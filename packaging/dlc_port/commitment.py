"""承诺闸：计划 + TTL + 未兑现记账（上游 index.ts 1840–2047 的承诺段）。

上游的形状：自主唤醒时立一条承诺 ``{gapId, summary, plan, status, created_at}``，
``plan`` 为 null 时不许用"自作主张"的工具；超过 ``commitmentTtlMinutes``（默认
20）没核对 → 自动判未解决并惩罚；缺口被别的路径提前闭合 → 承诺直接收尾，不惩罚。

搬到 JARVIS 时**不另起账本**：承诺记在 ``mind_governance`` 已有的状态文件里，
和"升级/搁置"共用同一份 topics 账。映射关系：

* 上游的"缺口被唤醒" → JARVIS 的"话题进了升级名单（view 展示给模型）"；
* 上游的 ``plan``（探索计划） → 模型对这条话题给出的处理意向；没有就空着；
* 上游的 ``status: done`` → 话题有了进展（``_has_progress``）或被明确搁置；
* 上游的"未兑现惩罚" → 记一条 ``topic_commitment_missed``，并把逾期分钟数
  摆回下一轮的升级条目里，让"拖着不办"这件事本身可见。

本模块只放纯状态机；读写状态文件在 ``mind_governance`` 里（那里已经有锁）。
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "DEFAULT_TTL_MINUTES",
    "new_commitment",
    "expiry",
    "settle",
    "renew",
    "overdue_minutes",
]

DEFAULT_TTL_MINUTES = 20.0


def new_commitment(
    *,
    topic: str,
    plan: str,
    now_ms: float,
    ttl_minutes: float = DEFAULT_TTL_MINUTES,
    previous: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """立一条承诺。重复立不会重置计时——那正是"拖着不办"要防的。"""
    if previous and previous.get("status") == "pending":
        return previous
    return {
        "topic": topic,
        "plan": plan.strip(),
        "status": "pending",
        "created_at_ms": float(now_ms),
        "ttl_minutes": float(ttl_minutes),
        "missed": int(previous.get("missed", 0)) if previous else 0,
    }


def overdue_minutes(commitment: dict[str, Any], *, now_ms: float) -> float:
    """这条承诺已经挂了多久（分钟），不含 TTL 扣减。"""
    created = float(commitment.get("created_at_ms") or 0.0)
    return max(0.0, (float(now_ms) - created) / 60_000.0)


def expiry(commitment: dict[str, Any], *, now_ms: float) -> dict[str, Any] | None:
    """过期了吗？过期返回未兑现回执（上游：TTL 到了自动判未解决）。"""
    if commitment.get("status") != "pending":
        return None
    age = overdue_minutes(commitment, now_ms=now_ms)
    ttl = float(commitment.get("ttl_minutes") or DEFAULT_TTL_MINUTES)
    if age < ttl:
        return None
    return {
        "topic": str(commitment.get("topic") or ""),
        "plan": str(commitment.get("plan") or ""),
        "age_minutes": round(age, 1),
        "ttl_minutes": ttl,
        "status": "missed",
    }


def settle(
    commitment: dict[str, Any], *, fulfilled: bool, now_ms: float, reason: str = ""
) -> dict[str, Any]:
    """收尾：``fulfilled=True`` 是办到了，否则是明确不办（搁置/放弃）。"""
    done = dict(commitment)
    done["status"] = "done" if fulfilled else "declined"
    done["settled_at_ms"] = float(now_ms)
    done["settle_reason"] = reason
    return done


def renew(
    commitment: dict[str, Any],
    *,
    now_ms: float,
    ttl_minutes: float = DEFAULT_TTL_MINUTES,
    plan: str | None = None,
) -> dict[str, Any]:
    """过期续期：**重新计时 + 未兑现 +1**（一个 TTL 周期只记一次）。

    上游的 ``newCommitment`` 对 ``pending`` 的旧承诺原样返回（那是"重复立承诺
    不许重置计时"的纪律，防的是靠重复登记把逾期洗掉）。续期是另一件事：它必须
    真的把计时起点挪到现在，否则下一次读 view 立刻又\"过期\"，missed 会按读取
    次数虚增、审计事件也跟着膨胀。

    所以这里是**独立的**状态转换，不借 ``new_commitment`` 的重复登记语义。
    """
    renewed = dict(commitment)
    renewed["status"] = "pending"
    renewed["created_at_ms"] = float(now_ms)
    renewed["ttl_minutes"] = float(ttl_minutes)
    renewed["missed"] = int(commitment.get("missed") or 0) + 1
    renewed["renewed_at_ms"] = float(now_ms)
    renewed["renewals"] = int(commitment.get("renewals") or 0) + 1
    if plan is not None:
        renewed["plan"] = str(plan).strip()
    renewed.pop("settled_at_ms", None)
    renewed.pop("settle_reason", None)
    return renewed
