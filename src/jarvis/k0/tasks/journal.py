"""Append-only ledger for task-layer K0 jobs.

Two tables in their own SQLite file (``<root>/journal/k0_tasks.sqlite3``):

``k0_jobs``
    one row per job id; state transitions are compare-and-set so a duplicate or
    racing runner cannot move a job twice, and the recorded request digest makes
    a re-submit of a *different* payload with the same id a hard conflict.

``k0_job_events``
    the human-readable trail (submit / start / finish / reject / cancel),
    protected by triggers that reject UPDATE and DELETE. This is the ledger the
    report and the reviewers read.

The ledger is deliberately not part of the frozen contract schema: contract
DDL lives in ``jarvis.k0._schema_sql`` and is validated against
``contracts/draft/sqlite_schema.yaml``. Keeping the task ledger in its own file
means new task kinds cannot perturb that contract by accident.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from .errors import TaskRejected

SCHEMA_VERSION = 1

STATE_PENDING = "PENDING"
STATE_RUNNING = "RUNNING"
STATE_REVIEWING = "REVIEWING"
STATE_SUCCEEDED = "SUCCEEDED"
STATE_FAILED = "FAILED"
STATE_CANCELED = "CANCELED"
STATE_REJECTED = "REJECTED"
STATE_UNKNOWN = "UNKNOWN"

TERMINAL_STATES = (
    STATE_SUCCEEDED,
    STATE_FAILED,
    STATE_CANCELED,
    STATE_REJECTED,
    STATE_UNKNOWN,
)
CANCELABLE_STATES = (STATE_PENDING, STATE_RUNNING, STATE_REVIEWING)

# Adjustable retention for executed but unaccepted reviews; not a retry lease.
UNRESOLVED_REVIEW_DEDUP_WINDOW_MS = 24 * 60 * 60 * 1000
UNRESOLVED_REVIEW_ERRORS = (
    "review_worker_errors_exhausted",
    "review_deadline_exceeded",
    "review_journal_unavailable",
)


def review_unresolved(row: Mapping[str, Any]) -> bool:
    return (
        row["state"] == STATE_UNKNOWN
        and bool(row["effect_applied"])
        and row["error_code"] in UNRESOLVED_REVIEW_ERRORS
    )


def _review_candidate_filter(stamp: int) -> tuple[str, tuple[Any, ...]]:
    """One clock/window/resolution rule for replay and the current status view."""
    errors = ",".join("?" for _ in UNRESOLVED_REVIEW_ERRORS)
    predicate = (
        "state = ? OR (state = ? AND effect_applied = 1 "
        f"AND error_code IN ({errors}) AND COALESCE(finished_ms, created_ms) > ? "
        "AND NOT EXISTS (SELECT 1 FROM k0_job_events e "
        "WHERE e.job_id = k0_jobs.job_id "
        "AND e.event = 'redteam.review_resolved' AND e.actor = 'sir'))"
    )
    return predicate, (
        STATE_REVIEWING,
        STATE_UNKNOWN,
        *UNRESOLVED_REVIEW_ERRORS,
        stamp - UNRESOLVED_REVIEW_DEDUP_WINDOW_MS,
    )


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS k0_jobs (
    job_id             TEXT PRIMARY KEY,
    kind               TEXT NOT NULL,
    request_digest     TEXT NOT NULL,
    request_json       TEXT NOT NULL,
    state              TEXT NOT NULL,
    release            TEXT NOT NULL,
    network            INTEGER NOT NULL DEFAULT 0,
    timeout_s          REAL NOT NULL,
    max_output_bytes   INTEGER NOT NULL,
    origin_json        TEXT NOT NULL,
    created_ms         INTEGER NOT NULL,
    started_ms         INTEGER,
    finished_ms        INTEGER,
    deadline_ms        INTEGER,
    attempts           INTEGER NOT NULL DEFAULT 0,
    output_bytes       INTEGER,
    result_json        TEXT,
    error_code         TEXT,
    error_detail       TEXT,
    effect_applied     INTEGER NOT NULL DEFAULT 0,
    cancel_requested_ms INTEGER,
    cancel_reason      TEXT,
    cancel_actor       TEXT
);
CREATE INDEX IF NOT EXISTS k0_jobs_state_idx ON k0_jobs (state, created_ms);
CREATE TABLE IF NOT EXISTS k0_job_events (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id     TEXT NOT NULL,
    event      TEXT NOT NULL,
    actor      TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    at_ms      INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS k0_job_events_job_idx ON k0_job_events (job_id, seq);
CREATE TRIGGER IF NOT EXISTS k0_job_events_no_update
    BEFORE UPDATE ON k0_job_events
BEGIN
    SELECT RAISE(ABORT, 'k0_job_events is append-only');
END;
CREATE TRIGGER IF NOT EXISTS k0_job_events_no_delete
    BEFORE DELETE ON k0_job_events
BEGIN
    SELECT RAISE(ABORT, 'k0_job_events is append-only');
END;
CREATE TABLE IF NOT EXISTS k0_device_commands (
    envelope_id     TEXT PRIMARY KEY,
    job_id          TEXT NOT NULL,
    device_id       TEXT NOT NULL,
    command         TEXT NOT NULL,
    params_json     TEXT NOT NULL,
    envelope_json   TEXT NOT NULL,
    envelope_sha256 TEXT NOT NULL,
    deadline_ms     INTEGER NOT NULL,
    created_ms      INTEGER NOT NULL,
    actor           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS k0_device_commands_job_idx ON k0_device_commands (job_id);
CREATE TABLE IF NOT EXISTS k0_device_command_events (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    envelope_id TEXT NOT NULL,
    event       TEXT NOT NULL,
    actor       TEXT NOT NULL,
    detail_json TEXT NOT NULL,
    at_ms       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS k0_device_command_events_idx
    ON k0_device_command_events (envelope_id, seq);
CREATE TRIGGER IF NOT EXISTS k0_device_commands_no_update
    BEFORE UPDATE ON k0_device_commands
BEGIN
    SELECT RAISE(ABORT, 'k0_device_commands is append-only');
END;
CREATE TRIGGER IF NOT EXISTS k0_device_commands_no_delete
    BEFORE DELETE ON k0_device_commands
BEGIN
    SELECT RAISE(ABORT, 'k0_device_commands is append-only');
END;
CREATE TRIGGER IF NOT EXISTS k0_device_command_events_no_update
    BEFORE UPDATE ON k0_device_command_events
BEGIN
    SELECT RAISE(ABORT, 'k0_device_command_events is append-only');
END;
CREATE TRIGGER IF NOT EXISTS k0_device_command_events_no_delete
    BEFORE DELETE ON k0_device_command_events
BEGIN
    SELECT RAISE(ABORT, 'k0_device_command_events is append-only');
END;
CREATE TABLE IF NOT EXISTS k0_self_inits (
    seq              INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id           TEXT NOT NULL,
    kind             TEXT NOT NULL,
    params_json      TEXT NOT NULL,
    session_id       TEXT NOT NULL,
    turn_id          TEXT NOT NULL,
    round_index      INTEGER NOT NULL,
    intent_seq       INTEGER NOT NULL,
    utterance_sha256 TEXT NOT NULL,
    utterance_excerpt TEXT NOT NULL,
    decision         TEXT NOT NULL,
    code             TEXT,
    detail           TEXT,
    actor            TEXT NOT NULL,
    at_ms            INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS k0_self_inits_job_idx ON k0_self_inits (job_id, seq);
CREATE INDEX IF NOT EXISTS k0_self_inits_turn_idx
    ON k0_self_inits (session_id, turn_id, round_index);
CREATE TRIGGER IF NOT EXISTS k0_self_inits_no_update
    BEFORE UPDATE ON k0_self_inits
BEGIN
    SELECT RAISE(ABORT, 'k0_self_inits is append-only');
END;
CREATE TRIGGER IF NOT EXISTS k0_self_inits_no_delete
    BEFORE DELETE ON k0_self_inits
BEGIN
    SELECT RAISE(ABORT, 'k0_self_inits is append-only');
END;
CREATE TABLE IF NOT EXISTS k0_cursors (
    name    TEXT PRIMARY KEY,
    at_ms   INTEGER NOT NULL,
    job_id  TEXT NOT NULL DEFAULT ''
);
"""


def now_ms() -> int:
    return int(time.time() * 1000)


def _dumps(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _loads(raw: str | None) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:  # pragma: no cover - defensive
        return None


class Journal:
    """Ledger operations; every write is a single immediate transaction."""

    def __init__(self, path: Path, *, clock: Callable[[], int] = now_ms) -> None:
        self.path = Path(path)
        self._clock = clock
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = self._connect()
        try:
            with connection:
                connection.executescript(SCHEMA_SQL)
        finally:
            connection.close()

    # -- plumbing -----------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.path), timeout=5.0, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA busy_timeout = 5000")
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def _now(self) -> int:
        return int(self._clock())

    @staticmethod
    def _event(
        connection: sqlite3.Connection,
        job_id: str,
        event: str,
        actor: str,
        payload: Mapping[str, Any],
        at_ms: int,
    ) -> None:
        connection.execute(
            "INSERT INTO k0_job_events (job_id, event, actor, payload_json, at_ms) VALUES (?, ?, ?, ?, ?)",
            (job_id, event, actor, _dumps(dict(payload)), at_ms),
        )

    # -- submit -------------------------------------------------------
    def _semantic_replay(
        self, connection: sqlite3.Connection, *, kind: str, request: Mapping[str, Any], stamp: int
    ) -> dict[str, Any] | None:
        # Keep same-id digests strict, but turn/session provenance is not an action.
        semantic = {k: v for k, v in request.items() if k not in {"job_id", "origin"}}
        predicate, params = _review_candidate_filter(stamp)
        candidates = connection.execute(
            "SELECT * FROM k0_jobs WHERE kind = ? AND ("
            + predicate
            + ") ORDER BY created_ms, job_id",
            (kind, *params),
        ).fetchall()
        for candidate in candidates:
            stored = json.loads(candidate["request_json"])
            if {k: v for k, v in stored.items() if k not in {"job_id", "origin"}} == semantic:
                return dict(candidate)
        return None

    def resolve_review(
        self,
        job_id: str,
        *,
        actor: str,
        reason: str,
        apply: bool = False,
        source: str = "manual",
        message_id: str = "",
    ) -> dict[str, Any]:
        """Trusted Sir ingress only: release semantic replay, not job identity.

        A resolution acknowledges the previous effect; it neither approves its
        output nor re-runs it. The ingress, not request-supplied metadata, must
        authenticate Sir before calling with actor='sir'.
        """
        if actor != "sir":
            raise TaskRejected("review_resolution_forbidden", "Sir confirmation required")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 1000:
            raise TaskRejected("invalid_review_resolution", "explicit reason required")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM k0_jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None or not review_unresolved(row):
                raise TaskRejected(
                    "review_resolution_not_eligible", "not an executed unresolved UNKNOWN job"
                )
            existing = (
                connection.execute(
                    "SELECT 1 FROM k0_job_events WHERE job_id = ? "
                    "AND event = 'redteam.review_resolved' AND actor = 'sir' LIMIT 1",
                    (job_id,),
                ).fetchone()
                is not None
            )
            if apply and not existing:
                self._event(
                    connection,
                    job_id,
                    "redteam.review_resolved",
                    "sir",
                    {
                        "reason": reason.strip(),
                        "source": source,
                        "message_id": message_id,
                        "previous_state": row["state"],
                        "previous_error_code": row["error_code"],
                        "effect_applied": True,
                        "scope": "semantic_replay_only",
                    },
                    self._now(),
                )
            connection.execute("COMMIT")
            return {
                "job_id": job_id,
                "dry_run": not apply,
                "resolved": existing or apply,
                "already_resolved": existing,
                "scope": "semantic_replay_only",
            }
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()

    def replay(
        self,
        *,
        job_id: str,
        kind: str,
        request_digest: str,
        request: Mapping[str, Any],
        actor: str = "submitter",
    ) -> dict[str, Any] | None:
        """Preflight before K1 writes planned; register rechecks under its write lock."""
        stamp = self._now()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM k0_jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is not None:
                if row["kind"] != kind or row["request_digest"] != request_digest:
                    self._event(
                        connection,
                        job_id,
                        "submit.conflict",
                        actor,
                        {"incoming_digest": request_digest, "incoming_kind": kind},
                        stamp,
                    )
                    connection.execute("COMMIT")
                    raise TaskRejected(
                        "request_conflict",
                        f"job id {job_id} already exists with a different payload",
                    )
                found = dict(row)
            else:
                found = self._semantic_replay(connection, kind=kind, request=request, stamp=stamp)
            if found is not None:
                self._event(
                    connection,
                    found["job_id"],
                    "submit.replay",
                    actor,
                    {"incoming_job_id": job_id, "request_digest": request_digest},
                    stamp,
                )
            connection.execute("COMMIT")
            return found
        finally:
            connection.close()

    def register(
        self,
        *,
        job_id: str,
        kind: str,
        request_digest: str,
        request: Mapping[str, Any],
        release: str,
        network: bool,
        timeout_s: float,
        max_output_bytes: int,
        origin: Mapping[str, Any],
        actor: str = "submitter",
        review_ids: tuple[str, ...] = (),
    ) -> tuple[dict[str, Any], bool]:
        """Insert the job, or recognise an idempotent replay.

        Returns ``(row, created)``. A same-id/different-payload submit raises
        :class:`TaskRejected` and is journalled against the existing job.
        """

        stamp = self._now()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM k0_jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is not None:
                same = row["request_digest"] == request_digest and row["kind"] == kind
                if same:
                    self._event(
                        connection,
                        job_id,
                        "submit.replay",
                        actor,
                        {"request_digest": request_digest},
                        stamp,
                    )
                    connection.execute("COMMIT")
                    return dict(row), False
                self._event(
                    connection,
                    job_id,
                    "submit.conflict",
                    actor,
                    {
                        "existing_digest": row["request_digest"],
                        "incoming_digest": request_digest,
                        "incoming_kind": kind,
                    },
                    stamp,
                )
                connection.execute("COMMIT")
                raise TaskRejected(
                    "request_conflict",
                    f"job id {job_id} already exists with a different payload",
                )
            candidate = self._semantic_replay(connection, kind=kind, request=request, stamp=stamp)
            if candidate is not None:
                self._event(
                    connection,
                    candidate["job_id"],
                    "submit.replay",
                    actor,
                    {"incoming_job_id": job_id, "request_digest": request_digest},
                    stamp,
                )
                connection.execute("COMMIT")
                return candidate, False
            connection.execute(
                "INSERT INTO k0_jobs (job_id, kind, request_digest, request_json, state, release,"
                " network, timeout_s, max_output_bytes, origin_json, created_ms, attempts)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                (
                    job_id,
                    kind,
                    request_digest,
                    _dumps(dict(request)),
                    STATE_PENDING,
                    release,
                    1 if network else 0,
                    timeout_s,
                    max_output_bytes,
                    _dumps(dict(origin)),
                    stamp,
                ),
            )
            self._event(
                connection,
                job_id,
                "submit",
                actor,
                {
                    "kind": kind,
                    "request_digest": request_digest,
                    "k1_review_ids": list(review_ids),
                },
                stamp,
            )
            row = connection.execute("SELECT * FROM k0_jobs WHERE job_id = ?", (job_id,)).fetchone()
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()
        return dict(row), True

    def record_rejection(
        self,
        *,
        job_id: str,
        kind: str,
        request_digest: str,
        request: Mapping[str, Any],
        origin: Mapping[str, Any],
        code: str,
        detail: str,
        actor: str = "submitter",
    ) -> dict[str, Any]:
        """Record a job that never ran; the row exists so the refusal is traceable."""

        stamp = self._now()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT * FROM k0_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if existing is not None:
                self._event(
                    connection,
                    job_id,
                    "reject.duplicate",
                    actor,
                    {"code": code, "detail": detail, "incoming_digest": request_digest},
                    stamp,
                )
                connection.execute("COMMIT")
                return dict(existing)
            connection.execute(
                "INSERT INTO k0_jobs (job_id, kind, request_digest, request_json, state, release,"
                " network, timeout_s, max_output_bytes, origin_json, created_ms, finished_ms,"
                " attempts, error_code, error_detail, effect_applied)"
                " VALUES (?, ?, ?, ?, ?, ?, 0, 0, 0, ?, ?, ?, 0, ?, ?, 0)",
                (
                    job_id,
                    kind,
                    request_digest,
                    _dumps(dict(request)),
                    STATE_REJECTED,
                    str(request.get("release", "shadow")),
                    _dumps(dict(origin)),
                    stamp,
                    stamp,
                    code,
                    detail,
                ),
            )
            self._event(
                connection, job_id, "reject", actor, {"code": code, "detail": detail}, stamp
            )
            row = connection.execute("SELECT * FROM k0_jobs WHERE job_id = ?", (job_id,)).fetchone()
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()
        return dict(row)

    # -- transitions ---------------------------------------------------
    def transition(
        self,
        job_id: str,
        to_state: str,
        *,
        expect: Iterable[str],
        actor: str = "runner",
        event: str | None = None,
        payload: Mapping[str, Any] | None = None,
        **fields: Any,
    ) -> bool:
        """Compare-and-set a state change; returns False when the CAS lost."""

        expected = tuple(expect)
        if not expected:
            raise ValueError("expect must name at least one state")
        if to_state == STATE_RUNNING and event != "start":
            # "Never dispatched" is proven by the absence of a start event, so a
            # RUNNING transition under any other name would silently make an
            # executed job look unexecuted (rrtp8 medium). Refuse instead of
            # recording evidence the accounting layer cannot read.
            raise ValueError("transition into RUNNING must be journalled as start")
        assignments = ["state = ?"]
        values: list[Any] = [to_state]
        for key, value in fields.items():
            if key not in {
                "started_ms",
                "finished_ms",
                "deadline_ms",
                "attempts",
                "output_bytes",
                "result_json",
                "error_code",
                "error_detail",
                "effect_applied",
                "cancel_requested_ms",
                "cancel_reason",
                "cancel_actor",
            }:
                raise ValueError(f"unsupported job field {key}")
            assignments.append(f"{key} = ?")
            values.append(value)
        placeholders = ",".join("?" for _ in expected)
        stamp = self._now()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            # Cancellation recheck and delivery CAS share one write transaction.
            current = connection.execute(
                "SELECT state, cancel_requested_ms FROM k0_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if (
                current
                and current["state"] == STATE_REVIEWING
                and current["cancel_requested_ms"] is not None
                and to_state in (STATE_SUCCEEDED, STATE_FAILED)
            ):
                to_state = STATE_CANCELED
                values[0] = to_state
                event = "cancel.too_late"
                payload = {**dict(payload or {}), "state": to_state}
                for key, value in (
                    ("error_code", "canceled_after_completion"),
                    ("error_detail", "canceled while reviewing; result retained for audit"),
                ):
                    assignment = f"{key} = ?"
                    if assignment in assignments:
                        values[assignments.index(assignment)] = value
                    else:
                        assignments.append(assignment)
                        values.append(value)
            cursor = connection.execute(
                f"UPDATE k0_jobs SET {', '.join(assignments)}"
                f" WHERE job_id = ? AND state IN ({placeholders})",
                (*values, job_id, *expected),
            )
            changed = cursor.rowcount == 1
            if changed and event:
                self._event(connection, job_id, event, actor, dict(payload or {}), stamp)
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()
        return changed

    def claim_review(
        self, job_id: str, *, actor: str, owner: str, now_ms: int, timeout_ms: int
    ) -> dict[str, Any] | None:
        """CAS review ownership via append-only events, without schema changes.

        A live process owns its claim across runner instances. Dead processes
        can be recovered immediately; expired claims only finalize, never review
        again. BEGIN IMMEDIATE serializes independent Journal connections.
        """
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM k0_jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None or row["state"] != STATE_REVIEWING:
                connection.execute("COMMIT")
                return None
            events = connection.execute(
                "SELECT event, payload_json, at_ms FROM k0_job_events WHERE job_id = ?"
                " AND event IN ('redteam.review_queued', 'redteam.review_claimed',"
                " 'redteam.review_released') ORDER BY seq",
                (job_id,),
            ).fetchall()
            queued_ms = int(events[0]["at_ms"]) if events else now_ms
            deadline_ms = queued_ms + timeout_ms
            claims = [e for e in events if e["event"] != "redteam.review_queued"]
            if claims and claims[-1]["event"] == "redteam.review_claimed":
                prior = _loads(claims[-1]["payload_json"]) or {}
                if now_ms < deadline_ms:
                    pid = int(prior.get("pid") or 0)
                    try:
                        if pid > 0:
                            os.kill(pid, 0)
                            connection.execute("COMMIT")
                            return None
                    except ProcessLookupError:
                        pass
                    except PermissionError:
                        connection.execute("COMMIT")
                        return None
            self._event(
                connection,
                job_id,
                "redteam.review_claimed",
                actor,
                {"owner": owner, "pid": os.getpid(), "deadline_ms": deadline_ms},
                now_ms,
            )
            connection.execute("COMMIT")
            return {"deadline_ms": deadline_ms}
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()

    def event(
        self,
        job_id: str,
        event: str,
        *,
        actor: str = "runner",
        payload: Mapping[str, Any] | None = None,
    ) -> None:
        stamp = self._now()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            self._event(connection, job_id, event, actor, dict(payload or {}), stamp)
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()

    # -- cancel --------------------------------------------------------
    def request_cancel(self, job_id: str, *, actor: str, reason: str) -> bool:
        """Mark a cancel request; returns False when the job is not cancelable."""

        stamp = self._now()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                "UPDATE k0_jobs SET cancel_requested_ms = ?, cancel_reason = ?, cancel_actor = ?"
                " WHERE job_id = ? AND cancel_requested_ms IS NULL AND state IN (?, ?, ?)",
                (stamp, reason, actor, job_id, *CANCELABLE_STATES),
            )
            if cursor.rowcount != 1:
                connection.execute("COMMIT")
                return False
            self._event(connection, job_id, "cancel.requested", actor, {"reason": reason}, stamp)
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()
        return True

    def cancel_requested(self, job_id: str) -> bool:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT cancel_requested_ms FROM k0_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
        finally:
            connection.close()
        return bool(row and row["cancel_requested_ms"])

    # -- reads ---------------------------------------------------------
    def get(self, job_id: str) -> dict[str, Any] | None:
        connection = self._connect()
        try:
            row = connection.execute("SELECT * FROM k0_jobs WHERE job_id = ?", (job_id,)).fetchone()
        finally:
            connection.close()
        return dict(row) if row else None

    def review_snapshot(self, *, limit: int = 50) -> tuple[list[dict[str, Any]], int]:
        """Bound status material without silently losing the undisplayed count."""
        connection = self._connect()
        try:
            connection.execute("BEGIN")
            predicate, params = _review_candidate_filter(self._now())
            total = connection.execute(
                "SELECT COUNT(*) FROM k0_jobs WHERE " + predicate, params
            ).fetchone()[0]
            rows = connection.execute(
                "SELECT * FROM k0_jobs WHERE "
                + predicate
                + " ORDER BY created_ms DESC, job_id DESC LIMIT ?",
                (*params, min(50, max(0, int(limit)))),
            ).fetchall()
            return [dict(row) for row in rows], total - len(rows)
        finally:
            connection.close()

    def jobs(self, *, state: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        connection = self._connect()
        try:
            if state:
                rows = connection.execute(
                    "SELECT * FROM k0_jobs WHERE state = ? ORDER BY created_ms DESC, job_id DESC LIMIT ?",
                    (state, int(limit)),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM k0_jobs ORDER BY created_ms DESC, job_id DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
        finally:
            connection.close()
        return [dict(row) for row in rows]

    def pending(self, *, limit: int = 10) -> list[dict[str, Any]]:
        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT * FROM k0_jobs WHERE state = ? ORDER BY created_ms ASC, job_id ASC LIMIT ?",
                (STATE_PENDING, int(limit)),
            ).fetchall()
        finally:
            connection.close()
        return [dict(row) for row in rows]

    def events(self, job_id: str) -> list[dict[str, Any]]:
        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT seq, job_id, event, actor, payload_json, at_ms FROM k0_job_events"
                " WHERE job_id = ? ORDER BY seq ASC",
                (job_id,),
            ).fetchall()
        finally:
            connection.close()
        result = []
        for row in rows:
            item = dict(row)
            item["payload"] = _loads(item.pop("payload_json")) or {}
            result.append(item)
        return result

    def recent_events(self, *, event: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        connection = self._connect()
        try:
            if event:
                rows = connection.execute(
                    "SELECT seq, job_id, event, actor, payload_json, at_ms FROM k0_job_events"
                    " WHERE event = ? ORDER BY seq DESC LIMIT ?",
                    (event, int(limit)),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT seq, job_id, event, actor, payload_json, at_ms FROM k0_job_events"
                    " ORDER BY seq DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
        finally:
            connection.close()
        result = []
        for row in rows:
            item = dict(row)
            item["payload"] = _loads(item.pop("payload_json")) or {}
            result.append(item)
        return result

    def results_since(self, *, since_ms: int = 0, limit: int = 20) -> list[dict[str, Any]]:
        """Finished jobs whose result has not been consumed yet (write-back feed)."""

        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT * FROM k0_jobs WHERE finished_ms IS NOT NULL AND finished_ms > ?"
                " AND state IN (?, ?, ?) ORDER BY finished_ms ASC LIMIT ?",
                (int(since_ms), STATE_SUCCEEDED, STATE_FAILED, STATE_UNKNOWN, int(limit)),
            ).fetchall()
        finally:
            connection.close()
        return [dict(row) for row in rows]

    # -- recovery ------------------------------------------------------
    def recover_unfinished(self) -> list[str]:
        """Quarantine jobs that were RUNNING when the process died.

        Their side effects are unknown, so they go to UNKNOWN with
        ``effect_applied = 1`` and are never replayed automatically.
        """

        recovered: list[str] = []
        for row in self.jobs(state=STATE_RUNNING, limit=100):
            job_id = row["job_id"]
            changed = self.transition(
                job_id,
                STATE_UNKNOWN,
                expect=(STATE_RUNNING,),
                actor="recovery",
                event="recover.unknown",
                payload={"reason": "process restarted while job was running"},
                finished_ms=self._now(),
                error_code="unknown_outcome",
                error_detail="job was RUNNING when the executor restarted; effect not reconciled",
                effect_applied=1,
            )
            if changed:
                recovered.append(job_id)
        return recovered

    def file_size(self) -> int:
        try:
            return os.stat(self.path).st_size
        except OSError:  # pragma: no cover
            return 0

    # -- device envelopes ---------------------------------------------
    def record_device_command(
        self,
        envelope: Mapping[str, Any],
        *,
        actor: str,
        envelope_sha256: str,
    ) -> None:
        """Insert one server-side device envelope (rows are never updated)."""

        envelope_id = str(envelope["envelope_id"])
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    "INSERT INTO k0_device_commands (envelope_id, job_id, device_id, command,"
                    " params_json, envelope_json, envelope_sha256, deadline_ms, created_ms, actor)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        envelope_id,
                        str(envelope["job_id"]),
                        str(envelope["device_id"]),
                        str(envelope["command"]),
                        _dumps(envelope.get("params") or {}),
                        _dumps(envelope),
                        envelope_sha256,
                        int(envelope["deadline_ms"]),
                        self._now(),
                        actor,
                    ),
                )
                connection.execute(
                    "INSERT INTO k0_device_command_events (envelope_id, event, actor,"
                    " detail_json, at_ms) VALUES (?, 'queued', ?, ?, ?)",
                    (envelope_id, actor, _dumps({"job_id": str(envelope["job_id"])}), self._now()),
                )
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
        finally:
            connection.close()

    def device_command_event(
        self,
        envelope_id: str,
        event: str,
        *,
        actor: str,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        connection = self._connect()
        try:
            exists = connection.execute(
                "SELECT 1 FROM k0_device_commands WHERE envelope_id = ?", (envelope_id,)
            ).fetchone()
            if exists is None:
                raise KeyError(envelope_id)
            connection.execute(
                "INSERT INTO k0_device_command_events (envelope_id, event, actor, detail_json, at_ms)"
                " VALUES (?, ?, ?, ?, ?)",
                (envelope_id, event, actor, _dumps(dict(detail or {})), self._now()),
            )
        finally:
            connection.close()

    def device_command(self, envelope_id: str) -> dict[str, Any] | None:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT * FROM k0_device_commands WHERE envelope_id = ?", (envelope_id,)
            ).fetchone()
            if row is None:
                return None
            events = connection.execute(
                "SELECT seq, event, actor, detail_json, at_ms FROM k0_device_command_events"
                " WHERE envelope_id = ? ORDER BY seq ASC",
                (envelope_id,),
            ).fetchall()
        finally:
            connection.close()
        item = dict(row)
        item["params"] = _loads(item.pop("params_json")) or {}
        item["envelope"] = _loads(item.pop("envelope_json")) or {}
        item["events"] = [
            {
                "seq": event["seq"],
                "event": event["event"],
                "actor": event["actor"],
                "detail": _loads(event["detail_json"]) or {},
                "at_ms": event["at_ms"],
            }
            for event in events
        ]
        item["state"] = item["events"][-1]["event"] if item["events"] else "unknown"
        return item

    def device_commands(self, *, state: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT envelope_id FROM k0_device_commands ORDER BY created_ms DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        finally:
            connection.close()
        items = [item for item in (self.device_command(row["envelope_id"]) for row in rows) if item]
        if state is not None:
            items = [item for item in items if item["state"] == state]
        return items

    # -- self-initiated jobs -------------------------------------------
    def record_self_init(
        self,
        *,
        job_id: str,
        kind: str,
        params: Mapping[str, Any],
        session_id: str,
        turn_id: str,
        round_index: int,
        intent_seq: int,
        utterance_sha256: str,
        utterance_excerpt: str,
        decision: str,
        actor: str,
        code: str | None = None,
        detail: str | None = None,
    ) -> None:
        """Append one self-initiation record: which thought asked for what.

        Refusals land here too, so a request that never became a job is still
        attributable to a turn. The table is append-only by trigger.
        """

        connection = self._connect()
        try:
            connection.execute(
                "INSERT INTO k0_self_inits (job_id, kind, params_json, session_id, turn_id,"
                " round_index, intent_seq, utterance_sha256, utterance_excerpt, decision,"
                " code, detail, actor, at_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    job_id,
                    kind,
                    _dumps(dict(params)),
                    session_id,
                    turn_id,
                    int(round_index),
                    int(intent_seq),
                    utterance_sha256,
                    utterance_excerpt,
                    decision,
                    code,
                    detail,
                    actor,
                    self._now(),
                ),
            )
        finally:
            connection.close()

    def self_inits(
        self, *, job_id: str | None = None, session_id: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM k0_self_inits"
        clauses: list[str] = []
        args: list[Any] = []
        if job_id is not None:
            clauses.append("job_id = ?")
            args.append(job_id)
        if session_id is not None:
            clauses.append("session_id = ?")
            args.append(session_id)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY seq ASC LIMIT ?"
        args.append(int(limit))
        connection = self._connect()
        try:
            rows = connection.execute(sql, tuple(args)).fetchall()
        finally:
            connection.close()
        items = []
        for row in rows:
            item = dict(row)
            item["params"] = _loads(item.pop("params_json")) or {}
            items.append(item)
        return items

    # -- write-back cursor ---------------------------------------------
    def cursor(self, name: str) -> tuple[int, str]:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT at_ms, job_id FROM k0_cursors WHERE name = ?", (name,)
            ).fetchone()
        finally:
            connection.close()
        return (int(row["at_ms"]), str(row["job_id"])) if row else (0, "")

    def set_cursor(self, name: str, *, at_ms: int, job_id: str = "") -> None:
        """Advance a cursor. Never move it backwards: re-reading results is fine,
        silently losing one is not."""

        current_ms, current_job = self.cursor(name)
        if (int(at_ms), str(job_id)) < (current_ms, current_job):
            return
        connection = self._connect()
        try:
            connection.execute(
                "INSERT INTO k0_cursors (name, at_ms, job_id) VALUES (?,?,?)"
                " ON CONFLICT(name) DO UPDATE SET at_ms=excluded.at_ms, job_id=excluded.job_id",
                (name, int(at_ms), str(job_id)),
            )
        finally:
            connection.close()

    def results_after(
        self, *, after_ms: int = 0, after_job: str = "", limit: int = 20
    ) -> list[dict[str, Any]]:
        """Finished jobs after a ``(finished_ms, job_id)`` cursor.

        ``results_since`` compares only on ``finished_ms``; two jobs finishing in
        the same millisecond would make that cursor lose one of them, so the
        write-back feed carries the job id as a tie-breaker.
        """

        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT * FROM k0_jobs WHERE finished_ms IS NOT NULL AND state IN (?, ?, ?)"
                " AND (finished_ms > ? OR (finished_ms = ? AND job_id > ?))"
                " ORDER BY finished_ms ASC, job_id ASC LIMIT ?",
                (
                    STATE_SUCCEEDED,
                    STATE_FAILED,
                    STATE_UNKNOWN,
                    int(after_ms),
                    int(after_ms),
                    str(after_job),
                    int(limit),
                ),
            ).fetchall()
        finally:
            connection.close()
        return [dict(row) for row in rows]
