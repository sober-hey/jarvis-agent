"""JARVIS 只读步骤守门插件（金字塔分层：准不准做归 JARVIS，读写本身归 Hermes）。

只读步骤要读 JARVIS 自己的文件时，执行器照常授予 Hermes 原装 ``file`` 工具集
（read_file / write_file / patch / search_files），并在环境里打开 ``JARVIS_READONLY_STEP=1``。
本插件经 Hermes 官方 ``pre_tool_call`` 钩子（hermes_cli/plugins.py，返回
``{"action": "block", "message": ...}`` 即否决，与 Hermes 自带 security-guidance 插件同一机制）
拒绝写类工具。哪些路径不准读不在这里管，交给系统沙箱（mac_sandbox.deny_read_roots）。

开关只认环境变量 ``JARVIS_READONLY_STEP``：由 JARVIS 宿主写进工人环境，工人改不了自己的进程环境
之外的东西；没打开时本插件什么都不做。
"""

from __future__ import annotations

import os
from typing import Any

#: 只读步骤一律否决的工具（Hermes 原装写类 + 会落盘/执行命令的工具）。
WRITE_TOOLS = frozenset({
    "write_file", "patch", "terminal", "execute_code", "process",
    "skill_manage", "memory", "cronjob", "delegate_task",
})

BLOCK_MESSAGE = (
    "JARVIS：这一步是只读步骤，不允许 {tool}。只能用 read_file / search_files 读，"
    "需要改动请在结果里写明要改什么，由 JARVIS 决定是否另派写入步骤。"
)


def readonly_active() -> bool:
    return os.environ.get("JARVIS_READONLY_STEP", "").strip() == "1"


def _on_pre_tool_call(tool_name: str = "", **_kwargs: Any):
    if readonly_active() and tool_name in WRITE_TOOLS:
        return {"action": "block", "message": BLOCK_MESSAGE.format(tool=tool_name)}
    return None


def register(ctx) -> None:
    ctx.register_hook("pre_tool_call", _on_pre_tool_call)
