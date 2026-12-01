"""统一重试与「结果未知」语义（P4 F4.7）：唯一裁决处，纯函数 + 常量，无 IO。

规格：可重试类别沿用 ``model_group.TRANSIENT_CODES``；绝不重试（可能已执行，走对账不重放）
沿用 ``model_group.NEVER_FAILOVER_CODES`` 的「可能已执行」原则。数字为待确认参数（附录 A
「重试次数与退避」）。``JARVIS_COORD_MODE=off`` 时调用方走旧逻辑，本模块函数纯计算不受开关影响，
但投递/落队经注入对象，off 时由 ``coord_ledger`` 自行直返 None。
"""

from __future__ import annotations

import mode_flags

MODULE = "retry_policy"
VERSION = "1.0"

#: 可重试错误类别（沿用 model_group.TRANSIENT_CODES 的口径）
RETRYABLE = frozenset({"rate_limited", "busy"})
#: 绝不重试：可能已执行 → 走对账（沿用 model_group.NEVER_FAILOVER_CODES 原则）
NEVER_RETRY = frozenset({"timeout", "network", "unknown", "server_error", "side_effect_possible"})

#: 待确认参数「重试次数与退避」，见方案附录 A（沿用现值后校准）
MAX_ATTEMPTS = 3
#: 待确认参数「重试次数与退避」，见方案附录 A
BACKOFF_SCHEDULE: tuple[float, ...] = (0.5, 1.0, 2.0, 4.0)


def _off() -> bool:
    try:
        return mode_flags.mode("JARVIS_COORD_MODE") == "off"
    except Exception:
        return True


def classify(error_code: str) -> str:
    """返回 ``retry`` / ``never`` / ``unknown``。unknown=可能已执行，绝不重放。"""
    code = str(error_code or "").strip().lower()
    if code in NEVER_RETRY:
        return "unknown"
    if code in RETRYABLE:
        return "retry"
    return "never"


def decide(error_code: str, attempt: int) -> dict:
    """返回 {"action": "retry"|"giveup"|"reconcile", "delay_s": float|None, "reason": str}。"""
    attempt = max(0, int(attempt))
    cls = classify(error_code)
    if cls == "unknown":
        return {"action": "reconcile", "delay_s": None,
                "reason": f"{error_code}: may have executed, reconcile (never replay)"}
    if cls == "retry" and attempt < MAX_ATTEMPTS:
        delay = BACKOFF_SCHEDULE[min(attempt, len(BACKOFF_SCHEDULE) - 1)]
        return {"action": "retry", "delay_s": float(delay),
                "reason": f"{error_code}: transient (attempt {attempt + 1}/{MAX_ATTEMPTS})"}
    return {"action": "giveup", "delay_s": None,
            "reason": f"{error_code}: {'attempts exhausted' if cls == 'retry' else 'not retryable'}"}


def mark_unknown(ledger, ref: tuple[str, str], *, session_id: str | None = None,
                 reason: str = "unknown", now: float | None = None) -> None:
    """四执行面的「结果未知」统一落 ``coord.db reconcile_queue``（幂等，绝不重放）。"""
    ledger.open_reconcile(ref, session_id=session_id, reason=reason, now=now)


def report_exhausted(root, ref: tuple[str, str], *, failures: list[dict],
                     outreach, session_id: str | None = None) -> None:
    """连续失败达上限时向 Sir 结构化汇报一次（按 Session 隔离、幂等去重）。"""
    key = f"retry-exhausted:{session_id or ''}:{ref[0]}:{ref[1]}"
    intent = {
        "id": key,
        "kind": "retry_exhausted",
        "ref": f"{ref[0]}:{ref[1]}",
        "session_id": session_id,
        "count": len(failures),
        "categories": sorted({str(f.get("error_code", "")) for f in failures}),
        "rules_checked": ["retry", "never", "unknown"],
        "suggestion": "请确认是否改派或人工补做；结果未知的已进对账队列，不会自动重放。",
    }
    # P3：重试耗尽属内部事务，经呈现层判级（digest → 进日报「需要你知道」，不即时推送 Sir）。
    try:
        import presenter
        presenter.notify_sir(
            root, kind="retry_exhausted",
            text=str(intent.get("suggestion") or intent.get("reason") or "retry exhausted"),
            source="retry_policy", severity="high", task_id=None)
    except Exception:  # noqa: BLE001 - 内部汇报失败不影响重试策略本体
        pass


def self_evaluate() -> dict[str, object]:
    """Static metadata only."""
    return {
        "module": MODULE,
        "domain": "retry and unknown-result policy",
        "current_version": VERSION,
        "known_limitations": [
            "只做裁决，不执行重试；重试/对账由各执行面按 decide 的 action 落实",
            "结果未知绝不自动重放，一律进对账队列等确认",
            "退避时间与次数是待确认参数，需按故障样本校准",
        ],
    }
