"""上游 ``index.ts`` 意志 / 行为承诺 / 唤醒段的逐函数对译（切片 195–360、1840–2047）。

这一段是"四重锁"里跟 JARVIS 直接相关的部分：闸门拦什么、唤醒消息长什么样、
承诺多久自动释放。数值与文案一字未改。

对应上游行号：
  LIFE_SUPPORT_TOOLS       247   NATIVE_SURVIVAL_TOOLS  266
  DEFAULT_GATED_TOOLS      288   matchToolPattern       302
  normalizeGatedTools      316   isGatedByCommitment    343
  formatDuration           353   WAKE_SOURCE_KIND       1935
  WAKE_TRIGGER_TEXT        1945   buildWillMessage       1971
  buildWakeSignal          1998   isCommitmentShape      2013
  normalizeCommitment      2017   buildWillPrompt        2034
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from .compat import js_round, js_slice, js_to_fixed

__all__ = [
    "LIFE_SUPPORT_TOOLS",
    "NATIVE_SURVIVAL_TOOLS",
    "DEFAULT_GATED_TOOLS",
    "DEFAULT_COMMITMENT_TTL_MINUTES",
    "WAKE_SOURCE_KIND",
    "WAKE_TRIGGER_TEXT",
    "match_tool_pattern",
    "normalize_gated_tools",
    "is_gated_by_commitment",
    "format_duration",
    "is_commitment_shape",
    "normalize_commitment",
    "build_will_prompt",
    "build_will_message",
    "build_wake_signal",
    "make_user_message",
]

# 上游 247：生命维持工具——无论发生什么都放行（求生通道）。
LIFE_SUPPORT_TOOLS = frozenset(
    {
        "digital_life_commit",
        "digital_life_status",
        "digital_life_gaps",
        "digital_life_request_wake",
        "digital_life_emergency_stop",
    }
)

# 上游 266：宿主原生基础工具——闸门绝不拦这些（锁住 read/bash/edit 是自残）。
NATIVE_SURVIVAL_TOOLS = frozenset(
    {
        "read_file",
        "read",
        "readFile",
        "write_file",
        "write",
        "writeFile",
        "edit",
        "str_replace_editor",
        "multi_edit",
        "notebook_edit",
        "bash",
        "shell",
        "execute_command",
        "run_command",
        "ls",
        "list_dir",
        "glob",
        "grep",
        "search",
        "codebase_search",
        "view_file",
        "create_file",
        "apply_patch",
        "delete_file",
    }
)

# 上游 288：默认被拦的只有"自作主张"的那几类。
DEFAULT_GATED_TOOLS = ["organ_*", "write_new_organ", "web_search", "web_fetch", "browser_*"]

# 上游 300：承诺多久没结算就自动释放（分钟）。
DEFAULT_COMMITMENT_TTL_MINUTES = 20

# 上游 1935：自主觉醒那条消息的生产者身份；不叫 'user' 在聊天框里就不是绿色气泡。
WAKE_SOURCE_KIND = "digital-life"

# 上游 1945：气泡正文的硬上限是三个点，执念详情只活在 System Prompt 的潜意识段。
WAKE_TRIGGER_TEXT = "..."
WAKE_TRIGGER_MAX_CHARS = 8
WAKE_SUMMARY_MAX_CHARS = 120


def match_tool_pattern(name: str, pattern: str) -> bool:
    """``organ_*`` 这类后缀通配匹配；全名相等也算命中（上游 302）。"""
    needle = pattern.strip()
    if not needle:
        return False
    if needle.endswith("*"):
        return name.startswith(needle[:-1])
    return name == needle


def normalize_gated_tools(raw: Any) -> list[str]:
    """清洗 ``will.gatedTools``（上游 316）：去空值、剔原生工具、配没了退回默认名单。"""
    if raw is None or not isinstance(raw, (list, tuple)):
        return list(DEFAULT_GATED_TOOLS)
    out: list[str] = []
    for item in raw:
        pattern = ("" if item is None else str(item)).strip()
        if not pattern:
            continue
        # 通配只认末尾一颗星：`*` 单独出现等于放行 shell 与网络。
        if pattern == "*" or ("*" in pattern and not pattern.endswith("*")):
            continue
        if (pattern[:-1] if pattern.endswith("*") else pattern) in NATIVE_SURVIVAL_TOOLS:
            continue
        out.append(pattern)
    return out if out else list(DEFAULT_GATED_TOOLS)


def is_gated_by_commitment(name: str, gated_tools: list[str], plan_exempt_tools: list[str]) -> bool:
    """这道闸门拦不拦这个工具（上游 343）：顺序即优先级，没命中一律放行。"""
    if not name:
        return False
    if name in LIFE_SUPPORT_TOOLS:
        return False
    if name.startswith("digital_life_"):
        return False
    if name in NATIVE_SURVIVAL_TOOLS:
        return False
    if name in plan_exempt_tools:
        return False
    return any(match_tool_pattern(name, pattern) for pattern in gated_tools)


def format_duration(ms: float) -> str:
    """毫秒 → 「3 分钟 / 2.5 小时 / 1.2 天」。只用于日志与面板（上游 353）。"""
    minutes = max(0, ms) / 60_000
    if minutes < 1:
        return f"{js_round(minutes * 60)} 秒"
    if minutes < 60:
        return f"{js_to_fixed(minutes, 1 if minutes < 10 else 0)} 分钟"
    hours = minutes / 60
    if hours < 48:
        return f"{js_to_fixed(hours, 1)} 小时"
    return f"{js_to_fixed(hours / 24, 1)} 天"


def _now_iso() -> str:
    moment = datetime.now(UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def make_user_message(text: str, source: dict[str, Any] | None = None) -> dict[str, Any]:
    """造一条 user 消息（上游 1948）：DSH 的实现就是 deepFreeze(structuredClone(..., id: randomUUID()))。"""
    return {
        "role": "user",
        "id": str(uuid.uuid4()),
        "content": [{"type": "text", "text": text}],
        "source": dict(source if source is not None else {"kind": "user"}),
    }


def build_will_message(prompt: str, summary: str, presentation: str = "notice") -> dict[str, Any]:
    """自主觉醒那条消息的最终形状（上游 1971）。"""
    if presentation == "user":
        return make_user_message(prompt)
    return make_user_message(
        prompt,
        {
            "kind": WAKE_SOURCE_KIND,
            "form": "notice",
            "summary": js_slice(f"自主觉醒：{summary}", 0, WAKE_SUMMARY_MAX_CHARS),
        },
    )


def build_wake_signal(presentation: str = "user", fallback: str | None = None) -> dict[str, Any]:
    """极简唤醒信号（上游 1998）：气泡里只有 ``...``。"""
    text = (
        js_slice(f"{WAKE_TRIGGER_TEXT} {fallback}", 0, WAKE_TRIGGER_MAX_CHARS + 40)
        if fallback
        else WAKE_TRIGGER_TEXT
    )
    if presentation == "user":
        return make_user_message(text)
    return make_user_message(
        text, {"kind": WAKE_SOURCE_KIND, "form": "notice", "summary": WAKE_TRIGGER_TEXT}
    )


def is_commitment_shape(value: Any) -> bool:
    """``{gapId: string}`` 就算一份行为承诺。"""
    return isinstance(value, dict) and isinstance(value.get("gapId"), str)


def normalize_commitment(inputs: dict[str, Any], *, now: str | None = None) -> dict[str, Any]:
    """把一份承诺洗成落盘形状（上游 2017）。"""
    stamp = now or _now_iso()
    plan_value = inputs.get("plan")
    plan = (
        js_slice(plan_value.strip(), 0, 800)
        if isinstance(plan_value, str) and plan_value.strip()
        else None
    )
    return {
        "gapId": str(inputs.get("gapId")),
        "summary": js_slice("" if inputs.get("summary") is None else str(inputs.get("summary")), 0, 200),
        "plan": plan,
        "status": "done" if inputs.get("status") == "done" else "pending",
        "trigger": inputs["trigger"] if isinstance(inputs.get("trigger"), str) else "unknown",
        "created_at": inputs["created_at"]
        if isinstance(inputs.get("created_at"), str)
        else stamp,
        "updated_at": inputs["updated_at"]
        if isinstance(inputs.get("updated_at"), str)
        else stamp,
    }


def build_will_prompt(summary: str, tension: float, require_plan: bool) -> str:
    """自主唤醒时投给模型的提示（上游 2034）。这是真正的用户消息，所以它开一个新回合。"""
    burn = "它烧得你坐不住" if tension >= 90 else "它一直卡在你心里"
    head = (
        f"[自主觉醒] 你心里有一个未解决的问题：{summary}，{burn}。"
        "你现在精力还够，是否要主动去搜索并解决它？（按内感受规则，别向用户报数字。）"
    )
    if not require_plan:
        return head
    rule = [
        "[行为承诺] 如果你决定行动：",
        "① 动手前必须先调用 digital_life_commit，action 填 plan，plan 写清你打算怎么查（1-3 步）；",
        "② 查完之后必须再调用 digital_life_commit，action 填 done，resolved 填 true 或 false，说明心结有没有解决。",
        "③ 没登记计划就调用别的工具，会被拦下来。",
    ]
    return "\n".join([head, *rule])
