"""A-R3-3.2：紧急事项必须随时提醒，不能被 19:00 日报闸门掐住。

验收（逐条对应报告 3.2）：时钟 10:00 放入 emergency 事项，tick 后 outreach 查到
``urgency=emergency`` 意图一行；1 分钟内再 tick 不重复；21:30 新增的 emergency 当次即推。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import daemon_wiring
import reminder_engine

CST = ZoneInfo("Asia/Shanghai")


def _ts(day: str, hh: int, mm: int) -> float:
    return datetime.fromisoformat(day).replace(hour=hh, minute=mm, tzinfo=CST).timestamp()


def _host(root: Path, clock):
    host = daemon_wiring.Wiring.__new__(daemon_wiring.Wiring)
    host.root = root
    host.clock = clock
    host.log = lambda *a, **k: None
    host.repair_route_pin = lambda: None
    host._dlc_dream_tick = lambda: None
    host.reminder_upkeep = daemon_wiring._ReminderUpkeep(root, clock)
    return host


def _emergency_intents(root: Path):
    """发信队列里的紧急意图（intents 表 + payload.urgency）。"""
    import json

    import outreach

    queue = outreach.Outreach(root)
    with queue._connect() as db:
        rows = db.execute("SELECT id, payload FROM intents ORDER BY created_at").fetchall()
    out = []
    for intent_id, payload in rows:
        try:
            data = json.loads(payload)
        except Exception:
            continue
        if data.get("urgency") == "emergency":
            out.append({"id": intent_id, "reason": data.get("reason", "")})
    return out


def _add_emergency(root: Path, deadline: float, title: str = "服务器证书今天到期") -> str:
    from item_ledger import ItemLedger

    return ItemLedger(root).create_item(
        type="risk", title=title, deadline_at=deadline, urgency=4, importance=4,
        source_ref="test:r3-urgent", actor="test",
    )


@pytest.fixture()
def env(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
    monkeypatch.setenv("JARVIS_REMINDER_MODE", "on")
    monkeypatch.setenv("JARVIS_ITEMS_MODE", "on")
    return root


def test_emergency_at_1000_is_pushed_before_digest_time(env):
    now = _ts("2026-11-24", 10, 0)
    _add_emergency(env, deadline=now + 3600)
    _host(env, lambda: now).background()

    intents = _emergency_intents(env)
    assert len(intents) == 1, intents
    assert intents[0]["reason"].startswith("urgent_item:")


def test_second_tick_within_a_minute_does_not_duplicate(env):
    now = _ts("2026-11-24", 10, 0)
    _add_emergency(env, deadline=now + 3600)
    host = _host(env, lambda: now)
    host.background()
    host.background()  # 同一分钟再 tick
    assert len(_emergency_intents(env)) == 1


def test_emergency_added_at_2130_is_pushed_on_that_tick(env):
    later = _ts("2026-11-24", 21, 30)
    _add_emergency(env, deadline=later + 600, title="磁盘只剩 3%")
    _host(env, lambda: later).background()
    intents = _emergency_intents(env)
    assert len(intents) == 1
    assert "磁盘只剩 3%" not in intents[0]["reason"]  # reason 只带 item id，不带原文


def test_after_digest_still_scans_on_next_minute(env):
    """19:00 之后不能停扫：19:05 推一条，19:06 再来一条新的也要推。"""
    first = _ts("2026-11-24", 19, 5)
    _add_emergency(env, deadline=first + 600, title="第一条")
    _host(env, lambda: first).background()
    second = _ts("2026-11-24", 19, 6)
    _add_emergency(env, deadline=second + 600, title="第二条")
    _host(env, lambda: second).background()
    assert len(_emergency_intents(env)) == 2


def test_not_urgent_item_is_not_pushed(env):
    now = _ts("2026-11-24", 10, 0)
    from item_ledger import ItemLedger

    ItemLedger(env).create_item(type="todo", title="下周整理书架", due_at=now - 10,
                                urgency=1, importance=1, source_ref="test:calm", actor="test")
    _host(env, lambda: now).background()
    assert _emergency_intents(env) == []


def test_off_mode_pushes_nothing(env, monkeypatch):
    monkeypatch.setenv("JARVIS_REMINDER_MODE", "off")
    now = _ts("2026-11-24", 10, 0)
    _add_emergency(env, deadline=now + 600)
    _host(env, lambda: now).background()
    assert _emergency_intents(env) == []
