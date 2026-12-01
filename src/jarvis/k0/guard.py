"""Fail-closed domain guards for the K0 runtime closure.

``TaskRepository`` treats a missing/unknown domain guard as a denial, so this
module only ever *grants* on positive database evidence. Every predicate is a
read-only, single-SQLite-statement query against the row the transaction is
about to mutate; anything unexpected (missing row, unexpected type) returns
``False``.

The names are exactly the ones projected by ``repository.TASK_GUARDS`` and
``intent.STEP_DOMAIN_GUARDS``; ``KNOWN`` is the audited set and a name outside
it is denied.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping
from typing import Any

HEX64 = set("0123456789abcdef")
# Hard-coded on purpose: retry is bounded by a reviewed constant, never by a
# caller-provided budget or an inferred timer.
MAX_RETRY_ATTEMPTS = 3

KNOWN: frozenset[str] = frozenset(
    {
        "active_plan_bound",
        "all_effects_verified",
        "attempt_bound",
        "block_pair",
        "block_safe",
        "cancel_absent",
        "decision_block",
        "decision_fail",
        "effects_settled",
        "emergency_stop_inactive",
        "failure_safe",
        "intent_committed",
        "intent_prepared",
        "intent_verified",
        "k0_execution_slot_free",
        "no_active_attempt",
        "no_started_effect",
        "observation_bound",
        "old_worker_effects_settled",
        "preconditions_passed",
        "prepared_durable",
        "publish_start_arbitrated",
        "reconciliation_needed",
        "reconciled_all",
        "relationships_consistent",
        "required_steps_completed",
        "result_durable",
        "retry_safe",
        "retry_schedule_due",
        "retry_permitted",
        "retry_policy_proved",
        "step_in_active_plan",
        "task_running",
        "unblock_authorized",
        "valid_task_spec",
        "verification_evidence",
        "verification_passed",
        "verify_reconciled",
    }
)


class K0Guard:
    """Read-only guard predicates bound to one SQLite connection."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        self._checks: dict[str, Callable[[Mapping[str, Any]], bool]] = {
            "active_plan_bound": self._active_plan_bound,
            "all_effects_verified": self._all_effects_verified,
            "attempt_bound": self._attempt_bound,
            "block_pair": self._block_pair,
            "block_safe": self._block_decision,
            "cancel_absent": lambda row: self._task(row)["cancel_requested_at_ms"] is None,
            "decision_block": self._block_decision,
            "decision_fail": self._decision_fail,
            "effects_settled": self._effects_settled,
            "emergency_stop_inactive": lambda row: self._control()["emergency_stop"] == 0,
            "failure_safe": self._failure_safe,
            "intent_committed": self._intent_committed,
            "intent_prepared": lambda row: self._intent_state(row) == "PREPARED",
            "intent_verified": lambda row: self._intent_state(row) == "VERIFIED",
            "k0_execution_slot_free": self._slot_free,
            "no_active_attempt": self._no_active_attempt,
            "no_started_effect": self._no_started_effect,
            "observation_bound": self._observation_bound,
            "preconditions_passed": self._preconditions_passed,
            "prepared_durable": self._prepared_durable,
            "publish_start_arbitrated": self._publish_start_arbitrated,
            "reconciliation_needed": self._reconciliation_needed,
            "reconciled_all": self._reconciled_all,
            "relationships_consistent": self._relationships_consistent,
            "required_steps_completed": self._required_steps_completed,
            "result_durable": self._result_durable,
            "retry_safe": self._retry_safe,
            "retry_schedule_due": self._retry_schedule_due,
            "retry_permitted": self._retry_permitted,
            "retry_policy_proved": self._retry_policy_proved,
            "old_worker_effects_settled": self._old_worker_effects_settled,
            "step_in_active_plan": self._step_in_active_plan,
            "task_running": lambda row: self._task(row)["state"] == "RUNNING",
            "unblock_authorized": lambda row: False,
            "valid_task_spec": self._valid_task_spec,
            "verification_evidence": self._verification_evidence,
            "verification_passed": self._verification_evidence,
            "verify_reconciled": self._verify_reconciled,
        }
        assert set(self._checks) == KNOWN

    # -- plumbing ---------------------------------------------------------
    def __call__(self, name: str, row: Mapping[str, Any]) -> bool:
        check = self._checks.get(name)
        if check is None:
            return False
        try:
            return check(row) is True
        except (sqlite3.Error, KeyError, TypeError, IndexError):
            return False

    def _one(self, sql: str, params: tuple[Any, ...] = ()) -> tuple[Any, ...] | None:
        cursor = self.connection.execute(sql, params)
        row = cursor.fetchone()
        return None if row is None else tuple(row)

    def _count(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        row = self._one(sql, params)
        return 0 if row is None else int(row[0])

    def _task(self, row: Mapping[str, Any]) -> sqlite3.Row | dict[str, Any]:
        task_id = row.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            # TaskRepository passes the tasks row itself, whose key is "id".
            task_id = row.get("id")
        if not isinstance(task_id, str) or not task_id:
            raise KeyError("task_id")
        found = self._one("SELECT * FROM tasks WHERE id = ?", (task_id,))
        if found is None:
            raise KeyError("task")
        columns = [
            item[0]
            for item in self.connection.execute("SELECT * FROM tasks LIMIT 0").description or ()
        ]
        return dict(zip(columns, found, strict=True))

    def _control(self) -> dict[str, Any]:
        found = self._one("SELECT * FROM system_control WHERE singleton_id = 1")
        if found is None:
            raise KeyError("system_control")
        return {
            "singleton_id": found[0],
            "emergency_stop": found[1],
            "backup_mode": found[2],
            "worker_epoch": found[3],
        }

    def _intent_state(self, row: Mapping[str, Any]) -> str | None:
        operation_id = row.get("operation_id")
        if not isinstance(operation_id, str):
            raise KeyError("operation_id")
        found = self._one(
            "SELECT state FROM operation_intents WHERE operation_id = ?", (operation_id,)
        )
        return None if found is None else str(found[0])

    # -- predicates -------------------------------------------------------
    def _valid_task_spec(self, row: Mapping[str, Any]) -> bool:
        task = self._task(row)
        digest = task["request_digest"]
        return (
            task["task_kind"] == "inventory.generate"
            and isinstance(digest, str)
            and len(digest) == 64
            and set(digest) <= HEX64
        )

    def _active_plan_bound(self, row: Mapping[str, Any]) -> bool:
        task = self._task(row)
        plan_id = task["active_plan_id"]
        if not isinstance(plan_id, str) or not plan_id:
            return False
        if (
            self._count(
                "SELECT COUNT(*) FROM task_plans WHERE id = ? AND task_id = ? AND state = 'ACTIVE'",
                (plan_id, task["id"]),
            )
            != 1
        ):
            return False
        return self._count("SELECT COUNT(*) FROM task_steps WHERE plan_id = ?", (plan_id,)) >= 1

    def _slot_free(self, row: Mapping[str, Any]) -> bool:
        task = self._task(row)
        return (
            self._count(
                "SELECT COUNT(*) FROM tasks WHERE id <> ? AND state IN ('RUNNING','VERIFYING')",
                (task["id"],),
            )
            == 0
        )

    def _step(self, row: Mapping[str, Any]) -> dict[str, Any]:
        step_id = row.get("step_id")
        if not isinstance(step_id, str) or not step_id:
            raise KeyError("step_id")
        found = self._one("SELECT * FROM task_steps WHERE id = ?", (step_id,))
        if found is None:
            raise KeyError("step")
        return {
            "id": found[0],
            "task_id": found[1],
            "plan_id": found[2],
            "ordinal": found[3],
            "logical_effect_id": found[4],
            "state": found[5],
            "required": found[6],
            "version": found[7],
        }

    def _step_in_active_plan(self, row: Mapping[str, Any]) -> bool:
        step = self._step(row)
        task = self._task(row)
        if step["plan_id"] != task["active_plan_id"]:
            return False
        return (
            self._count(
                "SELECT COUNT(*) FROM task_plans WHERE id = ? AND state = 'ACTIVE'",
                (step["plan_id"],),
            )
            == 1
        )

    def _preconditions_passed(self, row: Mapping[str, Any]) -> bool:
        step = self._step(row)
        if step["state"] not in ("CLAIMED", "PREPARING"):
            return False
        unmet = self._one(
            "SELECT COUNT(*) FROM task_steps WHERE plan_id = ? AND ordinal < ?"
            " AND required = 1 AND state <> 'COMPLETED'",
            (step["plan_id"], step["ordinal"]),
        )
        return unmet is not None and int(unmet[0]) == 0

    def _publish_start_arbitrated(self, row: Mapping[str, Any]) -> bool:
        """Exactly one ACTIVE attempt is bound and the intent is ready to publish."""
        operation_id = row.get("operation_id")
        if not isinstance(operation_id, str):
            return False
        if self._intent_state(row) not in ("PREPARED", "PUBLISHING", "EXECUTING"):
            return False
        return (
            self._count(
                "SELECT COUNT(*) FROM attempts WHERE operation_id = ? AND state = 'ACTIVE'",
                (operation_id,),
            )
            == 1
        )

    def _intent_committed(self, row: Mapping[str, Any]) -> bool:
        operation_id = row.get("operation_id")
        if not isinstance(operation_id, str):
            return False
        return (
            self._count(
                "SELECT COUNT(*) FROM operation_intents WHERE operation_id = ?", (operation_id,)
            )
            == 1
            and self._count(
                "SELECT COUNT(*) FROM file_write_intents WHERE operation_id = ?", (operation_id,)
            )
            == 1
        )

    def _prepared_durable(self, row: Mapping[str, Any]) -> bool:
        operation_id = row.get("operation_id")
        if not isinstance(operation_id, str):
            return False
        found = self._one(
            "SELECT prepared_relpath, expected_size FROM file_write_intents WHERE operation_id = ?",
            (operation_id,),
        )
        return found is not None and int(found[1]) >= 0 and str(found[0]) != ""

    def _attempt_bound(self, row: Mapping[str, Any]) -> bool:
        operation_id = row.get("operation_id")
        if not isinstance(operation_id, str):
            return False
        return (
            self._count(
                "SELECT COUNT(*) FROM attempts WHERE operation_id = ? AND state = 'ACTIVE'",
                (operation_id,),
            )
            == 1
        )

    def _no_active_attempt(self, row: Mapping[str, Any]) -> bool:
        scope, params = self._attempt_scope(row)
        return (
            self._count(
                "SELECT COUNT(*) FROM attempts WHERE "
                + scope
                + " AND (state = 'ACTIVE' OR finished_at_ms IS NULL)",
                params,
            )
            == 0
        )

    def _relationships_consistent(self, row: Mapping[str, Any]) -> bool:
        """Post-write graph check for the task subgraph, inside the same transaction.

        Mirrors the cardinality/foreign-key rules of contracts/domain_relationships.yaml
        that the task lifecycle can touch: one ACTIVE plan per task, steps bound to
        their own plan/task, one intent per step, globally unique operation_key,
        attempts bound to existing intents/steps, unique attempt_no per step and at
        most one ACTIVE attempt per step. Fails closed on any violation.
        """
        task = self._task(row)
        task_id = task["id"]
        if (
            self._count(
                "SELECT COUNT(*) FROM (" + "SELECT task_id FROM task_plans WHERE state = 'ACTIVE' "
                "GROUP BY task_id HAVING COUNT(*) > 1)"
            )
            != 0
        ):
            return False
        plan_id = task["active_plan_id"]
        if plan_id is not None and (
            self._count(
                "SELECT COUNT(*) FROM task_plans WHERE id = ? AND task_id = ? AND state = 'ACTIVE'",
                (plan_id, task_id),
            )
            != 1
        ):
            return False
        checks = (
            (
                "SELECT COUNT(*) FROM task_steps WHERE task_id <> ? AND plan_id IN "
                "(SELECT id FROM task_plans WHERE task_id = ?)",
                (task_id, task_id),
            ),
            (
                "SELECT COUNT(*) FROM (SELECT id, task_id FROM task_steps "
                "WHERE id IN (SELECT id FROM task_steps) "
                "GROUP BY id HAVING COUNT(DISTINCT task_id) > 1)",
                (),
            ),
            (
                "SELECT COUNT(*) FROM (SELECT plan_id, ordinal FROM task_steps "
                "GROUP BY plan_id, ordinal HAVING COUNT(*) > 1)",
                (),
            ),
            (
                "SELECT COUNT(*) FROM operation_intents WHERE step_id NOT IN "
                "(SELECT id FROM task_steps)",
                (),
            ),
            (
                "SELECT COUNT(*) FROM (SELECT step_id FROM operation_intents "
                "GROUP BY step_id HAVING COUNT(*) > 1)",
                (),
            ),
            (
                "SELECT COUNT(*) FROM (SELECT operation_key FROM operation_intents "
                "GROUP BY operation_key HAVING COUNT(*) > 1)",
                (),
            ),
            (
                "SELECT COUNT(*) FROM attempts WHERE operation_id NOT IN "
                "(SELECT operation_id FROM operation_intents)",
                (),
            ),
            (
                "SELECT COUNT(*) FROM attempts WHERE step_id NOT IN (SELECT id FROM task_steps)",
                (),
            ),
            (
                "SELECT COUNT(*) FROM (SELECT step_id, attempt_no FROM attempts "
                "GROUP BY step_id, attempt_no HAVING COUNT(*) > 1)",
                (),
            ),
            (
                "SELECT COUNT(*) FROM (SELECT step_id FROM attempts WHERE state = 'ACTIVE' "
                "GROUP BY step_id HAVING COUNT(*) > 1)",
                (),
            ),
        )
        for sql, params in checks:
            if self._count(sql, params) != 0:
                return False
        return True

    def _attempt_scope(self, row: Mapping[str, Any]) -> tuple[str, tuple[Any, ...]]:
        step_id = row.get("step_id")
        if isinstance(step_id, str) and step_id:
            return "step_id = ?", (step_id,)
        task = self._task(row)
        return (
            "operation_id IN (SELECT operation_id FROM operation_intents WHERE step_id IN "
            "(SELECT id FROM task_steps WHERE task_id = ?))",
            (task["id"],),
        )

    def _no_started_effect(self, row: Mapping[str, Any]) -> bool:
        task = self._task(row)
        return (
            self._count(
                "SELECT COUNT(*) FROM attempts WHERE operation_id IN ("
                "SELECT operation_id FROM operation_intents WHERE step_id IN ("
                "SELECT id FROM task_steps WHERE task_id = ?))",
                (task["id"],),
            )
            == 0
        )

    def _result_durable(self, row: Mapping[str, Any]) -> bool:
        """A durable SUCCESS Attempt exists — for this Intent, or every Task step.

        ``TaskRepository`` asserts task-level guards against the *tasks* row, which
        carries no ``operation_id``; in that case require each required step's
        Intent to have at least one SUCCESS Attempt.
        """
        operation_id = row.get("operation_id")
        if isinstance(operation_id, str) and operation_id:
            found = self._one(
                "SELECT COUNT(*) FROM attempts a JOIN operation_intents i "
                "ON i.operation_id = a.operation_id WHERE a.operation_id = ? AND ("
                "a.state = 'SUCCESS' OR (i.state = 'VERIFIED' AND a.state = 'UNKNOWN' AND EXISTS ("
                "SELECT 1 FROM events e WHERE e.event_type = 'draft.intent.reconciled' "
                "AND e.payload_json LIKE ? AND e.payload_json LIKE ?)))",
                (operation_id, "%" + operation_id + "%", "%EXPECTED_EFFECT_PRESENT%"),
            )
            return found is not None and int(found[0]) >= 1
        task = self._task(row)
        return (
            self._count(
                "SELECT COUNT(*) FROM task_steps s WHERE s.task_id = ? AND s.required = 1 "
                "AND NOT EXISTS (SELECT 1 FROM operation_intents i JOIN attempts a "
                "ON a.operation_id = i.operation_id "
                "WHERE i.step_id = s.id AND (a.state = 'SUCCESS' OR ("
                "i.state = 'VERIFIED' AND a.state = 'UNKNOWN' AND EXISTS ("
                "SELECT 1 FROM events e WHERE e.event_type = 'draft.intent.reconciled' "
                "AND e.payload_json LIKE '%' || i.operation_id || '%' "
                "AND e.payload_json LIKE '%EXPECTED_EFFECT_PRESENT%'))))",
                (task["id"],),
            )
            == 0
        )

    def _required_steps_completed(self, row: Mapping[str, Any]) -> bool:
        task = self._task(row)
        return (
            self._count(
                "SELECT COUNT(*) FROM task_steps WHERE task_id = ? AND required = 1 "
                "AND state <> 'COMPLETED'",
                (task["id"],),
            )
            == 0
        )

    def _all_effects_verified(self, row: Mapping[str, Any]) -> bool:
        task = self._task(row)
        return (
            self._count(
                "SELECT COUNT(*) FROM operation_intents WHERE step_id IN ("
                "SELECT id FROM task_steps WHERE task_id = ?) AND state <> 'VERIFIED'",
                (task["id"],),
            )
            == 0
        )

    def _effects_settled(self, row: Mapping[str, Any]) -> bool:
        """No Attempt in flight and every effect VERIFIED except the one committing.

        ``complete_verified`` checks this *before* flipping its own Intent to
        VERIFIED, so the current operation may still be in NEEDS_RECONCILIATION
        provided its Attempt closed SUCCESS and its Step is in VERIFYING.
        """
        if not self._no_active_attempt(row):
            return False
        task = self._task(row)
        current = row.get("operation_id")
        rows = self.connection.execute(
            "SELECT i.operation_id, i.state, i.step_id FROM operation_intents i "
            "WHERE i.step_id IN (SELECT id FROM task_steps WHERE task_id = ?)",
            (task["id"],),
        ).fetchall()
        for operation_id, state, step_id in rows:
            if state == "VERIFIED":
                continue
            if operation_id != current:
                return False
            step = self._one("SELECT state FROM task_steps WHERE id = ?", (str(step_id),))
            if step is None:
                return False
            if str(step[0]) == "VERIFYING":
                settled_attempt = self._count(
                    "SELECT COUNT(*) FROM attempts WHERE operation_id = ? "
                    "AND (state = 'SUCCESS' OR (state = 'UNKNOWN' AND EXISTS ("
                    "SELECT 1 FROM events WHERE event_type = 'draft.intent.reconciled' "
                    "AND payload_json LIKE ? AND payload_json LIKE ?)))",
                    (str(operation_id), "%" + str(operation_id) + "%", "%EXPECTED_EFFECT_PRESENT%"),
                )
                if settled_attempt < 1:
                    return False
                continue
            # A retry re-prepares the Intent after an independent SAFE_TO_RETRY
            # decision. Only that exact, operation-bound evidence may settle the
            # current effect; every other non-VERIFIED Intent still denies.
            if str(step[0]) == "NEEDS_RECONCILIATION" and self._retry_safe(row):
                continue
            return False
        return True

    def _retry_policy_proved(self, row: Mapping[str, Any]) -> bool:
        """Bounded retry budget: hard-coded, never inferred from a timer or guess."""
        operation_id = row.get("operation_id")
        if not isinstance(operation_id, str):
            return False
        return (
            self._count("SELECT COUNT(*) FROM attempts WHERE operation_id = ?", (operation_id,))
            < MAX_RETRY_ATTEMPTS
        )

    def _retry_permitted(self, row: Mapping[str, Any]) -> bool:
        operation_id = row.get("operation_id")
        if not isinstance(operation_id, str):
            return False
        found = self._one(
            "SELECT t.id,t.state,t.cancel_requested_at_ms FROM operation_intents i "
            "JOIN task_steps s ON s.id=i.step_id JOIN tasks t ON t.id=s.task_id "
            "WHERE i.operation_id = ?",
            (operation_id,),
        )
        if found is None:
            return False
        task_id, task_state, cancel_requested = found
        if not isinstance(task_id, str) or not task_id:
            return False
        if str(task_state) not in {"READY", "RUNNING"} or cancel_requested is not None:
            return False
        if self._control()["emergency_stop"] != 0:
            return False
        return self._retry_policy_proved(row)

    def _old_worker_effects_settled(self, row: Mapping[str, Any]) -> bool:
        """Proof required before closing an older epoch's ACTIVE Attempt as UNKNOWN.

        The invariant is the process model, not a database guess: Publisher effects
        run synchronously while the exclusive project flock is held, so a Worker
        that acquired a newer epoch can only do so after every older holder died.
        The query additionally requires every ACTIVE Attempt to be strictly older
        than the current epoch and forbids a current-epoch Attempt for the same
        operation. K0Guard cannot prove a foreign process; K0-013 owns that check.
        """
        operation_id = row.get("operation_id")
        if not isinstance(operation_id, str):
            return False
        current = self._control()["worker_epoch"]
        if type(current) is not int:
            return False
        if (
            self._count(
                "SELECT COUNT(*) FROM attempts WHERE operation_id = ? AND worker_epoch >= ?",
                (operation_id, current),
            )
            != 0
        ):
            return False
        return (
            self._count(
                "SELECT COUNT(*) FROM attempts WHERE operation_id = ? AND state = 'ACTIVE' "
                "AND finished_at_ms IS NULL AND worker_epoch < ?",
                (operation_id, current),
            )
            >= 1
        )

    def _failure_safe(self, row: Mapping[str, Any]) -> bool:
        task = self._task(row)
        return self._count(
            "SELECT COUNT(*) FROM operation_intents WHERE step_id IN ("
            "SELECT id FROM task_steps WHERE task_id = ?) AND state IN ('PREPARED','EXECUTING')",
            (task["id"],),
        ) == 0 and self._no_active_attempt(row)

    def _verification_evidence(self, row: Mapping[str, Any]) -> bool:
        """Verification seam evidence, readable *before* the verified event lands.

        ``complete_verified`` asserts this guard in the same transaction that later
        writes the event, so requiring the event itself would be a deadlock. The
        positive evidence is: an Attempt closed SUCCESS for this Intent and its
        Step already advanced to VERIFYING (or already COMPLETED on re-verification).
        """
        operation_id = row.get("operation_id")
        if not isinstance(operation_id, str) or not operation_id:
            task = self._task(row)
            intents = self._count(
                "SELECT COUNT(*) FROM operation_intents WHERE step_id IN "
                "(SELECT id FROM task_steps WHERE task_id = ?)",
                (task["id"],),
            )
            return intents >= 1 and (
                self._count(
                    "SELECT COUNT(*) FROM operation_intents WHERE step_id IN "
                    "(SELECT id FROM task_steps WHERE task_id = ?) AND state <> 'VERIFIED'",
                    (task["id"],),
                )
                == 0
            )
        if (
            self._count(
                "SELECT COUNT(*) FROM events WHERE event_type = 'draft.intent.verified' "
                "AND payload_json LIKE ?",
                ("%" + operation_id + "%",),
            )
            >= 1
        ):
            return True
        found = self._one(
            "SELECT s.state FROM task_steps s JOIN operation_intents i ON i.step_id = s.id "
            "WHERE i.operation_id = ?",
            (operation_id,),
        )
        if found is None or str(found[0]) not in ("VERIFYING", "COMPLETED"):
            return False
        if (
            self._count(
                "SELECT COUNT(*) FROM attempts WHERE operation_id = ? AND state = 'SUCCESS'",
                (operation_id,),
            )
            >= 1
        ):
            return True
        # A crash after the link became visible leaves a genuinely UNKNOWN Attempt.
        # Recovery must not claim it succeeded, but once Reconciliation has re-read
        # the target bytes and recorded EXPECTED_EFFECT_PRESENT, that read-only
        # evidence (plus the Step's VERIFYING state) is sufficient for the separate
        # complete_verified readback. Still require the reconciled observation event
        # so a bare UNKNOWN cannot skip verification.
        return (
            self._count(
                "SELECT COUNT(*) FROM attempts WHERE operation_id = ? AND state = 'UNKNOWN'",
                (operation_id,),
            )
            >= 1
            and self._count(
                "SELECT COUNT(*) FROM events WHERE event_type = 'draft.intent.reconciled' "
                "AND payload_json LIKE ? AND payload_json LIKE ?",
                ("%" + operation_id + "%", "%EXPECTED_EFFECT_PRESENT%"),
            )
            >= 1
        )

    def _observation_bound(self, row: Mapping[str, Any]) -> bool:
        operation_id = row.get("operation_id")
        if not isinstance(operation_id, str):
            return False
        # The Attempt close itself is the observation record: an outcome can only
        # leave EXECUTING once an attempt for this intent was closed as unknown or
        # errored (never by assuming success).
        return (
            self._count(
                "SELECT COUNT(*) FROM attempts WHERE operation_id = ? "
                "AND state IN ('UNKNOWN', 'ERROR')",
                (operation_id,),
            )
            >= 1
        )

    def _retry_safe(self, row: Mapping[str, Any]) -> bool:
        operation_id = row.get("operation_id")
        if not isinstance(operation_id, str):
            return False
        return (
            self._count(
                "SELECT COUNT(*) FROM events WHERE event_type = 'draft.intent.reconciled' "
                "AND payload_json LIKE ? AND payload_json LIKE '%RETRY_SAFE%'",
                ("%" + operation_id + "%",),
            )
            >= 1
        )

    def _observations(self, row: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Reconciliation events bound to this operation, newest first."""
        operation_id = row.get("operation_id")
        if not isinstance(operation_id, str):
            return []
        rows = self.connection.execute(
            "SELECT payload_json FROM events WHERE event_type = 'draft.intent.reconciled' "
            "AND payload_json LIKE ? ORDER BY rowid DESC",
            ("%" + operation_id + "%",),
        ).fetchall()
        found: list[dict[str, Any]] = []
        for (payload,) in rows:
            try:
                data = json.loads(payload)
            except (TypeError, ValueError):
                continue
            if isinstance(data, dict) and data.get("operation_id") == operation_id:
                found.append(data)
        return found

    def _block_decision(self, row: Mapping[str, Any]) -> bool:
        """``decision=BLOCK`` must be an explicit, operation-bound observation."""
        return any(item.get("decision") == "BLOCK" for item in self._observations(row))

    def _block_pair(self, row: Mapping[str, Any]) -> bool:
        """Contracts/guards.yaml block_pair: a conservative BLOCK pairing.

        Only a bound decision=BLOCK together with an observation of
        TARGET_ABSENT / CONFLICTING_EFFECT_PRESENT / INSUFFICIENT_EVIDENCE counts;
        anything else (including "effect probably happened") stays denied.
        """
        blocked = {"TARGET_ABSENT", "CONFLICTING_EFFECT_PRESENT", "INSUFFICIENT_EVIDENCE"}
        return any(
            item.get("decision") == "BLOCK" and item.get("observation") in blocked
            for item in self._observations(row)
        )

    def _decision_fail(self, row: Mapping[str, Any]) -> bool:
        """``decision=FAIL`` bound to this operation."""
        return any(item.get("decision") == "FAIL" for item in self._observations(row))

    def _reconciled_all(self, row: Mapping[str, Any]) -> bool:
        """Task-level reconciliation: every intent of this task has an observation.

        Fail closed when there is nothing to reconcile, so "no intents" can never
        be mistaken for "all effects accounted for".
        """
        task = self._task(row)
        intents = self.connection.execute(
            "SELECT operation_id FROM operation_intents WHERE step_id IN "
            "(SELECT id FROM task_steps WHERE task_id = ?)",
            (task["id"],),
        ).fetchall()
        if not intents:
            return False
        for (operation_id,) in intents:
            if not isinstance(operation_id, str):
                return False
            if (
                self._count(
                    "SELECT COUNT(*) FROM events WHERE event_type = 'draft.intent.reconciled' "
                    "AND payload_json LIKE ?",
                    ("%" + operation_id + "%",),
                )
                == 0
            ):
                return False
        return True

    def _retry_schedule_due(self, row: Mapping[str, Any]) -> bool:
        from jarvis.k0.store import MAX_ATTEMPTS

        operation_id = row.get("operation_id")
        if not isinstance(operation_id, str):
            return False
        used = self._count("SELECT COUNT(*) FROM attempts WHERE operation_id = ?", (operation_id,))
        return used < MAX_ATTEMPTS

    def _verify_reconciled(self, row: Mapping[str, Any]) -> bool:
        return self._intent_state(row) == "VERIFIED" or self._observation_bound(row)

    def _reconciliation_needed(self, row: Mapping[str, Any]) -> bool:
        operation_id = row.get("operation_id")
        if not isinstance(operation_id, str):
            return False
        return (
            self._count(
                "SELECT COUNT(*) FROM attempts WHERE operation_id = ? "
                "AND state IN ('UNKNOWN', 'ERROR')",
                (operation_id,),
            )
            >= 1
        )


def make_guard(connection: sqlite3.Connection) -> K0Guard:
    return K0Guard(connection)
