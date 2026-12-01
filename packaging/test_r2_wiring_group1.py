"""Group 1 (R2 wiring) e2e: daemon_wiring.background() ticks P5 upkeep into items.db.

Covers the acceptance-report §4 group 1 requirement: from the entry function
``daemon_wiring.Wiring.background()`` into the *new* items ledger, with a real row
written via SQL. No real model, no network.

Also a negative control: with the switches off (default) the same entry writes
nothing and does not even create items.db.
"""

from __future__ import annotations

import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import daemon_wiring
from item_ledger import ItemLedger

CST = ZoneInfo("Asia/Shanghai")


def _root() -> Path:
    base = Path(tempfile.mkdtemp(prefix="r2w-g1-"))
    (base / "t").mkdir(mode=0o700)
    root = base / "t" / "acceptance-r2w"
    root.mkdir(mode=0o700)
    return root


def _host(root: Path, clock, *, reminder=True, stall=True, autonomy=True):
    """A minimal constructable object whose ``background()`` runs the real code.

    Uses ``Wiring.__new__`` so ``Wiring.background`` is bound to a real instance;
    only the handful of attributes the loop touches are provided. The three P5
    upkeeps are real objects, exactly as ``_wire_integrations`` builds them.
    """
    w = daemon_wiring.Wiring.__new__(daemon_wiring.Wiring)
    w.root = root
    w.clock = clock
    w.log = lambda *a, **k: None
    w.repair_route_pin = lambda: None
    w._dlc_dream_tick = lambda: None
    w.reminder_upkeep = daemon_wiring._ReminderUpkeep(root, clock) if reminder else None
    w.stall_upkeep = daemon_wiring._StallUpkeep(root, clock) if stall else None
    w.autonomy_upkeep = daemon_wiring._AutonomyUpkeep(root, clock) if autonomy else None
    return w


def test_background_entry_writes_item_ledger_reminder_row(monkeypatch):
    root = _root()
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
    monkeypatch.setenv("JARVIS_REMINDER_MODE", "on")
    monkeypatch.delenv("JARVIS_AUTONOMY_MODE", raising=False)

    # 一个已到点的事项（due 在过去、无 deadline => 不进紧急推送，只入提醒池）
    clock_val = datetime(2026, 11, 23, 19, 30, tzinfo=CST).timestamp()
    led = ItemLedger(root)
    item_id = led.create_item(
        type="todo", title="交季度报告", due_at=clock_val - 3600,
        deadline_at=None, actor="test",
    )

    w = _host(root, lambda: clock_val)
    # 入口函数：真 daemon_wiring.Wiring.background
    daemon_wiring.Wiring.background(w)

    db = root / "state" / "items" / "items.db"
    assert db.exists(), "items.db should have been created by the reminder tick"
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    try:
        reminders = con.execute(
            "SELECT item_id, tier, digest_date FROM reminders WHERE item_id=?", (item_id,)
        ).fetchall()
        events = con.execute(
            "SELECT type FROM item_events WHERE type='item.reviewed'"
        ).fetchall()
    finally:
        con.close()

    assert reminders, "expected a reminders projection row for the due item"
    assert reminders[0]["item_id"] == item_id
    assert reminders[0]["digest_date"] == "2026-11-23"
    assert events, "expected an item.reviewed event row in the new ledger"


def test_background_off_writes_nothing_and_creates_no_items_db(monkeypatch):
    root = _root()
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
    for flag in ("JARVIS_REMINDER_MODE", "JARVIS_ITEMS_MODE", "JARVIS_AUTONOMY_MODE"):
        # 默认已改为 on（可直接上线）；本用例测「off 档零副作用」，显式设 off。
        monkeypatch.setenv(flag, "off")

    clock_val = datetime(2026, 11, 23, 19, 30, tzinfo=CST).timestamp()
    w = _host(root, lambda: clock_val)
    daemon_wiring.Wiring.background(w)

    # off 档：任何 P5 upkeep 都不建库、不写行
    assert not (root / "state" / "items" / "items.db").exists()
