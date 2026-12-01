"""``vendor/digital-life-core/src/chemistry-core.ts`` 的逐函数对译。

上游只放纯函数：不读文件、不读时钟、不落盘，是整套内分泌的单测锚点。
这里保持同样的纪律——本模块不 import 任何宿主模块。
"""

from __future__ import annotations

import math
from typing import Any

from .compat import clamp_value, js_number, js_round  # noqa: F401  (js_round 供上层对齐 .5 边界)

__all__ = [
    "clamp",
    "decay_toward",
    "Temperament",
    "TEMPERAMENT_RANGES",
    "DEFAULT_TEMPERAMENT",
    "normalize_temperament",
    "apply_metabolism",
    "drive_serotonin",
    "SerotoninDriveInput",
]


def clamp(value: float, minimum: float = 0, maximum: float = 100) -> float:
    """夹区间（上游同函数）；实现共用 ``compat.clamp_value``，语义只有一份。"""
    return clamp_value(value, minimum, maximum)


def decay_toward(current: float, baseline: float, elapsed_ms: float, half_life_ms: float) -> float:
    """向基线指数衰减；没有定时器，靠调用时刻的时间差惰性计算。"""
    if isinstance(current, float) and not math.isfinite(current):
        return baseline
    if elapsed_ms <= 0 or half_life_ms <= 0:
        return clamp(current)
    factor = 0.5 ** (elapsed_ms / half_life_ms)
    return clamp(baseline + (current - baseline) * factor)


class Temperament:
    """出厂气质：四个改整套化学反应"性格"的旋钮。"""

    __slots__ = ("sensitivity", "resilience", "enthusiasm", "metabolism")

    def __init__(self, sensitivity: float, resilience: float, enthusiasm: float, metabolism: float) -> None:
        self.sensitivity = sensitivity
        self.resilience = resilience
        self.enthusiasm = enthusiasm
        self.metabolism = metabolism

    def as_dict(self) -> dict[str, float]:
        return {
            "sensitivity": self.sensitivity,
            "resilience": self.resilience,
            "enthusiasm": self.enthusiasm,
            "metabolism": self.metabolism,
        }

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Temperament) and self.as_dict() == other.as_dict()

    def __repr__(self) -> str:
        return f"Temperament({self.as_dict()})"


TEMPERAMENT_RANGES: dict[str, tuple[float, float]] = {
    "sensitivity": (0.5, 2),
    "resilience": (0.5, 2),
    "enthusiasm": (20, 80),
    "metabolism": (0.5, 2),
}

DEFAULT_TEMPERAMENT = Temperament(1, 1, 50, 1)


def normalize_temperament(raw: Any) -> Temperament:
    """把任意输入洗成合法气质：缺的补默认，越界的夹回范围，**永不抛错**。"""
    source = raw if isinstance(raw, dict) else {}

    def pick(key: str) -> float:
        low, high = TEMPERAMENT_RANGES[key]
        # 上游 Number(undefined) 是 NaN（→ 用默认值），Number(null) 才是 0。
        value = js_number(source[key]) if key in source else math.nan
        if not math.isfinite(value):
            return getattr(DEFAULT_TEMPERAMENT, key)
        return clamp(value, low, high)

    return Temperament(
        sensitivity=pick("sensitivity"),
        resilience=max(0.1, pick("resilience")),
        enthusiasm=pick("enthusiasm"),
        metabolism=pick("metabolism"),
    )


def apply_metabolism(base_cost: float, temperament: Temperament | None) -> float:
    """代谢乘数：一次请求的基础能量消耗。"""
    raw = temperament.metabolism if isinstance(temperament, Temperament) else float("nan")
    factor = max(0.1, min(2, raw)) if math.isfinite(raw) else 1
    return max(0, base_cost * factor)


class SerotoninDriveInput:
    """``drive_serotonin`` 的入参（上游是同名 interface）。"""

    __slots__ = (
        "current",
        "cortisol",
        "energy",
        "high_tension_gap",
        "elapsed_ms",
        "baseline",
        "half_life_minutes",
        "stress_cortisol",
        "stress_rate",
        "recover_energy",
        "recover_rate",
        "recover_ceiling",
    )

    def __init__(
        self,
        current: float,
        cortisol: float,
        energy: float,
        high_tension_gap: bool,
        elapsed_ms: float,
        baseline: float,
        half_life_minutes: float,
        stress_cortisol: float,
        stress_rate: float,
        recover_energy: float,
        recover_rate: float,
        recover_ceiling: float | None = None,
    ) -> None:
        self.current = current
        self.cortisol = cortisol
        self.energy = energy
        self.high_tension_gap = high_tension_gap
        self.elapsed_ms = elapsed_ms
        self.baseline = baseline
        self.half_life_minutes = half_life_minutes
        self.stress_cortisol = stress_cortisol
        self.stress_rate = stress_rate
        self.recover_energy = recover_energy
        self.recover_rate = recover_rate
        self.recover_ceiling = recover_ceiling


def drive_serotonin(inputs: SerotoninDriveInput) -> float:
    """血清素"被生活推着走"这一层：应激按分钟抽干，平静按分钟回升。"""
    relaxed = decay_toward(
        inputs.current,
        inputs.baseline,
        inputs.elapsed_ms,
        inputs.half_life_minutes * 60_000,
    )
    minutes = max(0, inputs.elapsed_ms) / 60_000
    if minutes <= 0:
        return relaxed
    if inputs.cortisol >= inputs.stress_cortisol:
        return clamp(relaxed - inputs.stress_rate * minutes)
    if inputs.energy > inputs.recover_energy and not inputs.high_tension_gap:
        ceiling = clamp(100 if inputs.recover_ceiling is None else inputs.recover_ceiling)
        # 已经在上限之上：交给自然回落，别硬压下来。
        if inputs.current >= ceiling:
            return relaxed
        return clamp(min(ceiling, relaxed + inputs.recover_rate * minutes))
    return relaxed
