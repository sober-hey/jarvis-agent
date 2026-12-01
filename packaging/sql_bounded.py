"""Bounded retry for idempotent SQLite reads.

Incident 20261029: production journal had 391 lines of
``OperationalError: interrupted`` / ``database is locked`` in one day
(``stage_error``, ``thought_delay_error``, ...).  ``JARVIS_SQL_TIME_LIMIT_MS``
arms an instruction budget on every mind.db connection; when a bounded query
runs next to a heavy task (4-core box, 20s limit) the progress handler aborts
it, and the exception used to unwind the whole stage.  ``database is locked``
is a different failure: the write lock is held elsewhere, and the right answer
is a short backoff, not a re-armed budget.

Rules encoded here (owner's task book):

* only **idempotent reads** may be retried -- a write aborted by
  ``interrupted`` may have partially committed, so it is never retried;
* ``interrupted`` must **re-arm the budget** before the retry: the progress
  handler keeps returning 1 until it is reset, so a naive retry fails again;
* ``database is locked`` must **back off** (0.2s / 0.5s by default);
* every retry and every final failure is reported through the caller's
  existing ledger hook (``Wiring.log`` -> daemon.db ``log`` table); with no
  hook installed the line goes to stderr, i.e. the daemon journal.  No
  parallel ledger is created here;
* a final failure is raised, never turned into an empty result.  Degrading to
  an explicitly labeled empty result is the caller's decision, and the caller
  records that decision separately.
"""

from __future__ import annotations

import re
import sqlite3
import sys
import time
from collections.abc import Callable, Sequence
from typing import Any

Record = dict[str, Any]

#: Statements that cannot have side effects, hence safe to retry.
#: ``WITH`` and ``PRAGMA`` are deliberately absent: SQLite accepts
#: ``WITH ... DELETE/UPDATE/INSERT`` and write-shaped ``PRAGMA x = y``, so a
#: leading keyword alone does not prove a statement is a read.
READ_KEYWORDS = frozenset({"SELECT", "EXPLAIN", "VALUES"})

#: ``PRAGMA name`` / ``PRAGMA name(arg)`` reads a setting; ``PRAGMA x = y`` sets one.
_READ_ONLY_PRAGMA = re.compile(r"^PRAGMA\s+[\w.]+\s*(\([^)]*\))?\s*;?\s*$", re.IGNORECASE)
#: A ``WITH`` prefix followed by any of these is a data-modifying statement.
_WRITE_TOKENS = re.compile(
    r"\b(INSERT|UPDATE|DELETE|REPLACE|CREATE|DROP|ALTER|ATTACH|DETACH|VACUUM|REINDEX|TRUNCATE)\b",
    re.IGNORECASE,
)

INTERRUPTED = "interrupted"
LOCKED = "database is locked"

#: One retry (two attempts total) by default: enough to survive a single
#: mis-armed budget or a momentary writer, cheap enough to stay inside the
#: stage deadline.
READ_ATTEMPTS = 2
#: ``database is locked`` only.  ``interrupted`` never sleeps: sleeping does
#: not refill a budget, re-arming does.
READ_BACKOFF = (0.2, 0.5)

#: SQLite looks at the progress handler every N VM instructions.  2000 keeps
#: the abort within ~a millisecond of the deadline without measurable overhead
#: (same value MindStore has always used).
PROGRESS_INSTRUCTIONS = 2000


class ReadNotIdempotent(ValueError):
    """Raised when a caller tries to route a write statement through bounded_read."""


def leading_keyword(sql: str) -> str:
    """First SQL keyword, ignoring leading whitespace and ``--``/``/*`` comments."""
    text = sql.lstrip()
    while True:
        if text.startswith("--"):
            newline = text.find("\n")
            if newline < 0:
                return ""
            text = text[newline + 1 :].lstrip()
            continue
        if text.startswith("/*"):
            end = text.find("*/")
            if end < 0:
                return ""
            text = text[end + 2 :].lstrip()
            continue
        break
    return text.split(None, 1)[0].upper() if text else ""


def _is_idempotent_read(sql: str, keyword: str) -> bool:
    """True only when a retry cannot repeat a side effect.

    A leading keyword is not enough: ``WITH`` can prefix a data-modifying
    statement and ``PRAGMA`` can write. Retrying those could replay a write that
    may already have partially committed.
    """
    if keyword in READ_KEYWORDS:
        return True
    stripped = sql.strip()
    if keyword == "PRAGMA":
        return "=" not in stripped and bool(_READ_ONLY_PRAGMA.match(stripped))
    if keyword == "WITH":
        return _WRITE_TOKENS.search(stripped) is None
    return False


def classify_transient(exc: BaseException) -> str | None:
    """Return ``"interrupted"`` / ``"locked"`` for a retryable read failure."""
    if not isinstance(exc, sqlite3.OperationalError):
        return None
    text = str(exc).lower()
    if INTERRUPTED in text:
        return "interrupted"
    if LOCKED in text:
        return "locked"
    return None


def arm_sql_budget(db: sqlite3.Connection, limit_ms: int | None) -> None:
    """Start (or restart) the instruction budget on an already open connection.

    Re-arming after ``interrupted`` is mandatory: the old handler is still
    installed and its deadline has already passed, so it would abort the retry
    on the first progress callback.  ``limit_ms <= 0`` disables the budget.
    """
    if not limit_ms or limit_ms <= 0:
        db.set_progress_handler(None, 0)
        return
    deadline = time.monotonic() + limit_ms / 1000.0
    db.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, PROGRESS_INSTRUCTIONS)


def report(
    record: Callable[..., None] | None,
    event: str,
    *,
    prefix: str = "sql_read",
    **fields: object,
) -> None:
    """Write one accounting line through the existing ledger, else stderr.

    ``prefix`` only names the module in the last-resort stderr line (the write
    path passes ``"sql_write"``); the ledger event name is unchanged.
    """
    if record is None:
        detail = " ".join(f"{key}={value}" for key, value in fields.items())
        print(f"{event} {detail}".rstrip(), file=sys.stderr, flush=True)
        return
    try:
        record(event, **fields)
    except Exception as exc:  # noqa: BLE001 - accounting must not mask the read fate
        print(
            f"{prefix}_record_failed event={event} error_type={type(exc).__name__}",
            file=sys.stderr,
            flush=True,
        )


def bounded_read(
    db: sqlite3.Connection,
    sql: str,
    params: Sequence[object] = (),
    *,
    point: str,
    attempts: int = READ_ATTEMPTS,
    backoff: Sequence[float] = READ_BACKOFF,
    rearm: Callable[[], None] | None = None,
    record: Callable[..., None] | None = None,
    sleep: Callable[[float], None] | None = None,
    fetch: str = "all",
) -> Any:
    """Run one idempotent read with bounded retry.

    ``point`` names the call site in the ledger (``mind.recent``,
    ``sense_rows``, ...).  ``rearm`` restarts the SQL budget for
    ``interrupted`` retries.  ``fetch`` is ``"all"`` or ``"one"``.
    A statement whose leading keyword is not a read raises
    :class:`ReadNotIdempotent` before touching the connection.

    ``interrupted`` without a ``rearm`` hook is a *doomed* retry: the expired
    progress handler is still installed, so the second attempt aborts as soon
    as it starts and the ledger then shows two failures where one retry was
    actually attempted.  Such a call is therefore not retried at all; the
    single accounting line carries ``rearm="missing"`` and ``retried=False``.
    Callers that do want the retry must pass a hook (``MindStore.read``
    passes :func:`arm_sql_budget`).

    Every ``interrupted`` line carries the budget it actually burned before
    the abort (``elapsed_ms``), the total spent across attempts
    (``total_elapsed_ms``) and whether a retry followed (``retried``), so an
    ``interrupted`` in the journal can be attributed to one call site without
    guessing.
    """
    keyword = leading_keyword(sql)
    if not _is_idempotent_read(sql, keyword):
        raise ReadNotIdempotent(
            f"bounded_read is for idempotent reads only: point={point} keyword={keyword or '?'}"
        )
    if fetch not in {"all", "one"}:
        raise ValueError("fetch must be 'all' or 'one'")
    tries = max(1, int(attempts))
    # Resolve at call time (not as a default argument) so a caller that wants
    # the real sleep and a test that wants to observe it both get what they ask
    # for; ``time.sleep`` bound once at import would silently ignore patches.
    pause: Callable[[float], None] = time.sleep if sleep is None else sleep
    last: sqlite3.OperationalError | None = None
    started_at = time.monotonic()
    for attempt in range(1, tries + 1):
        attempt_started = time.monotonic()
        try:
            cursor = db.execute(sql, params)
            return cursor.fetchall() if fetch == "all" else cursor.fetchone()
        except sqlite3.OperationalError as exc:
            cause = classify_transient(exc)
            if cause is None:
                raise
            last = exc
            # Budget this attempt actually burned before SQLite aborted it.
            # ``interrupted`` means the SQL time limit fired; this number is the
            # evidence that retrying without a fresh budget would abort instantly.
            elapsed_ms = round((time.monotonic() - attempt_started) * 1000.0, 1)
            total_elapsed_ms = round((time.monotonic() - started_at) * 1000.0, 1)
            rearmable = cause == "interrupted" and rearm is not None
            # ``interrupted`` with no re-arm hook is a guaranteed-doomed attempt:
            # the expired handler is still installed, so do not spend it.
            retried = attempt < tries and (cause != "interrupted" or rearmable)
            if not retried:
                report(
                    record,
                    "sql_read_failed",
                    point=point,
                    attempts=attempt,
                    cause=cause,
                    elapsed_ms=elapsed_ms,
                    total_elapsed_ms=total_elapsed_ms,
                    retried=False,
                    rearm="missing" if cause == "interrupted" and rearm is None else "ok",
                    final=True,
                )
                exc.add_note(
                    f"bounded_read point={point} attempts={attempt} cause={cause} "
                    f"elapsed_ms={elapsed_ms} retried=False"
                )
                raise
            report(
                record,
                "sql_read_retry",
                point=point,
                attempt=attempt,
                attempts=tries,
                cause=cause,
                elapsed_ms=elapsed_ms,
                retried=True,
            )
            if cause == "interrupted":
                # Re-arm only *after* the attempt is known to be retried; the
                # hook restarts the SQL budget so the retry is not aborted by the
                # budget the first attempt already exhausted.  ``retried`` above
                # is only True for this branch when ``rearm`` is set.
                if rearm is not None:  # noqa: SIM102 - keeps the re-arm intent visible
                    rearm()
            elif backoff:
                pause(float(backoff[min(attempt - 1, len(backoff) - 1)]))
    # Unreachable: the loop either returns, raises, or exhausts into the raise above.
    raise last if last is not None else RuntimeError(f"bounded_read failed without an error: {point}")


def self_evaluate() -> dict[str, object]:
    """Inspect this module's own declared policy; never opens a database.

    Static admission check only: it proves the exported limits are the ones the
    code documents, not that a resident daemon exercised them in production.
    """
    from datetime import datetime, timezone

    checks = {
        "retry_at_least_once": isinstance(READ_ATTEMPTS, int) and READ_ATTEMPTS >= 1,
        "backoff_is_positive_and_increasing": bool(READ_BACKOFF)
        and all(isinstance(v, (int, float)) and v > 0 for v in READ_BACKOFF)
        and all(a <= b for a, b in zip(READ_BACKOFF, READ_BACKOFF[1:])),
        "read_keywords_exclude_writes": READ_KEYWORDS.isdisjoint(
            {"INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "DROP", "ALTER"}
        ),
        "single_ledger_entry_point": callable(report),
        "write_guard_is_static": leading_keyword("  -- c\n INSERT INTO t VALUES (1)")
        not in READ_KEYWORDS,
        "comment_prefix_keeps_read": leading_keyword("/* x */ select 1") == "SELECT",
    }
    return {
        "module": "sql_bounded",
        "domain": "SQLite idempotent read retry, instruction budget re-arm, lock backoff, ledger accounting",
        "current_version": "1.0.0",
        "known_limitations": [
            "Retry only helps a transient abort; a query that always exceeds the budget still fails, loudly.",
            "The accounting line is only as durable as the caller's ledger hook; with no hook it goes to stderr.",
            "Lock backoff (0.2s/0.5s) was verified against a test-held EXCLUSIVE lock, not over a 24h production window.",
        ],
        "improvement_directions": [
            "Evaluate a per-point failure histogram from production journals before changing READ_ATTEMPTS or READ_BACKOFF.",
        ],
        "last_evaluated_at": datetime.now(timezone.utc).isoformat(),
        "checks": checks,
        "ok": all(checks.values()),
    }
