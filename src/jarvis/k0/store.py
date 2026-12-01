"""K0 storage: contract-derived schema, bounded retry constants, plan/step writes.

The schema is *not* redefined here — ``_schema_sql.SCHEMA_SQL`` is generated from
``contracts/draft/sqlite_schema.yaml`` and checked back against the contract by
``tests/k0/test_schema_matches_contract.py``.

Everything that mutates state goes through ``TaskRepository._write()`` so the
worker flock, the epoch fence and the single transaction (state + events) apply.
Retry bounds are constants in this module: they are deliberately not readable
from the environment, so no deployment can widen them by accident.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from jarvis.k0._schema_sql import SCHEMA_SQL
from jarvis.repository import RepositoryError, TaskRepository

#: Hard, compile-time retry budget for one operation intent (K0 semantics #1).
MAX_ATTEMPTS = 3
#: Deterministic backoff schedule; index = attempt number that just failed.
BACKOFF_MS = (0, 1_000, 4_000)
#: The publisher/identifier prefix for K0 workspace artefacts.
SCHEMA_VERSION = 1


class StoreError(RepositoryError):
    """Rejected K0 store operation."""


def now_ms() -> int:
    return int(time.time() * 1000)


def statements() -> tuple[str, ...]:
    """The contract DDL split into executable statements."""
    return tuple(part.strip() for part in SCHEMA_SQL.split(";") if part.strip())


def open_connection(path: Path) -> sqlite3.Connection:
    """Open (and create) the K0 database with the pragmas the guards rely on."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path), timeout=5.0)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA busy_timeout = 5000")
    return connection


def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
    row = connection.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None and int(row[0]) == 1


def bootstrap(connection: sqlite3.Connection, *, now: int | None = None) -> bool:
    """Create the schema once; return True if this call created it."""
    if _table_exists(connection, "tasks") and _table_exists(connection, "system_control"):
        return False
    stamp = now_ms() if now is None else now
    with connection:
        # The contract DDL has no IF NOT EXISTS; a half-created database must be
        # visible as an error instead of being silently repaired.
        if _table_exists(connection, "schema_version"):
            raise StoreError("database has schema_version but no tasks: refusing to repair")
        for statement in statements():
            connection.execute(statement)
        connection.execute(
            "INSERT INTO system_control "
            "(singleton_id, emergency_stop, backup_mode, worker_epoch, updated_at_ms) "
            "VALUES (1, 0, 0, 0, ?)",
            (stamp,),
        )
    return True


def record_plan(
    repository: TaskRepository,
    *,
    plan: Any,
    steps: Sequence[Mapping[str, Any]],
    target_relpath: str,
    now: int,
) -> None:
    """Bind a freshly planned plan (+ its steps) to the task, atomically."""
    with repository._write():
        repository.connection.execute(
            "INSERT INTO task_plans "
            "(id, task_id, plan_version, state, plan_digest, created_at_ms) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (plan.id, plan.task_id, plan.plan_version, "ACTIVE", plan.plan_digest, now),
        )
        for step in steps:
            repository.connection.execute(
                "INSERT INTO task_steps "
                "(id, task_id, plan_id, ordinal, logical_effect_id, state, required, version) "
                "VALUES (?, ?, ?, ?, ?, 'PENDING', ?, 0)",
                (
                    step["id"],
                    plan.task_id,
                    plan.id,
                    int(step["ordinal"]),
                    step["logical_effect_id"],
                    1 if step["required"] else 0,
                ),
            )
        repository.connection.execute(
            "UPDATE tasks SET active_plan_id = ?, updated_at_ms = ? WHERE id = ?",
            (plan.id, now, plan.task_id),
        )
        repository._event(
            plan.task_id,
            "k0.plan.recorded",
            {"plan_id": plan.id, "plan_digest": plan.plan_digest, "target": target_relpath},
            now,
        )


def plan_row(repository: TaskRepository, task_id: str) -> dict[str, Any] | None:
    row = repository.connection.execute(
        "SELECT id, plan_version, plan_digest, state FROM task_plans "
        "WHERE task_id = ? ORDER BY plan_version DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    if row is None:
        return None
    return {"id": row[0], "plan_version": row[1], "plan_digest": row[2], "state": row[3]}


def step_rows(repository: TaskRepository, task_id: str) -> list[dict[str, Any]]:
    rows = repository.connection.execute(
        "SELECT id, plan_id, ordinal, logical_effect_id, state, required, version "
        "FROM task_steps WHERE task_id = ? ORDER BY ordinal",
        (task_id,),
    ).fetchall()
    return [
        {
            "id": r[0],
            "plan_id": r[1],
            "ordinal": r[2],
            "logical_effect_id": r[3],
            "state": r[4],
            "required": bool(r[5]),
            "version": r[6],
        }
        for r in rows
    ]


def claim_step(repository: TaskRepository, step: Mapping[str, Any], *, now: int) -> dict[str, Any]:
    """PENDING -> CLAIMED, guarded by the row version (single writer wins)."""
    return _step_transition(repository, step, "PENDING", "CLAIMED", now=now)


def complete_step(repository: TaskRepository, step: Mapping[str, Any], *, now: int) -> None:
    """IN_FLIGHT -> COMPLETED after the intent reached VERIFIED."""
    current = _step_row(repository, step["id"])
    if current["state"] == "COMPLETED":
        return
    _step_transition(repository, current, current["state"], "COMPLETED", now=now)


def _step_row(repository: TaskRepository, step_id: str) -> dict[str, Any]:
    row = repository.connection.execute(
        "SELECT id, plan_id, ordinal, logical_effect_id, state, required, version "
        "FROM task_steps WHERE id = ?",
        (step_id,),
    ).fetchone()
    if row is None:
        raise StoreError("unknown step")
    return {
        "id": row[0],
        "plan_id": row[1],
        "ordinal": row[2],
        "logical_effect_id": row[3],
        "state": row[4],
        "required": bool(row[5]),
        "version": row[6],
    }


def _step_transition(
    repository: TaskRepository,
    step: Mapping[str, Any],
    source: str,
    target: str,
    *,
    now: int,
) -> dict[str, Any]:
    version = int(step["version"])
    with repository._write():
        cursor = repository.connection.execute(
            "UPDATE task_steps SET state = ?, version = version + 1 "
            "WHERE id = ? AND state = ? AND version = ?",
            (target, step["id"], source, version),
        )
        if cursor.rowcount != 1:
            raise StoreError(f"stale step {step['id']}: expected {source} v{version}")
        repository._event(
            repository.connection.execute(
                "SELECT task_id FROM task_steps WHERE id = ?", (step["id"],)
            ).fetchone()[0],
            "k0.step.transitioned",
            {"step_id": step["id"], "from": source, "to": target},
            now,
            from_state=source,
            to_state=target,
            from_version=version,
            to_version=version + 1,
        )
    return _step_row(repository, step["id"])


def in_flight(repository: TaskRepository) -> list[dict[str, Any]]:
    """Every intent that was committed but has not reached a terminal state.

    This is the "in-flight operations are visible" semantic (#2): it is a plain
    read of the intent/attempt tables, so it works while another process holds
    the flock and cannot itself advance state.
    """
    rows = repository.connection.execute(
        "SELECT o.operation_id, o.step_id, o.state, o.operation_key, o.created_at_ms, "
        "       (SELECT COUNT(*) FROM attempts a WHERE a.operation_id = o.operation_id "
        "         AND (a.state = 'ACTIVE' OR a.finished_at_ms IS NULL)) AS open_attempts "
        "FROM operation_intents o "
        "WHERE o.state NOT IN ('VERIFIED', 'ABANDONED') "
        "ORDER BY o.created_at_ms, o.operation_id"
    ).fetchall()
    return [
        {
            "operation_id": r[0],
            "step_id": r[1],
            "state": r[2],
            "operation_key": r[3],
            "created_at_ms": r[4],
            "open_attempts": r[5],
        }
        for r in rows
    ]
