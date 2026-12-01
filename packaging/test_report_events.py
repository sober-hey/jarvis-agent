"""Tests for report_event seven-situation emitter (P5 F5.5 / S5.5.1)."""

from __future__ import annotations

import json
import sqlite3
import tempfile
from pathlib import Path

import pytest

import reminder_engine
from item_ledger import ItemLedger
from reminder_engine import REPORT_URGENCY_MAP, ReminderEngine

NOW = 1_760_000_000.0
SEVEN = ["progress", "major_problem", "breakthrough", "risk", "needs_decision", "task_done", "long_goal_change"]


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
    return led, ReminderEngine(data_root, led, clock=lambda: NOW)


def _report_intents(root: Path) -> list[dict]:
    db_path = root / "outreach.db"
    if not db_path.exists():
        return []
    with sqlite3.connect(db_path) as db:
        rows = db.execute("SELECT id,payload FROM intents WHERE id LIKE 'report:%'").fetchall()
    return [{"id": r[0], "payload": json.loads(r[1])} for r in rows]


def test_seven_events_each_trigger_once(data_root):
    led, eng = _engine(data_root)
    for event_type in SEVEN:
        for i in range(5):
            eng.report_event(event_type, {"ref": f"{event_type}-{i}"})
    intents = _report_intents(data_root)
    assert len(intents) == 35
    # each (type, ref) exactly once even if repeated
    eng.report_event("progress", {"ref": "progress-0"})
    assert len(_report_intents(data_root)) == 35


def test_plain_progress_triggers_zero(data_root):
    led, eng = _engine(data_root)
    for i in range(100):
        assert eng.report_event("ordinary_progress", {"ref": f"p{i}"}) is None
    assert _report_intents(data_root) == []


def test_urgency_from_map(data_root):
    led, eng = _engine(data_root)
    for event_type in SEVEN:
        eng.report_event(event_type, {"ref": f"{event_type}-x"})
    intents = {i["id"]: i for i in _report_intents(data_root)}
    for event_type in SEVEN:
        intent = intents[f"report:{event_type}:{event_type}-x"]
        assert intent["payload"]["urgency"] == REPORT_URGENCY_MAP[event_type]


def test_mode_off_emits_nothing(data_root, monkeypatch):
    monkeypatch.setenv("JARVIS_REMINDER_MODE", "off")
    led, eng = _engine(data_root)
    assert eng.report_event("major_problem", {"ref": "x"}) is None
    assert _report_intents(data_root) == []
