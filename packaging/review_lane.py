"""Process-wide review admission shared by independent caller threads."""
from __future__ import annotations

import math
import queue
import threading
import time
from datetime import UTC, datetime
from typing import Callable, TypeVar, cast

T = TypeVar('T')
MAX_LIVE_REVIEWS = 16
# 2026-11-18：600s 对大产出（研究类步骤）不够，评审被"总墙钟预算耗尽"判 error。
TOTAL_TIMEOUT_S = 1800.0
_SLOTS = threading.BoundedSemaphore(MAX_LIVE_REVIEWS)


class ReviewDeadlineExceeded(TimeoutError):
    """The review's end-to-end deadline expired, including admission wait."""


def run_review(call: Callable[[], T], *, deadline: float | None = None) -> T:
    """Wait for admission, then run a review with a bounded wall-clock wait.

    Callers already have independent review threads. Only admitted calls create
    invocation threads (at most 16), so waiting callers cannot fan out workers.
    A timed-out Python thread cannot be killed: it retains its slot until it
    actually ends. redteam_gate separately caps its live/abandoned transport
    threads at 40; a lane timeout never clears either layer's live tokens.
    """
    end = time.monotonic() + TOTAL_TIMEOUT_S if deadline is None else deadline
    remaining = end - time.monotonic()
    if remaining <= 0:
        raise ReviewDeadlineExceeded('review deadline exceeded before admission')
    slots = _SLOTS
    if not slots.acquire(timeout=remaining):
        raise ReviewDeadlineExceeded('review deadline exceeded waiting for admission')
    if time.monotonic() >= end:
        slots.release()
        raise ReviewDeadlineExceeded('review deadline exceeded waiting for admission')
    box: queue.Queue[tuple[bool, object, float]] = queue.Queue(maxsize=1)

    def target() -> None:
        try:
            try:
                value, ok = call(), True
            except BaseException as exc:
                value, ok = exc, False
            box.put((ok, value, time.monotonic()))
        finally:
            # Release only here, never in the timed-out caller.
            slots.release()

    try:
        worker = threading.Thread(target=target, name='review-lane-call', daemon=True)
        worker.start()
    except BaseException:
        slots.release()
        raise
    try:
        ok, value, finished = box.get(timeout=max(0.0, end - time.monotonic()))
    except queue.Empty:
        raise ReviewDeadlineExceeded('review deadline exceeded during execution') from None
    if finished >= end:
        raise ReviewDeadlineExceeded('review completed after deadline')
    if not ok:
        raise cast(BaseException, value)
    return cast(T, value)


def self_evaluate() -> dict[str, object]:
    """Inspect declared bounds only; never acquire live slots or run a reviewer."""
    checks = {
        "positive_live_limit": type(MAX_LIVE_REVIEWS) is int and MAX_LIVE_REVIEWS > 0,
        "finite_positive_deadline": (
            type(TOTAL_TIMEOUT_S) in (int, float)
            and math.isfinite(TOTAL_TIMEOUT_S) and TOTAL_TIMEOUT_S > 0
        ),
        "review_entrypoint": callable(run_review),
        "admission_interface": callable(getattr(_SLOTS, "acquire", None))
        and callable(getattr(_SLOTS, "release", None)),
    }
    return {
        "module": "review_lane",
        "domain": "Process-wide asynchronous review admission",
        "current_version": "bounded-review-lane-v1",
        "last_evaluated_at": datetime.now(UTC).isoformat(),
        "ok": all(checks.values()),
        "checks": checks,
        "limits": {
            "max_live_reviews": MAX_LIVE_REVIEWS if checks["positive_live_limit"] else None,
            "total_timeout_s": TOTAL_TIMEOUT_S if checks["finite_positive_deadline"] else None,
        },
        "known_limitations": [
            "Timed-out Python invocation threads retain slots until they exit.",
            "Offline inspection does not measure active slot occupancy or execute reviews.",
            "Paid reviewers and production rollout are not verified by this hook.",
        ],
        "improvement_directions": ["Verify admission and deadline behavior with offline concurrency tests."],
    }
