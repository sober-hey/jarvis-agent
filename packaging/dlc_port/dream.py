"""上游 ``index.ts`` 梦境段的逐函数对译（切片 2480–2546）。

对应上游行号：DREAM_KEEP_CHARS 2480、parseLastDream 2486、
NOT_SAVED_RECEIPT 2500、DreamOutcome 2510（interface，无运行时代码）、emptyDream 2536。

上游的教训写在源码注释里，这里保留：**没有回执等于没有证据存住了**，
把"不知道"当成"存住了"，正是丢梦的真凶。所以 ``saved`` 默认 False，绝不给"大概存住了"。
"""

from __future__ import annotations

from typing import Any

from .compat import js_slice

__all__ = ["DREAM_KEEP_CHARS", "parse_last_dream", "NOT_SAVED_RECEIPT", "empty_dream"]

DREAM_KEEP_CHARS = 4000

# 上游 2500：没有器官接管，或器官没报回执时的回执。
NOT_SAVED_RECEIPT: dict[str, Any] = {
    "saved": False,
    "id": None,
    "tool": "",
    "note": "没有记忆器官接管这场梦（它只改变了张力）",
}


def parse_last_dream(raw: Any) -> dict[str, Any] | None:
    """读回上一场梦的留档；形状不对就当没有（上游 2486）。"""
    if raw is None or not isinstance(raw, dict):
        return None
    text = raw["text"].strip() if isinstance(raw.get("text"), str) else ""
    if not text:
        return None
    return {
        "at": raw["at"] if isinstance(raw.get("at"), str) else "1970-01-01T00:00:00.000Z",
        "gap": js_slice(raw["gap"], 0, 200) if isinstance(raw.get("gap"), str) else "",
        "text": js_slice(text, 0, DREAM_KEEP_CHARS),
        "savedTo": raw["savedTo"] if isinstance(raw.get("savedTo"), str) else None,
        "saved": raw.get("saved") is True,
    }


def empty_dream(reason: str) -> dict[str, Any]:
    """一次没做成、且没有正文的梦（上游 2536）。"""
    return {
        "ok": False,
        "reason": reason,
        "summary": "",
        "insight": "",
        "tensionBefore": 0,
        "tensionAfter": 0,
        "memory": {**NOT_SAVED_RECEIPT, "note": reason},
    }
