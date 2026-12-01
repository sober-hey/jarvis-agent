"""Tests for reminder_engine (P5 F5.3): pool filtering, per-day dedup, session merge, rule urgency."""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from item_ledger import ItemLedger
from reminder_engine import ReminderEngine, cst_date

BASE = 1_760_000_000.0  # fixed epoch


@pytest.fixture()
def data_root(monkeypatch):
    with tempfile.TemporaryDirectory(prefix="jarvis-acceptance-ts-") as temp:
        base = Path(temp).resolve()
        (base / "t").mkdir(mode=0o700)
        root = base / "t" / "acceptance-ts"
        root.mkdir(mode=0o700)
        monkeypatch.setenv("JARVIS_ACCEPTANCE_BASE", str(base))
        monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
        yield root


def _engine(data_root, now=BASE):
    led = ItemLedger(data_root)
    return led, ReminderEngine(data_root, led, clock=lambda: now)


def test_pool_excludes_done_canceled_deferred(data_root):
    led, eng = _engine(data_root)
    keep = led.create_item(type="todo", title="keep", due_at=BASE - 10, confidence=1.0)
    done = led.create_item(type="todo", title="done", due_at=BASE - 10, confidence=1.0)
    led.transition(done, "done", actor="t")
    canceled = led.create_item(type="todo", title="cancel", due_at=BASE - 10, confidence=1.0)
    led.transition(canceled, "canceled", actor="t")
    deferred = led.create_item(type="todo", title="defer", due_at=BASE - 10, confidence=1.0)
    led.transition(deferred, "deferred", actor="t", defer_until=BASE + 999)
    proposed = led.create_item(type="todo", title="prop", due_at=BASE - 10, confidence=0.4)
    pool = eng.build_pool(BASE)
    ids = {p["item_id"] for p in pool}
    assert keep in ids
    for excluded in (done, canceled, deferred, proposed):
        assert excluded not in ids
    assert len(pool) == 1


def test_each_item_appears_once_per_day(data_root):
    led, eng = _engine(data_root)
    n_items, n_days = 20, 12
    for i in range(n_items):
        led.create_item(type="todo", title=f"t{i}", due_at=BASE - 10,
                        urgency=i % 4, importance=i % 3, confidence=1.0)
    for day in range(n_days):
        now = BASE + day * 86400
        eng.collect(now)          # first pass records
        eng.collect(now)          # same-day repeat must add nothing
    total = led.read("SELECT count(*) AS n FROM reminders")[0]["n"]
    assert total == n_items * n_days  # each item exactly once per day


def test_merge_by_session_single_segment(data_root):
    led, eng = _engine(data_root)
    a = led.create_item(type="todo", title="a", session_id="s1", due_at=BASE - 10, confidence=1.0)
    b = led.create_item(type="todo", title="b", session_id="s1", due_at=BASE - 9, confidence=1.0)
    led.create_item(type="todo", title="c", session_id="s2", due_at=BASE - 8, confidence=1.0)
    segs = eng.merge_by_session(eng.build_pool(BASE))
    by_session = {s["session_id"]: s for s in segs}
    assert len(by_session["s1"]["items"]) == 2
    assert len(by_session["s2"]["items"]) == 1
    assert set(by_session["s1"]["dedup_keys"]) == {f"{a}:{cst_date(BASE)}", f"{b}:{cst_date(BASE)}"}


def test_urgency_by_rule_not_model(data_root):
    led, eng = _engine(data_root)
    iid = led.create_item(type="todo", title="imp", due_at=BASE - 10,
                          urgency=0, importance=0, confidence=1.0)
    item = led.get(iid)
    assert eng.tier_of(item, BASE) in ("important", "normal")
    assert eng.is_urgent(item, BASE) is False
    urgent_id = led.create_item(type="todo", title="due soon", deadline_at=BASE + 3600, confidence=1.0)
    assert eng.is_urgent(led.get(urgent_id), BASE) is True


def _intents(root: Path) -> list[dict]:
    import json as _json
    import sqlite3

    with sqlite3.connect(root / "outreach.db") as db:
        rows = db.execute("SELECT id,payload FROM intents").fetchall()
    return [{"id": r[0], "payload": _json.loads(r[1])} for r in rows]


def test_urgent_enqueued_as_emergency_intent(data_root, monkeypatch):
    monkeypatch.setenv("JARVIS_REMINDER_MODE", "on")
    led, eng = _engine(data_root)
    iid = led.create_item(type="commitment", title="pay", deadline_at=BASE + 600, confidence=1.0)
    intent_id = eng.dispatch_urgent(led.get(iid), BASE)
    assert intent_id
    found = [i for i in _intents(data_root) if i["id"].startswith("item-urgent:")]
    assert found and all(i["payload"]["urgency"] == "emergency" for i in found)


def test_urgent_latency_under_max(data_root, monkeypatch):
    import time

    monkeypatch.setenv("JARVIS_REMINDER_MODE", "on")
    led, eng = _engine(data_root)
    iid = led.create_item(type="commitment", title="pay", deadline_at=BASE + 600, confidence=1.0)
    started = time.monotonic()
    eng.dispatch_urgent(led.get(iid), BASE)
    assert time.monotonic() - started < 60


def test_urgent_escalates_after_window(data_root, monkeypatch):
    import reminder_engine as _re

    monkeypatch.setenv("JARVIS_REMINDER_MODE", "on")
    led, eng = _engine(data_root)
    iid = led.create_item(type="commitment", title="pay", deadline_at=BASE + 600, confidence=1.0)
    eng.dispatch_urgent(led.get(iid), BASE)
    later = BASE + _re.ESCALATE_AFTER + 5
    eng.dispatch_urgent(led.get(iid), later)   # escalates
    eng.dispatch_urgent(led.get(iid), later + 1)  # idempotent, no duplicate :n1
    esc = [i for i in _intents(data_root) if i["id"].endswith(":n1")]
    assert len(esc) == 1


def test_mode_off_does_not_dispatch(data_root, monkeypatch):
    monkeypatch.setenv("JARVIS_REMINDER_MODE", "off")
    led, eng = _engine(data_root)
    iid = led.create_item(type="commitment", title="pay", deadline_at=BASE + 600, confidence=1.0)
    assert eng.dispatch_urgent(led.get(iid), BASE) is None
