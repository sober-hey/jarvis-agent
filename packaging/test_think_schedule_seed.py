"""自定节奏 + 默认时点：默认 12:00/24:00，模型可自选 10 分钟~12 小时。

Sir 2026-11-27：把「自己决定下次隔多久」打开；12 点/24 点只是默认，不是硬限制。
锁三条：
* 打开后没有状态文件 → 起始时点来自默认时点表，不是"立刻想"；
* 本轮模型没给 next_think → 下一次回到默认时点；
* 模型给了 next_think → 按它；rails 仍把住 10 分钟下限 / 12 小时上限。
"""

from __future__ import annotations

import json
from datetime import datetime

from think_schedule import MAX_MINUTES, MIN_MINUTES, ThinkSchedule
from think_windows import ThinkWindows

ON = {"JARVIS_THINK_SCHEDULE": "on"}
WINDOWS = {"JARVIS_THINK_WINDOWS": "12:00,24:00"}
NOW = "2026-11-27 15:52"


def _ts(text: str) -> float:
    from jarvis_daemon import CST

    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=CST).timestamp()


class _Store:
    """最小账本：一轮 thought 调用 + 一条模型回复原文。"""

    def __init__(self, reply: str) -> None:
        self.reply = reply

    def iter_entries(self, category: str, after_seq: int = 0):
        if category == "model_call":
            return [{"id": "call-1", "seq": 2, "payload": {"phase": "thought"}}]
        if category == "model_response":
            return [{"id": "resp-1", "seq": 3, "payload": {"call_id": "call-1", "text": self.reply}}]
        return []


def _schedule(tmp_path, reply: str):
    windows = ThinkWindows(tmp_path, environ=WINDOWS)
    store = _Store(reply)
    schedule = ThinkSchedule(
        tmp_path,
        clock=lambda: _ts(NOW),
        store=lambda: store,
        environ=ON,
        seed_due=lambda now: windows.next_after(now),
    )
    schedule.start(_ts(NOW))
    return schedule


def test_start_uses_default_windows_not_now(tmp_path):
    assert _schedule(tmp_path, "").state.next_due == _ts("2026-11-28 00:00")


def test_missing_next_think_falls_back_to_default_window(tmp_path):
    schedule = _schedule(tmp_path, json.dumps({"thoughts": []}))
    receipt = schedule.after_round(_ts("2026-11-28 00:05"), since_seq=1)
    assert receipt is not None
    assert receipt["next_due"] == _ts("2026-11-28 12:00")


def test_model_choice_wins_and_rails_still_apply(tmp_path):
    cases = ((45, 45 * 60.0), (1, MIN_MINUTES * 60.0), (10_000, MAX_MINUTES * 60.0))
    for minutes, expected in cases:
        sub = tmp_path / str(minutes)
        sub.mkdir()
        reply = json.dumps({"next_think": {"minutes": minutes, "reason": "test"}})
        schedule = _schedule(sub, reply)
        receipt = schedule.after_round(_ts("2026-11-27 16:00"), since_seq=1)
        assert receipt is not None, minutes
        assert abs(receipt["next_due"] - (_ts("2026-11-27 16:00") + expected)) < 1.0, minutes


def test_woken_round_returns_to_default_window_not_model_choice(tmp_path):
    """唤醒轮（Sir 说话/告警）不参与下次间隔决策：跑完仍回到默认时点。"""
    reply = json.dumps({"next_think": {"minutes": 10, "reason": "被人叫醒"}})
    schedule = _schedule(tmp_path, reply)
    receipt = schedule.after_round(
        _ts("2026-11-27 15:30"), since_seq=1, default_due=_ts("2026-11-28 00:00")
    )
    assert receipt is not None
    assert receipt["next_due"] == _ts("2026-11-28 00:00")
    assert receipt["requested_minutes"] == 10  # 模型原话仍留档，只是不生效
