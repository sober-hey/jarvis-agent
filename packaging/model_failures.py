#!/usr/bin/env python3
"""Stable failure codes for model-call outcomes.

Adapted from nanoMuse (GPL-3.0) nanomuse/server/failures.py: instead of a
caller inspecting the provider's own exception text, a failure is classified
into a small, fixed vocabulary of codes an operator or a backoff policy can
act on. Unlike nanoMuse's ``describe_failure`` (which also produces a
user-facing sentence), this module never produces text for Sir: README's
design constraint 2 forbids writing fixed Sir-facing wording into Python, so
the only things exposed per code here are machine-readable: whether the
attempt may have left this process at all (``dispatched``), and how long to
pace the next attempt of that phase (``retryable_after``, by consecutive
failure count).

Safety invariant (do not relax without a new audit): only a failure CONFIRMED
not to have executed -- the provider explicitly rejected the request before
any generation could have happened (key / allowance / rate_limited / busy /
model / too_long), or the request never left this process at all
(local_invalid) -- gets its own backoff policy here (``retryable_after`` is a
callable). For timeout / network / unknown / server_error, the request may have
reached the provider and the true outcome is unknown; ``retryable_after`` is
``None`` for those four codes, and pacing falls back to the same default
escalation this module replaces (30s doubling to a 300s cap).

5xx split (A2 review): only 503 and 529 ("overloaded / unavailable, request not
taken") are ``busy``. 500 / 502 / 504 and every other 5xx (including the
Cloudflare 520-524 family) are ``server_error``: a gateway or upstream may
already have generated -- and billed -- the reply before the error surfaced,
so it is paced like an ambiguous outcome and is never a reason to send the
same prompt to another route (model_group.NEVER_FAILOVER_CODES). The at-most-once ledger
(``daemon_wiring.reconcile_model_calls`` / the ``unknown_abandoned`` state)
remains the only thing allowed to resolve those, and it never blindly resends
a prompt.

``local_invalid`` paces on its own short ladder (5s / 15s / 60s / 300s, then
flat), not the allowance-style 30s-doubling-to-1800s policy: a confirmed
never-dispatched failure is a local bug, stale local state (bad session
file, stale config binding) or local contention (a model migration holding
the data-root lock), never a provider-side condition that benefits
from a long cooldown. The first retry stays fast (5s) because a one-shot
local hiccup (e.g. a session file written concurrently) may already be gone
by the next attempt. Each further consecutive failure is evidence the cause
is not transient, so the pace backs off hard (15s, then 60s) to stop a
resident bug from busy-looping at a fixed 5s forever (~17k attempts/day,
each doing multiple fsync'd attempt-file writes under
``launcher-attempts/``, see ENG-003 and the MAJOR web_server.py review note
this module was revised for). It still caps at 300s, the same ceiling as the
ambiguous/default codes, so a persistent local bug paces no worse than an
ordinary provider outage.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC
from typing import Literal, cast, get_args

FailureCode = Literal[
    "key",
    "allowance",
    "rate_limited",
    "busy",
    "model",
    "too_long",
    "server_error",
    "timeout",
    "network",
    "local_invalid",
    "unknown",
]

# A plain constant (not just a string literal) so callers do not need to spell
# the code out, and a typo in a caller shows up as a NameError, not silently
# falling through ProductRequestFailure's own "UnknownProductError" guard.
LOCAL_INVALID: Literal["local_invalid"] = "local_invalid"

# Unchanged from the pre-existing daemon_wiring.MODEL_FAILURE_BACKOFF_* values:
# ambiguous/uncoded failures still back off 30s, doubling, capped at 5 minutes.
# daemon_wiring re-exports these two names so existing callers/tests importing
# them from there keep working; this module is now the single source of truth.
DEFAULT_BACKOFF_BASE_SECONDS = 30.0
DEFAULT_BACKOFF_MAX_SECONDS = 300.0


def _escalating(base: float, cap: float) -> Callable[[int], float]:
    """Doubling backoff from ``base``, capped at ``cap``, by failure count (>=1)."""

    def backoff(failures: int) -> float:
        return min(cap, base * 2.0 ** min(max(failures, 1) - 1, 20))

    return backoff


def _stepped(steps: tuple[float, ...]) -> Callable[[int], float]:
    """A short, explicit escalation ladder by consecutive failure count (>=1).

    Unlike ``_escalating``'s clean doubling, local_invalid's ladder is not
    geometric (see the module docstring for why each rung is the size it
    is); failure counts past the end of ``steps`` hold at the last rung.
    """

    def backoff(failures: int) -> float:
        return steps[min(max(failures, 1) - 1, len(steps) - 1)]

    return backoff


_DEFAULT_RETRY_AFTER = _escalating(DEFAULT_BACKOFF_BASE_SECONDS, DEFAULT_BACKOFF_MAX_SECONDS)

# 5s / 15s / 60s / 300s then flat: see the module docstring for the rationale.
_LOCAL_INVALID_RETRY_AFTER = _stepped((5.0, 15.0, 60.0, 300.0))


@dataclass(frozen=True, slots=True)
class FailureProfile:
    """Semantic properties of one failure code; no Sir-facing text lives here."""

    code: FailureCode
    # Documented invariant, not a runtime decision input: no production code
    # path branches on ``.dispatched`` today. It exists so a human (or
    # test_model_failures.py's ProfileSemanticsTests / self_evaluate's
    # "only_local_invalid_is_undispatched" check) can assert, per code,
    # whether a request may have left this process -- the same fact the
    # safety invariant above is written in terms of.
    dispatched: bool
    # Whether a request carrying this code may have left this process toward
    # the provider. False only for local_invalid (confirmed never reached the
    # child at all); true for every provider-side rejection as well as the
    # ambiguous timeout/network/unknown codes (a provider round-trip happened,
    # or might have -- dispatched alone never implies retry-safety).
    retryable_after: Callable[[int], float] | None
    # Backoff-seconds-by-consecutive-failure-count, defined only for outcomes
    # CONFIRMED not to have executed. None means the outcome is ambiguous:
    # this module hands back no independent policy, and callers must not
    # treat it as safe to retry -- the existing dispatched_unknown /
    # unknown_abandoned reconciliation remains the only path for those codes.


PROFILES: Mapping[FailureCode, FailureProfile] = {
    "key": FailureProfile("key", dispatched=True, retryable_after=_escalating(30.0, 1800.0)),
    "allowance": FailureProfile(
        "allowance", dispatched=True, retryable_after=_escalating(30.0, 1800.0)
    ),
    "rate_limited": FailureProfile(
        "rate_limited", dispatched=True, retryable_after=_escalating(30.0, 600.0)
    ),
    "busy": FailureProfile("busy", dispatched=True, retryable_after=_escalating(30.0, 300.0)),
    "model": FailureProfile("model", dispatched=True, retryable_after=_escalating(30.0, 1800.0)),
    "too_long": FailureProfile(
        "too_long", dispatched=True, retryable_after=_escalating(30.0, 1800.0)
    ),
    # Possibly executed upstream (see module docstring): no own retry policy,
    # paced by the default 30s-doubling-to-300s ladder like timeout/network.
    "server_error": FailureProfile("server_error", dispatched=True, retryable_after=None),
    "timeout": FailureProfile("timeout", dispatched=True, retryable_after=None),
    "network": FailureProfile("network", dispatched=True, retryable_after=None),
    "local_invalid": FailureProfile(
        "local_invalid", dispatched=False, retryable_after=_LOCAL_INVALID_RETRY_AFTER
    ),
    "unknown": FailureProfile("unknown", dispatched=True, retryable_after=None),
}

# Status codes with one obvious, unambiguous bucket. Anything else (other
# 4xx, 1xx, 3xx reaching this far) stays "unknown" rather than guessing.
_HTTP_STATUS_CODES: Mapping[int, FailureCode] = {
    401: "key",
    403: "key",
    402: "allowance",
    429: "rate_limited",
    404: "model",
    413: "too_long",
    # Explicit "not taken, come back later" statuses (503 Service Unavailable,
    # 529 Overloaded). Every other 5xx is server_error (may have executed).
    503: "busy",
    529: "busy",
}

_TOO_LONG_MARKERS = (
    "context length",
    "context_length",
    "maximum context",
    "too many tokens",
    "token limit",
    "too long",
)


def classify_http_status(status: int) -> FailureCode:
    """Map a provider HTTP status to a stable code.

    Never inspects response bodies; the integer status alone is already a
    safe, non-sensitive fact (see chat_entry.provider_failure_metadata).
    """
    if status in _HTTP_STATUS_CODES:
        return _HTTP_STATUS_CODES[status]
    if 500 <= status <= 599:
        return "server_error"
    return "unknown"


def classify_exception(exc: BaseException) -> FailureCode:
    """Best-effort classification of a raw exception, duck-typed, no deps.

    Only returns a code, never exception text, so it is safe to call on
    exceptions whose message might otherwise carry provider diagnostics.

    Reserved API: the current production path classifies failures only via
    ``classify_http_status`` (status code alone, from chat_entry's already
    duck-typed ``status_code`` extraction); no production caller invokes this
    function yet, it is exercised only by test_model_failures.py. Keep it --
    it documents the intended exception-level classification contract (and
    its tests lock in the bool/400-marker/Timeout/Connection-error behavior)
    for whenever a caller is wired up, but do not assume it runs today.
    """
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and not isinstance(status, bool) and 100 <= status <= 599:
        code = classify_http_status(status)
        if code == "unknown" and status == 400:
            text = str(exc).lower()
            if any(marker in text for marker in _TOO_LONG_MARKERS):
                return "too_long"
        return code
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, ConnectionError):
        return "network"
    return "unknown"


def profile(code: str | None) -> FailureProfile:
    """The profile for ``code``, or the conservative ``unknown`` default."""
    if isinstance(code, str) and code in PROFILES:
        return PROFILES[cast(FailureCode, code)]
    return PROFILES["unknown"]


def backoff_seconds(code: str | None, failures: int) -> float:
    """Seconds before the next model-call attempt of this phase is paced.

    Always returns a concrete number: codes without their own retry policy
    (timeout/network/unknown, and anything unrecognised) fall back to the
    same default escalation daemon_wiring used before this module existed, so
    existing backoff-timing tests are unaffected by codes they do not cover.
    """
    policy = profile(code).retryable_after
    return (policy or _DEFAULT_RETRY_AFTER)(failures)


def self_evaluate() -> dict[str, object]:
    """Check the code table's own invariants; reads no requests, ledger or provider."""
    from datetime import datetime

    unsafe_to_pace = ("timeout", "network", "unknown", "server_error")
    checks = {
        "every_code_has_profile": set(PROFILES) == set(get_args(FailureCode)),
        "only_local_invalid_is_undispatched": {
            code for code, item in PROFILES.items() if not item.dispatched
        }
        == {"local_invalid"},
        "uncertain_codes_have_no_own_retry_policy": all(
            PROFILES[cast(FailureCode, code)].retryable_after is None for code in unsafe_to_pace
        ),
        "only_503_529_are_busy": [
            status for status in range(500, 600) if classify_http_status(status) == "busy"
        ]
        == [503, 529],
        "backoff_is_non_decreasing_and_bounded": all(
            0 < backoff_seconds(code, n) <= backoff_seconds(code, n + 1) <= 1800
            for code in PROFILES
            for n in range(1, 12)
        ),
    }
    return {
        "module": "model_failures",
        "domain": "stable model-call failure codes, dispatch certainty and per-code pacing",
        "current_version": "1.0.0",
        "known_limitations": [
            "HTTP status mapping cannot tell a provider's 'quota' 429 from a 'rate' 429.",
            "Classification never resolves an unknown outcome; the at-most-once ledger does.",
        ],
        "improvement_directions": [
            "Feed per-code counts into an external monitor so a long 'allowance' stall alerts.",
        ],
        "last_evaluated_at": datetime.now(UTC).isoformat(),
        "checks": checks,
        "ok": all(checks.values()),
    }
