"""digital-life-core 的 python 对译层（分支 dlc-port）。

结构：
    vendor/digital-life-core/   上游源码，原字节入库（NOTICE.md 记来源与许可）
    dlc_port/                   python 对译，一个上游文件一个模块
    dlc_port/node_oracle.mjs    node 直接跑上游源码，作为对拍的"答案"
    dlc_port/fixtures/          合成语料与录制件（不含任何生产数据）

用法（生产侧只碰 adapter）：

    from dlc_port import adapter
    if adapter.enabled("gap_filter"):
        kept, dropped = adapter.gap_decision(gaps)

六个功能各有独立开关（``flags``），默认 off；off 时与改动前逐字节一致。

**化学模块是封存的**：``chemistry`` 只作为对译忠实度的一部分存在，不在包导入时
加载，生产模块（gap/will/epiphany/adapter…）一律不 import 它——Sir 定 JARVIS 是
管家，激素与化学池不进运行路径。要它请显式 ``from dlc_port import chemistry``，
测试里有扫描守着这条线。
"""

from __future__ import annotations

from typing import Any

from . import (
    adapter,
    commitment,
    compat,
    dream,
    dream_schedule,
    epiphany,
    flags,
    gap,
    jarvis_ext,
    json_safe,
    recheck,
    sleep,
    will,
)

__all__ = [
    "adapter",
    "commitment",
    "compat",
    "dream",
    "dream_schedule",
    "epiphany",
    "flags",
    "gap",
    "jarvis_ext",
    "json_safe",
    "recheck",
    "sleep",
    "will",
    "chemistry",
]

_LAZY = {"chemistry"}


def __getattr__(name: str) -> Any:
    """``chemistry`` 延迟加载：包导入本身不能把化学模块带进进程。"""
    if name in _LAZY:
        from importlib import import_module

        module = import_module(f".{name}", __name__)
        globals()[name] = module
        return module
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
