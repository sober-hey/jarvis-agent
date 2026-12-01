"""Tests for the event+projection ledger base (P0 S0.6.1)."""

from __future__ import annotations

import multiprocessing
import os
import sqlite3
from pathlib import Path

import pytest

import ledger_base
from ledger_base import Change, Conflict, EventLedger, LedgerError

EVENTS_DDL = """
CREATE TABLE IF NOT EXISTS demo_events (
  seq        INTEGER PRIMARY KEY AUTOINCREMENT,
  at         REAL NOT NULL,
  actor      TEXT NOT NULL,
  type       TEXT NOT NULL,
  session_id TEXT,
  idem_key   TEXT,
  body       TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS demo_events_idem ON demo_events(idem_key) WHERE idem_key IS NOT NULL;
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);
"""


class DemoLedger(EventLedger):
    DDL = EVENTS_DDL
    EVENTS_TABLE = "demo_events"
    PROJECTIONS = ("kv",)


@pytest.fixture()
def ledger(tmp_path):
    return DemoLedger(tmp_path / "demo.db")


def _kv(key: str, value: str) -> Change:
    return Change("kv", {"k": key}, {"k": key, "v": value})


def test_append_and_project(ledger):
    assert ledger.write("demo.set", [_kv("a", "1")], actor="test") == 1
    assert ledger.read("SELECT k, v FROM kv") == [{"k": "a", "v": "1"}]
    assert len(ledger.events()) == 1


def test_idem_key_returns_none(ledger):
    assert ledger.write("demo.set", [_kv("a", "1")], actor="test", idem_key="k1") == 1
    assert ledger.write("demo.set", [_kv("a", "2")], actor="test", idem_key="k1") is None
    assert len(ledger.events()) == 1
    assert ledger.read("SELECT v FROM kv") == [{"v": "1"}]


def test_guard_conflict_rolls_back(ledger):
    def guard(db):
        raise Conflict("nope")

    with pytest.raises(Conflict):
        ledger.write("demo.set", [_kv("a", "1")], actor="test", guard=guard)
    assert ledger.events() == []
    assert ledger.read("SELECT * FROM kv") == []


def test_append_only_trigger(ledger):
    ledger.write("demo.set", [_kv("a", "1")], actor="test")
    with pytest.raises(sqlite3.IntegrityError):
        with ledger.connection() as db:
            db.execute("UPDATE demo_events SET actor='x'")
    with pytest.raises(sqlite3.IntegrityError):
        with ledger.connection() as db:
            db.execute("DELETE FROM demo_events")


def test_post_apply_failure_rolls_back(ledger):
    ledger.post_apply = lambda db, events: (_ for _ in ()).throw(RuntimeError("boom"))
    with pytest.raises(RuntimeError):
        ledger.write("demo.set", [_kv("a", "1")], actor="test")
    assert ledger.events() == []
    assert ledger.read("SELECT * FROM kv") == []


def test_post_apply_sees_same_transaction(tmp_path):
    seen: list[int] = []

    def post_apply(db, events):
        seen.append(db.execute("SELECT COUNT(*) FROM kv").fetchone()[0])

    ledger = DemoLedger(tmp_path / "demo.db", post_apply=post_apply)
    ledger.write("demo.set", [_kv("a", "1")], actor="test")
    assert seen == [1]


def test_rebuild_digest_equal(ledger, tmp_path):
    for index in range(5):
        ledger.write("demo.set", [_kv(f"k{index}", str(index))], actor="test")
    ledger.write("demo.delete", [Change("kv", {"k": "k1"}, None)], actor="test")
    target = tmp_path / "rebuilt.db"
    ledger.rebuild_into(target)
    rebuilt = DemoLedger(target)
    assert rebuilt.projection_digest() == ledger.projection_digest()
    assert rebuilt.read("SELECT * FROM kv ORDER BY k") == ledger.read("SELECT k, v FROM kv ORDER BY k")


def test_refuses_symlink(tmp_path):
    real = tmp_path / "real.db"
    real.write_text("", encoding="utf-8")
    link = tmp_path / "link.db"
    link.symlink_to(real)
    with pytest.raises(LedgerError):
        DemoLedger(link)


def test_file_permissions(tmp_path):
    ledger = DemoLedger(tmp_path / "secure" / "demo.db")
    ledger.write("demo.set", [_kv("a", "1")], actor="test")
    assert ledger.path.stat().st_mode & 0o777 == 0o600
    assert ledger.path.parent.stat().st_mode & 0o777 == 0o700


def test_unknown_projection_table_rejected(ledger):
    with pytest.raises(LedgerError):
        ledger.write("demo.set", [Change("other", {"k": "a"}, {"k": "a"})], actor="test")


def _writer(path: str, count: int, tag: str, queue) -> None:
    ledger = DemoLedger(Path(path))
    for index in range(count):
        ledger.write("demo.set", [_kv(f"{tag}-{index}", str(index))], actor=tag)
    queue.put(tag)


def test_two_processes_500_writes_each(tmp_path):
    path = tmp_path / "shared.db"
    DemoLedger(path)
    ctx = multiprocessing.get_context("spawn")
    queue = ctx.Queue()
    procs = [ctx.Process(target=_writer, args=(str(path), 500, f"p{i}", queue)) for i in range(2)]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(180)
    assert [proc.exitcode for proc in procs] == [0, 0]

    ledger = DemoLedger(path)
    events = ledger.events()
    assert len(events) == 1000
    assert [event["seq"] for event in events] == list(range(1, 1001))
    target = tmp_path / "rebuilt.db"
    ledger.rebuild_into(target)
    assert DemoLedger(target).projection_digest() == ledger.projection_digest()


def test_self_evaluate_is_static():
    data = ledger_base.self_evaluate()
    assert data["module"] == "ledger_base"
    assert isinstance(data["known_limitations"], list)
