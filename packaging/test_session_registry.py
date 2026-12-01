"""Tests for session.db (P1 F1.1 / F1.2 / S1.1.3)."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

import pytest

import session_registry as sr
from ledger_base import Conflict, LedgerError


@pytest.fixture()
def root(tmp_path, monkeypatch):
    base = tmp_path / "data"
    base.mkdir(mode=0o700)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(base))
    return base


@pytest.fixture()
def reg(root):
    return sr.open_registry(root)


def test_create_and_read_back(reg):
    sid = reg.create(title="办公桌改造", kind="project", goal="换桌面", deliverable="桌子")
    row = reg.get(sid)
    assert row["title"] == "办公桌改造"
    assert row["kind"] == "project"
    assert row["state"] == "active"
    assert row["version"] == 1
    assert row["created_at"] == row["last_activity_at"]


def test_create_is_idempotent_on_idem_key(reg):
    first = reg.create(title="A", kind="adhoc", session_id="s-fixed")
    second = reg.create(title="B", kind="adhoc", session_id="s-fixed")
    assert first == second == "s-fixed"
    assert len(reg.events()) == 1
    assert reg.get("s-fixed")["title"] == "A"


def test_system_sessions_preset(root):
    sr.ensure_system_sessions(root)
    reg = sr.open_registry(root)
    rows = {row["session_id"]: row for row in reg.read("SELECT * FROM sessions")}
    assert sr.ROUTINE in rows and sr.UNASSIGNED in rows
    assert rows[sr.ROUTINE]["kind"] == "system"
    # idempotent: a second call adds no events
    before = len(reg.events())
    sr.ensure_system_sessions(root)
    assert len(sr.open_registry(root).events()) == before


def test_update_bumps_version_and_sets_last_activity(reg):
    sid = reg.create(title="A", kind="project")
    before = reg.get(sid)["last_activity_at"]
    version = reg.update(sid, goal="新目标", now=before + 10)
    assert version == 2
    row = reg.get(sid)
    assert row["goal"] == "新目标"
    assert row["last_activity_at"] == pytest.approx(before + 10)


def test_set_state_validates_enum(reg):
    sid = reg.create(title="A", kind="project")
    with pytest.raises(ValueError):
        reg.set_state(sid, "sleeping")
    assert reg.get(sid)["state"] == "active"


def test_optimistic_concurrency_conflict(reg):
    sid = reg.create(title="A", kind="project")
    reg.update(sid, goal="x")
    with pytest.raises(Conflict):
        reg.update(sid, expect_version=1, goal="y")
    assert reg.get(sid)["goal"] == "x"


def test_add_ref_idempotent_and_move(reg):
    a = reg.create(title="A", kind="project")
    b = reg.create(title="B", kind="project")
    reg.add_ref(a, "company_task", "t1")
    reg.add_ref(a, "company_task", "t1")
    assert len(reg.refs_of(a)) == 1
    reg.move_ref("company_task", "t1", b)
    assert reg.resolve_ref("company_task", "t1")["session_id"] == b
    assert len(reg.refs_of(a)) == 0
    types = [event["type"] for event in reg.events()]
    assert "session.ref_moved" in types


def test_invalid_ref_kind_rejected(reg):
    sid = reg.create(title="A", kind="project")
    with pytest.raises(ValueError):
        reg.add_ref(sid, "not_a_kind", "x")


def test_archive_keeps_ref_count(reg):
    sid = reg.create(title="A", kind="project")
    for index in range(3):
        reg.add_ref(sid, "bg_task", f"t{index}")
    before = len(reg.refs_of(sid))
    reg.set_state(sid, "archived")
    assert reg.get(sid)["state"] == "archived"
    assert len(reg.refs_of(sid)) == before == 3


def test_search_index_refreshed_in_same_transaction(reg):
    sid = reg.create(title="空调维修", kind="adhoc", goal="客厅空调不制冷")
    hits = reg.search("空调维")  # trigram 需要 3 个字符以上
    assert [row["session_id"] for row in hits] == [sid]
    reg.update(sid, goal="卧室空调噪音")
    assert "卧室空" in reg.search("卧室空")[0]["text"]


def test_replay_projection_digest_matches(reg, tmp_path):
    for index in range(5):
        sid = reg.create(title=f"S{index}", kind="project")
        reg.add_ref(sid, "bg_task", f"t{index}")
        reg.link(sid, sr.ROUTINE, "related")
    target = tmp_path / "rebuilt.db"
    reg.rebuild_into(target)
    rebuilt = sr.SessionRegistry(target)
    assert rebuilt.projection_digest() == reg.projection_digest()


def test_twenty_thousand_step_replay_matches(root, tmp_path):
    reg = sr.open_registry(root)
    sr.ensure_system_sessions(root)
    ids = [reg.create(title=f"S{i}", kind="project") for i in range(40)]
    started = time.time()
    for step in range(20000):
        sid = ids[step % len(ids)]
        if step % 3 == 0:
            reg.add_ref(sid, "bg_task", f"job-{step}")
        elif step % 3 == 1:
            reg.link(sid, sr.ROUTINE, "related")
        else:
            reg.touch(sid)
    assert len(reg.events()) == 20000 + 42  # 40 creates + 2 system sessions
    target = tmp_path / "replay.db"
    reg.rebuild_into(target)
    assert sr.SessionRegistry(target).projection_digest() == reg.projection_digest()
    seqs = [event["seq"] for event in reg.events()]
    assert seqs == list(range(1, len(seqs) + 1))
    assert time.time() - started < 600


def test_two_hundred_crash_restarts_integrity(root):
    db = root / "state" / "session" / "session.db"
    sr.open_registry(root)  # create schema once
    for index in range(200):
        pid = os.fork()
        if pid == 0:  # child: write one event then die without closing
            try:
                reg = sr.SessionRegistry(db)
                reg.create(title=f"crash{index}", kind="adhoc")
            finally:
                os._exit(0)
        os.waitpid(pid, 0)
    reg = sr.open_registry(root)
    with reg.connection() as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    events = reg.events()
    assert len(events) == 200
    assert [event["seq"] for event in events] == list(range(1, 201))
    assert len(reg.read("SELECT session_id FROM sessions")) == 200


def test_self_evaluate_static():
    data = sr.self_evaluate()
    assert data["module"] == "session_registry"
    assert set(data) == {"module", "domain", "current_version", "known_limitations"}


# --------------------------------------------------- S1.2.1 registration


def test_register_dispatch_ref_writes_ref(root, monkeypatch):
    monkeypatch.setenv("JARVIS_SESSION_MODE", "on")
    sr.register_dispatch_ref(root, "company_task", "t-1")
    reg = sr.open_registry(root)
    assert reg.resolve_ref("company_task", "t-1")["session_id"] == sr.UNASSIGNED


def test_register_dispatch_ref_off_is_noop(root, monkeypatch):
    monkeypatch.setenv("JARVIS_SESSION_MODE", "off")
    sr.register_dispatch_ref(root, "company_task", "t-2")
    assert not (root / "state" / "session" / "pending-refs.jsonl").exists()
    assert not (root / "state" / "session" / "session.db").exists()


def test_register_dispatch_ref_never_raises_on_broken_db(root, monkeypatch):
    monkeypatch.setenv("JARVIS_SESSION_MODE", "on")
    broken = root / "blocked"
    broken.write_text("")  # a file where a directory is needed
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(broken))
    sr.register_dispatch_ref(None, "bg_task", "t-3")  # must not raise


def test_flush_pending_replays_then_drains(root, monkeypatch):
    monkeypatch.setenv("JARVIS_SESSION_MODE", "on")
    path = root / "state" / "session" / "pending-refs.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lines = [
        json.dumps({"ref_kind": "bg_task", "ref_id": "j1", "session_id": sr.UNASSIGNED,
                    "method": "default", "at": 1.0}),
        json.dumps({"ref_kind": "bg_task", "ref_id": "j2", "session_id": sr.UNASSIGNED,
                    "method": "default", "at": 2.0}),
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert sr.flush_pending(root) == 2
    reg = sr.open_registry(root)
    got = {row["ref_id"] for row in reg.read("SELECT ref_id FROM session_refs")}
    assert got == {"j1", "j2"}
    assert path.read_text(encoding="utf-8").strip() == ""
