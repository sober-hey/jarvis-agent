"""Self-determined thinking cadence.

Sir 2026-10-30: "定时思考，这个定时也不是死规矩，而是根据 jarvis 的发展自行定时
思考". The model names the next interval itself (``next_think``); this module only
holds the two hard rails (10 minutes .. 12 hours), the initial 30 minutes, the
state file that survives a restart, and the closed list of things allowed to
wake him early.

Nothing here decides *when* to think. Facts go into the round prompt, the
decision comes back in the reply, and the ledger keeps both. A missing or
malformed field never voids a round: the current interval stands and the
receipt says why.

Modes (``JARVIS_THINK_SCHEDULE``): ``off`` (default, byte-identical behaviour),
``shadow`` (record what the next interval *would* be, change nothing), ``on``.
"""

from __future__ import annotations

import json
import math
import os
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Mapping, cast

# Alert-category rows close the wake list only from writers already defined in
# this repo. The pairs come from ``mind_sources``, which imports nothing: the
# identities are shared with the writers, and importing this module neither
# pulls in ``health_alert``/``cost_ledger`` nor disturbs the default `off` mode
# (red-team rts1 #3, rts2 medium, rts3 medium).
from mind_sources import TRUSTED_ALERT_PRODUCERS

MODE_ENV = "JARVIS_THINK_SCHEDULE"
DEFAULT_MODE = "off"
STATE_FILENAME = "think_schedule.json"
# The only two rails. Everything between them is JARVIS's call.
MIN_MINUTES = 10.0
MAX_MINUTES = 720.0
INITIAL_MINUTES = 30.0
# A scheduled wait is not a fault until the round is later than its own due
# time by a full model budget. Mirrors jarvis_daemon.MODEL_BUDGET_SECONDS.
ROUND_GRACE_SECONDS = 2100.0
# Early wake is a bounded exception, not a second scheduler. The gap is global
# (no machine-gun wakes); the hourly quota is *per reason*, so an exhausted
# alert budget can never silence Sir or an execution fault (red-team rts1 #1/#3).
WAKE_MIN_GAP_SECONDS = 60.0
WAKE_MAX_PER_HOUR = 6
# Wake scanning pages forward from the cursor through the ledger's own keyset
# batches. Nothing before the per-scan budget is ever skipped -- the tail simply
# waits for the next scan -- so a burst of ordinary rows cannot bury an alert
# (red-team rts1 #2).
SCAN_BATCH_ROWS = 256
SCAN_MAX_ROWS = 2000
# (TRUSTED_ALERT_PRODUCERS is imported at the top, from the dependency-free
# mind_sources module the writers also import.)
# Restored state is trusted only inside this window: a due time far in the past
# or beyond one full interval from now is a corrupt/tampered file, not a plan.
STATE_PAST_GRACE_SECONDS = MAX_MINUTES * 60.0 + ROUND_GRACE_SECONDS
# A wake record is only ever written at `now`. Anything stamped further ahead
# than this came from a clock rollback or an edited file, never from an honest
# run, and must not be read as "he was woken a moment ago" (rts2 high2).
STATE_FUTURE_TOLERANCE_SECONDS = 5.0
# The hourly quota window; also the longest an honest pending wake may be parked.
WAKE_QUOTA_SECONDS = 3600.0
FACTS_BYTE_LIMIT = 300
REASON_LIMIT = 80

MODES = ("off", "shadow", "on")

# The only skip reasons think() writes that mean "deliberately did not ask the
# model this round": the daily cost cap and the token budget. Everything else
# think() can return early for (a queued chat turn, a pending socket message, a
# sense retry waiting, an exception) is not a plan and must keep the round
# counted as owed (red-team rts3 medium).
PAUSE_SKIP_REASONS = frozenset({"cost_cap", "budget"})

# Rounds that returned early because another lane owned the moment: a queued
# chat turn, a dialogue turn in flight, a sense retry still waiting. None of
# them is a plan (nobody decided to rest) and none is a fault (the round never
# failed) -- the round simply was not taken. Treated as a *yield*: retried on a
# short floor, and not counted as overdue while the lane stays busy, or one long
# dialogue would look like a stall alarm and get the daemon restarted mid-turn
# (red-team rts4 medium). A yield is not a licence for silence, so the chain is
# bounded: past YIELD_MAX_SECONDS the owed round is put back where the chain
# began and the alarm is real again. That bound must stay larger than
# ROUND_GRACE_SECONDS, or restoring the old owed time would still be inside the
# grace window and the expiry would alarm nowhere.
YIELD_SKIP_REASONS = frozenset({"chat_queued", "dialogue_busy", "sense_retry_waiting"})
YIELD_RETRY_SECONDS = 60.0
YIELD_MAX_SECONDS = 3600.0


def resolve_mode(environ: Mapping[str, str] | None = None) -> tuple[str, str | None]:
    """Return (mode, problem). Unknown values are off, never a guess."""
    raw = str((environ if environ is not None else os.environ).get(MODE_ENV, "")).strip()
    if not raw:
        return DEFAULT_MODE, None
    folded = raw.casefold()
    if folded in MODES:
        return folded, None
    return "off", "invalid_mode"


@dataclass
class ThinkState:
    """Durable scheduling state. Money-free; safe to inspect and delete."""

    interval_seconds: float = INITIAL_MINUTES * 60.0
    next_due: float = 0.0
    # Planned time of the round currently owed. Unlike next_due it is NOT moved
    # by a failed attempt, so overdue keeps growing while rounds keep failing
    # (red-team rts1 #4).
    expected_due: float = 0.0
    # Wall time of the last round that actually produced a model response.
    last_success: float = 0.0
    decision: dict[str, Any] | None = None
    last_wake: dict[str, Any] | None = None
    # [{"at": float, "reason": str}] -- one entry per accepted wake.
    wakes: list[dict[str, Any]] = field(default_factory=list)
    # A wake the limiter refused, keyed by reason: {"alert": {...},
    # "sir_message": {...}}. One slot per reason is the point -- a later alert
    # must not overwrite a parked Sir message (and vice versa), which used to
    # postpone the other reason by up to the whole hourly quota (red-team rts3
    # high). Each slot keeps its own `retry_at` (the earliest time the limiter
    # could free that reason) and `reported` (the suppression is already in the
    # ledger, so a parked item is recorded once, not on every scan).
    pending_wakes: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Why the last round deliberately asked nothing of the model (cost cap /
    # token budget). A planned pause is not a failed round, so it is carried
    # here and reported instead of surfacing as cognition_overdue (rts2 medium).
    paused_reason: str | None = None
    paused_at: float = 0.0
    # A run of rounds skipped because another lane was busy (dialogue/chat/
    # sense retry). `yield_since` is when the run began, `yield_owed` the owed
    # time it displaced (restored when the run outlives YIELD_MAX_SECONDS), and
    # `yield_reason` the last lane that asked for the wait.
    yield_reason: str | None = None
    yield_since: float = 0.0
    yield_owed: float = 0.0
    cursor: int = 0
    updated_at: float = 0.0

    def to_json(self) -> dict[str, Any]:
        return {
            "version": 3,
            "interval_seconds": round(float(self.interval_seconds), 3),
            "next_due": round(float(self.next_due), 3),
            "expected_due": round(float(self.expected_due), 3),
            "last_success": round(float(self.last_success), 3),
            "decision": self.decision,
            "last_wake": self.last_wake,
            "wakes": [
                {"at": round(float(w.get("at") or 0.0), 3), "reason": str(w.get("reason") or "")}
                for w in self.wakes
                if isinstance(w, dict)
            ],
            "pending_wakes": {
                str(reason): _pending_to_json(entry)
                for reason, entry in self.pending_wakes.items()
                if isinstance(entry, dict)
            },
            "paused_reason": self.paused_reason,
            "paused_at": round(float(self.paused_at), 3),
            "yield_reason": self.yield_reason,
            "yield_since": round(self.yield_since, 3),
            "yield_owed": round(self.yield_owed, 3),
            "cursor": int(self.cursor),
            "updated_at": round(float(self.updated_at), 3),
        }


def _number(value: object) -> float | None:
    """Finite float, or None. Never raises: a bad field is not a bad round.

    ``float(10**400)`` raises OverflowError; model replies can carry such
    integers and json.loads accepts them (red-team rts1 medium).
    """
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError, TypeError):
        return None
    return number if math.isfinite(number) else None


def _wake_entries(raw: object) -> list[dict[str, Any]]:
    """v1 stored bare floats; v2 stores {at, reason}. Read both."""
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if isinstance(item, dict):
            entry = cast(dict[str, Any], item)
            at = _number(entry.get("at"))
            if at is not None:
                out.append({"at": at, "reason": str(entry.get("reason") or "")})
            continue
        at = _number(item)
        if at is not None:
            out.append({"at": at, "reason": ""})
    return out


def _pending_to_json(entry: Mapping[str, Any]) -> dict[str, Any]:
    """One parked wake, written the way state_from_json reads it back."""
    parked: dict[str, Any] = {
        "at": round(float(_number(entry.get("at")) or 0.0), 3),
        "seq": int(_number(entry.get("seq")) or 0),
        "reported": bool(entry.get("reported")),
    }
    retry = _number(entry.get("retry_at"))
    if retry is not None:
        parked["retry_at"] = round(retry, 3)
    return parked


def _pending_entry(reason: str, entry: Mapping[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """(reason, slot) for one parked wake; raises on a malformed seq."""
    reason = reason.strip()
    if not reason:
        return None
    seq_raw = entry.get("seq")
    seq = 0.0 if seq_raw is None else _number(seq_raw)
    if seq is None or seq < 0 or seq != int(seq):
        raise ValueError("pending_wakes seq")
    parked: dict[str, Any] = {
        "at": _number(entry.get("at")) or 0.0,
        "seq": int(seq),
        "reported": bool(entry.get("reported")),
    }
    retry = _number(entry.get("retry_at"))
    if retry is not None:
        parked["retry_at"] = retry
    return reason, parked


def _pending_wakes(raw: object) -> dict[str, dict[str, Any]]:
    """v3 stores one slot per reason; v2 stored a single ``pending_wake``.

    A v2 file is migrated on read, not rejected: upgrading the daemon must not
    cost Sir the wake that was already parked when it stopped (rts3 high).
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("pending_wakes must be an object")
    slots = cast(dict[str, Any], raw)
    if "reason" in slots:
        # v2 single slot: {"reason": ..., "at": ..., "seq": ...}
        single = _pending_entry(str(slots.get("reason") or ""), slots)
        return {} if single is None else {single[0]: single[1]}
    out: dict[str, dict[str, Any]] = {}
    for reason, entry in slots.items():
        if not isinstance(entry, dict):
            raise ValueError("pending_wakes entry must be an object")
        item = _pending_entry(str(reason), cast(dict[str, Any], entry))
        if item is not None:
            out[item[0]] = item[1]
    return out


def state_from_json(raw: object) -> ThinkState:
    """Strict reader; anything unexpected raises and the caller defaults."""
    if not isinstance(raw, dict):
        raise ValueError("state must be an object")
    raw = cast(dict[str, Any], raw)
    interval = _number(raw.get("interval_seconds"))
    if interval is None or not MIN_MINUTES * 60 <= interval <= MAX_MINUTES * 60:
        raise ValueError("interval out of rails")
    due = _number(raw.get("next_due"))
    if due is None:
        raise ValueError("next_due")
    if due < 0:
        raise ValueError("next_due before the epoch")
    expected = _number(raw.get("expected_due")) or 0.0
    if expected < 0:
        raise ValueError("expected_due before the epoch")
    last_success = _number(raw.get("last_success")) or 0.0
    if last_success < 0:
        raise ValueError("last_success before the epoch")
    cursor_raw = raw.get("cursor")
    cursor = _number(cursor_raw) if cursor_raw is not None else 0.0
    if cursor is None or cursor < 0 or cursor != int(cursor):
        raise ValueError("cursor")
    decision = raw.get("decision")
    last_wake = raw.get("last_wake")
    # v3 key first; a v2 file still carries the single `pending_wake` slot.
    pending_raw = raw.get("pending_wakes")
    if pending_raw is None:
        pending_raw = raw.get("pending_wake")
    pending_state = _pending_wakes(pending_raw)
    paused_at = _number(raw.get("paused_at")) or 0.0
    if paused_at < 0:
        raise ValueError("paused_at before the epoch")
    paused_raw = raw.get("paused_reason")
    yield_since = _number(raw.get("yield_since")) or 0.0
    if yield_since < 0:
        raise ValueError("yield_since before the epoch")
    yield_owed = _number(raw.get("yield_owed")) or 0.0
    if yield_owed < 0:
        raise ValueError("yield_owed before the epoch")
    if yield_owed and yield_since and yield_owed > yield_since + STATE_PAST_GRACE_SECONDS:
        raise ValueError("yield_owed beyond the chain")
    if yield_since and not yield_owed:
        # Every chain start records both; an owed time of zero with a live
        # chain would silently excuse the round for ever (rts5).
        raise ValueError("yield chain without owed time")
    yield_reason_raw = raw.get("yield_reason")
    return ThinkState(
        interval_seconds=interval,
        next_due=due,
        expected_due=expected,
        last_success=last_success,
        decision=decision if isinstance(decision, dict) else None,
        last_wake=last_wake if isinstance(last_wake, dict) else None,
        wakes=_wake_entries(raw.get("wakes")),
        pending_wakes=pending_state,
        paused_reason=(
            str(paused_raw)[:REASON_LIMIT] if isinstance(paused_raw, str) and paused_raw else None
        ),
        paused_at=paused_at,
        yield_reason=(
            str(yield_reason_raw)[:REASON_LIMIT]
            if isinstance(yield_reason_raw, str) and yield_reason_raw
            else None
        ),
        yield_since=yield_since,
        yield_owed=yield_owed,
        cursor=int(cursor),
        updated_at=_number(raw.get("updated_at")) or 0.0,
    )


def state_path(root: Path) -> Path:
    return Path(root) / STATE_FILENAME


def load_state(root: Path) -> tuple[ThinkState, str | None]:
    """(state, problem). A corrupt/missing file falls back to the default."""
    path = state_path(root)
    if not path.exists():
        return ThinkState(), None
    try:
        return state_from_json(json.loads(path.read_text(encoding="utf-8"))), None
    except (OSError, ValueError, TypeError):
        return ThinkState(), "corrupt_state"


def save_state(root: Path, state: ThinkState) -> None:
    """Atomic, owner-only. A half-written file must never become the schedule."""
    path = state_path(root)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(state.to_json(), ensure_ascii=False), encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def clamp_minutes(minutes: float) -> tuple[float, bool]:
    """Apply the two rails; (effective, clamped)."""
    if minutes < MIN_MINUTES:
        return MIN_MINUTES, True
    if minutes > MAX_MINUTES:
        return MAX_MINUTES, True
    return minutes, False


def _document(text: object) -> dict[str, Any] | None:
    """Loose parse: whole reply, then the outermost braces. Never raises."""
    if not isinstance(text, str) or not text.strip():
        return None
    candidates = [text]
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        candidates.append(text[start : end + 1])
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except (ValueError, TypeError):
            continue
        if isinstance(value, dict):
            return value
    return None


def parse_decision(text: object) -> tuple[float | None, str, str]:
    """(minutes, reason, status); status is ok|missing|invalid|unparsable.

    Lenient on purpose: ``{"next_think": {"minutes": 90, "reason": "..."}}``,
    a bare number, or a numeric string all work. Anything else is "invalid"
    and the caller keeps the current interval -- a bad field never voids a
    round that produced real thoughts.
    """
    document = _document(text)
    if document is None:
        return None, "", "unparsable"
    if "next_think" not in document:
        return None, "", "missing"
    value = document["next_think"]
    reason = ""
    if isinstance(value, dict):
        reason = str(value.get("reason") or "")[:REASON_LIMIT]
        raw_minutes: object = value.get("minutes")
    else:
        raw_minutes = value
    if isinstance(raw_minutes, str) and raw_minutes.strip():
        try:
            raw_minutes = float(raw_minutes.strip())
        except ValueError:
            return None, reason, "invalid"
    minutes = _number(raw_minutes)
    if minutes is None or minutes <= 0:
        return None, reason, "invalid"
    return minutes, reason, "ok"


def _success_state(payload: Mapping[str, Any]) -> bool:
    import mind_governance

    state = str(payload.get("state") or "").strip().casefold()
    return bool(state) and (
        state in mind_governance.ACTION_SUCCESS_STATES or state == "succeeded"
    )


def wake_reason_for(row: Mapping[str, Any]) -> str | None:
    """One ledger row -> early-wake reason, or None for "wait for the round".

    Reuses mind_governance._origin_of (the senses-waste vocabulary) instead of
    inventing a second category table. An *alert* additionally has to come from
    a writer defined in this repo (TRUSTED_ALERT_PRODUCERS): a sensing channel
    that merely labels its payload ``kind=alert`` -- or a thought reply that
    emits a critical ``outreach_intent`` -- cannot pull a round in on its own.
    Unknown shapes fail closed to None.
    """
    import mind_governance

    category = str(row.get("category") or "")
    source = str(row.get("source") or "")
    payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
    origin = mind_governance._origin_of(category, source, payload)  # noqa: SLF001
    if origin == "alert":
        trusted = (category.casefold(), source.casefold()) in TRUSTED_ALERT_PRODUCERS
        return "alert" if trusted else None
    if origin in {"k0_fault", "k0_alert"}:
        return "execution_fault"
    if origin == "sir_message":
        return "sir_message"
    if category == "k0_result" and _success_state(payload):
        return "task_result"
    if category == "delegation_result":
        return "task_result"
    return None


_WAKE_PRIORITY = {"alert": 4, "execution_fault": 3, "sir_message": 2, "task_result": 1}


class ThinkSchedule:
    """State, wake gate and receipts for one daemon process."""

    def __init__(
        self,
        root: Path,
        *,
        clock: Callable[[], float] = time.time,
        log: Callable[..., None] | None = None,
        store: Callable[[], Any] | None = None,
        environ: Mapping[str, str] | None = None,
        seed_due: Callable[[float], float] | None = None,
    ) -> None:
        self.root = Path(root)
        # 没有状态文件时的初始时点、以及模型本轮没给 next_think 时的默认时点
        # （Sir 2026-11-27：默认每天 12:00 / 24:00，但这不是硬限制 —— 模型每轮
        # 仍可在 MIN_MINUTES..MAX_MINUTES 之间自选）。
        self.seed_due = seed_due
        self.clock = clock
        self.log: Callable[..., None] = log if log is not None else (lambda *args, **kwargs: None)
        self._store = store or (lambda: None)
        self.mode, self.mode_problem = resolve_mode(environ)
        # `off` must not touch the data root at all: no read, no parse, no
        # dependency on the file's size/type/permissions (red-team rts1 medium).
        # The mode is decided from the environment before any state exists.
        if self.mode in {"on", "shadow"}:
            self.state, self.load_problem = load_state(self.root)
        else:
            self.state, self.load_problem = ThinkState(), None
        self.started = False
        self.would_be_due = 0.0
        # Set when the ledger tail could not be read at start time; the cursor
        # is then checked by the first scan that can read it instead of being
        # trusted unverified (red-team rts2 medium).
        self._cursor_unverified = False

    # -- lifecycle -----------------------------------------------------
    @property
    def enabled(self) -> bool:
        return self.mode in {"on", "shadow"}

    @property
    def active(self) -> bool:
        return self.mode == "on"

    @property
    def retry_seconds(self) -> float:
        """How soon a refused wake may be retried (never the full interval)."""
        return WAKE_MIN_GAP_SECONDS

    def _ledger_tail(self) -> int | None:
        store = self._store()
        if store is None:
            return None
        try:
            return int(store.latest_seq(None))
        except Exception as exc:  # noqa: BLE001 - unknown tail, not a verdict
            self.log("think_schedule_tail_error", error_type=type(exc).__name__)
            return None

    def _restore_is_sane(self, now: float) -> str | None:
        """Reject a restored state that no honest run could have written.

        A finite JSON number is not evidence of a sane plan: ``next_due=1e20``
        stops thinking for good and ``cursor=1e18`` skips every future wake
        while ``status()`` still reports nothing overdue (red-team rts1 #5).
        """
        state = self.state
        if state.next_due > now + MAX_MINUTES * 60.0 + ROUND_GRACE_SECONDS:
            return "next_due_too_far"
        if state.next_due and state.next_due < now - STATE_PAST_GRACE_SECONDS:
            return "next_due_too_old"
        if state.expected_due > now + MAX_MINUTES * 60.0 + ROUND_GRACE_SECONDS:
            return "expected_due_too_far"
        if state.expected_due and state.expected_due < now - STATE_PAST_GRACE_SECONDS:
            return "expected_due_too_old"
        for name in ("yield_since", "yield_owed"):
            if getattr(state, name) > now + STATE_FUTURE_TOLERANCE_SECONDS:
                return f"{name}_in_the_future"
        tail = self._ledger_tail()
        if tail is None:
            # Not a verdict yet: the ledger cannot answer, so the cursor is
            # judged by the first scan that can read it (red-team rts2 medium).
            self._cursor_unverified = True
            return None
        if state.cursor > tail:
            return "cursor_beyond_ledger"
        return None

    def _drop_impossible_wakes(self, now: float, tail: int | None) -> list[str]:
        """Forget wake records no honest run could have written.

        ``last_wake`` and ``wakes`` are only ever stamped at ``now``. A record
        in the future means the clock was rolled back (or the file edited);
        read as "he was just woken" it refuses every early wake -- including
        Sir's -- for good (red-team rts2 high2). The same applies to a pending
        wake whose stamps are impossible: the wake itself is still owed, so it
        is moved to "retry now" instead of being trusted or dropped.
        """
        horizon = now + STATE_FUTURE_TOLERANCE_SECONDS
        dropped: list[str] = []
        last = self.state.last_wake
        if last is not None:
            at = _number(last.get("at"))
            if at is None or at > horizon:
                self.state.last_wake = None
                dropped.append("last_wake")
        kept: list[dict[str, Any]] = []
        for wake in self.state.wakes:
            at = _number(wake.get("at"))
            if at is None or at > horizon:
                dropped.append("wakes")
                continue
            kept.append(wake)
        self.state.wakes = kept
        kept_pending: dict[str, dict[str, Any]] = {}
        for reason, pending in self.state.pending_wakes.items():
            if reason not in _WAKE_PRIORITY:
                # A reason this code cannot rank is not a wake it can retry.
                dropped.append("pending_wakes.reason")
                continue
            at = _number(pending.get("at"))
            if at is None or at > horizon:
                pending["at"] = now
                at = now
                dropped.append("pending_wake.at")
            retry = _number(pending.get("retry_at"))
            # A file without `retry_at` is old, not wrong (see
            # _pending_is_due): the limiter judges it, so it is not an error.
            if retry is not None and retry > now + WAKE_QUOTA_SECONDS:
                pending["retry_at"] = at
                dropped.append("pending_wake.retry_at")
            seq = _number(pending.get("seq"))
            if seq is None or seq < 0 or (tail is not None and seq > tail):
                pending["seq"] = 0 if tail is None else max(0, tail)
                dropped.append("pending_wake.seq")
            kept_pending[reason] = pending
        self.state.pending_wakes = kept_pending
        return dropped

    def start(self, now: float) -> float | None:
        """First tick of this process. Returns the due time in ``on`` mode.

        A persisted due time wins over "restart means think now": a restart is
        not new evidence, so it must not buy an extra round.
        """
        if self.started:
            return self.state.next_due if self.active else None
        self.started = True
        if self.mode_problem:
            self.log("think_schedule_mode_invalid", value=os.environ.get(MODE_ENV, ""))
        if self.load_problem:
            # Defaults plus an alarm; the next round re-establishes a baseline.
            self.log("think_schedule_state_corrupt", fallback_seconds=self.state.interval_seconds)
        if not self.enabled:
            return None
        if not self.load_problem:
            problem = self._restore_is_sane(now)
            if problem is not None:
                # Fall back to defaults and say so: a restored plan we cannot
                # trust must not silence thinking or the wake cursor.
                self.state = ThinkState()
                self.load_problem = problem
                self.log("think_schedule_state_invalid", problem=problem)
            else:
                dropped = self._drop_impossible_wakes(now, self._ledger_tail())
                if dropped:
                    # A rolled-back clock leaves wake records in the future;
                    # dropping them is what keeps early wakes possible
                    # (rts2 high2). The plan itself is kept.
                    self.log(
                        "think_schedule_state_invalid",
                        problem="wake_record_from_the_future",
                        fields=sorted(set(dropped)),
                    )
                    self._save(now)
        expected_filled_with_now = False
        if self.state.expected_due <= 0:
            expected_filled_with_now = self.state.next_due <= 0
            self.state.expected_due = self.state.next_due if self.state.next_due > 0 else now
        if self.state.next_due <= 0:
            self.state.next_due = self.seed_due(now) if self.seed_due is not None else now
            if expected_filled_with_now and self.seed_due is not None:
                # First start: expected_due was only a stand-in for "now"; the
                # plan this run just seeded is the round actually owed. Without
                # this, one call leaves expected_due=start time and
                # next_due=the seeded window, so status() reports the new plan
                # as overdue and the daemon heartbeat turns degraded.
                self.state.expected_due = self.state.next_due
            self._save(now)
        if self.state.cursor <= 0:
            # First start: history was already there before this process, and a
            # restart is not new evidence. Replaying it would fire alerts that
            # were handled days ago (red-team rts1 medium).
            tail = self._ledger_tail()
            if tail:
                self.state.cursor = tail
                self._save(now)
        self.log(
            "think_schedule_started",
            mode=self.mode,
            interval_seconds=self.state.interval_seconds,
            due_in=round(self.state.next_due - now, 1),
            recovered_due=self.state.next_due > now,
            cursor=self.state.cursor,
        )
        return self.state.next_due if self.active else None

    def _save(self, now: float) -> None:
        self.state.updated_at = now
        try:
            save_state(self.root, self.state)
        except OSError as exc:
            self.log("think_schedule_state_write_error", error_type=type(exc).__name__)

    # -- wake gate -----------------------------------------------------
    @staticmethod
    def _pause_reason(skip_reason: str | None) -> str | None:
        """The planned-pause reason, or None when the round simply failed.

        Only the two gates ``think()`` really pauses on count. Any other skip
        (chat queued, budget for senses, ...) and any unknown/absent value is
        not a pause: the round stays owed so the stall alarm still works
        (red-team rts3 medium).
        """
        if not skip_reason:
            return None
        reason = str(skip_reason)[:REASON_LIMIT]
        return reason if reason in PAUSE_SKIP_REASONS else None

    @staticmethod
    def _yield_reason(skip_reason: str | None) -> str | None:
        """A lane-owned skip, or None when the round is not waiting on one.

        Only the three lanes ``think()`` really yields to count. A yield is not
        a plan and not a fault: the round is retried on a short floor and
        exempted from overdue only for as long as the chain stays young
        (rts4 medium).
        """
        if not skip_reason:
            return None
        reason = str(skip_reason)[:REASON_LIMIT]
        return reason if reason in YIELD_SKIP_REASONS else None

    def _yield_receipt(self, now: float, reason: str, retry: float) -> dict[str, Any]:
        """Take the round on a short retry without calling it late.

        The owed time is displaced while the lane is busy (``yield_owed`` keeps
        it) and put back the moment the chain outlives YIELD_MAX_SECONDS, so a
        long dialogue neither alarms nor silences him for ever.
        """
        if self.state.yield_since <= 0 or self.state.yield_since > now + STATE_FUTURE_TOLERANCE_SECONDS:
            self.state.yield_since = now
            self.state.yield_owed = self.state.expected_due or self.state.next_due or now
        self.state.yield_reason = reason
        held = max(0.0, now - self.state.yield_since)
        self.state.paused_reason = None
        if held > YIELD_MAX_SECONDS:
            # The lane never freed. Stop excusing the round: put the owed time
            # back where the chain began, so overdue (and the alarm) is real.
            self.state.expected_due = min(
                (value for value in (self.state.yield_owed, self.state.yield_since) if value),
                default=self.state.expected_due,
            )
            self.state.next_due = retry
            self._save(now)
            self.log(
                "think_schedule_yield_expired",
                reason=reason,
                held_seconds=round(held, 1),
                overdue_seconds=round(max(0.0, now - self.state.expected_due), 1),
            )
            return {
                "mode": self.mode,
                "status": "no_call",
                "yielded": False,
                "yield_expired": True,
                "yield_reason": reason,
                "yield_seconds": round(held, 1),
                "requested_minutes": None,
                "effective_minutes": round(self.state.interval_seconds / 60.0, 1),
                "next_due": self.state.next_due,
            }
        self.state.next_due = now + YIELD_RETRY_SECONDS
        # A busy lane displaces a round that was not yet late: while the chain
        # holds such a round, the short retry *is* the owed time, so the round is
        # not called late (rts4). A round that was already past the grace when
        # the lane went busy is a real stall, and a yield may not make it look
        # punctual -- its `expected_due` keeps growing instead (rts5 ②).
        lateness = max(0.0, self.state.yield_since - self.state.yield_owed)
        if self.state.yield_owed <= 0 or lateness <= ROUND_GRACE_SECONDS:
            self.state.expected_due = self.state.next_due
        self._save(now)
        self.log(
            "think_schedule_yielded",
            reason=reason,
            retry_in=round(YIELD_RETRY_SECONDS, 1),
            held_seconds=round(held, 1),
        )
        return {
            "mode": self.mode,
            "status": "no_call",
            "yielded": True,
            "yield_expired": False,
            "yield_reason": reason,
            "yield_seconds": round(held, 1),
            "requested_minutes": None,
            "effective_minutes": round(self.state.interval_seconds / 60.0, 1),
            "next_due": self.state.next_due,
        }

    def _wake_allowed(self, now: float, reason: str) -> tuple[bool, str]:
        """Global 60s gap; hourly quota is counted per reason.

        Separate quotas are the point: six alarms must never be able to spend
        the round that Sir's own message or a failed task is owed (rts1 #3).

        A record stamped in the future is not evidence of a recent wake: it can
        only come from a clock rollback or an edited file, so it neither blocks
        this wake nor counts against the hour (rts2 high2). Read as "he was
        just woken", the same record refused every early wake forever.
        """
        horizon = now + STATE_FUTURE_TOLERANCE_SECONDS
        if self.state.last_wake:
            last = _number(self.state.last_wake.get("at"))
            if last is not None and last <= horizon and now - last < WAKE_MIN_GAP_SECONDS:
                return False, "gap"
        hour = [
            w
            for w in self.state.wakes
            if (at := _number(w.get("at"))) is not None
            and 0.0 <= now - at < WAKE_QUOTA_SECONDS
            and str(w.get("reason") or "") == reason
        ]
        if len(hour) >= WAKE_MAX_PER_HOUR:
            return False, "budget"
        return True, ""

    def _wake_retry_at(self, now: float, reason: str) -> float:
        """Earliest time the limiter could accept ``reason`` again.

        Both gates have to be free, so this is the later of the 60s gap and the
        moment the oldest counted wake ages out of the hour. Conservative on
        purpose: retrying earlier can only be refused again.
        """
        release = now
        horizon = now + STATE_FUTURE_TOLERANCE_SECONDS
        if self.state.last_wake:
            last = _number(self.state.last_wake.get("at"))
            if last is not None and last <= horizon:
                release = max(release, last + WAKE_MIN_GAP_SECONDS)
        stamps = sorted(
            at
            for w in self.state.wakes
            if (at := _number(w.get("at"))) is not None
            and 0.0 <= now - at < WAKE_QUOTA_SECONDS
            and str(w.get("reason") or "") == reason
        )
        if len(stamps) >= WAKE_MAX_PER_HOUR:
            release = max(release, stamps[len(stamps) - WAKE_MAX_PER_HOUR] + WAKE_QUOTA_SECONDS)
        return release

    @staticmethod
    def _pending_is_due(now: float, pending: Mapping[str, Any]) -> bool:
        """Has the parked wake's own retry time arrived?

        Before it, the scan must not call the limiter at all: every attempt used
        to rewrite the state file and append another suppressed row (rts2
        medium). A file without the field is old, not wrong -- let the limiter
        judge it.
        """
        retry_at = _number(pending.get("retry_at"))
        return True if retry_at is None else now >= retry_at

    def _park_wake(self, now: float, reason: str, *, seq: int, limit: str) -> None:
        """Keep a refused wake on the books -- recorded once, with a retry time.

        Each reason has its own slot: a later alert being refused must not take
        over the slot a parked Sir message is in (nor the other way round), or
        the wake it displaced waits out a whole hourly quota it never spent
        (red-team rts3 high).

        The first refusal of *that reason* writes the state file and one
        ``think_wake_suppressed`` row; later refusals of the same parked item
        only move the in-memory retry time and stay out of the ledger, so an
        exhausted quota does not produce one row per scan (red-team rts2
        medium).
        """
        previous = self.state.pending_wakes.get(reason) or {}
        retry_at = self._wake_retry_at(now, reason)
        if previous:
            earlier = _number(previous.get("retry_at"))
            if earlier is not None:
                retry_at = max(retry_at, earlier)
            at = _number(previous.get("at")) or now
            seq = int(seq or previous.get("seq") or 0)
            first = not previous.get("reported")
        else:
            at = now
            first = True
        self.state.pending_wakes[reason] = {
            "at": at,
            "seq": int(seq),
            "retry_at": retry_at,
            "reported": True,
        }
        if not first:
            return
        self._save(now)
        self._record(
            "think_wake_suppressed",
            {
                "reason": reason,
                "limit": limit,
                "at": at,
                "mode": self.mode,
                "deferred": True,
                "retry_at": retry_at,
            },
        )
        self.log(
            "think_schedule_wake_suppressed",
            reason=reason,
            limit=limit,
            retry_in=round(retry_at - now, 1),
        )

    def _next_batch(self, store: Any) -> Any:
        """Ledger rows after the cursor, paged by the store itself."""
        return store.iter_entries(after_seq=self.state.cursor, batch_size=SCAN_BATCH_ROWS)

    def _verify_cursor(self, now: float, store: Any) -> None:
        """Deferred cursor check, for a start whose ledger tail was unreadable.

        A cursor beyond the ledger cannot be judged while the ledger refuses to
        answer, and letting it through unchecked means no event ever wakes him
        again (rts2 medium). The first scan that can read the tail either
        confirms it or pulls it back to the tail and says so.
        """
        if not self._cursor_unverified:
            return
        try:
            latest = int(store.latest_seq(None))
        except Exception as exc:  # noqa: BLE001 - still unknown, try next scan
            self.log("think_schedule_tail_error", error_type=type(exc).__name__)
            return
        self._cursor_unverified = False
        if self.state.cursor > latest:
            self.log(
                "think_schedule_state_invalid",
                problem="cursor_beyond_ledger",
                cursor=self.state.cursor,
                ledger_tail=latest,
            )
            self.state.cursor = latest
            self._save(now)

    def scan_wake(self, now: float) -> str | None:
        """Advance the wake cursor; return the strongest new wake reason.

        Three rules make a missed wake impossible (red-team rts1 #1/#2, rts2 #1):

        * an outstanding wake is retried once its own limiter window closes and
          cleared only when it is *accepted*;
        * a refused pending wake never stops the scan: every reason has its own
          quota, so a parked alert cannot postpone Sir's message or an
          execution fault for an hour;
        * rows are examined strictly forward from the cursor in batches, so an
          alert in the first page is found even after a burst of ordinary rows.
          Whatever the per-scan budget leaves unexamined stays behind the
          cursor for the next scan -- nothing is dropped in silence.

        Ordinary sensing is deliberately silent: it is examined at the next
        scheduled round, which is the whole point of having a schedule.
        """
        if not self.enabled:
            return None
        store = self._store()
        if store is None:
            return None
        self._verify_cursor(now, store)
        # Retry every parked reason that has come due, strongest first: one
        # refused wake must never hide another, and accepting one discharges
        # only that reason's slot (red-team rts3 high).
        stale = [r for r in self.state.pending_wakes if r not in _WAKE_PRIORITY]
        if stale:
            for reason in stale:
                self.state.pending_wakes.pop(reason, None)
            self._save(now)
        for parked in self._parked_order():
            entry = self.state.pending_wakes[parked]
            if not self._pending_is_due(now, entry):
                # Its own limiter window has not closed yet: asking again would
                # only rewrite the state file and append another row (rts2).
                continue
            if self._accept_wake(now, parked, seq=int(entry.get("seq") or 0)):
                return parked
            # Refused again: it stays parked on its own quota (recorded once)
            # and the scan keeps going for the other reasons.
        reason: str | None = None
        seq = 0
        cursor = self.state.cursor
        examined = 0
        try:
            for row in self._next_batch(store):
                cursor = max(cursor, int(row.get("seq") or 0))
                examined += 1
                found = wake_reason_for(row)
                if found and (reason is None or _WAKE_PRIORITY[found] > _WAKE_PRIORITY[reason]):
                    reason, seq = found, cursor
                if examined >= SCAN_MAX_ROWS:
                    break
        except Exception as exc:  # noqa: BLE001 - a read fault is not a wake
            self.log("think_schedule_scan_error", error_type=type(exc).__name__)
            return None
        if cursor != self.state.cursor:
            self.state.cursor = cursor
            self._save(now)
        if reason is None:
            return None
        if self._accept_wake(now, reason, seq=seq):
            return reason
        return None

    def request_wake(self, now: float, reason: str) -> bool:
        """Ask to pull the next round in now (e.g. Sir interrupted a round)."""
        if not self.enabled:
            return False
        if not self.active:
            self.log("think_schedule_wake_shadow", reason=reason)
            return True  # shadow keeps the pre-existing cadence byte-identical
        # Accepting one reason discharges only that reason's slot and never
        # another reason's owed wake (rts2 high1); each refusal parks under its
        # own key, so nothing can displace anything (rts3 high).
        return self._accept_wake(now, reason)

    def _parked_order(self) -> list[str]:
        """Parked reasons, strongest first; ties by the earlier retry time."""

        def key(reason: str) -> tuple[int, float]:
            entry = self.state.pending_wakes.get(reason) or {}
            return (-_WAKE_PRIORITY.get(reason, 0), _number(entry.get("retry_at")) or 0.0)

        return sorted(self.state.pending_wakes, key=key)

    def defer_wake(
        self,
        now: float,
        reason: str = "",
        *,
        round_started: float | None = None,
        round_ok: bool | None = None,
    ) -> float:
        """Park the daemon's next attempt at the limiter's own release time.

        A refused interrupt used to send the daemon back after a fixed 60s,
        which thought again inside the hour's quota and left the daemon's due
        time disagreeing with the state file (red-team rts2 medium). Both now
        name the same moment: when the limiter frees *that* reason.

        ``reason`` is the wake the caller just had refused (``request_wake``'s
        own rejection). Only that reason's slot sets the release: another
        reason parked later may free much later, and naming its time for a Sir
        interrupt turned a 60s gap into a wait of up to the whole hourly quota
        (red-team rts4 medium). Without a reason the strongest parked slot is
        still the fallback, for callers that cannot name one.

        The plan may only move *earlier* or stay: ``min`` of the scheduled round
        and the release. A round that is already due is therefore taken at once
        -- pushing it to the release would postpone a round the daemon was
        entitled to run and let one refused interrupt hide the stall
        (core-loop rts4). An owed round already overdue keeps its
        ``expected_due``.

        ``round_started`` is when the round that just ran began. A ``next_due``
        at or before it was *consumed* by that round, so it is not evidence that
        another round is owed now: only the release sets the plan (rts5 ①).
        Without it the old rule stands -- a plan that is due but never ran is
        taken at once (core-loop rts4).
        """
        slot_reason = reason if reason in _WAKE_PRIORITY else ""
        if not slot_reason:
            newest = float("-inf")
            for candidate, slot in self.state.pending_wakes.items():
                if candidate not in _WAKE_PRIORITY:
                    continue
                at = _number(slot.get("at")) or 0.0
                if at >= newest:
                    slot_reason, newest = candidate, at
        if slot_reason in _WAKE_PRIORITY:
            release = self._wake_retry_at(now, slot_reason)
            recorded = _number((self.state.pending_wakes.get(slot_reason) or {}).get("retry_at"))
            if recorded is not None:
                release = max(release, recorded)
        else:
            release = now + WAKE_MIN_GAP_SECONDS
        due = min(self.state.next_due, release)
        expected = self.state.expected_due
        if round_started is not None and self.state.next_due <= round_started:
            # The round that just ran was the one this plan named. Taking it as
            # "already due" would think again on the very next tick, inside a
            # spent quota, and make the limiter meaningless (rts5 ①). The round
            # is consumed: only the release is left to wait for.
            due = release
            # rts7: the round's own outcome decides the debt. A successful round
            # paid it, so the plan moves to the release even if it started late.
            # A failed round paid nothing: the debt stays and keeps growing, or
            # failures plus refused interrupts would reset it forever.
            if round_ok is True:
                expected = due
            elif round_ok is None and round_started - expected <= ROUND_GRACE_SECONDS:
                # Callers that cannot say: a debt already past grace when the
                # round began is kept (rts6), a younger one is taken as paid.
                expected = due
        # Never push an already-overdue round further into the future: the
        # daemon may defer its own attempt, but not the evidence that it is late.
        elif expected >= now:
            expected = due
        if self.state.next_due != due or self.state.expected_due != expected:
            self.state.next_due = due
            self.state.expected_due = expected
            self._save(now)
        return due

    def _accept_wake(self, now: float, reason: str, *, seq: int = 0) -> bool:
        allowed, why = self._wake_allowed(now, reason)
        if not allowed:
            # Refused, not consumed: the reason stays on the books with its own
            # retry time, and is retried when the limiter frees up (rts1 #1).
            self._park_wake(now, reason, seq=seq, limit=why)
            return False
        # Accepting one reason discharges only that reason's slot: a different
        # one that is still parked stays owed and is not cleared by this
        # acceptance (rts2 high1). Refusing, above, parks under its own key,
        # so no slot can ever displace another (rts3 high).
        self.state.pending_wakes.pop(reason, None)
        self.state.last_wake = {"at": now, "reason": reason}
        kept: list[dict[str, Any]] = []
        for wake in self.state.wakes:
            at = _number(wake.get("at"))
            if at is None or not 0.0 <= now - at < WAKE_QUOTA_SECONDS:
                continue  # aged out, or stamped in the future: not a real wake
            kept.append(wake)
        kept.append({"at": now, "reason": reason})
        self.state.wakes = kept
        self.state.next_due = now
        # The round is now wanted at `now`, so overdue counts from here if it
        # then fails -- not from a due time that a failure would keep moving.
        self.state.expected_due = now
        self.state.paused_reason = None
        self._save(now)
        self._record("think_wake", {"reason": reason, "at": now, "mode": self.mode})
        self.log("think_schedule_wake", reason=reason)
        return True

    # -- after a round -------------------------------------------------
    def _round_reply(self, since_seq: int) -> tuple[str, str]:
        """Raw text of the newest thought-phase reply after ``since_seq``."""
        store = self._store()
        if store is None:
            return "", "no_store"
        thought_ids: list[str] = []
        try:
            for row in store.iter_entries("model_call", after_seq=since_seq):
                payload = row.get("payload") or {}
                if str(payload.get("phase") or "thought") == "thought":
                    thought_ids.append(str(row.get("id")))
        except Exception as exc:  # noqa: BLE001
            self.log("think_schedule_reply_error", error_type=type(exc).__name__)
            return "", "read_error"
        if not thought_ids:
            return "", "no_call"
        wanted = thought_ids[-1]
        try:
            for row in store.iter_entries("model_response", after_seq=since_seq):
                payload = row.get("payload") or {}
                if str(payload.get("call_id") or "") == wanted:
                    return str(payload.get("text") or ""), "ok"
        except Exception as exc:  # noqa: BLE001
            self.log("think_schedule_reply_error", error_type=type(exc).__name__)
            return "", "read_error"
        return "", "no_response"

    def round_succeeded(self, since_seq: int) -> bool:
        """True when the newest thought call after ``since_seq`` got a reply."""
        return self._round_reply(since_seq)[1] == "ok"

    def after_round(
        self,
        now: float,
        *,
        since_seq: int,
        covered_seq: int | None = None,
        skip_reason: str | None = None,
        default_due: float | None = None,
    ) -> dict[str, Any] | None:
        """Parse the reply, apply the rails, persist and receipt. None if off.

        ``covered_seq`` is the ledger tail when the round *read* its context, so
        everything up to it was seen by this round: acknowledging it stops the
        next scan from waking him again for events he already handled
        (red-team rts1 medium). Rows that arrived during the round stay behind
        the cursor -- here the tail is taken before the model call, never after.

        ``skip_reason`` is what ``think()`` itself wrote when it returned before
        calling the model. Only that explicit statement is believed: probing the
        gates afterwards cannot tell a planned pause from a round that died
        before the call while the cap happened to be reached, which used to hide
        a real fault as a planned one (red-team rts3 medium). A deliberate pause
        is a plan, so the owed round moves to the retry time and the reason is
        carried in the state; a real failure keeps growing overdue
        (red-team rts2 medium).
        """
        if not self.enabled:
            return None
        text, read_status = self._round_reply(since_seq)
        if read_status != "ok":
            retry = now + MIN_MINUTES * 60.0
            yield_reason = self._yield_reason(skip_reason) if read_status == "no_call" else None
            if yield_reason:
                return self._yield_receipt(now, yield_reason, retry)
            pause_reason = self._pause_reason(skip_reason) if read_status == "no_call" else None
            if pause_reason:
                # Deliberate pause: nothing was attempted, so nothing is owed
                # from a moment that never came. Say why, and wait for the
                # retry -- silence here is not a failed round.
                self.state.paused_reason = pause_reason
                self.state.paused_at = now
                # A pause is its own plan; the yield chain it replaced is over.
                self.state.yield_reason = None
                self.state.yield_since = 0.0
                self.state.yield_owed = 0.0
                self.state.next_due = retry
                self.state.expected_due = retry
                self._save(now)
                self.log(
                    "think_schedule_paused",
                    reason=pause_reason,
                    retry_in=round(retry - now, 1),
                    mode=self.mode,
                )
                return {
                    "mode": self.mode,
                    "status": read_status,
                    "paused": True,
                    "pause_reason": pause_reason,
                    "requested_minutes": None,
                    "effective_minutes": round(self.state.interval_seconds / 60.0, 1),
                    "next_due": self.state.next_due,
                }
            # Nothing came back, or the read failed. The round is still owed:
            # retry at the floor interval, and leave `expected_due` alone so
            # overdue keeps growing and healthcheck can still alarm on a round
            # that never succeeds (red-team rts1 #4).
            self.state.paused_reason = None
            # A real failure is not a yield: the chain is over. But the round it
            # displaced is still owed, so put that time back before clearing --
            # otherwise failure and yield alternating never reach overdue and
            # the fault is never reported (rts5 ②).
            if self.state.yield_owed > 0:
                current = self.state.expected_due
                self.state.expected_due = (
                    self.state.yield_owed if current <= 0 else min(current, self.state.yield_owed)
                )
            self.state.yield_reason = None
            self.state.yield_since = 0.0
            self.state.yield_owed = 0.0
            # Never push a failed round further out than the floor interval.
            if self.state.next_due <= now or self.state.next_due > retry:
                self.state.next_due = retry
            self._save(now)
            self.log(
                "think_schedule_no_decision",
                status=read_status,
                mode=self.mode,
                retry_in=round(self.state.next_due - now, 1),
            )
            return {
                "mode": self.mode,
                "status": read_status,
                "requested_minutes": None,
                "effective_minutes": round(self.state.interval_seconds / 60.0, 1),
                "next_due": self.state.next_due,
            }
        requested, reason, status = parse_decision(text)
        clamped = False
        if requested is None:
            # 没给下次间隔 = 回到默认时点（12:00/24:00），不是沿用上一轮的秒数。
            if self.seed_due is not None:
                effective = max(0.0, self.seed_due(now) - now)
            else:
                effective = self.state.interval_seconds
            status = status if status != "ok" else "missing"
        else:
            minutes, clamped = clamp_minutes(requested)
            effective = minutes * 60.0
        self.state.interval_seconds = effective
        # 唤醒轮（Sir 说话/告警把等待打断的那一轮）不参与下次间隔的决策：
        # 跑完仍回到默认时点，不能因为被叫醒一次就退回几分钟一轮的节奏。
        self.state.next_due = default_due if default_due is not None else now + effective
        self.state.expected_due = self.state.next_due
        self.state.last_success = now
        self.state.paused_reason = None
        # The chain is over: this round asked the model and answered.
        self.state.yield_reason = None
        self.state.yield_since = 0.0
        self.state.yield_owed = 0.0
        if covered_seq is not None and covered_seq > self.state.cursor:
            self.state.cursor = int(covered_seq)
        self.state.pending_wakes.clear()
        self.state.decision = {
            "minutes": round(effective / 60.0, 1),
            "requested_minutes": None if requested is None else round(requested, 3),
            "reason": reason,
            "status": status,
            "clamped": clamped,
            "at": now,
            "mode": self.mode,
        }
        self._save(now)
        receipt = {
            "mode": self.mode,
            "status": status,
            "requested_minutes": self.state.decision["requested_minutes"],
            "effective_minutes": self.state.decision["minutes"],
            "reason": reason,
            "clamped": clamped,
            "next_due": self.state.next_due,
            "interval_seconds": effective,
        }
        self._record(
            "think_schedule",
            {**receipt, "shadow": not self.active, "at": now},
        )
        self.log("think_schedule_decided", **{k: v for k, v in receipt.items() if k != "reason"})
        return receipt

    # -- status --------------------------------------------------------
    def status(self, now: float) -> dict[str, Any]:
        # Overdue is measured against the round we still owe (`expected_due`,
        # set at the last success or at the last accepted wake), never against
        # `next_due`, which a failed attempt legitimately moves (rts1 #4).
        owed = self.state.expected_due or self.state.next_due
        overdue = 0.0
        if self.active and owed > 0:
            overdue = max(0.0, now - owed - ROUND_GRACE_SECONDS)
        return {
            "mode": self.mode,
            "interval_seconds": round(self.state.interval_seconds, 1),
            "next_due": round(self.state.next_due, 1),
            "expected_due": round(owed, 1),
            "due_in_seconds": round(self.state.next_due - now, 1),
            "overdue_seconds": round(overdue, 1),
            "last_success": round(self.state.last_success, 1),
            "last_decision": self.state.decision,
            "last_wake": self.state.last_wake,
            "pending_wakes": {r: dict(slot) for r, slot in self.state.pending_wakes.items()},
            # The strongest parked item, kept under the old name for readers
            # that only know the single-slot shape.
            "pending_wake": next(
                (dict(self.state.pending_wakes[r]) | {"reason": r} for r in self._parked_order()),
                None,
            ),
            # A deliberate pause says why it is not thinking; healthcheck reads
            # this instead of treating the wait as an overdue round (rts2 medium).
            "paused": bool(self.state.paused_reason),
            "pause_reason": self.state.paused_reason,
            "paused_at": round(self.state.paused_at, 1) if self.state.paused_reason else None,
            # A yield (dialogue/chat/sense lane busy) is not late while its
            # chain is young; `yield_expired` says the chain outlived its bound
            # and the round is owed again (rts4 medium).
            "yielded": bool(self.state.yield_reason and self.state.yield_since > 0),
            "yield_reason": self.state.yield_reason,
            "yield_seconds": (
                round(max(0.0, now - self.state.yield_since), 1)
                if self.state.yield_since > 0
                else None
            ),
            "yield_expired": bool(
                self.state.yield_since > 0 and now - self.state.yield_since > YIELD_MAX_SECONDS
            ),
        }

    def overdue(self, now: float) -> bool:
        owed = self.state.expected_due or self.state.next_due
        return self.active and owed > 0 and (now - owed > ROUND_GRACE_SECONDS)

    # -- facts for the prompt -----------------------------------------
    def facts(
        self,
        now: float,
        *,
        rounds_24h: int = 0,
        tokens_24h: int = 0,
        work_24h: int = 0,
        pending_senses: int = 0,
    ) -> dict[str, Any]:
        """Facts only, no rules and no example numbers. <= FACTS_BYTE_LIMIT."""
        decision = self.state.decision or {}
        last: dict[str, Any] = {"min": round(self.state.interval_seconds / 60.0, 1)}
        if decision.get("reason"):
            last["why"] = str(decision["reason"])[:REASON_LIMIT]
        if decision.get("at"):
            try:
                stamp = datetime.fromtimestamp(float(decision["at"])).strftime("%m-%d %H:%M")
            except (TypeError, ValueError, OSError):
                stamp = ""
            if stamp:
                last["at"] = stamp
        facts: dict[str, Any] = {
            "interval_min": round(self.state.interval_seconds / 60.0, 1),
            "last": last,
            "rounds_24h": int(rounds_24h),
            "tokens_24h": int(tokens_24h),
            "work_24h": int(work_24h),
            "backlog": int(pending_senses),
        }
        if self.state.next_due > 0:
            facts["due_in_min"] = int(round((self.state.next_due - now) / 60.0))
        return _fit_facts(facts)

    def _record(self, event: str, payload: Mapping[str, Any]) -> None:
        store = self._store()
        if store is None:
            return
        try:
            store.append(event, dict(payload), source="think_schedule")
        except Exception as exc:  # noqa: BLE001 - ledger loss must not stop scheduling
            self.log("think_schedule_ledger_error", error_type=type(exc).__name__)


def _fit_facts(facts: dict[str, Any]) -> dict[str, Any]:
    """Trim until the JSON is within budget; the reason goes first."""
    def size(value: object) -> int:
        return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())

    last = facts.get("last")
    while size(facts) > FACTS_BYTE_LIMIT and isinstance(last, dict):
        if "why" in last:
            last.pop("why")
        elif "at" in last:
            last.pop("at")
        elif not last:
            facts.pop("last", None)
            break
        else:
            last.pop(next(iter(last)))
    for key in ("due_in_min", "tokens_24h", "work_24h", "rounds_24h"):
        if size(facts) > FACTS_BYTE_LIMIT and key in facts:
            facts.pop(key)
    return facts


def daily_stats(store: Any, now: float) -> tuple[int, int, int]:
    """(thought rounds, tokens, finished work) over the last 24 hours."""
    import mind_governance

    since = datetime.fromtimestamp(now - 86400.0, UTC).isoformat()
    successes = tuple(sorted(mind_governance.ACTION_SUCCESS_STATES))
    marks = ",".join("?" * len(successes))
    with store.connection() as db:
        rounds = int(
            store.read(
                db,
                "SELECT count(*) FROM entries WHERE category='model_call' "
                "AND json_extract(payload,'$.phase')='thought' AND created_at>=?",
                (since,),
                point="think_schedule_rounds",
                fetch="one",
            )[0]
        )
        tokens = int(
            store.read(
                db,
                "SELECT COALESCE(SUM(COALESCE("
                "json_extract(r.payload,'$.usage.total_tokens'),"
                "json_extract(r.payload,'$.usage.prompt_tokens')+"
                "json_extract(r.payload,'$.usage.completion_tokens'),0)),0) "
                "FROM entries r JOIN entries c ON c.id=json_extract(r.payload,'$.call_id') "
                "WHERE r.category='model_response' AND c.category='model_call' "
                "AND json_extract(c.payload,'$.phase')='thought' AND r.created_at>=?",
                (since,),
                point="think_schedule_tokens",
                fetch="one",
            )[0]
        )
        work = int(
            store.read(
                db,
                "SELECT count(*) FROM entries WHERE created_at>=? AND ("
                "category='thought' OR category='delegation_result' OR "
                "(category='action' AND json_extract(payload,'$.state') IN (" + marks + ")) OR "
                "(category='k0_result' AND lower(json_extract(payload,'$.state')) IN ('succeeded')))",
                (since, *successes),
                point="think_schedule_work",
                fetch="one",
            )[0]
        )
    return rounds, tokens, work


def self_evaluate() -> dict[str, object]:
    """Check the scheduler's fixed rails and the dependency-free alert source."""
    valid = 0 < MIN_MINUTES < INITIAL_MINUTES < MAX_MINUTES
    return {
        "ok": valid and len(TRUSTED_ALERT_PRODUCERS) == 2,
        "mode_default": resolve_mode({})[0],
        "interval_bounds_minutes": [MIN_MINUTES, MAX_MINUTES],
        "initial_minutes": INITIAL_MINUTES,
        "trusted_alert_producer_count": len(TRUSTED_ALERT_PRODUCERS),
    }
