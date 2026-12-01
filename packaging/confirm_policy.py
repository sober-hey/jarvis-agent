"""The only three decisions that go back to Sir: spend, irreversible delete, direction change.

Pure classifier (00 §4.7). It never opens a card and never executes anything;
P2 F2.6 / P5 F5.10 call it before acting. The switch ``JARVIS_CONFIRM_POLICY_MODE``
is read by callers through :mod:`mode_flags`, not here.
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any, Literal, Mapping

MODULE = "confirm_policy"
VERSION = "1.0"

SirClass = Literal["spend", "irreversible_delete", "direction_change"]

#: 删除后就回不来的 SQL 形态（对 Sir 数据的 DELETE 也算）。
_DESTRUCTIVE_SQL = re.compile(
    r"\b(drop\s+table|drop\s+database|truncate\s+table|truncate)\b", re.IGNORECASE
)
_DELETE_SQL = re.compile(r"\bdelete\s+from\b", re.IGNORECASE)
_DELETE_TOOLS = {"delete_file", "delete_dir", "remove_file", "rm", "unlink", "rmdir"}


def classify(action: Mapping[str, Any]) -> SirClass | None:
    """Return the Sir class for ``action``, or ``None`` when JARVIS may self-decide."""
    try:
        kind = str(action.get("kind") or "")
        if kind == "trash_purge":
            return "irreversible_delete"
        if kind == "direction_change":
            return "direction_change" if action.get("initiated_by") == "jarvis" else None
        if kind == "tool_call":
            return _classify_tool_call(action)
        return None
    except Exception:  # noqa: BLE001 - 判定失败按「不误拦」处理
        return None


def _classify_tool_call(action: Mapping[str, Any]) -> SirClass | None:
    tool = str(action.get("tool") or "")
    args = action.get("args") if isinstance(action.get("args"), Mapping) else {}
    sql = str(args.get("sql") or action.get("sql") or "")

    # 1) 花钱：直接复用工具策略的判据（模型 API 正常费用不算）。
    try:
        import tool_policy

        assessment = tool_policy.assess(tool, args, risk=action.get("risk"))
        if tool_policy.is_payment_call(assessment, args):
            return "spend"
    except Exception:  # noqa: BLE001
        pass

    # 2) 不可逆删除。
    if tool in _DELETE_TOOLS and not action.get("git_tracked") and not action.get("moved_to_trash"):
        return "irreversible_delete"
    # 命令类删除（tool=execute，真正干活的是 rm）自己不带工具名线索：工具策略已经给出
    # deletes_file / deletes_files / recursive_delete 这类告警，按告警判（A-R3-3.3）。
    signals = [str(signal).lower() for signal in (action.get("signals") or [])]
    if any("delete" in signal for signal in signals) and not action.get("moved_to_trash"):
        return "irreversible_delete"
    if sql and (_DESTRUCTIVE_SQL.search(sql) or (_DELETE_SQL.search(sql) and action.get("targets_sir_data", True))):
        return "irreversible_delete"
    return None


def trash_root(root: Path | str, *, now: float | None = None) -> Path:
    """``<root>/state/trash/<YYYYMMDD>/`` -- the recoverable area for JARVIS deletes."""
    day = time.strftime("%Y%m%d", time.localtime(now if now is not None else time.time()))
    return Path(root) / "state" / "trash" / day


def self_evaluate() -> dict[str, object]:
    """Static metadata only."""
    return {
        "module": MODULE,
        "domain": "confirmation_policy",
        "current_version": VERSION,
        "known_limitations": [
            "只判定，不开卡、不执行；真正的拦截在 P2/P5 调用点",
            "删除判据依赖调用方如实给出 git_tracked/moved_to_trash",
            "对 sql 的判定是关键字级，不解析方言",
        ],
        "classes": ["spend", "irreversible_delete", "direction_change"],
    }
