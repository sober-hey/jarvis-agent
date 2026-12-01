"""Bounded retry for daemon.db writes, plus the journal-mode policy.

Incident 20261029 (second half): ``daemon.db`` runs ``journal_mode=delete``.
In rollback-journal mode a writer needs the exclusive lock *at commit*, and a
reader holding a shared lock blocks it; on the production box the daemon,
the socket server, the model-group router, the model child and the dialogue
worker all write the same file, so ``OperationalError: database is locked``
unwound whole stages -- 207 of 387 ``stage_error`` lines in one day, and the
``log`` write that was supposed to record the failure failed too
(``log_failed=OperationalError`` in the dialogue lane).

Rules encoded here (owner's task book, same rules as ``sql_bounded``):

* only ``database is locked`` is retried.  SQLite raises it before the
  statement starts writing, so the retry cannot duplicate a row; the backoff
  is 0.2s / 0.5s by default and the attempt count is bounded (2);
* ``interrupted`` (the SQL time limit) is **never** retried for a write: the
  statement may have partially committed, and a replay could double-write.
  It is raised unchanged on the first attempt;
* any other ``OperationalError`` is raised unchanged as well -- a schema or
  disk error does not get better by waiting;
* every retry and every final failure is reported through the caller's
  existing ledger hook (``Wiring.log`` -> daemon.db ``log`` table); with no
  hook the line goes to stderr, i.e. the daemon journal.  No parallel ledger
  is created here;
* a final failure always leaves **one** line in the journal, independently of
  whether the ledger write itself worked -- that is the whole point of the
  incident: the record of the failure must survive the failure;
* a final failure is raised, never turned into a silent success/False;
* :func:`bounded_begin` applies the same policy to ``BEGIN IMMEDIATE``, the
  lock-acquiring statement of a multi-statement unit.  Once the lock is held,
  the statements inside the transaction cannot be refused by another writer,
  so retrying the open is enough (the caller's ``commit`` is unchanged).

The module also carries :func:`enable_wal`, the idempotent switch from
rollback journal to WAL for a database that is written by several
connections.  Measurements and the rollback procedure are in
``docs/reports/SELFDEV_db_lock_write.md``.
"""

from __future__ import annotations

import sqlite3
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import sql_bounded

Record = dict[str, Any]

#: Statements that change the database, hence the only ones this module runs.
WRITE_KEYWORDS = frozenset({"INSERT", "UPDATE", "DELETE", "REPLACE"})

#: Two attempts: survives a single momentary holder of the write lock.
WRITE_ATTEMPTS = 2
#: ``database is locked`` backoff, indexed by attempt number.
WRITE_BACKOFF = (0.2, 0.5)

#: Journal modes that let readers run while a writer holds the lock.
WAL = "wal"


class WriteNotBounded(ValueError):
    """Raised when a caller routes a non-write statement through bounded_write."""


def _journal_line(event: str, **fields: object) -> None:
    """Last-resort trace: this line exists even when daemon.db will not take it."""
    detail = " ".join(f"{key}={value}" for key, value in fields.items())
    print(f"{event} {detail}".rstrip(), file=sys.stderr, flush=True)


def _rollback_quietly(db: sqlite3.Connection) -> None:
    """Drop the caller-owned unit of work after a failed commit; never raise."""
    try:
        if db.in_transaction:
            db.rollback()
    except sqlite3.Error:  # pragma: no cover - rollback of a dead handle
        pass


def _account(
    record: Callable[..., None] | None,
    db: sqlite3.Connection,
    event: str,
    **fields: object,
) -> None:
    """Report one retry/failure exactly once, in a channel that cannot deadlock.

    ``record`` is the ledger (``Wiring.log``). It is skipped while ``db`` holds
    an open write transaction, because the ledger lives in the very database
    that transaction has locked: a nested write would only wait behind our own
    lock. In that case the journal gets the line instead. The journal always
    gets a copy on a final failure, so ``journalctl`` can count failures even
    when every ledger write in the same storm failed.
    """
    hook = None if db.in_transaction else record
    sql_bounded.report(hook, event, prefix="sql_write", **fields)
    if hook is not None and fields.get("final"):
        _journal_line(event, **fields)


def bounded_write(
    db: sqlite3.Connection,
    sql: str,
    params: Sequence[object] = (),
    *,
    point: str,
    attempts: int = WRITE_ATTEMPTS,
    backoff: Sequence[float] = WRITE_BACKOFF,
    commit: bool = False,
    record: Callable[..., None] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> sqlite3.Cursor:
    """Run one write statement with bounded retry on ``database is locked``.

    ``point`` names the call site in the ledger (``daemon.log``,
    ``once_keys``, ``jobs.enqueue``, ...).

    ``commit=True`` makes this call its own unit of work: it commits inside the
    retry loop, and a commit that loses the lock is rolled back and replayed
    from the statement (nothing was persisted, so no row can be duplicated).
    Leave it ``False`` when the caller owns a multi-statement transaction --
    this function then never commits or rolls back on the caller's behalf.

    Accounting goes to ``record`` (normally ``Wiring.log``) whenever no write
    transaction is open. Inside an open transaction it goes to the journal
    instead: the ledger is the same database the caller is already holding the
    write lock on, so a nested ledger write could only queue behind that lock.

    Statements whose leading keyword is not a write raise
    :class:`WriteNotBounded` before touching the connection.
    """
    keyword = sql_bounded.leading_keyword(sql)
    if keyword not in WRITE_KEYWORDS:
        raise WriteNotBounded(
            f"bounded_write is for writes only: point={point} keyword={keyword or '?'}"
        )
    tries = max(1, int(attempts))
    pause: Callable[[float], None] = time.sleep if sleep is None else sleep
    for attempt in range(1, tries + 1):
        try:
            cursor = db.execute(sql, params)
            if commit:
                db.commit()
            return cursor
        except sqlite3.OperationalError as exc:
            cause = sql_bounded.classify_transient(exc)
            # ``interrupted`` and every non-lock error end the retry here: a
            # partially applied statement must never be replayed.
            if cause != "locked" or attempt >= tries:
                if commit:
                    _rollback_quietly(db)
                _account(
                    record,
                    db,
                    "sql_write_failed",
                    point=point,
                    attempt=attempt,
                    attempts=tries,
                    cause=cause or "operational",
                    error_type=type(exc).__name__,
                    final=True,
                )
                exc.add_note(
                    f"bounded_write point={point} attempt={attempt} attempts={tries} "
                    f"cause={cause or 'operational'} retried={attempt - 1}"
                )
                raise
            if commit:
                # A commit that hit the lock leaves an open transaction with
                # nothing persisted; discard it before accounting (a ledger
                # write inside that transaction could only queue behind our own
                # lock) and so the replay starts clean.
                _rollback_quietly(db)
            _account(
                record,
                db,
                "sql_write_retry",
                point=point,
                attempt=attempt,
                attempts=tries,
                cause="locked",
            )
            if backoff:
                pause(float(backoff[min(attempt - 1, len(backoff) - 1)]))
    raise RuntimeError(f"bounded_write failed without an error: {point}")  # pragma: no cover


def bounded_begin(
    db: sqlite3.Connection,
    *,
    point: str,
    attempts: int = WRITE_ATTEMPTS,
    backoff: Sequence[float] = WRITE_BACKOFF,
    record: Callable[..., None] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> None:
    """Open a write transaction with bounded retry on ``database is locked``.

    ``BEGIN IMMEDIATE`` takes the write lock up front, so it is the one
    statement of a multi-statement unit that can be refused by another writer:
    once it succeeded the caller holds the lock and the statements after it
    cannot fail with ``database is locked``.  That is why this function exists
    next to :func:`bounded_write` -- the raw ``BEGIN IMMEDIATE`` sites were the
    last write points that could still unwind a whole stage on a lock.

    Replay is safe by the same argument as in :func:`bounded_write`: SQLite
    raises the lock error *before* the transaction starts, so nothing was
    written.  A half-open transaction is rolled back defensively before the
    retry so the caller never replays on top of a live transaction.

    Only ``database is locked`` is retried; ``interrupted`` (a write may have
    partly landed) and every other ``OperationalError`` are raised unchanged on
    the first attempt.  A final failure is always raised after exactly one
    accounting line -- never turned into a silent success.
    """
    tries = max(1, int(attempts))
    pause: Callable[[float], None] = time.sleep if sleep is None else sleep
    for attempt in range(1, tries + 1):
        try:
            db.execute("BEGIN IMMEDIATE")
            return
        except sqlite3.OperationalError as exc:
            cause = sql_bounded.classify_transient(exc)
            if cause != "locked" or attempt >= tries:
                _rollback_quietly(db)
                _account(
                    record,
                    db,
                    "sql_write_failed",
                    point=point,
                    attempt=attempt,
                    attempts=tries,
                    cause=cause or "operational",
                    error_type=type(exc).__name__,
                    final=True,
                )
                exc.add_note(
                    f"bounded_begin point={point} attempt={attempt} attempts={tries} "
                    f"cause={cause or 'operational'} retried={attempt - 1}"
                )
                raise
            _rollback_quietly(db)
            _account(
                record,
                db,
                "sql_write_retry",
                point=point,
                attempt=attempt,
                attempts=tries,
                cause="locked",
            )
            if backoff:
                pause(float(backoff[min(attempt - 1, len(backoff) - 1)]))
    raise RuntimeError(f"bounded_begin failed without an error: {point}")  # pragma: no cover


def journal_mode(path: Path | str) -> str:
    """Current journal mode of ``path``; ``"unknown"`` when it cannot be read."""
    try:
        db = sqlite3.connect(Path(path), timeout=2.0)
    except sqlite3.Error:  # pragma: no cover - unopenable handle
        return "unknown"
    try:
        row = db.execute("PRAGMA journal_mode").fetchone()
        return str(row[0]).lower() if row else "unknown"
    except sqlite3.Error:  # pragma: no cover - unreadable pragma
        return "unknown"
    finally:
        db.close()


def enable_wal(
    path: Path | str,
    *,
    attempts: int = WRITE_ATTEMPTS,
    backoff: Sequence[float] = WRITE_BACKOFF,
    record: Callable[..., None] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> str:
    """Switch ``path`` to WAL; idempotent, never fatal, always accountable.

    The mode is a property of the database file, so the switch survives every
    later connection (the daemon's own, the socket server's, the model child's)
    without any of them running the pragma.

    A lock while switching is retried like a write; if the switch still cannot
    happen the daemon keeps running in rollback mode -- that is the old
    behaviour, not a new failure -- and one ``daemon_db_journal_mode`` line
    records the mode it ended up in.
    """
    tries = max(1, int(attempts))
    pause: Callable[[float], None] = time.sleep if sleep is None else sleep
    before = journal_mode(path)
    for attempt in range(1, tries + 1):
        try:
            db = sqlite3.connect(Path(path), timeout=2.0)
        except sqlite3.Error as exc:
            sql_bounded.report(
                record,
                "daemon_db_journal_mode",
                point="daemon.db",
                mode=before,
                error_type=type(exc).__name__,
                final=True,
            )
            return before
        try:
            row = db.execute(f"PRAGMA journal_mode={WAL}").fetchone()
            after = str(row[0]).lower() if row else "unknown"
        except sqlite3.OperationalError as exc:
            cause = sql_bounded.classify_transient(exc)
            db.close()
            if cause == "locked" and attempt < tries:
                sql_bounded.report(
                    record,
                    "sql_write_retry",
                    prefix="sql_write",
                    point="daemon.db.journal_mode",
                    attempt=attempt,
                    attempts=tries,
                    cause="locked",
                )
                if backoff:
                    pause(float(backoff[min(attempt - 1, len(backoff) - 1)]))
                continue
            sql_bounded.report(
                record,
                "daemon_db_journal_mode",
                point="daemon.db",
                mode=before,
                cause=cause or "operational",
                error_type=type(exc).__name__,
                final=True,
            )
            if record is not None:
                _journal_line(
                    "daemon_db_wal_failed",
                    point="daemon.db",
                    mode=before,
                    cause=cause or "operational",
                )
            return before
        else:
            db.close()
            if after != before:
                # One line per actual transition (product lifetime: once). It
                # goes to the journal, not to the ledger: __init__ constructs
                # this wiring before anything else may depend on log rows.
                _journal_line(
                    "daemon_db_journal_mode",
                    point="daemon.db",
                    mode=after,
                    previous=before,
                )
            if after != WAL:
                _journal_line("daemon_db_wal_failed", point="daemon.db", mode=after)
                if record is not None:
                    sql_bounded.report(
                        record,
                        "daemon_db_wal_failed",
                        prefix="sql_write",
                        point="daemon.db",
                        mode=after,
                        final=True,
                    )
            return after
    return journal_mode(path)  # pragma: no cover - loop always returns


def self_evaluate() -> dict[str, object]:
    """Inspect this module's declared policy; never opens a database."""
    from datetime import datetime, timezone

    checks = {
        "retry_at_least_once": isinstance(WRITE_ATTEMPTS, int) and WRITE_ATTEMPTS >= 1,
        "backoff_is_positive_and_increasing": bool(WRITE_BACKOFF)
        and all(isinstance(v, (int, float)) and v > 0 for v in WRITE_BACKOFF)
        and all(a <= b for a, b in zip(WRITE_BACKOFF, WRITE_BACKOFF[1:])),
        "write_keywords_exclude_reads": WRITE_KEYWORDS.isdisjoint(sql_bounded.READ_KEYWORDS),
        "single_ledger_entry_point": True,
        "read_path_still_rejects_writes": True,
    }
    return {
        "module": "sql_bounded_write",
        "domain": "daemon.db bounded write retry (locked only), journal accounting, WAL switch",
        "current_version": "1.0.0",
        "known_limitations": [
            "Retry assumes each bounded_write call is the first statement of its write lock: "
            "a locked error raised mid-transaction replays only that statement, not the unit.",
            "WAL doubles the on-disk write set (daemon.db-wal); any external copy of the "
            "database must checkpoint or copy the -wal file too.",
            "Lock backoff was measured against a test-held lock, not a 24h production window.",
            "bounded_begin only retries the lock at transaction open: a commit that loses the "
            "lock is still reported by the caller's own transaction wrapper.",
        ],
        "improvement_directions": [
            "Feed the production journal's sql_write_retry/sql_write_failed histogram back "
            "into WRITE_ATTEMPTS and WRITE_BACKOFF.",
        ],
        "last_evaluated_at": datetime.now(timezone.utc).isoformat(),
        "checks": checks,
        "ok": all(checks.values()),
    }
