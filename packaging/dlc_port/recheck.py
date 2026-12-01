"""上游 ``index.ts`` 投递前复核段的逐段对译（wakeGap 内部，5794–5924）。

为什么这一段单独成模块：它管的不是"该不该想起"，而是**话已经备好、马上就
要出口的那一瞬间**。决定唤醒和真正投递之间可能隔着一个回合，这期间缺口可能
被梦境缓解、被手动闭合、被别的流程改写。照旧投那份快照，模型醒来会收到一条
过期提示，然后去找一个根本不存在的执念——这是上游 v0.7.1 的原始事故，也是
这段代码存在的唯一理由。

五道闸按上游顺序，一道都不能省：

1. **触发者还在池子里吗**（重读之后现查，不信手里那份地址簿）
2. **触发者是不是刚被别的机制闭合**（回声：不能换目标顶上）
3. **池子里还有 open 的吗**（一条都没有 → 取消）
4. **目标是不是刚闭合那条的同义兄弟**（替身回声）
5. **目标是不是那次闭合的漏网兄弟**（幽灵执念：顺手闭合它）
6. 张力门槛（JARVIS 没有张力，默认不启用）

上游文案与判据原样搬来；``recheck`` 只吃数据、不碰磁盘，这样回放测试能把
"投递那一刻的池子"直接喂进来。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from .gap import text_similarity
from .will import format_duration

__all__ = [
    "DEFAULT_OPTIONS",
    "closed_by_label",
    "parse_time",
    "recheck",
    "check_intent",
    "intent_protection",
    "AUTONOMOUS_KINDS",
    "PROTECTED_URGENCIES",
]

# 上游 2193/2198/2207 的默认值：去重阈值 0.6、张力门槛 80、回声窗口 10 分钟
# （DEFAULT_ECHO_GRACE_MINUTES = 10）。
DEFAULT_OPTIONS: dict[str, Any] = {
    "dedupe_threshold": 0.6,
    "min_tension": 80.0,
    "echo_grace_minutes": 10.0,
    "enforce_tension": False,
}

# ── 谁能被回声撤回：投递保护名单 ─────────────────────────────────────────
#
# 红队 rdp1 的现场：健康告警、Sir 明确要求的消息，只要 reason 和刚闭合的缺口
# 文本相似，就会被 withdraw_intent 撤回——一条心率告警因为"听起来像那条已经
# 闭合的执念"而没送到。所以复核入口先过保护名单：
#
#   * 紧急度 high / critical / emergency → 豁免；
#   * 紧急度缺失或读不懂 → 豁免（**宁可多发，不可漏发**）；
#   * 需要 Sir 回话（needs_response）→ 豁免（撤回等于把问题咽回去）；
#   * 类别字段（kind/category/message_kind/intent_kind/source）命中
#     health / alert / incident / safety / sir / request / permission / report
#     / key / question → 豁免；
#   * 类别读不到，或没写"这是自主缺口探索" → 豁免。
#
# 只有**显式**标成自主缺口探索、低紧急度、不需要回话的意图才允许被撤回。
# 类别只从结构化字段读，绝不从 reason 这种自由文本猜。
PROTECTED_URGENCIES = frozenset({"high", "critical", "emergency"})
WITHDRAWABLE_URGENCIES = frozenset({"low", "normal"})
AUTONOMOUS_KINDS = frozenset(
    {
        "gap_exploration",
        "autonomous_exploration",
        "autonomous_gap_exploration",
        "curiosity",
        "dlc_gap_exploration",
    }
)
CATEGORY_FIELDS: tuple[str, ...] = ("kind", "category", "message_kind", "intent_kind", "source")
PROTECTED_CATEGORY_RE = re.compile(
    "health|alert|incident|critical|safety|emergency|sir|request|permission|report|key|question"
)


def intent_protection(intent: Mapping[str, Any]) -> dict[str, Any] | None:
    """这条意图允许被回声撤回吗？不允许就返回豁免凭据（含代号与来源字段）。

    ``None`` = 允许撤回；任何非空 dict = 豁免，**必须照发**。
    """
    urgency = str(intent.get("urgency") or "").strip().casefold()
    if urgency in PROTECTED_URGENCIES:
        return {"exempt": "urgency_protected", "detail": urgency}
    if urgency not in WITHDRAWABLE_URGENCIES:
        # 缺字段 / 拼错 / 新词：读不懂就不许撤。
        return {"exempt": "urgency_unknown", "detail": urgency or "missing"}
    if intent.get("needs_response") is True:
        return {"exempt": "needs_response", "detail": "意图在等 Sir 回话"}
    categories = [
        (field, str(intent.get(field) or "").strip().casefold())
        for field in CATEGORY_FIELDS
        if str(intent.get(field) or "").strip()
    ]
    if not categories:
        # 类别读不到 → 按豁免处理：宁可多发，不可漏发。
        return {"exempt": "category_unreadable", "detail": "没有可读的类别字段"}
    for field, value in categories:
        if PROTECTED_CATEGORY_RE.search(value):
            return {"exempt": "category_protected", "field": field, "detail": value}
    for field, value in categories:
        if value in AUTONOMOUS_KINDS:
            return None
    return {
        "exempt": "category_not_autonomous",
        "detail": ",".join(f"{field}={value}" for field, value in categories)[:200],
    }

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def parse_time(value: object, fallback: float) -> float:
    """``Date.parse``：认 ISO 8601；认不出就给 fallback（上游 1844）。"""
    if not value or not isinstance(value, str):
        return fallback
    text = value.strip()
    if not text:
        return fallback
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return fallback
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return (moment - _EPOCH).total_seconds() * 1000.0


def closed_by_label(by: str) -> str:
    """谁闭合的 → 她听得懂的说法（上游 1213）。"""
    if not by:
        return "外部改动"
    if by.startswith("epiphany"):
        return "你自己长出的新器官"
    if by == "dream":
        return "一场梦"
    if by == "will":
        return "你自己把它办完了"
    if by == "manual":
        return "造物主"
    return "别的什么东西"


def _closed_as(gap: Mapping[str, Any], now_ms: float) -> str:
    """「刚刚被一场梦闭合」这类说法——把机制记账翻译成人话（上游 5846）。"""
    elapsed = parse_time(gap.get("resolved_at"), now_ms) if gap.get("resolved_at") else now_ms
    delta = now_ms - elapsed
    ago = (
        f"{format_duration(delta)}前"
        if delta >= 60_000
        else "刚刚"
    )
    return f"{ago}被{closed_by_label(str(gap.get('closed_by') or ''))}闭合"


def _within_grace(
    gaps: Sequence[Mapping[str, Any]], moment: float, policy: Mapping[str, Any]
) -> list[Mapping[str, Any]]:
    grace_ms = float(policy["echo_grace_minutes"]) * 60_000
    if grace_ms <= 0:
        return []
    cutoff = moment - grace_ms
    kept: list[Mapping[str, Any]] = []
    for gap in gaps:
        resolved = gap.get("resolved_at")
        if resolved and parse_time(resolved, 0.0) >= cutoff:
            kept.append(gap)
    return kept


def _summary(gap: Mapping[str, Any]) -> str:
    return str(gap.get("summary") or "")


def _gap_id(gap: Mapping[str, Any]) -> str:
    return str(gap.get("id") or "")


def recheck(
    *,
    trigger_id: str,
    open_gaps: Sequence[Mapping[str, Any]],
    all_gaps: Sequence[Mapping[str, Any]],
    recently_closed: Sequence[Mapping[str, Any]] = (),
    now_ms: float | None = None,
    options: Mapping[str, Any] | None = None,
    on_ghost: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """投递前复核。返回 ``{"deliver", "target", "replaced_from", "reason", "close_ghost"}``。

    ``open_gaps`` 必须是**重读之后**的池子（调用方负责），``all_gaps`` 含已闭合的。
    ``trigger_id`` 只给 id，不给对象：上游的教训是拿旧对象问"它闭合了吗"，
    答案永远是"没有"。
    """
    policy = {**DEFAULT_OPTIONS, **(options or {})}
    moment = float(now_ms if now_ms is not None else datetime.now(UTC).timestamp() * 1000.0)
    dedupe = float(policy["dedupe_threshold"])
    # 回声窗口由本函数统一收口：调用方给候选（可以是最近 24 小时），
    # 这里按上游 echoGraceMinutes（默认 10 分钟）裁到"刚刚闭合"。
    recently_closed = _within_grace(recently_closed, moment, policy)

    live = next((gap for gap in all_gaps if _gap_id(gap) == trigger_id), None)
    trigger_ref = {
        "id": trigger_id,
        "summary": _summary(live) if live is not None else "（已从池子中消失的执念）",
    }
    if live is None:
        return {
            "deliver": False,
            "target": None,
            "replaced_from": None,
            "close_ghost": None,
            "reason": f"触发者「{trigger_ref['summary']}」已不在真实池子里（手里的是过期的地址簿），本次投递取消",
        }

    closed_trigger = next(
        (gap for gap in recently_closed if _gap_id(gap) == _gap_id(live)), None
    )
    if closed_trigger is not None:
        return {
            "deliver": False,
            "target": None,
            "replaced_from": None,
            "close_ghost": None,
            "reason": (
                f"「{_summary(live)}」{_closed_as(closed_trigger, moment)}，"
                "本次投递取消（回声）"
            ),
        }

    target = open_gaps[0] if open_gaps else None
    if target is None:
        return {
            "deliver": False,
            "target": None,
            "replaced_from": None,
            "close_ghost": None,
            "reason": f"缺口池已空（原本要解决的「{_summary(live)}」已被闭合），本次投递取消",
        }

    echo = next(
        (
            gap
            for gap in recently_closed
            if text_similarity(_summary(gap), _summary(target)) >= dedupe
        ),
        None,
    )
    if echo is not None:
        return {
            "deliver": False,
            "target": None,
            "replaced_from": None,
            "close_ghost": None,
            "reason": (
                f"「{_summary(target)}」和{_closed_as(echo, moment)}的"
                f"「{_summary(echo)}」是同一件事，本次投递取消（回声）"
            ),
        }

    ghost = next(
        (
            gap
            for gap in all_gaps
            if str(gap.get("status")) == "resolved"
            and _gap_id(gap) != _gap_id(target)
            and gap.get("resolved_at")
            and text_similarity(_summary(gap), _summary(target)) >= dedupe
            and parse_time(gap.get("resolved_at"), 0.0)
            >= parse_time(target.get("created_at"), moment)
        ),
        None,
    )
    if ghost is not None:
        if on_ghost is not None:
            on_ghost(_gap_id(target))
        return {
            "deliver": False,
            "target": None,
            "replaced_from": None,
            "close_ghost": _gap_id(target),
            "reason": (
                f"「{_summary(target)}」是{_closed_as(ghost, moment)}的「{_summary(ghost)}」的漏网兄弟"
                "（幽灵执念，闭合时没被一起带走），本次投递取消，并把它一并闭合"
            ),
        }

    if policy["enforce_tension"] and float(target.get("tension") or 0) < float(policy["min_tension"]):
        return {
            "deliver": False,
            "target": None,
            "replaced_from": None,
            "close_ghost": None,
            "reason": (
                f"「{_summary(target)}」张力已回落到 {round(float(target.get('tension') or 0))}"
                f"（门槛 {round(float(policy['min_tension']))}），不再投递"
            ),
        }

    replaced_from = None if _gap_id(target) == trigger_id else trigger_id
    return {
        "deliver": True,
        "target": dict(target),
        "replaced_from": replaced_from,
        "close_ghost": None,
        "reason": "",
    }


def check_intent(
    intent: Mapping[str, Any],
    *,
    open_gaps: Sequence[Mapping[str, Any]],
    all_gaps: Sequence[Mapping[str, Any]],
    recently_closed: Sequence[Mapping[str, Any]] = (),
    now_ms: float | None = None,
    options: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """把 JARVIS 的一条外联意图接到上游复核上。

    JARVIS 的意图没有"触发缺口 id"，它带的是一组 ``evidence``。两种接法：

    * 证据里引了 ``gap:<belief_id>`` → 走完整五闸（触发者就是那条缺口）。
    * 没引缺口 → 只做同义回声闸：拿意图的 reason 当"目标摘要"，和刚闭合的
      缺口比相似度。这是上游闸二在"没有触发者"时的自然退化，不是另写一套。

    **保护名单在一切闸之前**：健康告警、事故通知、Sir 明确要求的消息、高紧急度
    意图一律豁免，直接照发（``exempt`` 字段说明凭哪条豁免）。读不懂的意图也照发。
    """
    protection = intent_protection(intent)
    if protection is not None:
        return {
            "deliver": True,
            "target": None,
            "replaced_from": None,
            "close_ghost": None,
            "reason": "",
            "exempt": protection,
        }
    reason = str(intent.get("reason") or "")
    evidence = [str(item) for item in intent.get("evidence") or ()]
    trigger_id = ""
    for ref in evidence:
        if ref.startswith("gap:") and len(ref) > 4:
            bare = ref[4:]
            # 两种 id 口径都要认：上游的 Gap.id 不带前缀（evidence 写成 gap:<id>），
            # JARVIS 的 belief_id 自带 gap: 前缀（evidence 就是 gap:gap:...？不，
            # 是 gap:<belief_id> 且 belief_id 本身以 gap: 开头）。以池子里真实存在的
            # 那个 id 为准，两种写法都试一遍，不猜。
            present = {str(gap.get("id")) for gap in all_gaps}
            trigger_id = ref if ref in present else bare
            break
    policy = {**DEFAULT_OPTIONS, **(options or {})}
    moment = float(now_ms if now_ms is not None else datetime.now(UTC).timestamp() * 1000.0)
    if not trigger_id:
        recent = _within_grace(recently_closed, moment, policy)
        echo = next(
            (
                gap
                for gap in recent
                if text_similarity(reason, _summary(gap)) >= float(policy["dedupe_threshold"])
            ),
            None,
        )
        if echo is not None:
            return {
                "deliver": False,
                "target": None,
                "replaced_from": None,
                "close_ghost": None,
                "reason": (
                    f"意图正文和{_closed_as(echo, moment)}的「{_summary(echo)}」是同一件事，"
                    "本次投递取消（回声）"
                ),
            }
        return {
            "deliver": True,
            "target": None,
            "replaced_from": None,
            "close_ghost": None,
            "reason": "",
            "exempt": None,
        }
    return recheck(
        trigger_id=trigger_id,
        open_gaps=open_gaps,
        all_gaps=all_gaps,
        recently_closed=recently_closed,
        now_ms=now_ms,
        options=options,
    )
