"""Tests for digest delivery & quota exemption (P5 F5.4 / S5.4.2)."""

from __future__ import annotations

import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path

import pytest

from item_ledger import ItemLedger
from reminder_engine import CST, ReminderEngine

NOW = datetime(2025, 11, 22, 19, 0, tzinfo=CST)


@pytest.fixture()
def data_root(monkeypatch):
    with tempfile.TemporaryDirectory(prefix="jarvis-acceptance-ts-") as temp:
        base = Path(temp).resolve()
        (base / "t").mkdir(mode=0o700)
        root = base / "t" / "acceptance-ts"
        root.mkdir(mode=0o700)
        monkeypatch.setenv("JARVIS_ACCEPTANCE_BASE", str(base))
        monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
        monkeypatch.setenv("JARVIS_REMINDER_MODE", "on")
        yield root


def _engine(data_root):
    led = ItemLedger(data_root)
    return led, ReminderEngine(data_root, led, clock=lambda: NOW.timestamp())


def _preset_deliveries(db_path: Path, n: int, *, kind: str, urgency: str = "normal") -> None:
    with sqlite3.connect(db_path) as db:
        for i in range(n):
            db.execute(
                "INSERT INTO deliveries(key,created_at,urgency,reason,text,channel,kind,message_ids) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (f"preset-{kind}-{i}-{urgency}", NOW.isoformat(), urgency, "preset", "x", "email",
                 kind, "[]"),
            )
        db.commit()


def _delivery_count(db_path: Path, reason: str) -> int:
    with sqlite3.connect(db_path) as db:
        return db.execute("SELECT count(*) FROM deliveries WHERE reason=?", (reason,)).fetchone()[0]


def test_digest_ignores_proactive_daily_limit(data_root):
    led, eng = _engine(data_root)
    queue = eng._outreach_queue()
    _preset_deliveries(queue.db_path, 8, kind="proactive")  # 8 proactive today
    text, numbers = eng.compose_digest(NOW.timestamp())
    assert eng.deliver_digest(text, numbers, NOW.timestamp())
    queue.dispatch_due(now=NOW)
    assert _delivery_count(queue.db_path, "daily_digest") == 1


def test_digest_delivered_outside_quiet_even_if_regular_cap_hit(data_root):
    led, eng = _engine(data_root)
    queue = eng._outreach_queue()
    _preset_deliveries(queue.db_path, 2, kind="single")  # REGULAR_HOURLY_LIMIT reached
    text, numbers = eng.compose_digest(NOW.timestamp())
    eng.deliver_digest(text, numbers, NOW.timestamp())
    queue.dispatch_due(now=NOW)
    assert _delivery_count(queue.db_path, "daily_digest") == 1


def test_digest_not_delivered_during_quiet(data_root, monkeypatch):
    monkeypatch.setenv("JARVIS_DAILY_DIGEST_AT", "03:00")
    quiet_now = datetime(2025, 11, 22, 3, 0, tzinfo=CST)
    led, eng = _engine(data_root)
    text, numbers = eng.compose_digest(quiet_now.timestamp())
    assert eng.deliver_digest(text, numbers, quiet_now.timestamp()) is None
    with sqlite3.connect(eng._outreach_queue().db_path) as db:
        assert db.execute("SELECT count(*) FROM messages WHERE dedupe_key LIKE 'digest:%'").fetchone()[0] == 0


def test_digest_idempotent_same_day(data_root):
    led, eng = _engine(data_root)
    queue = eng._outreach_queue()
    text, numbers = eng.compose_digest(NOW.timestamp())
    eng.deliver_digest(text, numbers, NOW.timestamp())
    eng.deliver_digest(text, numbers, NOW.timestamp())  # same-day repeat
    queue.dispatch_due(now=NOW)
    assert _delivery_count(queue.db_path, "daily_digest") == 1  # only one delivery same day


def test_non_digest_still_capped(data_root):
    led, eng = _engine(data_root)
    queue = eng._outreach_queue()
    _preset_deliveries(queue.db_path, 2, kind="single")  # cap reached
    queue.enqueue("普通消息", reason="plain", urgency="normal", dedupe_key="plain:1", now=NOW)
    queue.dispatch_due(now=NOW)
    assert _delivery_count(queue.db_path, "plain") == 0  # still capped
