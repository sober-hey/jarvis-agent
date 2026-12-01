"""Tests for stall_detector (P5 F5.6 / S5.6.1)."""

from __future__ import annotations

import json
import sqlite3
import tempfile
from pathlib import Path

import pytest

from item_ledger import ItemLedger
from reminder_engine import ReminderEngine
import stall_detector
from stall_detector import DAY, STALL_BASELINE_DAYS, StallDetector

NOW = 1_760_000_000.0
TYPES = ["long_goal", "stage_goal", "project", "plan", "commitment", "todo", "research", "risk"]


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


def _set_activity(led: ItemLedger, item_id: str, ts: float) -> None:
    with led.connection() as db:
        db.execute("UPDATE items SET last_activity_at=?, state_changed_at=? WHERE item_id=?",
                   (ts, ts, item_id))


def test_detect_8_types_5_stalled_each(data_root):
    led = ItemLedger(data_root)
    det = StallDetector(data_root, led)
    stalled_ids = []
    for t in TYPES:
        for i in range(5):
            iid = led.create_item(type=t, title=f"{t}{i}", confidence=1.0)
            _set_activity(led, iid, NOW - STALL_BASELINE_DAYS[t] * 3 * DAY)
            stalled_ids.append(iid)
    scanned = {e["item_id"] for e in det.scan(NOW)}
    detected = sum(1 for iid in stalled_ids if iid in scanned)
    assert detected / len(stalled_ids) >= stall_detector.STALL_RECALL


def test_normal_samples_false_positive_bound(data_root):
    led = ItemLedger(data_root)
    det = StallDetector(data_root, led)
    for t in TYPES:
        for i in range(5):
            iid = led.create_item(type=t, title=f"{t}{i}", confidence=1.0)
            _set_activity(led, iid, NOW - 1 * DAY)  # recent, well under baseline
    flagged = det.scan(NOW)
    assert len(flagged) <= stall_detector.STALL_FP_MAX


def test_suggestion_cites_ledger_fact(data_root):
    led = ItemLedger(data_root)
    det = StallDetector(data_root, led)
    iid = led.create_item(type="project", title="迁移数据库", confidence=1.0)
    _set_activity(led, iid, NOW - STALL_BASELINE_DAYS["project"] * 3 * DAY)
    item = led.get(iid)
    suggestion = det.suggest_next(item)
    assert "迁移数据库" in suggestion  # cites the item title fact


def test_stall_gt2_reports_once(data_root, monkeypatch):
    monkeypatch.setenv("JARVIS_REMINDER_MODE", "on")
    led = ItemLedger(data_root)
    det = StallDetector(data_root, led)
    rem = ReminderEngine(data_root, led, clock=lambda: NOW)
    iid = led.create_item(type="project", title="拖住的项目", confidence=1.0)
    _set_activity(led, iid, NOW - STALL_BASELINE_DAYS["project"] * 3 * DAY)  # stall>2
    det.escalate(NOW, rem)
    det.escalate(NOW, rem)  # idempotent: once per item
    with sqlite3.connect(data_root / "outreach.db") as db:
        n = db.execute("SELECT count(*) FROM intents WHERE id LIKE 'report:risk:stall:%'").fetchone()[0]
    assert n == 1
