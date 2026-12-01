"""固定时点念头闸：只在 Sir 指定的本地时刻自己思考。

2026-11-27 Sir 令：每天 12:00 和 24:00 想，其余时间不思考。边界：
* 时点解析严格（跨天、排序、非法值）；
* 下一时点严格晚于现在，跨午夜顺延；
* 启动落在时点后 15 分钟内且该时点没跑过 → 立即补一轮；跑过就不补；
* 一轮跑完记下这个时点，重启不会再跑同一时点。
"""

from __future__ import annotations

import json
from datetime import datetime

import pytest

from think_windows import ENV, START_GRACE_S, ThinkWindows, parse


def _windows(tmp_path, value="12:00,00:00"):
    return ThinkWindows(tmp_path, environ={ENV: value})


def _ts(text: str) -> float:
    from jarvis_daemon import CST

    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=CST).timestamp()


def test_parse_sorts_and_rejects_garbage():
    assert parse("12:00,00:00") == ((0, 0), (12, 0))
    assert parse("24:00") == ((0, 0),)  # Sir 说「24 点」即午夜，等同 00:00
    with pytest.raises(ValueError):
        parse("12:60")
    with pytest.raises(ValueError):
        parse("noon")


def test_disabled_without_env(tmp_path):
    assert ThinkWindows(tmp_path, environ={}).enabled is False


def test_next_after_crosses_midnight(tmp_path):
    windows = _windows(tmp_path)
    assert windows.next_after(_ts("2026-11-27 13:00")) == _ts("2026-11-28 00:00")
    assert windows.next_after(_ts("2026-11-27 23:00")) == _ts("2026-11-28 00:00")
    assert windows.next_after(_ts("2026-11-28 00:00")) == _ts("2026-11-28 12:00")
    assert windows.next_after(_ts("2026-11-28 11:59")) == _ts("2026-11-28 12:00")


def test_startup_inside_grace_fires_but_only_once(tmp_path):
    windows = _windows(tmp_path)
    now = _ts("2026-11-27 12:05")
    assert windows.startup_due(now) == now  # 时点后 START_GRACE_S 内补跑
    windows.after_round(now)  # 跑完记账
    assert windows.startup_due(now) == _ts("2026-11-28 00:00")  # 重启不再补
    assert json.loads(windows.state_path.read_text())["last_slot"] == _ts("2026-11-27 12:00")


def test_startup_outside_grace_waits_for_next_slot(tmp_path):
    windows = _windows(tmp_path)
    now = _ts("2026-11-27 15:52")
    assert now - _ts("2026-11-27 12:00") > START_GRACE_S
    assert windows.startup_due(now) == _ts("2026-11-28 00:00")


def test_after_round_marks_and_returns_next(tmp_path):
    windows = _windows(tmp_path)
    now = _ts("2026-11-28 00:10")
    assert windows.after_round(now) == _ts("2026-11-28 12:00")
    assert json.loads(windows.state_path.read_text())["last_slot"] == _ts("2026-11-28 00:00")
