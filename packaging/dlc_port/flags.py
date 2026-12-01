"""dlc-port 的六个独立开关：``off`` / ``shadow`` / ``on``，缺省 ``off``。

每个功能一条环境变量，互不连坐：缺口闸出问题不该把梦境一起关掉。

    JARVIS_DLC_GAP_FILTER         缺口过滤（curiosity.discover 入口）
    JARVIS_DLC_EPIPHANY           新能力上线时闭合对应缺口
    JARVIS_DLC_OUTREACH_RECHECK   外联投递前复核
    JARVIS_DLC_DREAM              缺口离线反思（梦境调度）
    JARVIS_DLC_COMMITMENT         承诺闸（mind_governance 的升级/搁置）
    JARVIS_DLC_AFFINITY           记忆召回结果重排

三档语义：

* ``off``    —— 与改动前逐字节一致。调用方必须走自己原来的路径，不 import、不写账本。
* ``shadow`` —— 只记录"本来会怎样"，行为不变。写一条 ``dlc_shadow`` 事件就结束。
* ``on``     —— 真正生效。

取值只认这三个词（大小写不敏感、允许首尾空白）。**读不懂一律当 off**：
一个拼错的开关值如果被当成"开"，就是悄悄改生产行为；宁可不生效，也不能乱生效。
"""

from __future__ import annotations

import os
from collections.abc import Mapping

__all__ = [
    "FEATURES",
    "OFF",
    "SHADOW",
    "ON",
    "ENV_NAMES",
    "mode",
    "enabled",
    "active",
    "describe",
]

OFF = "off"
SHADOW = "shadow"
ON = "on"
_MODES = frozenset({OFF, SHADOW, ON})

FEATURES: tuple[str, ...] = (
    "gap_filter",
    "epiphany",
    "outreach_recheck",
    "dream",
    "commitment",
    "affinity",
)

ENV_NAMES: dict[str, str] = {name: "JARVIS_DLC_" + name.upper() for name in FEATURES}


def mode(feature: str) -> str:
    """读一个功能的档位；未设置或读不懂都是 ``off``。"""
    if feature not in ENV_NAMES:
        raise KeyError(f"未知的 dlc 功能：{feature}")
    raw = os.environ.get(ENV_NAMES[feature])
    if raw is None:
        return OFF
    value = raw.strip().lower()
    return value if value in _MODES else OFF


def enabled(feature: str) -> bool:
    """真正生效（``on``）。"""
    return mode(feature) == ON


def active(feature: str) -> bool:
    """需要跑这套代码（``on`` 或 ``shadow``）。"""
    return mode(feature) != OFF


def describe() -> Mapping[str, str]:
    """六档状态自述，给 /health 或日志用。"""
    return {name: mode(name) for name in FEATURES}
