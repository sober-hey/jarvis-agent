"""工具健康台账与同类替代：在 tool_router 统一调用口记录成功率/错误类别，失效自动改用替代。

工具调用结果落 ``tool_health`` 表（事件投影，经 CoordLedger.write 落 coord_events）。
失效（fail_rate 超阈）时 ``substitute_for`` 返回登记的同类替代工具；替代调用仍必须
重走 ``tool_policy.check()`` 权限闸。全部受 ``JARVIS_RESOURCE_MODE`` 控制，off 时只读
不写、不替代。import 时无副作用。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import mode_flags

MODULE = "tool_health"
VERSION = "1.0"
MODE_FLAG = "JARVIS_RESOURCE_MODE"

# ------------------------------------------------------------- 待确认参数
TOOL_FAIL_THRESHOLD = 0.3        # 待确认参数 TOOL_FAIL_THRESHOLD，见方案附录 A
TOOL_WINDOW_SEC = 3600           # 待确认参数，工具健康滑动窗口；见增补登记

#: 同类替代（静态兜底；U6：工具注册表当前无替代元数据）。
SUBSTITUTES = {
    "web_fetch": "web_search",
    "fetch_url": "web_search",
    "web_search": "web_fetch",
}


def _on() -> bool:
    return mode_flags.is_on(MODE_FLAG)


def _ledger(root):
    import resource_monitor

    return resource_monitor.open_ledger(root)


def _data_root(root):
    import os

    if root is not None:
        return Path(root)
    return Path(os.environ.get("JARVIS_DATA_ROOT") or ".")


def health(root, tool: str) -> dict[str, Any] | None:
    """返回该工具当前健康行；不存在返回 None。"""
    try:
        rows = _ledger(_data_root(root)).read(
            "SELECT * FROM tool_health WHERE tool=?", (tool,)
        )
        return rows[0] if rows else None
    except Exception:
        return None


def _state_for(fail_rate: float) -> str:
    if fail_rate > TOOL_FAIL_THRESHOLD:
        return "failed"
    if fail_rate > TOOL_FAIL_THRESHOLD / 2.0:
        return "degraded"
    return "healthy"


def record(root, tool: str, status: str, *, error_class: str = "",
           now: float | None = None) -> None:
    """记一次调用结果（成功/失败+错误类别）；按窗口重算 fail_rate 与 state，写 tool_health。"""
    if not _on():
        return
    if not isinstance(tool, str) or not tool:
        return
    moment = time.time() if now is None else now
    root = _data_root(root)
    prev = health(root, tool)
    if prev and (moment - float(prev["window_start"])) <= TOOL_WINDOW_SEC:
        window_start = float(prev["window_start"])
        calls = int(prev["calls"])
        failures = int(prev["failures"])
        try:
            error_classes = dict(json.loads(prev["error_classes_json"] or "{}"))
        except Exception:
            error_classes = {}
        substitute = prev.get("substitute", "") or ""
    else:
        window_start = moment
        calls = 0
        failures = 0
        error_classes = {}
        substitute = ""
    calls += 1
    ok = status in ("success", "ok", "completed", "done")
    if not ok:
        failures += 1
        if error_class:
            error_classes[str(error_class)] = error_classes.get(str(error_class), 0) + 1
    fail_rate = round(failures / calls, 4) if calls else 0.0
    state = _state_for(fail_rate)
    if state == "healthy":
        substitute = ""  # 恢复则切回主用
    row = {
        "tool": tool, "window_start": window_start, "window_end": moment,
        "calls": calls, "failures": failures, "fail_rate": fail_rate,
        "error_classes_json": json.dumps(error_classes, ensure_ascii=False, sort_keys=True),
        "state": state, "substitute": substitute, "updated_at": moment,
    }
    _write(root, row)
    if state != (prev["state"] if prev else "healthy"):
        _record_switch(root, tool, prev["state"] if prev else "healthy", state, moment)


def _write(root, row) -> None:
    try:
        from ledger_base import Change

        _ledger(root).write(
            "tool_health.updated", [Change("tool_health", {"tool": row["tool"]}, row)], actor=MODULE
        )
    except Exception:
        # 投影写入失败时退化为直接事务更新，保证台账不丢（紧凑兜底）。
        try:
            led = _ledger(root)
            with led.connection() as db:
                db.execute("BEGIN IMMEDIATE")
                cols = ", ".join(row.keys())
                ph = ", ".join("?" for _ in row)
                db.execute(f"INSERT OR REPLACE INTO tool_health({cols}) VALUES({ph})",
                           tuple(row.values()))
                db.execute("COMMIT")
        except Exception:
            pass


def _record_switch(root, tool, before, after, now) -> None:
    try:
        from ledger_base import Change

        did = "rd-" + __import__("uuid").uuid4().hex[:12]
        row = {
            "decision_id": did, "at": now, "kind": "tool_switch", "subject": tool,
            "before_json": json.dumps({"state": before}, ensure_ascii=False),
            "after_json": json.dumps({"state": after}, ensure_ascii=False),
            "reason_code": f"tool_{after}", "policy_version": 1,
            "effect_due_at": now + 86400, "effect_json": "{}",
        }
        _ledger(root).write("resource.decision",
                            [Change("resource_decisions", {"decision_id": did}, row)], actor=MODULE)
    except Exception:
        pass


def substitute_for(root, tool: str) -> str | None:
    """主工具 failed 时返回登记的同类替代工具名；无则 None。"""
    if not _on():
        return None
    row = health(_data_root(root), tool)
    if row is None or row.get("state") != "failed":
        return None
    return SUBSTITUTES.get(tool)


def _persist_substitute(root, tool: str, alt: str) -> None:
    """把当前接管替代写回台账（state 保持 failed，substitute=alt）。"""
    row = health(_data_root(root), tool)
    if not row:
        return
    row = dict(row)
    row["substitute"] = alt
    try:
        _write(_data_root(root), row)
    except Exception:
        pass


def self_evaluate() -> dict[str, object]:
    """只返回静态元数据，不建库/不联网。"""
    return {
        "module": MODULE,
        "domain": "tool_health",
        "current_version": 1,
        "known_limitations": [
            "替代关系当前用静态 SUBSTITUTES（U6：注册表暂无替代元数据）",
            "替代调用仍必须重走 tool_policy.check() 权限闸",
        ],
    }
