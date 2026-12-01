"""A-R3-3.1：19:00 日报必须 compose→deliver 进 outreach 发信队列，且当日只发一次（跨重启）。

验收（逐条对应报告 3.1）：从 ``Wiring.background()`` 进；时钟 19:05 → outreach 队列
查到 ``reason=daily_digest`` 一行；同日再 tick 不新增；重建 Wiring 后再 tick 仍不新增；
时钟 18:59 时不产生。
"""

from __future__ import annotations

import daemon_wiring
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

CST = ZoneInfo("Asia/Shanghai")


def _ts(day: str, hh: int, mm: int) -> float:
    hour, minute = hh, mm
    return datetime.fromisoformat(day).replace(hour=hour, minute=minute, tzinfo=CST).timestamp()


def _host(root: Path, clock):
    """真 ``Wiring.background()`` + 真 ``_ReminderUpkeep``，只补 background 会碰到的几个属性。"""
    host = daemon_wiring.Wiring.__new__(daemon_wiring.Wiring)
    host.root = root
    host.clock = clock
    host.log = lambda *a, **k: None
    host.repair_route_pin = lambda: None
    host._dlc_dream_tick = lambda: None
    host.reminder_upkeep = daemon_wiring._ReminderUpkeep(root, clock)
    return host


def _digest_rows(root: Path):
    import outreach

    queue = outreach.Outreach(root)
    with queue._connect() as db:
        return [
            {"text": row[0], "reason": row[1], "dedupe_key": row[2]}
            for row in db.execute(
                "SELECT text, reason, dedupe_key FROM messages WHERE reason='daily_digest'"
            ).fetchall()
        ]


@pytest.fixture()
def env(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
    monkeypatch.setenv("JARVIS_REMINDER_MODE", "on")
    monkeypatch.setenv("JARVIS_ITEMS_MODE", "on")
    return root


def test_background_at_1905_delivers_digest_into_outreach_queue(env):
    clock = lambda: _ts("2026-11-24", 19, 5)
    _host(env, clock).background()

    rows = _digest_rows(env)
    assert len(rows) == 1, rows
    assert rows[0]["dedupe_key"].startswith("digest:2026-11-24")
    # 用户可见效果：队列里那条就是要发出去的日报正文，不是空壳记录
    assert "JARVIS 日报 2026-11-24" in rows[0]["text"]


def test_same_day_second_tick_adds_nothing(env):
    clock = lambda: _ts("2026-11-24", 19, 5)
    host = _host(env, clock)
    host.background()
    host.background()
    assert len(_digest_rows(env)) == 1


def test_rebuilt_wiring_does_not_resend_same_day(env):
    clock = lambda: _ts("2026-11-24", 19, 5)
    _host(env, clock).background()
    # 进程重启：全新的 Wiring 与全新的 ReminderEngine（进程内标志全丢）
    _host(env, clock).background()
    assert len(_digest_rows(env)) == 1


def test_before_1900_delivers_nothing(env):
    _host(env, lambda: _ts("2026-11-24", 18, 59)).background()
    assert _digest_rows(env) == []


def test_next_day_delivers_again(env):
    _host(env, lambda: _ts("2026-11-24", 19, 5)).background()
    _host(env, lambda: _ts("2026-11-25", 19, 5)).background()
    keys = sorted(row["dedupe_key"] for row in _digest_rows(env))
    assert keys == ["digest:2026-11-24", "digest:2026-11-25"]


def test_off_mode_delivers_nothing(env, monkeypatch):
    monkeypatch.setenv("JARVIS_REMINDER_MODE", "off")
    _host(env, lambda: _ts("2026-11-24", 19, 5)).background()
    assert _digest_rows(env) == []
