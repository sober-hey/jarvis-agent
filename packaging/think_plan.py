"""CEO-scheduled think rhythm: policy read, agenda, watch list, todos, summary.

Switch: ``JARVIS_THINK_PLAN=off|on`` (default **off**). With the switch off the
daemon takes its existing code path: ``Wiring.thought_delay`` keeps the fixed
15 s / 300 s cadence, the round prompt is byte-identical, and nothing here is
read or written. With it on, "when to wake and what to think about" comes from
the CEO-owned policy file::

    <data-root>/company/policy.json
    {"think": {"min_interval_s": 60, "max_interval_s": 7200,
               "agenda": [{"topic": "...", "kind": "sir|security|evolution|maintenance|todo",
                           "priority": 0.0-1.0, "until": "ISO8601 or epoch"}],
               "next_wake_at": "ISO8601 or epoch", "reason": "why"}}

``company_policy`` (owned by another module) persists that file; this module
only *reads* the ``think`` section and never writes it. A missing, unreadable
or malformed section degrades to the documented defaults (60 s floor, 7200 s
ceiling, one item per category) instead of stopping the daemon.

Everything here is side-effect free except the explicit ``store`` writers:
``refresh_topics``/``apply_topic_updates``/``add_todo``/``mark_todo_done``.
The watch list and the todo table live in ``mind.db`` (append-only entries for
the watch list, one small mutable table for todos). ``summary_for_ceo`` is the
read-only hand-off the CEO uses to rewrite the agenda.

Two scheduling surfaces, deliberately different (red-team r1):

* **agenda** -- the CEO's items. Each one is periodic: due every
  ``KIND_INTERVAL_S[kind]`` (clamped into ``[min_interval_s, max_interval_s]``).
  Nothing the model does -- no evidence drought, no ``park`` -- takes an agenda
  item out of the schedule; otherwise "wake up every 6 h for security" would
  quietly disable itself after three boring rounds.
* **watch list (topics)** -- the model's own threads. These are parked after
  ``PARK_AFTER_ROUNDS`` evidence-free rounds and reopened by new evidence or by
  their own kind period (``rescan_parked``), never by nothing at all.

Two persisted one-shot triggers sit beside the schedule (red-team r2): the CEO's
``next_wake_at`` and the model's own ``next_wake_in_s`` -- the latter stored as
an absolute instant in ``think_model_wake`` so it survives a restart. Both are
*triggers* in their own right (an empty agenda still wakes), and both are
consumed only after a round really applied its plan.

Evidence is matched by keyword (``AgendaItem.keywords`` / ``Topic.keywords``,
defaulting to the segments of the topic text), not by the whole sentence: a
sentence like "服务器安全：暴露面、登录、权限与异常" never appears verbatim in a
payload, so whole-string matching guaranteed a permanent park.
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Collection, Mapping, Sequence, cast

if TYPE_CHECKING:  # pragma: no cover - typing only
    from inner_loop import MindStore, Record

ENV_FLAG = "JARVIS_THINK_PLAN"
POLICY_PATH = Path("company") / "policy.json"

DEFAULT_MIN_INTERVAL_S = 60.0
DEFAULT_MAX_INTERVAL_S = 7200.0
# The file is operator/CEO-owned, but a bad edit must not turn the scheduler
# into a busy loop or a week-long sleep.
MIN_INTERVAL_FLOOR_S = 5.0
MAX_INTERVAL_CEILING_S = 86400.0
MAX_AGENDA_ITEMS = 12
MAX_TOPICS = 24
# A topic that survives this many presented rounds with no new evidence is
# parked: it stays off the agenda until evidence reopens it.
PARK_AFTER_ROUNDS = 3
# Bounded backward look for one topic's evidence scan; keeps a caught-up
# cursor from ever turning into an unbounded LIKE over the whole ledger.
EVIDENCE_SCAN_ROWS = 20000
# A parked topic is looked at most once per this interval. The precheck runs on
# every tick, and a chatty ledger used to make every parked topic re-run its
# payload LIKE scan each time a single row landed anywhere (red-team r2).
PARKED_SCAN_INTERVAL_S = 600.0

KINDS = ("sir", "security", "evolution", "maintenance", "todo")
STATUSES = ("open", "parked", "closed")

# How often each kind of agenda item comes due on its own. The policy window
# still bounds the result (``agenda_interval``), so a CEO who wants security
# every 6 h sets ``max_interval_s`` >= 6 h; the default 2 h ceiling just means
# every kind is re-examined at least every two hours.
KIND_INTERVAL_S: dict[str, float] = {
    "sir": 4 * 3600.0,
    "security": 6 * 3600.0,
    "evolution": 12 * 3600.0,
    "maintenance": 24 * 3600.0,
    "todo": 6 * 3600.0,
}
# A parked topic is reopened once per this many seconds even without new
# evidence, so a wrong park cannot bury a subject for good.
DEFAULT_REOPEN_S = 24 * 3600.0
# "Nothing due" ticks are cheap in RAM and expensive in mind.db (one append =
# one WAL commit + a lock hand-off). Aggregate them: at most one row per
# window, carrying how many ticks it stands for.
SKIP_LEDGER_INTERVAL_S = 3600.0
# Segments of an agenda/topic line that make usable evidence keywords.
KEYWORD_SPLIT = re.compile(r"[：:；;，,、/|·\s（）()\[\]【】<>《》\"'“”‘’]+")
MAX_KEYWORDS = 4

TOPIC_CATEGORY = "think_topic"
ROUND_CATEGORY = "think_round"
SKIP_CATEGORY = "think_skipped"
PLAN_NO_ACTION_CATEGORY = "plan_without_action"
AGENDA_RUN_CATEGORY = "think_agenda_run"
# One row per consumed CEO ``next_wake_at``. Persisted so a restart cannot
# re-fire a wake time that already produced a round.
POLICY_WAKE_CATEGORY = "think_policy_wake"
# The model's own absolute ``next_wake_in_s`` target, as append-only state:
# the newest row wins, ``wake_at: null`` means "cleared". Persisted because a
# wake the model asked for has to survive a daemon restart, and it is its own
# trigger -- ``thought_delay`` alone never wakes anything.
MODEL_WAKE_CATEGORY = "think_model_wake"
TODO_TABLE = "think_todo"
# One row per round that *presented* due todos without finishing them. A todo
# stays open until the model names it, so without a durable attempt record the
# next precheck would find the same overdue row and call the model every tick
# (red-team r3: "keep it open for a later round" must not mean "every tick").
TODO_ATTEMPT_CATEGORY = "think_todo_attempt"
TODO_ATTEMPT_ROWS = 500
TODO_RETRY_MAX_S = 3600.0

# The round counter the CEO review reads. Kept as a module constant so the
# EXPLAIN QUERY PLAN gate in test_think_plan checks the exact statement that
# runs in production, not a copy of it.
ROUNDS_WINDOW_SQL = (
    "SELECT count(*) FROM entries WHERE category='model_call' "
    "AND seq>=? AND created_at>=? AND "
    "COALESCE(json_extract(payload,'$.phase'), "
    "CASE WHEN json_type(payload,'$.phase') IS NULL THEN 'thought' END)='thought'"
)

# Facts that can count as new evidence for a topic. A thought the model wrote
# about the topic is deliberately NOT evidence (that would be self-feeding).
EVIDENCE_CATEGORIES = (
    "event",
    "k0_tick",
    "delegation_tick",
    "belief_version",
    "action_request",
    "knowledge_gap",
)


def enabled(environ: Mapping[str, str] | None = None) -> bool:
    """True only for the explicit on-spellings; everything else is off."""
    value = (environ or os.environ).get(ENV_FLAG, "off")
    return value.strip().lower() in {"on", "1", "true", "yes"}


@dataclass(frozen=True)
class AgendaItem:
    topic: str
    kind: str = "maintenance"
    priority: float = 0.5
    until: float | None = None  # epoch seconds; None = no expiry
    # Evidence keywords. Empty means "derive from the topic text" (see
    # ``item_keywords``), which is what the default agenda relies on.
    keywords: tuple[str, ...] = ()


DEFAULT_AGENDA: tuple[AgendaItem, ...] = (
    AgendaItem("Sir 的近况、未完成事项与待办", "sir", 1.0),
    AgendaItem("服务器安全：暴露面、登录、权限与异常", "security", 0.9),
    AgendaItem("自进化：上网找新的库/代码/功能并评估可用性", "evolution", 0.8),
    AgendaItem("维护：磁盘、日志、依赖、旧债与失败面", "maintenance", 0.5),
    AgendaItem("长期目标对齐：核对各长期目标的子项进度与方向", "maintenance", 0.6),
)


@dataclass(frozen=True)
class ThinkPolicy:
    min_interval_s: float = DEFAULT_MIN_INTERVAL_S
    max_interval_s: float = DEFAULT_MAX_INTERVAL_S
    agenda: tuple[AgendaItem, ...] = DEFAULT_AGENDA
    next_wake_at: float | None = None
    reason: str = "default"
    source: str = "default"


@dataclass(frozen=True)
class Topic:
    topic: str
    status: str = "open"
    no_evidence_rounds: int = 0
    evidence_seq: int = 0
    scanned_seq: int = 0
    updated_round: int = 0
    kind: str = "maintenance"
    keywords: tuple[str, ...] = ()
    # Epoch seconds of the last transition into ``parked``; drives the
    # periodic reopen so a wrong park is never permanent.
    parked_at: float = 0.0


@dataclass(frozen=True)
class WakeDecision:
    reason: str
    topics: tuple[str, ...] = ()
    # For reason="policy": the absolute next_wake_at being consumed. The
    # caller records it so the same instant can never wake the daemon twice.
    wake_at: float | None = None


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def epoch_seconds(value: object) -> float | None:
    """Accept epoch seconds or an ISO-8601 string (naive means UTC)."""
    number = _number(value)
    if number is not None:
        return number
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()



def _clean_topic(value: object) -> str:
    if not isinstance(value, str):
        return ""
    topic = " ".join(value.split())
    return topic[:120]


def _clean_reason(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:200]


def topic_keywords(topic: str, *, limit: int = MAX_KEYWORDS) -> tuple[str, ...]:
    """2-4 evidence keywords out of a topic line.

    Chinese topic lines are usually written with separators
    ("服务器安全：暴露面、登录、权限与异常"); each meaningful segment is a far
    better LIKE probe than the whole sentence, which never appears verbatim in
    an event payload. A line without separators is its own single keyword.
    """
    text = _clean_topic(topic)
    if not text:
        return ()
    parts = [part for part in KEYWORD_SPLIT.split(text) if 2 <= len(part) <= 24]
    deduped = list(dict.fromkeys(parts))
    if deduped:
        return tuple(deduped[:limit])
    return (text,) if len(text) <= 24 else (text[:24],)


def _clean_keywords(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    words: list[str] = []
    for raw in cast(list[object], value)[: MAX_KEYWORDS * 2]:
        if not isinstance(raw, str):
            continue
        word = " ".join(raw.split())
        if 2 <= len(word) <= 24 and word not in words:
            words.append(word)
    return tuple(words[:MAX_KEYWORDS])


def item_keywords(item: AgendaItem) -> tuple[str, ...]:
    """Effective keywords for one agenda item (explicit, else derived)."""
    return item.keywords or topic_keywords(item.topic)


def agenda_interval(item: AgendaItem, policy: ThinkPolicy) -> float:
    """How long an agenda item may wait before it is due again.

    Per-kind period, clamped into the CEO's window: the window is the ceiling
    on any sleep, so a 2 h window means "at least every two hours" for every
    kind, while a 12 h window lets each kind keep its own period.
    """
    base = KIND_INTERVAL_S.get(item.kind, policy.max_interval_s)
    return min(max(min(base, policy.max_interval_s), policy.min_interval_s), MAX_INTERVAL_CEILING_S)


def reopen_interval(kind: str, policy: ThinkPolicy) -> float:
    base = KIND_INTERVAL_S.get(kind, DEFAULT_REOPEN_S)
    return min(max(min(base, policy.max_interval_s), policy.min_interval_s), MAX_INTERVAL_CEILING_S)


def _same_instant(left: float | None, right: float | None) -> bool:
    if left is None or right is None:
        return False
    return abs(float(left) - float(right)) < 1e-6


def consumed_wake_at(store: MindStore) -> float | None:
    """The newest ``next_wake_at`` that already produced a round, if any.

    ``next_wake_at`` is a one-shot trigger. Without this record a value in the
    past makes every precheck return "policy", and ``thought_delay`` clamps the
    negative remaining time to ``min_interval_s`` -- a model call every minute
    forever (red-team r1, high).
    """
    try:
        rows = store.entries(POLICY_WAKE_CATEGORY, 1)
    except sqlite3.Error:
        return None
    if not rows:
        return None
    value = rows[-1].get("payload", {}).get("next_wake_at")
    return float(value) if isinstance(value, (int, float)) else None


def record_wake_consumed(store: MindStore, wake_at: float | None) -> None:
    """Remember a consumed ``next_wake_at`` so it can never fire twice."""
    if wake_at is None:
        return
    store.append(
        POLICY_WAKE_CATEGORY,
        {"next_wake_at": float(wake_at), "consumed_at": datetime.now(UTC).isoformat()},
        source="think-plan",
    )


def model_wake_at(store: MindStore) -> float | None:
    """The model's persisted absolute wake target, or None when cleared/none.

    The newest row wins; ``{"wake_at": null}`` means the last applied round did
    not ask for a wake. A daemon restart must not forget a sleep the model
    requested (red-team r2: ``next_wake_in_s`` only reached ``thought_delay``,
    so a model wake with an empty agenda never produced a round at all).
    """
    try:
        rows = store.entries(MODEL_WAKE_CATEGORY, 1)
    except sqlite3.Error:
        return None
    if not rows:
        return None
    value = rows[-1].get("payload", {}).get("wake_at")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def record_model_wake(
    store: MindStore, wake_at: float | None, *, round_number: int = 0
) -> None:
    """Persist the model's chosen wake instant; ``None`` clears it.

    Only a change is written, so a steady plan appends nothing. ``wake_at`` is
    absolute epoch seconds: storing the relative ``next_wake_in_s`` would make
    it unreachable once the process restarts.
    """
    current = model_wake_at(store)
    if wake_at is None:
        if current is None:
            return
        payload: dict[str, object] = {
            "wake_at": None,
            "round": int(round_number),
            "cleared_at": datetime.now(UTC).isoformat(),
        }
    else:
        target = float(wake_at)
        if current is not None and _same_instant(current, target):
            return
        payload = {"wake_at": target, "round": int(round_number)}
    store.append(MODEL_WAKE_CATEGORY, payload, source="think-plan")


def clear_model_wake(
    store: MindStore, wake_at: float | None, *, round_number: int = 0
) -> bool:
    """Clear the persisted wake **only while it is still this exact instant**.

    A round that consumed wake ``X`` may itself have asked for a new wake
    ``Y``; ``Y`` was written while the round was applied and must survive the
    consumption of ``X``. Mismatch means "a newer plan replaced it", not
    "clear whatever is there".
    """
    if wake_at is None:
        return False
    current = model_wake_at(store)
    if current is None or not _same_instant(current, wake_at):
        return False
    record_model_wake(store, None, round_number=round_number)
    return True


def consume_expired_model_wake(
    store: MindStore, *, now: float, round_number: int = 0
) -> bool:
    """Clear a persisted model wake that is already in the past.

    A wake instant is a **one-shot** trigger. Once a round has been applied at
    or after that instant, the trigger is spent -- even when the round rewrote
    the target itself in the same commit (then ``clear_model_wake`` sees a
    mismatch and leaves the new value in place). If that new value is already
    expired it would fire again on the very next precheck, and every round that
    answered it could write another expired target: a model call per tick
    (red-team r3, high).
    """
    current = model_wake_at(store)
    if current is None or current > float(now):
        return False
    record_model_wake(store, None, round_number=round_number)
    return True


def policy_from_section(section: Mapping[str, object]) -> ThinkPolicy:
    """Build a policy from the ``think`` object; never raise on user data."""
    minimum = _number(section.get("min_interval_s"))
    maximum = _number(section.get("max_interval_s"))
    minimum = DEFAULT_MIN_INTERVAL_S if minimum is None else minimum
    maximum = DEFAULT_MAX_INTERVAL_S if maximum is None else maximum
    minimum = min(max(minimum, MIN_INTERVAL_FLOOR_S), MAX_INTERVAL_CEILING_S)
    maximum = min(max(maximum, MIN_INTERVAL_FLOOR_S), MAX_INTERVAL_CEILING_S)
    if maximum < minimum:
        maximum = minimum
    agenda: list[AgendaItem] = []
    raw_agenda = section.get("agenda")
    if isinstance(raw_agenda, list):
        for raw_row in cast(list[object], raw_agenda)[:MAX_AGENDA_ITEMS]:
            if not isinstance(raw_row, dict):
                continue
            row = cast(Mapping[str, object], raw_row)
            topic = _clean_topic(row.get("topic"))
            if not topic:
                continue
            kind = row.get("kind")
            priority = _number(row.get("priority"))
            agenda.append(
                AgendaItem(
                    topic=topic,
                    kind=kind if kind in KINDS else "maintenance",
                    priority=0.5 if priority is None else min(max(priority, 0.0), 1.0),
                    until=epoch_seconds(row.get("until")),
                    keywords=_clean_keywords(row.get("keywords")),
                )
            )
    if not agenda:
        agenda = list(DEFAULT_AGENDA)
    return ThinkPolicy(
        min_interval_s=minimum,
        max_interval_s=maximum,
        agenda=tuple(agenda),
        next_wake_at=epoch_seconds(section.get("next_wake_at")),
        reason=_clean_reason(section.get("reason")),
        source="file",
    )


def load_policy(root: Path | str, *, now: float | None = None) -> ThinkPolicy:
    """Read ``<root>/company/policy.json`` ``think`` section.

    Missing file, bad JSON, or a non-object section is the documented default
    policy -- never an exception: the daemon must keep thinking with sane
    intervals even while the CEO's policy is being rewritten.
    """
    path = Path(root) / POLICY_PATH
    try:
        if path.stat().st_size > 256 * 1024:
            return ThinkPolicy()
        body = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return ThinkPolicy()
    if not isinstance(body, dict):
        return ThinkPolicy()
    section = body.get("think")
    if not isinstance(section, dict):
        return ThinkPolicy()
    return policy_from_section(cast(Mapping[str, object], section))


def clamp_seconds(value: float | None, policy: ThinkPolicy) -> float:
    """Clamp a model/agenda delay into the policy window."""
    if value is None or not math.isfinite(value):
        return policy.max_interval_s
    return min(max(float(value), policy.min_interval_s), policy.max_interval_s)


def agenda_view(
    policy: ThinkPolicy,
    topics: Mapping[str, Topic] | None = None,
    *,
    now: float | None = None,
) -> list[Record]:
    """Compact agenda for the round prompt: unexpired, priority-ordered.

    The watch-list status is deliberately NOT consulted: a parked or closed
    topic must not remove a CEO agenda item from the schedule (red-team r1 --
    the whole agenda used to disappear after three boring rounds).
    """
    moment = time.time() if now is None else now
    rows: list[Record] = []
    for item in policy.agenda:
        if item.until is not None and item.until <= moment:
            continue
        rows.append(
            {
                "topic": item.topic,
                "kind": item.kind,
                "priority": item.priority,
                "period_s": agenda_interval(item, policy),
                "keywords": list(item_keywords(item)),
            }
        )
    rows.sort(key=lambda row: (-float(row["priority"]), str(row["topic"])))
    return rows[:MAX_AGENDA_ITEMS]


def due_agenda(
    policy: ThinkPolicy,
    last_run: Mapping[str, float],
    topics: Mapping[str, Topic] | None = None,
    *,
    now: float,
) -> list[AgendaItem]:
    """Agenda items past their own per-kind period.

    ``until`` is an expiry for the topic's relevance window, not its schedule:
    an expired item is done, not due. Cancellation is the CEO's: it edits the
    file (or ``until``). A model ``park``/``close`` only affects the watch list.
    ``topics`` is accepted for call compatibility and deliberately ignored.
    """
    due: list[AgendaItem] = []
    for item in policy.agenda:
        if item.until is not None and item.until <= now:
            continue
        ran_at = last_run.get(item.topic)
        if ran_at is None or now - ran_at >= agenda_interval(item, policy):
            due.append(item)
    due.sort(key=lambda item: (-item.priority, item.topic))
    return due


def next_event_delay(
    policy: ThinkPolicy,
    last_run: Mapping[str, float],
    *,
    now: float,
    todo_at: float | None = None,
    wake_at: float | None = None,
    model_wake_at: float | None = None,
) -> float:
    """Seconds until the earliest thing that *could* make a round due.

    Used for a "nothing due" sleep: sleeping on ``min_interval_s`` and
    re-checking is what turned an idle daemon into a write-ahead poll every minute
    (red-team r1). Everything here is cheap RAM arithmetic -- no query.

    ``model_wake_at`` matters even when nothing is due: the model's own
    ``next_wake_in_s`` is a trigger, and ignoring it here made the daemon sleep
    straight past the time the model asked to be woken (red-team r2, high).
    """
    candidates: list[float] = []
    for item in policy.agenda:
        if item.until is not None and item.until <= now:
            continue
        ran_at = last_run.get(item.topic)
        due_at = now if ran_at is None else ran_at + agenda_interval(item, policy)
        candidates.append(due_at - now)
    for wake in (wake_at, model_wake_at):
        if wake is not None and wake > now:
            candidates.append(wake - now)
    if todo_at is not None and todo_at > now:
        candidates.append(todo_at - now)
    if not candidates:
        return policy.max_interval_s
    return clamp_seconds(min(candidates), policy)


def precheck(
    policy: ThinkPolicy,
    *,
    now: float,
    event: bool,
    due_todo_ids: Sequence[int] = (),
    continue_topic: str | None = None,
    topics: Mapping[str, Topic] | None = None,
    last_run: Mapping[str, float] | None = None,
    consumed_wake_at: float | None = None,
    model_wake_at: float | None = None,
    wake_not_before: float | None = None,
) -> WakeDecision | None:
    """Cheap local rules run before any model call.

    Returns None when nothing at all is waiting: no new event, no due todo, no
    continued topic, no agenda item past its window. The caller then records
    ``think_skipped`` and sleeps until :func:`next_event_delay`.

    ``consumed_wake_at`` is the CEO ``next_wake_at`` that already produced a
    round. A ``next_wake_at`` in the past is a **one-shot** trigger: without
    that record every precheck returned ``policy`` forever and the daemon
    called the model every ``min_interval_s`` (red-team r1, high).

    ``model_wake_at`` is the model's own absolute ``next_wake_in_s`` target.
    It is a trigger in its own right: an agenda that is not due, no event and
    no todo must still produce exactly one round when the model's wake time
    arrives (red-team r2, high). ``wake_not_before`` delays both wake reasons
    after a failed round so a broken round cannot turn into a model call every
    tick (red-team r2, medium).
    """
    if event:
        return WakeDecision("event")
    if due_todo_ids:
        return WakeDecision("todo")
    continued = _clean_topic(continue_topic)
    runs = last_run or {}
    due = due_agenda(policy, runs, topics, now=now)
    if continued:
        return WakeDecision("continue", (continued,))
    if due:
        return WakeDecision("agenda", tuple(item.topic for item in due[:MAX_AGENDA_ITEMS]))
    cooling = wake_not_before is not None and now < wake_not_before
    if (
        model_wake_at is not None
        and model_wake_at <= now
        and not cooling
    ):
        return WakeDecision("model_wake", wake_at=model_wake_at)
    # The CEO can name one absolute wake time even with an empty agenda.
    if (
        policy.next_wake_at is not None
        and policy.next_wake_at <= now
        and not _same_instant(policy.next_wake_at, consumed_wake_at)
        and not cooling
    ):
        return WakeDecision("policy", wake_at=policy.next_wake_at)
    return None


def latest_seq(store: MindStore) -> int:
    return int(store.latest_seq())


def evidence_latest_seq(store: MindStore) -> int:
    """Newest ledger seq among the categories evidence can actually live in.

    The global ``latest_seq`` advances on every thought, model call and topic
    write; using it as the "is there anything new?" watermark made every parked
    topic re-scan its payload LIKE window after unrelated traffic (red-team r2).
    """
    return max(
        (int(store.latest_seq(category) or 0) for category in EVIDENCE_CATEGORIES),
        default=0,
    )


def _like(token: str) -> str:
    escaped = token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def evidence_since(
    store: MindStore,
    topic: str,
    after_seq: int,
    *,
    keywords: Sequence[str] = (),
) -> int | None:
    """Newest non-model entry after ``after_seq`` that names ``topic``.

    Matching is per keyword (any hit counts), not against the whole topic
    sentence: agenda lines are long Chinese phrases that never appear verbatim
    in a payload, so whole-string matching parked every topic after three
    rounds (red-team r1, high).

    The scan never walks the whole ledger: the lower bound also excludes
    everything older than ``EVIDENCE_SCAN_ROWS`` rows back.
    """
    probes = tuple(word for word in (_clean_topic(word) for word in keywords) if word)
    if not probes:
        probes = topic_keywords(topic)
    if not probes:
        return None
    # Bound the look-back by the newest *evidence* row, not by the newest row
    # of any category: unrelated writes would otherwise raise the floor past
    # evidence that is still inside the scan window.
    newer = evidence_latest_seq(store)
    floor = max(int(after_seq), newer - EVIDENCE_SCAN_ROWS)
    placeholders = ",".join("?" for _ in EVIDENCE_CATEGORIES)
    like = " OR ".join("payload LIKE ? ESCAPE '\\'" for _ in probes)
    with store.connection() as db:
        row = store.read(
            db,
            f"SELECT seq FROM entries WHERE seq>? AND category IN ({placeholders}) "
            f"AND ({like}) ORDER BY seq DESC LIMIT 1",
            (floor, *EVIDENCE_CATEGORIES, *(_like(word) for word in probes)),
            point="think_plan_evidence",
            fetch="one",
        )
    return int(row[0]) if row and row[0] is not None else None


def evidence_rows(
    store: MindStore,
    probes: Sequence[str],
    *,
    after_seq: int,
    limit: int = EVIDENCE_SCAN_ROWS,
) -> list[tuple[int, str]]:
    """One bounded scan shared by every parked topic.

    The parked-topic pass used to run one ``payload LIKE`` query per topic, so
    an unrelated ``event``/``action_request`` row made N topics each scan up to
    ``EVIDENCE_SCAN_ROWS`` rows (red-team r3, medium). Here the keywords of all
    eligible topics are OR-ed into a single statement and the rows are matched
    per topic in memory: one scan per pass, and only rows that already look
    like evidence are transferred.
    """
    cleaned = tuple(dict.fromkeys(word for word in (_clean_topic(p) for p in probes) if word))
    if not cleaned:
        return []
    placeholders = ",".join("?" for _ in EVIDENCE_CATEGORIES)
    like = " OR ".join("payload LIKE ? ESCAPE '\\'" for _ in cleaned)
    with store.connection() as db:
        rows = store.read(
            db,
            f"SELECT seq, payload FROM entries WHERE seq>? AND category IN ({placeholders}) "
            f"AND ({like}) ORDER BY seq DESC LIMIT ?",
            (int(after_seq), *EVIDENCE_CATEGORIES, *(_like(word) for word in cleaned), int(limit)),
            point="think_plan_evidence_batch",
        )
    return [(int(seq), str(body or "")) for seq, body in rows]


def evidence_hit(
    rows: Sequence[tuple[int, str]], *, after_seq: int, keywords: Sequence[str]
) -> int | None:
    """Newest row in a batched scan that really names one topic's keyword.

    ``rows`` must already be case-folded (:func:`evidence_fold`), so one batch
    of payloads is folded once and compared for every parked topic instead of
    once per topic.
    """
    probes = tuple(word.casefold() for word in (_clean_topic(k) for k in keywords) if word)
    if not probes:
        return None
    best: int | None = None
    for seq, body in rows:
        if seq <= int(after_seq):
            continue
        if any(probe in body for probe in probes):
            if best is None or seq > best:
                best = seq
    return best


def evidence_fold(rows: Sequence[tuple[int, str]]) -> list[tuple[int, str]]:
    """Case-fold a batch once; matching is substring-based like ``LIKE``."""
    return [(seq, body.casefold()) for seq, body in rows]


def load_topics(store: MindStore, *, limit: int = 2000) -> dict[str, Topic]:
    """Latest state per topic from the append-only ``think_topic`` category."""
    topics: dict[str, Topic] = {}
    with store.connection() as db:
        rows = store.read(
            db,
            "SELECT payload FROM entries WHERE category=? ORDER BY seq DESC LIMIT ?",
            (TOPIC_CATEGORY, int(limit)),
            point="think_plan_topics",
        )
    for (body,) in reversed(rows):
        try:
            payload = json.loads(body)
        except (TypeError, ValueError):
            continue
        topic = _clean_topic(payload.get("topic"))
        if not topic:
            continue
        status = payload.get("status")
        kind = payload.get("kind")
        topics[topic] = Topic(
            topic=topic,
            status=status if status in STATUSES else "open",
            no_evidence_rounds=int(payload.get("no_evidence_rounds") or 0),
            evidence_seq=int(payload.get("evidence_seq") or 0),
            scanned_seq=int(payload.get("scanned_seq") or 0),
            updated_round=int(payload.get("round") or 0),
            kind=kind if kind in KINDS else "maintenance",
            keywords=_clean_keywords(payload.get("keywords")),
            parked_at=float(payload.get("parked_at") or 0.0),
        )
    # Closed topics are inert (never scanned, never presented); keep only the
    # newest MAX_TOPICS so an eviction-heavy history cannot grow this dict or
    # the per-tick precheck without bound.
    closed = sorted(
        (state for state in topics.values() if state.status == "closed"),
        key=lambda state: (state.updated_round, state.topic),
    )
    for state in closed[: max(0, len(closed) - MAX_TOPICS)]:
        topics.pop(state.topic, None)
    return topics


def _write_topic(store: MindStore, state: Topic, *, round_number: int, reason: str) -> None:
    store.append(
        TOPIC_CATEGORY,
        {
            "topic": state.topic,
            "status": state.status,
            "no_evidence_rounds": state.no_evidence_rounds,
            "evidence_seq": state.evidence_seq,
            "scanned_seq": state.scanned_seq,
            "round": int(round_number),
            "kind": state.kind,
            "keywords": list(state.keywords),
            "parked_at": float(state.parked_at),
            "reason": reason[:200],
        },
        source="think-plan",
    )


def refresh_topics(
    store: MindStore,
    topics: Mapping[str, Topic],
    presented: Sequence[str],
    *,
    round_number: int,
    now: float | None = None,
    agenda_topics: Collection[str] = (),
) -> dict[str, Topic]:
    """Evidence pass for every known/presented topic.

    A **watch-list** topic is parked after ``PARK_AFTER_ROUNDS`` presented
    rounds with no new evidence. An **agenda** topic (``agenda_topics``, the
    CEO's own items) is never *auto*-parked that way: the schedule belongs to
    the CEO, not to an evidence drought (red-team r1, high). A park/close the
    model asked for still sticks -- it governs the watch list, while
    ``due_agenda``/``agenda_view`` keep presenting the item on its period.

    Only transitions are appended, so a steady state writes nothing. A parked
    topic that has newer evidence than its last scan reopens immediately; a
    topic the model closed stays closed (only the model reopens it).
    """
    moment = time.time() if now is None else now
    protected = {_clean_topic(name) for name in agenda_topics}
    current = dict(topics)
    for raw_topic in list(current) + [t for t in presented if t not in current]:
        topic = _clean_topic(raw_topic)
        if not topic:
            continue
        state = current.get(topic, Topic(topic=topic))
        if topic not in current and len(current) >= MAX_TOPICS:
            continue
        if state.status == "closed":
            continue
        keywords = state.keywords or topic_keywords(topic)
        # The cursor may only ever advance to a watermark read *before* the
        # scan: using the post-scan global seq could swallow a row another
        # writer appended in between, and the next ``seq>?`` query would skip
        # it for good (red-team r3, low). A lagging cursor re-scans, which is
        # harmless; a leading one loses evidence.
        upper = evidence_latest_seq(store)
        found = evidence_since(store, topic, state.scanned_seq, keywords=keywords)
        cursor = max(state.scanned_seq, upper)
        new = Topic(
            topic=topic,
            status=state.status,
            no_evidence_rounds=state.no_evidence_rounds,
            evidence_seq=state.evidence_seq,
            scanned_seq=cursor,
            updated_round=round_number,
            kind=state.kind,
            keywords=keywords,
            parked_at=state.parked_at,
        )
        if found is not None:
            new = Topic(
                topic=topic,
                status="open",
                no_evidence_rounds=0,
                evidence_seq=max(found, state.evidence_seq),
                scanned_seq=cursor,
                updated_round=round_number,
                kind=state.kind,
                keywords=keywords,
                parked_at=0.0,
            )
            if state.status != "open" or state.evidence_seq != new.evidence_seq:
                _write_topic(store, new, round_number=round_number, reason="evidence")
        elif state.status == "open" and topic in presented and topic not in protected:
            rounds = state.no_evidence_rounds + 1
            parked = rounds >= PARK_AFTER_ROUNDS
            new = Topic(
                topic=topic,
                status="parked" if parked else "open",
                no_evidence_rounds=rounds,
                evidence_seq=state.evidence_seq,
                scanned_seq=cursor,
                updated_round=round_number,
                kind=state.kind,
                keywords=keywords,
                parked_at=moment if parked else state.parked_at,
            )
            _write_topic(
                store,
                new,
                round_number=round_number,
                reason="no_evidence_parked" if parked else "no_evidence",
            )
        current[topic] = new
    return current


def _scan_cursor(cursors: Mapping[str, object], name: str) -> tuple[int, float]:
    """Read one parked-topic cursor, tolerating the old plain-int form."""
    raw = cursors.get(name)
    if isinstance(raw, Mapping):
        seq = cast(Mapping[str, object], raw).get("seq")
        at = cast(Mapping[str, object], raw).get("at")
        seq_ok = isinstance(seq, (int, float)) and not isinstance(seq, bool)
        at_ok = isinstance(at, (int, float)) and not isinstance(at, bool)
        return (
            int(cast(float, seq)) if seq_ok else 0,
            float(cast(float, at)) if at_ok else 0.0,
        )
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return int(raw), 0.0
    return 0, 0.0


def rescan_parked(
    store: MindStore,
    topics: Mapping[str, Topic],
    cursors: Mapping[str, object],
    *,
    round_number: int,
    now: float | None = None,
    policy: ThinkPolicy | None = None,
    agenda_topics: Collection[str] = (),
) -> tuple[dict[str, Topic], dict[str, dict[str, float]]]:
    """Reopen parked topics that gained evidence or reached their kind period.

    Called on the cheap precheck path (no model), so it must never walk the
    whole ledger:

    * the watermark is :func:`evidence_latest_seq` -- a thought or model call
      landing does not make every parked topic re-scan (red-team r2);
    * each parked topic is looked at at most once per
      ``PARKED_SCAN_INTERVAL_S``; when rate-limited the cursor stays put, so
      the rows piling up behind it are still seen by the next scan;
    * every eligible topic shares ONE bounded ``payload LIKE`` batch
      (:func:`evidence_rows`) instead of one scan per topic (red-team r3), and
      no query runs while the topic's cursor is already at the watermark.
    """
    from dataclasses import replace

    moment = time.time() if now is None else now
    window = policy or ThinkPolicy()
    protected = {_clean_topic(name) for name in agenda_topics}
    current = dict(topics)
    advanced: dict[str, dict[str, float]] = {}
    newest = evidence_latest_seq(store)
    # Pass 1: decide who is allowed to look, without querying. Cursors and rate
    # limits are preserved for everyone, so a skipped tick never resets the
    # window it declined to scan. Every parked topic is still *examined* -- the
    # periodic reopen does not need evidence.
    scanned: dict[str, tuple[Topic, int, tuple[str, ...]]] = {}
    parked_topics: list[str] = []
    probes: list[str] = []
    for name, state in list(current.items()):
        if state.status != "parked":
            continue
        if name in protected:
            continue  # the agenda pass reopens those; never scan them here
        after, scanned_at = _scan_cursor(cursors, name)
        after = max(after, state.scanned_seq)
        advanced[name] = {"seq": float(after), "at": float(scanned_at)}
        parked_topics.append(name)
        if after >= newest:
            continue  # nothing new in any evidence category
        if scanned_at > 0.0 and 0.0 <= moment - scanned_at < PARKED_SCAN_INTERVAL_S:
            # Keep the old cursor: the next allowed scan must still see the
            # rows this tick declined to look at.
            continue
        keywords = tuple(state.keywords or topic_keywords(name))
        scanned[name] = (state, after, keywords)
        probes.extend(keywords)
    # Pass 2: one bounded LIKE scan for every eligible topic at once. An
    # unrelated evidence write can no longer cost one table scan per topic.
    rows: list[tuple[int, str]] = []
    if scanned:
        floor = max(
            min(after for _, after, _ in scanned.values()),
            newest - EVIDENCE_SCAN_ROWS,
        )
        # One fold for the whole batch: matching every topic against its own
        # lower-cased copy of the same payloads was O(topics x rows) work.
        rows = evidence_fold(evidence_rows(store, probes, after_seq=floor))
    for name in parked_topics:
        state = current[name]
        found: int | None = None
        if name in scanned:
            _, after, keywords = scanned[name]
            found = evidence_hit(rows, after_seq=after, keywords=keywords)
            advanced[name] = {"seq": float(newest), "at": float(moment)}
        if found is None:
            # A park is never permanent: after its kind period the topic is
            # allowed one fresh look (red-team r1).
            if state.parked_at and moment - state.parked_at >= reopen_interval(state.kind, window):
                opened = replace(
                    state,
                    status="open",
                    no_evidence_rounds=0,
                    scanned_seq=int(advanced[name]["seq"]),
                    updated_round=round_number,
                    parked_at=0.0,
                )
                _write_topic(store, opened, round_number=round_number, reason="periodic_reopen")
                current[name] = opened
            continue
        opened = replace(
            state,
            status="open",
            no_evidence_rounds=0,
            evidence_seq=max(found, state.evidence_seq),
            scanned_seq=int(advanced[name]["seq"]),
            updated_round=round_number,
            parked_at=0.0,
        )
        _write_topic(store, opened, round_number=round_number, reason="evidence_reopen")
        current[name] = opened
    return current, advanced


def apply_topic_updates(
    store: MindStore,
    updates: Sequence[Mapping[str, object]],
    topics: Mapping[str, Topic],
    *,
    round_number: int,
    now: float | None = None,
    agenda_topics: Collection[str] = (),
) -> dict[str, Topic]:
    """Apply the model's own close/park/open decisions.

    Bounded on every action, not just ``open`` (red-team r1): the model can
    only park/close a topic it already has, and an unknown name is one new
    topic at most, capped by ``MAX_TOPICS``. At the cap the least recently
    touched watch-list topic is evicted instead of growing the list -- one
    eviction per round, never an agenda item.
    """
    moment = time.time() if now is None else now
    protected = {_clean_topic(name) for name in agenda_topics}
    current = dict(topics)
    room_made = False
    for row in updates:
        topic = _clean_topic(row.get("topic"))
        action = row.get("action")
        if not topic or action not in {"open", "park", "close"}:
            continue
        if topic not in current:
            if action != "open" and topic not in protected:
                # park/close of a name the model was never shown is a no-op: it
                # must not mint a row, or the list could be grown by refusals
                # alone. CEO agenda names ARE shown, so they may be parked.
                continue
            active = [state for state in current.values() if state.status != "closed"]
            if len(active) >= MAX_TOPICS:
                if room_made:
                    continue
                victim = min(
                    (
                        state
                        for state in current.values()
                        if state.topic not in protected and state.status != "closed"
                    ),
                    key=lambda state: (state.updated_round, state.topic),
                    default=None,
                )
                if victim is None:
                    continue
                evicted = Topic(
                    topic=victim.topic,
                    status="closed",
                    no_evidence_rounds=0,
                    evidence_seq=victim.evidence_seq,
                    scanned_seq=victim.scanned_seq,
                    updated_round=round_number,
                    kind=victim.kind,
                    keywords=victim.keywords,
                    parked_at=0.0,
                )
                _write_topic(store, evicted, round_number=round_number, reason="evicted")
                current[victim.topic] = evicted
                room_made = True
        state = current.get(topic)
        status = {"open": "open", "park": "parked", "close": "closed"}[cast(str, action)]
        if state is not None and state.status == status:
            continue
        base = state or Topic(topic=topic)
        updated = Topic(
            topic=topic,
            status=status,
            no_evidence_rounds=0 if status == "open" else base.no_evidence_rounds,
            evidence_seq=base.evidence_seq,
            scanned_seq=base.scanned_seq,
            updated_round=round_number,
            kind=base.kind,
            keywords=base.keywords or topic_keywords(topic),
            parked_at=moment if status == "parked" else 0.0,
        )
        _write_topic(store, updated, round_number=round_number, reason="model_" + cast(str, action))
        current[topic] = updated
    return current


# --------------------------------------------------------------------------- #
# todos
# --------------------------------------------------------------------------- #


_TODO_READY: set[str] = set()


def ensure_todo_table(store: MindStore) -> None:
    """Create the small due-date table once per process.

    ``executescript`` implicitly commits and takes a write lock, so this must
    not run on every precheck: the table only changes when a plan round writes
    a todo (red-team r1). Repeat calls for the same database are a no-op.
    """
    key = str(store.path)
    if key in _TODO_READY:
        return
    with store.connection() as db:
        db.executescript(
            f"""
            CREATE TABLE IF NOT EXISTS {TODO_TABLE} (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at REAL NOT NULL,
                due_at REAL NOT NULL,
                trigger_text TEXT NOT NULL,
                topic TEXT,
                state TEXT NOT NULL DEFAULT 'open',
                done_at REAL
            );
            CREATE INDEX IF NOT EXISTS {TODO_TABLE}_due
                ON {TODO_TABLE}(state, due_at);
            """
        )
    _TODO_READY.add(key)


def add_todo(
    store: MindStore,
    *,
    trigger: str,
    due_at: float,
    topic: str | None = None,
    now: float | None = None,
) -> int:
    """Insert one due-dated intention and return its id."""
    moment = time.time() if now is None else now
    ensure_todo_table(store)
    with store.connection() as db:
        cursor = db.execute(
            f"INSERT INTO {TODO_TABLE}(created_at,due_at,trigger_text,topic,state) "
            "VALUES(?,?,?,?,'open')",
            (moment, float(due_at), " ".join(trigger.split())[:300], _clean_topic(topic or "")),
        )
        return int(cursor.lastrowid or 0)


def _due_todos_from_items(store: MindStore, moment: float, limit: int) -> list[Record] | None:
    """JARVIS_ITEMS_MODE active 时改读 items.db 的 todo；否则返回 None 走原 think_todo 路径。"""
    try:
        from mode_flags import active as _items_active

        if not _items_active("JARVIS_ITEMS_MODE"):
            return None
    except Exception:  # noqa: BLE001
        return None
    import zlib

    mind_path = Path(store.path)
    items_db = Path(mind_path).parent / "state" / "items" / "items.db"
    if not items_db.exists():
        return None
    import sqlite3

    with sqlite3.connect(items_db.as_uri() + "?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(
            "SELECT item_id,title,due_at,attrs_json FROM items "
            "WHERE type='todo' AND status IN ('active','waiting','blocked') "
            "AND due_at IS NOT NULL AND due_at<=? ORDER BY due_at LIMIT ?",
            (moment, int(limit)),
        ).fetchall()
    out: list[Record] = []
    for row in rows:
        try:
            attrs = json.loads(row["attrs_json"] or "{}")
        except Exception:  # noqa: BLE001
            attrs = {}
        legacy = attrs.get("legacy_id")
        ident = int(legacy) if isinstance(legacy, int) else (zlib.crc32(row["item_id"].encode()) & 0x7FFFFFFF)
        out.append({
            "id": ident,
            "due_at": float(row["due_at"]),
            "trigger": row["title"],
            "topic": attrs.get("topic"),
        })
    return out


def due_todos(
    store: MindStore,
    now: float | None = None,
    *,
    limit: int = 16,
    min_interval_s: float | None = None,
) -> list[Record]:
    """Open todos whose due date has passed; a missing table means none.

    Read-only on purpose: a due-date query runs on every precheck, and creating
    the table there meant a schema write per tick (red-team r1).

    ``min_interval_s`` enables the retry backoff: an overdue todo that a round
    already presented but did not finish is not due again until its backoff has
    elapsed. A todo stays open until the model names it, so without this the
    same overdue row would wake the model on every tick (red-team r3).
    """
    moment = time.time() if now is None else now
    items_view = _due_todos_from_items(store, moment, limit)
    if items_view is not None:
        return items_view
    try:
        with store.connection() as db:
            rows = db.execute(
                f"SELECT id,due_at,trigger_text,topic FROM {TODO_TABLE} "
                "WHERE state='open' AND due_at<=? ORDER BY due_at LIMIT ?",
                # Cooling rows are filtered below, so read a few extra
                # candidates instead of letting them hide a fresh one.
                (moment, int(limit) * 4 if min_interval_s is not None else int(limit)),
            ).fetchall()
    except sqlite3.Error:
        return []
    found = [
        {"id": int(row[0]), "due_at": float(row[1]), "trigger": row[2], "topic": row[3]}
        for row in rows
    ]
    if min_interval_s is not None and found:
        attempts = todo_attempts(store)
        kept: list[Record] = []
        for row in found:
            count, at = attempts.get(int(row["id"]), (0, 0.0))
            if count and at + todo_retry_delay(min_interval_s, count) > moment:
                continue
            kept.append(row)
        found = kept
    return found[: int(limit)]


def record_todo_attempt(
    store: MindStore,
    identities: Sequence[int],
    *,
    now: float | None = None,
    outcome: str = "open",
) -> None:
    """Remember that a round presented these todos without finishing them."""
    ids = sorted({int(identity) for identity in identities})
    if not ids:
        return
    moment = time.time() if now is None else now
    store.append(
        TODO_ATTEMPT_CATEGORY,
        {"ids": ids, "at": float(moment), "outcome": str(outcome)[:40]},
        source="think-plan",
    )


def todo_attempts(
    store: MindStore, *, limit: int = TODO_ATTEMPT_ROWS
) -> dict[int, tuple[int, float]]:
    """Per-todo ``(attempt_count, last_attempt_at)`` from the newest rows."""
    try:
        rows = store.entries(TODO_ATTEMPT_CATEGORY, int(limit))
    except sqlite3.Error:
        return {}
    seen: dict[int, tuple[int, float]] = {}
    for row in rows:
        payload = cast(Mapping[str, object], row.get("payload") or {})
        ids = payload.get("ids")
        at = payload.get("at")
        if not isinstance(ids, list) or isinstance(at, bool) or not isinstance(at, (int, float)):
            continue
        for identity in cast(list[object], ids):
            if isinstance(identity, bool) or not isinstance(identity, (int, float)):
                continue
            key = int(identity)
            count = seen.get(key, (0, 0.0))[0]
            seen[key] = (count + 1, float(at))
    return seen


def todo_retry_delay(min_interval_s: float, attempt: int) -> float:
    """Exponential retry gap for an overdue todo a round left open."""
    base = max(float(min_interval_s), 1.0)
    return min(TODO_RETRY_MAX_S, base * (2 ** max(0, min(int(attempt) - 1, 10))))


def next_todo_due(
    store: MindStore,
    now: float | None = None,
    *,
    min_interval_s: float | None = None,
) -> float | None:
    """Earliest instant an open todo can legitimately wake the daemon.

    With ``min_interval_s`` the overdue-but-cooling todos contribute their
    retry instant instead of their past due date: without that the scheduler
    would sleep past the backoff (their ``due_at`` is in the past and no longer
    a candidate), and the retry would wait for an unrelated agenda period.
    """
    moment = time.time() if now is None else now
    try:
        with store.connection() as db:
            row = db.execute(
                f"SELECT MIN(due_at) FROM {TODO_TABLE} WHERE state='open' AND due_at>?",
                (moment,),
            ).fetchone()
    except sqlite3.Error:
        return None
    candidates: list[float] = []
    if row and row[0] is not None:
        candidates.append(float(row[0]))
    if min_interval_s is not None:
        # Overdue-but-cooling todos are invisible to the query above (their
        # due_at is past); they contribute their retry instant instead.
        overdue: set[int] = set()
        try:
            with store.connection() as db:
                for probe in db.execute(
                    f"SELECT id FROM {TODO_TABLE} WHERE state='open' AND due_at<=?",
                    (moment,),
                ).fetchall():
                    overdue.add(int(probe[0]))
        except sqlite3.Error:
            overdue = set()
        attempts = todo_attempts(store) if overdue else {}
        for identity, (count, at) in attempts.items():
            if identity not in overdue:
                continue
            retry = at + todo_retry_delay(min_interval_s, count)
            if retry > moment:
                candidates.append(retry)
    return min(candidates) if candidates else None


def mark_todo_done(store: MindStore, identities: Sequence[int], now: float | None = None) -> None:
    if not identities:
        return
    moment = time.time() if now is None else now
    ensure_todo_table(store)
    with store.connection() as db:
        db.executemany(
            f"UPDATE {TODO_TABLE} SET state='done', done_at=? WHERE id=? AND state='open'",
            [(moment, int(identity)) for identity in identities],
        )


# --------------------------------------------------------------------------- #
# CEO hand-off
# --------------------------------------------------------------------------- #


def _read_only(path: Path) -> sqlite3.Connection | None:
    if not path.exists():
        return None
    try:
        return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error:
        return None


def _seq_floor(db: sqlite3.Connection, cutoff_iso: str) -> int:
    """Smallest seq whose row is at/after ``cutoff_iso``.

    The ledger is append-only and stamps ``created_at`` with the wall clock, so
    seq and time agree; a binary search on the primary key turns a
    ``created_at >= ?`` filter (no index -- a full scan of a 1 GB category) into
    a ``seq >= ?`` range that the existing ``entries(category,seq)`` /
    ``entries_thought_v1`` indexes can serve. Callers still keep the exact
    ``created_at`` predicate as a filter, so a clock jump cannot change counts.
    """
    row = db.execute("SELECT COALESCE(MAX(seq),0) FROM entries").fetchone()
    high = int(row[0] or 0)
    floor = 0
    low = 1
    while low <= high:
        mid = (low + high) // 2
        probe = db.execute(
            "SELECT created_at FROM entries WHERE seq<=? ORDER BY seq DESC LIMIT 1", (mid,)
        ).fetchone()
        if probe is None:
            low = mid + 1
        elif str(probe[0]) >= cutoff_iso:
            floor = mid
            high = mid - 1
        else:
            low = mid + 1
    return floor


def summary_for_ceo(root: Path | str, hours: float = 24, *, now: float | None = None) -> Record:
    """What the CEO needs to rewrite the agenda: counts, actions, spend.

    Read-only. Windows are on the ledger's UTC ISO ``created_at``, applied on
    top of a seq floor so no query scans a whole category. A missing database
    yields zeros rather than an exception; the CEO review must be able to run
    before the first plan round exists.
    """
    moment = time.time() if now is None else now
    cutoff = datetime.fromtimestamp(moment - float(hours) * 3600, UTC).isoformat()
    base = Path(root)
    summary: Record = {
        "window_hours": float(hours),
        "rounds": 0,
        "skipped": 0,
        "actions": {
            "k0_requests": 0,
            "k0_accepted": 0,
            "todos": 0,
            "closed_topics": 0,
            "total": 0,
        },
        "plan_without_action": 0,
        "topics": {},
        "spend": None,
        "policy": {
            "min_interval_s": DEFAULT_MIN_INTERVAL_S,
            "max_interval_s": DEFAULT_MAX_INTERVAL_S,
            "agenda": [],
            "reason": "",
        },
        "generated_at": datetime.fromtimestamp(moment, UTC).isoformat(),
    }
    policy = load_policy(base, now=moment)
    summary["policy"] = {
        "min_interval_s": policy.min_interval_s,
        "max_interval_s": policy.max_interval_s,
        "agenda": [item.topic for item in policy.agenda],
        "reason": policy.reason,
    }
    db = _read_only(base / "mind.db")
    if db is not None:
        try:
            floor = _seq_floor(db, cutoff)
            summary["rounds"] = int(
                db.execute(ROUNDS_WINDOW_SQL, (floor, cutoff)).fetchone()[0]
            )
            # Skipped ticks are aggregated rows (one per window, with its own count).
            summary["skipped"] = int(
                db.execute(
                    "SELECT COALESCE(SUM(COALESCE(json_extract(payload,'$.count'),1)),0) "
                    "FROM entries WHERE category=? AND seq>=? AND created_at>=?",
                    (SKIP_CATEGORY, floor, cutoff),
                ).fetchone()[0]
            )
            k0 = int(
                db.execute(
                    "SELECT count(*) FROM entries WHERE category='k0_intent' "
                    "AND seq>=? AND created_at>=?",
                    (floor, cutoff),
                ).fetchone()[0]
            )
            k0_accepted = int(
                db.execute(
                    "SELECT count(*) FROM entries WHERE category='k0_intent' "
                    "AND seq>=? AND created_at>=? "
                    "AND json_extract(payload,'$.type')='k0_submitted'",
                    (floor, cutoff),
                ).fetchone()[0]
            )
            closed = int(
                db.execute(
                    "SELECT count(*) FROM entries WHERE category=? AND seq>=? AND created_at>=? "
                    "AND json_extract(payload,'$.status')='closed'",
                    (TOPIC_CATEGORY, floor, cutoff),
                ).fetchone()[0]
            )
            topics: dict[str, int] = {}
            parked: dict[str, int] = {}
            for (body,) in db.execute(
                "SELECT payload FROM entries WHERE category=? AND seq>=? AND created_at>=?",
                (ROUND_CATEGORY, floor, cutoff),
            ):
                try:
                    payload = json.loads(body)
                except (TypeError, ValueError):
                    continue
                for raw_topic in payload.get("topics") or []:
                    name = _clean_topic(raw_topic)
                    if name:
                        topics[name] = topics.get(name, 0) + 1
            for (body,) in db.execute(
                "SELECT payload FROM entries WHERE category=? AND seq>=? AND created_at>=? "
                "AND json_extract(payload,'$.status')='parked'",
                (TOPIC_CATEGORY, floor, cutoff),
            ):
                try:
                    name = _clean_topic(json.loads(body).get("topic"))
                except (TypeError, ValueError):
                    continue
                if name:
                    parked[name] = parked.get(name, 0) + 1
            summary["topics"] = {
                name: {"rounds": count, "parked": parked.get(name, 0)}
                for name, count in sorted(topics.items(), key=lambda row: -row[1])
            }
            summary["actions"]["k0_requests"] = k0
            summary["actions"]["k0_accepted"] = k0_accepted
            summary["actions"]["closed_topics"] = closed
            summary["plan_without_action"] = int(
                db.execute(
                    "SELECT count(*) FROM entries WHERE category=? AND seq>=? AND created_at>=?",
                    (PLAN_NO_ACTION_CATEGORY, floor, cutoff),
                ).fetchone()[0]
            )
            todos: int | None = None
            try:
                todos = int(
                    db.execute(
                        f"SELECT count(*) FROM {TODO_TABLE} WHERE created_at>=?",
                        (moment - float(hours) * 3600,),
                    ).fetchone()[0]
                )
            except sqlite3.Error:
                todos = None  # table absent until the first plan round
            summary["actions"]["todos"] = todos
        except sqlite3.Error:
            pass
        finally:
            db.close()
    if summary["actions"]["todos"] is None:
        summary["actions"]["todos"] = 0
    summary["actions"]["total"] = (
        int(summary["actions"]["k0_requests"])
        + int(summary["actions"]["todos"])
        + int(summary["actions"]["closed_topics"])
    )
    try:
        import cost_ledger

        ledger = cost_ledger.current_ledger(base, now=datetime.fromtimestamp(moment, UTC))
        summary["spend"] = {
            "currency": "CNY",
            "today_total": round(ledger.total_cny, 6),
            "think_today": round(float(ledger.by_purpose.get("think", 0.0)), 6),
            "by_purpose": {k: round(v, 6) for k, v in ledger.by_purpose.items()},
            "note": "Beijing calendar day, not the rolling window",
        }
    except Exception:  # noqa: BLE001 - cost data is advisory for the CEO
        summary["spend"] = None
    return summary


def agenda_last_run(store: MindStore, *, limit: int = 2000) -> dict[str, float]:
    """Most recent round timestamp that presented each agenda topic."""
    runs: dict[str, float] = {}
    with store.connection() as db:
        rows = store.read(
            db,
            "SELECT created_at,payload FROM entries WHERE category=? ORDER BY seq DESC LIMIT ?",
            (AGENDA_RUN_CATEGORY, int(limit)),
            point="think_plan_agenda_runs",
        )
    for created_at, body in reversed(rows):
        try:
            payload = json.loads(body)
        except (TypeError, ValueError):
            continue
        stamp = epoch_seconds(created_at)
        if stamp is None:
            continue
        for topic in payload.get("topics") or []:
            name = _clean_topic(topic)
            if name:
                runs[name] = max(runs.get(name, 0.0), stamp)
    return runs


def record_agenda_run(store: MindStore, topics: Sequence[str], *, round_number: int) -> None:
    rows = [_clean_topic(topic) for topic in topics]
    rows = [topic for topic in rows if topic]
    if not rows:
        return
    store.append(
        AGENDA_RUN_CATEGORY,
        {"round": int(round_number), "topics": rows[:MAX_AGENDA_ITEMS]},
        source="think-plan",
    )


def self_evaluate() -> dict[str, object]:
    """Static self-description for integration_registry; not runtime proof."""
    return {
        "module": "think_plan",
        "domain": "CEO-scheduled think rhythm: policy window, agenda, watch list, todos, CEO summary",
        "current_version": (
            "Reads the think section of <data-root>/company/policy.json (default 60s..7200s, "
            "four default agenda items scheduled by kind period -- security 6h, evolution 12h, "
            "never auto-parked), derives a watch list from mind.db (think_topic: keyword evidence, "
            "auto-park after 3 evidence-free rounds, reopen on evidence or on the kind period, "
            "capped at MAX_TOPICS), stores plan-thought todos in mind.db.think_todo and gives the "
            "CEO a read-only summary_for_ceo() window (rounds, aggregated skips, k0 requested vs "
            "accepted, todos, closed topics, per-topic rounds, today's spend). Off by default."
        ),
        "known_limitations": [
            "CEO 复盘只是接口 summary_for_ceo(root, hours)；真正定期调用 CEO 改写 policy.json 的调度器不在本模块。",
            "company_policy 模块由别的分支实现；这里只读 policy.json 的 think 段，不写它。",
            "关注清单的“新证据”是类别白名单 + 关键词子串匹配（上限 EVIDENCE_SCAN_ROWS 行），不是语义判定。",
            "议程项不因无证据搁置，但模型仍可 close 它（只影响关注清单）；CEO 用 until 或改文件来真正取消。",
            "只在离线夹具与分支测试里验证过；生产 on 模式的真实节律与花费未观测。",
        ],
        "improvement_directions": [
            "接入 CEO 定期复盘（读 summary_for_ceo、改 policy.json），并记录日程变更的历史。",
            "用真实事件流校准“三轮无证据”阈值和证据扫描窗口，别把真实更新误判成无证据。",
            "按话题记录 K0 动作的实际产出（不只是请求数），让复盘看结果而不是看动作。",
        ],
        "last_evaluated_at": datetime.now(UTC).isoformat(),
    }
