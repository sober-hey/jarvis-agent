"""``vendor/digital-life-core/src/sleep-energy.ts`` 的逐函数对译（休眠与自然恢复 · 积分内核）。

上游为什么是**分段积分**而不是"总时长 × 速率"：速率取决于当时的能量与时段，
一次惰性结算可能横跨 8 小时，一次乘法算不出这种变化。这里照抄分段逻辑，
步长 5 分钟、上限 2000 段，误差与上游完全一致。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from .compat import js_round

__all__ = [
    "DEFAULT_QUIET_HOURS",
    "DEFAULT_SLEEP_CONFIG",
    "is_quiet_hour",
    "settle_rest",
]

DEFAULT_QUIET_HOURS = (0, 6)

DEFAULT_SLEEP_CONFIG: dict[str, Any] = {
    "recoverPerMinute": 0.2,      # 50 点 → 250 分钟 ≈ 4 小时
    "sleepRecoverPerMinute": 1,   # 0 → 60 用一小时；0 → 20 只要 20 分钟
    "sleepEnergyThreshold": 20,
    "naturalCap": 60,
    "overshootDecayPerMinute": 0.1,
    "quietHours": DEFAULT_QUIET_HOURS,
    "stepMinutes": 5,
}

MAX_STEPS = 2000
MINUTE = 60_000


def is_quiet_hour(ms: float, quiet_hours: tuple[int, int] | None) -> bool:
    """某个时刻是否落在深夜窗口里（本地时区，上游 86）。"""
    if not quiet_hours:
        return False
    start, end = quiet_hours
    if start == end:
        return False
    hour = datetime.fromtimestamp(ms / 1000).hour
    # 跨零点：22 → 3 表示 22,23,0,1,2
    return start <= hour < end if start < end else (hour >= start or hour < end)


def _plan_steps(now_ms: float, elapsed_ms: float, step_minutes: float) -> list[tuple[float, float]]:
    """把一次结算切成若干段，返回每段的（开始时刻, 时长毫秒）。"""
    total = max(0, elapsed_ms)
    if total <= 0:
        return []
    step_ms = max(1, step_minutes) * MINUTE
    # 段数太多就放大步长：宁可粗一点，也不要在一次读状态里跑几十万次循环。
    step = max(step_ms, total / MAX_STEPS)
    steps: list[tuple[float, float]] = []
    consumed = 0.0
    while consumed < total:
        span = min(step, total - consumed)
        steps.append((now_ms - total + consumed, span))
        consumed += span
    return steps


def settle_rest(inputs: Mapping[str, Any]) -> dict[str, Any]:
    """结算一段"没人管它"的时间（上游 122）。纯函数：不读时钟、不写盘。"""
    config = inputs["config"]
    cap = min(inputs["maxEnergy"], max(0, config["naturalCap"]))
    threshold = max(0, config["sleepEnergyThreshold"])
    quiet_fn: Callable[[float], bool] = inputs.get("isQuietHour") or (
        lambda ms: is_quiet_hour(ms, config["quietHours"])
    )

    # 冻结：既不回血也不衰减。急停是人的明确指令，机器不该替人改主意。
    if inputs["frozen"]:
        return {"energy": inputs["energy"], "sleepMs": 0, "mode": "frozen"}

    energy = max(0, min(inputs["maxEnergy"], inputs["energy"]))
    sleep_ms = 0.0
    saw_deep_sleep = False
    saw_night_rest = False

    for at, span in _plan_steps(inputs["nowMs"], inputs["elapsedMs"], config["stepMinutes"]):
        minutes = span / MINUTE
        quiet = quiet_fn(at)
        # 深度休眠的判据是"当下的能量"，不是"结算时的能量"。
        deep = energy < threshold
        if deep:
            saw_deep_sleep = True
            sleep_ms += span
        elif quiet:
            saw_night_rest = True

        if energy >= cap:
            # 高于自然上限：朝 cap 回落（人工喂满的部分留不住，但也不会瞬间蒸发）
            energy = max(cap, energy - config["overshootDecayPerMinute"] * minutes)
            continue

        rate = config["sleepRecoverPerMinute"] if (deep or quiet) else config["recoverPerMinute"]
        energy = min(cap, energy + rate * minutes)

    energy = max(0, min(inputs["maxEnergy"], energy))

    mode = (
        "deep-sleep"
        if saw_deep_sleep
        else "night-rest"
        if saw_night_rest
        else "sated"
        if energy >= cap
        else "awake"
    )

    return {"energy": energy, "sleepMs": js_round(sleep_ms), "mode": mode}
