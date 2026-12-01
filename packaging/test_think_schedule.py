"""think_schedule units: rails, lenient parsing, wake gate, facts, ledger.

Sir 2026-10-30: JARVIS decides when to think next. These tests pin the parts
that are *not* his to decide -- the two rails, the state file, the closed wake
list and its rate limit -- and pin that a bad decision never voids a round.
"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import think_schedule as ts
from inner_loop import MindStore


class _Root(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="jarvis-think-schedule-", dir="/tmp")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve() / "data"
        self.root.mkdir(mode=0o700)


class ModeTests(unittest.TestCase):
    def test_self_evaluate_reports_scheduler_rails_and_producers(self) -> None:
        report = ts.self_evaluate()
        self.assertTrue(report["ok"])
        self.assertEqual(report["trusted_alert_producer_count"], 2)
        self.assertEqual(report["interval_bounds_minutes"], [ts.MIN_MINUTES, ts.MAX_MINUTES])
        self.assertEqual(report["initial_minutes"], ts.INITIAL_MINUTES)

    def test_self_evaluate_reports_the_resolved_default_mode(self) -> None:
        from unittest import mock

        self.assertEqual(ts.self_evaluate()["mode_default"], ts.resolve_mode({})[0])
        with mock.patch.object(ts, "DEFAULT_MODE", "on"):
            self.assertEqual(ts.self_evaluate()["mode_default"], "on")

    def test_absent_is_off_and_unknown_falls_back_with_a_problem(self) -> None:
        self.assertEqual(ts.resolve_mode({}), ("off", None))
        self.assertEqual(ts.resolve_mode({"JARVIS_THINK_SCHEDULE": " ON "}), ("on", None))
        self.assertEqual(ts.resolve_mode({"JARVIS_THINK_SCHEDULE": "shadow"}), ("shadow", None))
        # A typo must not silently upgrade behaviour, and must be reportable.
        self.assertEqual(ts.resolve_mode({"JARVIS_THINK_SCHEDULE": "yes"}), ("off", "invalid_mode"))


class ParseTests(unittest.TestCase):
    def test_reads_the_documented_shape(self) -> None:
        minutes, reason, status = ts.parse_decision(
            '{"thoughts":[],"next_think":{"minutes":90,"reason":"夜里没新输入"}}'
        )
        self.assertEqual((minutes, reason, status), (90.0, "夜里没新输入", "ok"))

    def test_accepts_bare_numbers_and_numeric_strings(self) -> None:
        self.assertEqual(ts.parse_decision('{"next_think":45}')[:3], (45.0, "", "ok"))
        self.assertEqual(ts.parse_decision('{"next_think":{"minutes":"12.5"}}')[:3], (12.5, "", "ok"))

    def test_surrounding_prose_is_tolerated(self) -> None:
        text = '好的，本轮结束。\n{"thoughts":[],"next_think":{"minutes":30}}\n'
        self.assertEqual(ts.parse_decision(text)[0], 30.0)

    def test_missing_invalid_and_unparsable_are_distinct(self) -> None:
        self.assertEqual(ts.parse_decision('{"thoughts":[]}'), (None, "", "missing"))
        self.assertEqual(ts.parse_decision('{"next_think":{"minutes":"soon"}}')[2], "invalid")
        self.assertEqual(ts.parse_decision('{"next_think":{"minutes":-5}}')[2], "invalid")
        self.assertEqual(ts.parse_decision("not json at all")[2], "unparsable")

    def test_rails_are_the_only_hard_numbers(self) -> None:
        self.assertEqual(ts.MIN_MINUTES, 10.0)
        self.assertEqual(ts.MAX_MINUTES, 720.0)
        self.assertEqual(ts.INITIAL_MINUTES, 30.0)
        self.assertEqual(ts.clamp_minutes(1.0), (10.0, True))
        self.assertEqual(ts.clamp_minutes(90.0), (90.0, False))
        self.assertEqual(ts.clamp_minutes(10_000.0), (720.0, True))


class StateTests(_Root):
    def test_round_trip_is_atomic_and_owner_only(self) -> None:
        state = ts.ThinkState(interval_seconds=5400.0, next_due=1_700_000_000.0, cursor=7)
        ts.save_state(self.root, state)
        path = ts.state_path(self.root)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        restored, problem = ts.load_state(self.root)
        self.assertIsNone(problem)
        self.assertEqual(restored.interval_seconds, 5400.0)
        self.assertEqual(restored.cursor, 7)

    def test_corrupt_file_falls_back_to_defaults(self) -> None:
        ts.state_path(self.root).write_text("{not json", encoding="utf-8")
        state, problem = ts.load_state(self.root)
        self.assertEqual(problem, "corrupt_state")
        self.assertEqual(state.interval_seconds, ts.INITIAL_MINUTES * 60)

    def test_out_of_rails_state_is_treated_as_corrupt(self) -> None:
        ts.state_path(self.root).write_text(
            json.dumps({"interval_seconds": 5.0, "next_due": 1.0}), encoding="utf-8"
        )
        _, problem = ts.load_state(self.root)
        self.assertEqual(problem, "corrupt_state")

    def test_a_negative_yield_owed_is_corrupt(self) -> None:
        ts.state_path(self.root).write_text(
            json.dumps({"interval_seconds": 600.0, "next_due": 1_000_000.0, "yield_owed": -1.0}),
            encoding="utf-8",
        )
        _, problem = ts.load_state(self.root)
        self.assertEqual(problem, "corrupt_state")

    def test_a_live_yield_chain_without_owed_time_is_corrupt(self) -> None:
        # Zero owed with a live chain would excuse the round for ever (rts5).
        ts.state_path(self.root).write_text(
            json.dumps(
                {
                    "interval_seconds": 600.0,
                    "next_due": 1_000_000.0,
                    "yield_since": 999_000.0,
                    "yield_owed": 0.0,
                }
            ),
            encoding="utf-8",
        )
        _, problem = ts.load_state(self.root)
        self.assertEqual(problem, "corrupt_state")

    def test_yield_owed_beyond_the_chain_start_is_corrupt(self) -> None:
        ts.state_path(self.root).write_text(
            json.dumps(
                {
                    "interval_seconds": 600.0,
                    "next_due": 1_000_000.0,
                    "yield_since": 999_000.0,
                    "yield_owed": 999_000.0 + ts.STATE_PAST_GRACE_SECONDS + 1.0,
                }
            ),
            encoding="utf-8",
        )
        _, problem = ts.load_state(self.root)
        self.assertEqual(problem, "corrupt_state")


class _Store:
    """Ledger double: append-only rows, the two read shapes the schedule uses."""

    def __init__(self) -> None:
        self.rows: list[dict[str, object]] = []
        self.seq = 0

    def append(self, category: str, payload: dict, source: str = "") -> dict[str, object]:
        self.seq += 1
        row = {
            "id": f"e{self.seq}",
            "seq": self.seq,
            "category": category,
            "source": source,
            "payload": payload,
        }
        self.rows.append(row)
        return row

    def iter_entries(self, category: str | None = None, *, after_seq: int = 0, **_):
        return iter(
            [
                row
                for row in self.rows
                if int(row["seq"]) > after_seq
                and (category is None or row["category"] == category)
            ]
        )

    def latest_seq(self, category: str | None = None) -> int:
        return max(
            (int(r["seq"]) for r in self.rows if category is None or r["category"] == category),
            default=0,
        )

    def connection(self):
        return nullcontext(None)

    def read(self, db, sql, args=(), **_):
        return (0,)


class WakeTests(_Root):
    def _schedule(self, store: _Store, now: float = 1_000_000.0) -> ts.ThinkSchedule:
        return ts.ThinkSchedule(
            self.root,
            clock=lambda: now,
            store=lambda: store,
            environ={"JARVIS_THINK_SCHEDULE": "on"},
        )

    def test_only_the_closed_list_wakes_him(self) -> None:
        # An alert wake has to come from a writer that exists in this repo:
        # health_alert.HealthAlertManager and cost_ledger's cap crossing. The
        # category alone is not evidence (red-team rts1 #3).
        self.assertEqual(
            ts.wake_reason_for(
                {"category": "health_alert", "source": "health_alert_manager", "payload": {"kind": "disk"}}
            ),
            "alert",
        )
        self.assertEqual(
            ts.wake_reason_for(
                {"category": "event", "source": "cost", "payload": {"kind": "cost_cap_crossed"}}
            ),
            "alert",
        )
        # The same categories from a producer nobody here defines: no wake.
        self.assertIsNone(
            ts.wake_reason_for({"category": "health_alert", "source": "x", "payload": {}})
        )
        self.assertIsNone(ts.wake_reason_for({"category": "alert", "source": "x", "payload": {}}))
        # A sensing channel cannot buy an alert wake by labelling its payload.
        self.assertIsNone(
            ts.wake_reason_for({"category": "event", "source": "senses", "payload": {"kind": "alert"}})
        )
        # Nor can the model's own outreach intent.
        self.assertIsNone(
            ts.wake_reason_for(
                {"category": "outreach_intent", "source": "mind", "payload": {"urgency": "critical"}}
            )
        )
        self.assertEqual(
            ts.wake_reason_for({"category": "k0_result", "source": "k0", "payload": {"state": "FAILED"}}),
            "execution_fault",
        )
        self.assertEqual(
            ts.wake_reason_for({"category": "k0_result", "source": "k0", "payload": {"state": "SUCCEEDED"}}),
            "task_result",
        )
        self.assertEqual(
            ts.wake_reason_for({"category": "delegation_result", "source": "delegation", "payload": {}}),
            "task_result",
        )
        self.assertEqual(
            ts.wake_reason_for({"category": "voice_user", "source": "speech", "payload": {}}),
            "sir_message",
        )
        # Ordinary sensing stays silent, and anything unrecognised fails closed.
        self.assertIsNone(
            ts.wake_reason_for(
                {"category": "event", "source": "senses", "payload": {"kind": "heart_rate"}}
            )
        )
        self.assertIsNone(
            ts.wake_reason_for({"category": "thought", "source": "mind", "payload": {"state": "ok"}})
        )
        self.assertIsNone(ts.wake_reason_for({"category": "k0_result", "source": "k0", "payload": {}}))

    def test_ordinary_senses_do_not_wake_even_when_they_say_alert(self) -> None:
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        schedule.state.next_due = 1_005_400.0
        store.append("event", {"kind": "heart_rate", "data": {}}, source="senses")
        self.assertIsNone(schedule.scan_wake(1_000_100.0))
        store.append("event", {"kind": "alert", "data": {}}, source="senses")
        self.assertIsNone(schedule.scan_wake(1_000_200.0), "a self-declared alert is not a wake")
        self.assertEqual(schedule.state.next_due, 1_005_400.0)
        # The health sentinel's own row does wake him.
        store.append("health_alert", {"kind": "disk"}, source="health_alert_manager")
        self.assertEqual(schedule.scan_wake(1_000_300.0), "alert")
        self.assertEqual(schedule.state.next_due, 1_000_300.0)

    def test_wake_rate_limit_is_one_per_minute_and_six_per_hour(self) -> None:
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        accepted = [
            schedule.request_wake(1_000_000.0 + step * 61.0, "alert") for step in range(8)
        ]
        self.assertEqual(accepted[:6], [True] * 6)
        self.assertEqual(accepted[6:], [False, False])
        # 15s after the last accepted wake, on a monotonic clock. (An earlier
        # stamp is a rollback: those records are dropped, not read as "just
        # woken" -- rts2 high2 -- so the gap has to be exercised forward.)
        self.assertFalse(schedule.request_wake(1_000_320.0, "alert"))
        suppressed = [r for r in store.rows if r["category"] == "think_wake_suppressed"]
        self.assertTrue(suppressed, "a refused wake must be recorded, not silently dropped")


class RoundTests(_Root):
    def _schedule(self, store: _Store, mode: str = "on", now: float = 1_000_000.0):
        return ts.ThinkSchedule(
            self.root,
            clock=lambda: now,
            store=lambda: store,
            environ={"JARVIS_THINK_SCHEDULE": mode},
        )

    def _round(self, store: _Store, text: str) -> None:
        call = store.append("model_call", {"phase": "thought"})
        store.append("model_response", {"call_id": call["id"], "text": text})

    def test_ninety_minutes_is_honoured(self) -> None:
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        self._round(store, '{"thoughts":[],"next_think":{"minutes":90,"reason":"夜里安静"}}')
        receipt = schedule.after_round(1_000_100.0, since_seq=0)
        assert receipt is not None
        self.assertEqual(receipt["effective_minutes"], 90.0)
        self.assertEqual(receipt["status"], "ok")
        self.assertEqual(schedule.state.next_due, 1_000_100.0 + 5400.0)
        saved, _ = ts.load_state(self.root)
        self.assertEqual(saved.interval_seconds, 5400.0)

    def test_one_minute_becomes_the_ten_minute_floor_and_he_is_told(self) -> None:
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        self._round(store, '{"next_think":{"minutes":1}}')
        receipt = schedule.after_round(1_000_100.0, since_seq=0)
        assert receipt is not None
        self.assertTrue(receipt["clamped"])
        self.assertEqual(receipt["requested_minutes"], 1.0)
        self.assertEqual(receipt["effective_minutes"], 10.0)
        receipts = [r for r in store.rows if r["category"] == "think_schedule"]
        self.assertEqual(len(receipts), 1)
        self.assertTrue(receipts[0]["payload"]["clamped"])

    def test_illegal_field_keeps_the_interval_and_the_round_stands(self) -> None:
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        schedule.state.interval_seconds = 3600.0
        self._round(store, '{"thoughts":[{"x":1}],"next_think":{"minutes":"eventually"}}')
        receipt = schedule.after_round(1_000_100.0, since_seq=0)
        assert receipt is not None
        self.assertEqual(receipt["status"], "invalid")
        self.assertEqual(receipt["effective_minutes"], 60.0)
        self.assertEqual(schedule.state.next_due, 1_000_100.0 + 3600.0)

    def test_missing_field_keeps_the_interval_with_a_receipt(self) -> None:
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        schedule.state.interval_seconds = 1800.0
        self._round(store, '{"thoughts":[]}')
        receipt = schedule.after_round(1_000_100.0, since_seq=0)
        assert receipt is not None
        self.assertEqual(receipt["status"], "missing")
        self.assertEqual(receipt["effective_minutes"], 30.0)
        self.assertTrue([r for r in store.rows if r["category"] == "think_schedule"])

    def test_shadow_records_without_being_authoritative(self) -> None:
        store = _Store()
        schedule = self._schedule(store, mode="shadow")
        self.assertIsNone(schedule.start(1_000_000.0))
        self._round(store, '{"next_think":{"minutes":90}}')
        receipt = schedule.after_round(1_000_100.0, since_seq=0)
        assert receipt is not None
        self.assertEqual(receipt["mode"], "shadow")
        receipts = [r for r in store.rows if r["category"] == "think_schedule"]
        self.assertTrue(receipts[0]["payload"]["shadow"])

    def test_a_failed_round_retries_at_the_floor_without_a_decision_receipt(self) -> None:
        """A round that never reached the model still owes a round.

        Retry is bounded (the 10-minute floor), not a full interval of silence,
        and `expected_due` must not move -- that is what healthcheck alarms on
        (red-team rts1 #4).
        """
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        schedule.state.interval_seconds = 1800.0
        owed = schedule.state.expected_due
        receipt = schedule.after_round(1_000_100.0, since_seq=0)
        assert receipt is not None
        self.assertEqual(receipt["status"], "no_call")
        self.assertEqual(schedule.state.next_due, 1_000_100.0 + ts.MIN_MINUTES * 60.0)
        self.assertEqual(schedule.state.expected_due, owed, "a failure must not reschedule the debt")
        self.assertFalse([r for r in store.rows if r["category"] == "think_schedule"])


class Rts1Tests(_Root):
    """The red-team rts1 shapes, each as its own executable counter-example."""

    def _schedule(
        self,
        store: Any,
        mode: str = "on",
        now: float = 1_000_000.0,
        logs: list[tuple[str, dict[str, Any]]] | None = None,
    ) -> ts.ThinkSchedule:
        return ts.ThinkSchedule(
            self.root,
            clock=lambda: now,
            store=lambda: store,
            log=(lambda event, **fields: logs.append((event, fields))) if logs is not None else None,
            environ={"JARVIS_THINK_SCHEDULE": mode},
        )

    @staticmethod
    def _round(store: Any, text: str) -> None:
        call = store.append("model_call", {"phase": "thought"})
        store.append("model_response", {"call_id": call["id"], "text": text})

    def test_a_refused_urgent_wake_is_retried_not_consumed(self) -> None:
        """#1: a limiter refusal must not swallow the alert forever."""
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        for step in range(ts.WAKE_MAX_PER_HOUR):
            self.assertTrue(schedule.request_wake(1_000_000.0 + step * 61.0, "alert"), step)
        self.assertFalse(schedule.request_wake(1_000_400.0, "alert"))
        self.assertIn("alert", schedule.state.pending_wakes)
        # Still inside the hour: refused again, but still on the books.
        self.assertIsNone(schedule.scan_wake(1_000_500.0))
        self.assertIn("alert", schedule.state.pending_wakes)
        # The oldest accepted wake ages out of the window and it lands.
        self.assertEqual(schedule.scan_wake(1_003_700.0), "alert")
        self.assertEqual(schedule.state.pending_wakes, {})
        self.assertEqual(schedule.state.next_due, 1_003_700.0)

    def test_each_reason_has_its_own_hourly_budget(self) -> None:
        """#3: six alarms must not spend the round Sir's message is owed."""
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        for step in range(ts.WAKE_MAX_PER_HOUR):
            self.assertTrue(schedule.request_wake(1_000_000.0 + step * 61.0, "alert"), step)
        self.assertTrue(schedule.request_wake(1_000_400.0, "sir_message"))
        self.assertTrue(schedule.request_wake(1_000_500.0, "execution_fault"))
        self.assertFalse(schedule.request_wake(1_000_600.0, "alert"))

    def test_an_alert_after_a_burst_of_ordinary_rows_still_wakes(self) -> None:
        """#2: the scan pages forward from the cursor; it never drops a prefix."""
        store = MindStore(self.root)
        schedule = ts.ThinkSchedule(
            self.root,
            clock=lambda: 1_000_000.0,
            store=lambda: store,
            environ={"JARVIS_THINK_SCHEDULE": "on"},
        )
        schedule.start(1_000_000.0)
        store.append("health_alert", {"kind": "disk"}, source="health_alert_manager")
        for index in range(600):
            store.append("event", {"kind": "heart_rate", "data": {"i": index}}, source="senses")
        tail = store.latest_seq(None)
        self.assertGreater(tail, ts.SCAN_BATCH_ROWS)
        self.assertEqual(schedule.scan_wake(1_000_100.0), "alert")
        self.assertEqual(schedule.state.cursor, tail)

    def test_a_burst_bigger_than_one_scan_budget_keeps_its_front(self) -> None:
        """The per-scan budget defers the tail; it never skips the head."""
        store = MindStore(self.root)
        schedule = ts.ThinkSchedule(
            self.root,
            clock=lambda: 1_000_000.0,
            store=lambda: store,
            environ={"JARVIS_THINK_SCHEDULE": "on"},
        )
        schedule.start(1_000_000.0)
        store.append("health_alert", {"kind": "disk"}, source="health_alert_manager")
        for index in range(ts.SCAN_MAX_ROWS + 200):
            store.append("event", {"kind": "heart_rate", "data": {"i": index}}, source="senses")
        tail = store.latest_seq(None)
        self.assertEqual(schedule.scan_wake(1_000_100.0), "alert")
        self.assertLess(schedule.state.cursor, tail, "the unexamined tail waits for the next scan")
        self.assertGreaterEqual(schedule.state.cursor, ts.SCAN_MAX_ROWS)
        # The next scan resumes exactly where the budget stopped.
        resumed = schedule.state.cursor
        schedule.scan_wake(1_000_200.0)
        self.assertEqual(schedule.state.cursor, store.latest_seq(None))
        self.assertGreater(schedule.state.cursor, resumed)

    def test_restored_state_beyond_the_ledger_is_rejected_and_alarmed(self) -> None:
        """#5: a legal JSON number is not evidence of a sane plan."""
        logs: list[tuple[str, dict]] = []
        store = _Store()
        store.append("health_alert", {"kind": "disk"}, source="health_alert_manager")
        ts.state_path(self.root).write_text(
            json.dumps(
                {
                    "version": 2,
                    "interval_seconds": 1800.0,
                    "next_due": 1e20,
                    "expected_due": 1e20,
                    "cursor": 10**18,
                }
            ),
            encoding="utf-8",
        )
        schedule = self._schedule(store, logs=logs)
        schedule.start(1_000_000.0)
        self.assertIn("think_schedule_state_invalid", [event for event, _ in logs])
        self.assertEqual(schedule.state.next_due, 1_000_000.0)
        self.assertEqual(schedule.state.cursor, store.latest_seq(None))
        # A sane due time with an impossible cursor is rejected on its own.
        ts.state_path(self.root).write_text(
            json.dumps(
                {"version": 2, "interval_seconds": 1800.0, "next_due": 1_000_000.0, "cursor": 10**18}
            ),
            encoding="utf-8",
        )
        second = self._schedule(store, logs=logs)
        second.start(1_000_000.0)
        self.assertEqual(second.load_problem, "cursor_beyond_ledger")
        self.assertEqual(second.state.cursor, store.latest_seq(None))

    def test_a_four_hundred_digit_minutes_keeps_the_interval(self) -> None:
        """Medium: ``float(10**400)`` must not void a round that produced thoughts."""
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        schedule.state.interval_seconds = 3600.0
        self._round(store, '{"thoughts":[{"x":1}],"next_think":{"minutes":' + "9" * 400 + "}}")
        receipt = schedule.after_round(1_000_100.0, since_seq=0)
        assert receipt is not None
        self.assertEqual(receipt["status"], "invalid")
        self.assertEqual(receipt["effective_minutes"], 60.0)
        self.assertEqual(schedule.state.next_due, 1_000_100.0 + 3600.0)
        self.assertTrue([r for r in store.rows if r["category"] == "think_schedule"])

    def test_rows_a_round_already_read_do_not_wake_him_again(self) -> None:
        """Medium: covered_seq acknowledges what the round actually saw."""
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        store.append("health_alert", {"kind": "disk"}, source="health_alert_manager")
        covered = store.latest_seq(None)
        self._round(store, '{"next_think":{"minutes":90}}')
        schedule.after_round(1_000_050.0, since_seq=0, covered_seq=covered)
        self.assertEqual(schedule.state.cursor, covered)
        self.assertIsNone(schedule.scan_wake(1_000_060.0))
        self.assertEqual(schedule.state.next_due, 1_000_050.0 + 5400.0)
        # A row that landed after the round still wakes him.
        store.append("health_alert", {"kind": "cpu"}, source="health_alert_manager")
        self.assertEqual(schedule.scan_wake(1_000_120.0), "alert")

    def test_first_start_does_not_replay_history(self) -> None:
        store = _Store()
        for _ in range(3):
            store.append("health_alert", {"kind": "disk"}, source="health_alert_manager")
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        self.assertEqual(schedule.state.cursor, 3)
        self.assertIsNone(schedule.scan_wake(1_000_100.0))

    def test_consecutive_failures_keep_growing_overdue(self) -> None:
        """#4: only a successful round may clear the owed time."""
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        owed = schedule.state.expected_due
        for step in range(1, 4):
            now = 1_000_000.0 + step * 700.0
            receipt = schedule.after_round(now, since_seq=0)
            assert receipt is not None
            self.assertLessEqual(schedule.state.next_due - now, ts.MIN_MINUTES * 60.0)
        self.assertEqual(schedule.state.expected_due, owed)
        self.assertFalse(schedule.overdue(1_001_000.0))
        self.assertTrue(schedule.overdue(1_003_500.0))
        self.assertEqual(schedule.status(1_003_500.0)["overdue_seconds"], 1400.0)


class FactsTests(_Root):
    def test_facts_are_bounded_and_state_only_facts(self) -> None:
        schedule = ts.ThinkSchedule(self.root, environ={"JARVIS_THINK_SCHEDULE": "on"})
        schedule.start(1_000_000.0)
        schedule.state.interval_seconds = 5400.0
        schedule.state.next_due = 1_000_000.0 + 5400.0
        schedule.state.decision = {
            "minutes": 90.0,
            "reason": "理由" * 80,
            "at": 1_000_000.0,
            "status": "ok",
        }
        facts = schedule.facts(
            1_000_100.0, rounds_24h=12, tokens_24h=34567, work_24h=4, pending_senses=9
        )
        blob = json.dumps(facts, ensure_ascii=False, separators=(",", ":")).encode()
        self.assertLessEqual(len(blob), 300, blob)
        self.assertEqual(facts["interval_min"], 90.0)
        self.assertEqual(facts["rounds_24h"], 12)
        self.assertEqual(facts["backlog"], 9)
        self.assertIn("due_in_min", facts)
        # No rule, threshold or example number may leak into the prompt facts.
        text = blob.decode()
        for banned in ("至少", "最多", "建议", "应该", "规则"):
            self.assertNotIn(banned, text)


class StatsTests(_Root):
    def test_daily_stats_counts_thought_rounds_tokens_and_finished_work(self) -> None:
        store = MindStore(self.root)
        call = store.append("model_call", {"phase": "thought"}, source="mind")
        store.append(
            "model_response", {"call_id": call["id"], "usage": {"total_tokens": 1234}}, source="mind"
        )
        store.append("model_call", {"phase": "reflection"}, source="mind")
        store.append("thought", {"call_id": call["id"], "text": "x"}, source="mind")
        store.append("action", {"state": "succeeded"}, source="k0")
        store.append("k0_result", {"state": "SUCCEEDED"}, source="k0")
        store.append("delegation_result", {"status": "finished"}, source="delegation")
        store.append("action", {"state": "intent"}, source="mind")
        rounds, tokens, work = ts.daily_stats(store, time.time())
        self.assertEqual(rounds, 1)
        self.assertEqual(tokens, 1234)
        self.assertEqual(work, 4)

    def test_daily_stats_window_is_utc_not_local(self) -> None:
        """A local-time 24h window is 32h wide in CST -- twice the facts."""
        import os
        import uuid
        from datetime import UTC, datetime

        store = MindStore(self.root)
        now = time.time()
        with store.connection() as db:
            for age_h in (20, 30):
                db.execute(
                    "INSERT INTO entries(id,category,created_at,source,payload,refs) "
                    "VALUES(?,?,?,?,?,?)",
                    (
                        uuid.uuid4().hex,
                        "model_call",
                        datetime.fromtimestamp(now - age_h * 3600, UTC).isoformat(),
                        "mind",
                        json.dumps({"phase": "thought"}),
                        "[]",
                    ),
                )
        previous = os.environ.get("TZ")
        os.environ["TZ"] = "Asia/Shanghai"
        time.tzset()
        try:
            rounds, _, _ = ts.daily_stats(store, now)
        finally:
            if previous is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = previous
            time.tzset()
        self.assertEqual(rounds, 1, "only the row inside the UTC 24h window counts")


class PromptTests(_Root):
    def test_facts_reach_the_round_prompt_and_state_nothing_more(self) -> None:
        from inner_runtime import InnerLoop

        store = MindStore(self.root)
        loop = InnerLoop(store, lambda prompt: {"text": "{}"})
        self.assertNotIn("think_schedule", loop.context(bounded=False))
        loop.schedule_facts = {"interval_min": 30.0, "rounds_24h": 3, "backlog": 1}
        context = loop.context(bounded=False)
        self.assertEqual(context["think_schedule"]["interval_min"], 30.0)
        self.assertIn("next_think", context["instructions"])


class WakeScanRegressionTests(_Root):
    """rts2 high1 + medium: a parked wake must not block, flood or vanish."""

    def _schedule(
        self, store: Any, logs: list[tuple[str, dict[str, Any]]] | None = None
    ) -> ts.ThinkSchedule:
        return ts.ThinkSchedule(
            self.root,
            clock=lambda: 1_000_000.0,
            store=lambda: store,
            log=(lambda event, **fields: logs.append((event, fields))) if logs is not None else None,
            environ={"JARVIS_THINK_SCHEDULE": "on"},
        )

    @staticmethod
    def _spend_alert_quota(schedule: ts.ThinkSchedule) -> None:
        for step in range(ts.WAKE_MAX_PER_HOUR):
            assert schedule.request_wake(1_000_000.0 + step * 61.0, "alert"), step

    def test_a_parked_alert_does_not_block_a_sir_message(self) -> None:
        """rts2 high1: an exhausted alert quota must not postpone Sir for an hour."""
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        self._spend_alert_quota(schedule)
        self.assertFalse(schedule.request_wake(1_000_400.0, "alert"))
        self.assertIn("alert", schedule.state.pending_wakes)
        store.append("voice_user", {"text": "在吗"}, source="speech")
        self.assertEqual(
            schedule.scan_wake(1_000_500.0),
            "sir_message",
            "a parked alert must not stop the scan from finding Sir's message",
        )
        # Sir's wake did not spend the alert: it is still owed, on its own quota.
        self.assertIn("alert", schedule.state.pending_wakes)

    def test_a_parked_alert_does_not_block_an_execution_fault(self) -> None:
        """rts2 high1: nor may it postpone a failed execution."""
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        self._spend_alert_quota(schedule)
        self.assertFalse(schedule.request_wake(1_000_400.0, "alert"))
        store.append("k0_result", {"state": "FAILED"}, source="k0")
        self.assertEqual(schedule.scan_wake(1_000_500.0), "execution_fault")
        self.assertIn("alert", schedule.state.pending_wakes)

    def test_a_parked_alert_still_lands_after_a_higher_priority_wake(self) -> None:
        """The other quota is not a licence to drop the parked one."""
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        self._spend_alert_quota(schedule)
        self.assertFalse(schedule.request_wake(1_000_400.0, "alert"))
        store.append("voice_user", {"text": "在吗"}, source="speech")
        self.assertEqual(schedule.scan_wake(1_000_500.0), "sir_message")
        retry_at = schedule.state.pending_wakes["alert"].get("retry_at")
        self.assertEqual(retry_at, 1_003_600.0, "the oldest counted alert plus one hour")
        self.assertIsNone(schedule.scan_wake(1_003_599.0))
        self.assertEqual(schedule.scan_wake(1_003_600.0), "alert")
        self.assertEqual(schedule.state.pending_wakes, {})

    def test_a_parked_wake_is_not_retried_inside_its_window_and_is_recorded_once(self) -> None:
        """rts2 medium: one suppressed row, no state write, no limiter churn."""
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        self._spend_alert_quota(schedule)
        self.assertFalse(schedule.request_wake(1_000_400.0, "alert"))
        # The first scan catches the cursor up on the six accepted wakes; after
        # that a parked wake must be completely quiet until its retry time.
        self.assertIsNone(schedule.scan_wake(1_000_400.0))
        before = ts.state_path(self.root).read_bytes()
        asked: list[float] = []
        original = schedule._accept_wake

        def counting(now: float, *args: Any, **kwargs: Any) -> bool:
            asked.append(now)
            return original(now, *args, **kwargs)

        schedule._accept_wake = counting  # type: ignore[method-assign]
        for offset in (30.0, 120.0, 600.0, 1200.0):
            self.assertIsNone(schedule.scan_wake(1_000_400.0 + offset))
        self.assertEqual(
            asked, [], "the limiter must not even be asked before the retry time"
        )
        self.assertEqual(
            ts.state_path(self.root).read_bytes(),
            before,
            "a parked wake must not rewrite the state file on every scan",
        )
        suppressed = [r for r in store.rows if r["category"] == "think_wake_suppressed"]
        self.assertEqual(len(suppressed), 1, "a parked wake is recorded once, not per scan")
        # At the recorded retry time it is asked again -- and lands.
        self.assertEqual(schedule.scan_wake(1_003_600.0), "alert")
        self.assertEqual(asked, [1_003_600.0])

    def test_a_second_refusal_of_the_same_parked_wake_is_not_recorded_again(self) -> None:
        """rts2 medium: a due-but-refused parked wake is still recorded once."""
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        self._spend_alert_quota(schedule)
        self.assertFalse(schedule.request_wake(1_000_400.0, "alert"))
        self.assertEqual(schedule.state.pending_wakes["alert"].get("retry_at"), 1_003_600.0)
        # A Sir wake lands 30s before the alert's window opens, so when the
        # alert becomes due the 60s gap refuses it: a second refusal of the
        # *same* parked item.
        self.assertTrue(schedule.request_wake(1_003_570.0, "sir_message"))
        self.assertIsNone(schedule.scan_wake(1_003_600.0))
        suppressed = [r for r in store.rows if r["category"] == "think_wake_suppressed"]
        self.assertEqual(
            len(suppressed),
            1,
            "a second refusal of the same parked wake must not append a ledger row",
        )
        # The retry time moves to when the gap closes, and then it lands.
        self.assertEqual(schedule.state.pending_wakes["alert"].get("retry_at"), 1_003_630.0)
        self.assertEqual(schedule.scan_wake(1_003_631.0), "alert")

    def test_a_cursor_from_a_start_without_a_ledger_is_checked_on_the_first_scan(self) -> None:
        """rts2 medium: an unreadable ledger defers the cursor check, not cancels it."""

        class _Blind(_Store):
            blind = True

            def latest_seq(self, category: str | None = None) -> int:
                if self.blind:
                    raise RuntimeError("ledger busy")
                return super().latest_seq(category)

        store = _Blind()
        for index in range(3):
            store.append("event", {"kind": "heart_rate", "i": index}, source="senses")
        logs: list[tuple[str, dict[str, Any]]] = []
        ts.state_path(self.root).write_text(
            json.dumps(
                {
                    "version": 2,
                    "interval_seconds": 1800.0,
                    "next_due": 1_000_000.0,
                    "expected_due": 1_000_000.0,
                    "cursor": 10**18,
                }
            ),
            encoding="utf-8",
        )
        schedule = self._schedule(store, logs=logs)
        schedule.start(1_000_000.0)
        self.assertIsNone(schedule.load_problem, "an unreadable ledger is not a corrupt file")
        self.assertEqual(schedule.state.cursor, 10**18)
        store.blind = False
        self.assertIsNone(schedule.scan_wake(1_000_100.0))
        self.assertEqual(schedule.state.cursor, 3, "the impossible cursor is pulled back to the tail")
        invalid = [fields for event, fields in logs if event == "think_schedule_state_invalid"]
        self.assertEqual([f.get("problem") for f in invalid], ["cursor_beyond_ledger"])
        # And a new alert still wakes him afterwards.
        store.append("health_alert", {"kind": "disk"}, source="health_alert_manager")
        self.assertEqual(schedule.scan_wake(1_000_200.0), "alert")


class FutureWakeRecordTests(_Root):
    """rts2 high2: a wake record in the future must not refuse every early wake."""

    def _schedule(
        self, store: Any, logs: list[tuple[str, dict[str, Any]]] | None = None
    ) -> ts.ThinkSchedule:
        return ts.ThinkSchedule(
            self.root,
            clock=lambda: 1_000_000.0,
            store=lambda: store,
            log=(lambda event, **fields: logs.append((event, fields))) if logs is not None else None,
            environ={"JARVIS_THINK_SCHEDULE": "on"},
        )

    def _write_state(self, **overrides: object) -> None:
        payload: dict[str, object] = {
            "version": 2,
            "interval_seconds": 1800.0,
            "next_due": 1_000_000.0,
            "expected_due": 1_000_000.0,
            "cursor": 0,
        }
        payload.update(overrides)
        ts.state_path(self.root).write_text(json.dumps(payload), encoding="utf-8")

    def test_tampered_future_wakes_are_dropped_and_early_wakes_still_work(self) -> None:
        store = _Store()
        future = 1_000_000.0 + 7200.0
        self._write_state(
            last_wake={"at": future, "reason": "sir_message"},
            wakes=[{"at": future + step, "reason": "sir_message"} for step in range(6)],
            pending_wake={"reason": "sir_message", "at": future, "seq": 0},
        )
        logs: list[tuple[str, dict[str, Any]]] = []
        schedule = self._schedule(store, logs=logs)
        schedule.start(1_000_000.0)
        self.assertIsNone(schedule.state.last_wake, "a stamp from the future is not a wake")
        self.assertEqual(schedule.state.wakes, [])
        invalid = [
            fields
            for event, fields in logs
            if event == "think_schedule_state_invalid"
            and fields.get("problem") == "wake_record_from_the_future"
        ]
        self.assertEqual(len(invalid), 1)
        self.assertIn("last_wake", invalid[0].get("fields", []))
        # The point of the fix: Sir's early wake is possible again, twice.
        self.assertTrue(schedule.request_wake(1_000_001.0, "sir_message"))
        self.assertTrue(schedule.request_wake(1_000_100.0, "sir_message"))
        self.assertFalse(schedule.overdue(1_000_200.0))

    def test_a_clock_rollback_keeps_early_wakes_possible(self) -> None:
        store = _Store()
        # Written at wall clock T, then the clock was set back two hours.
        written = 1_000_000.0
        self._write_state(
            last_wake={"at": written, "reason": "alert"},
            wakes=[
                {"at": written - 120.0, "reason": "alert"},
                {"at": written - 60.0, "reason": "alert"},
                {"at": written, "reason": "alert"},
            ],
        )
        rolled_back = written - 7200.0
        schedule = ts.ThinkSchedule(
            self.root,
            clock=lambda: rolled_back,
            store=lambda: store,
            environ={"JARVIS_THINK_SCHEDULE": "on"},
        )
        schedule.start(rolled_back)
        self.assertIsNone(schedule.state.last_wake)
        self.assertEqual(schedule.state.wakes, [])
        self.assertTrue(
            schedule.request_wake(rolled_back + 1.0, "alert"),
            "the rollback must not lock the wake gate for the length of its error",
        )

    def test_a_future_window_record_does_not_count_against_the_hour(self) -> None:
        """The same guard inside _wake_allowed, without a restart."""
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        future = 1_000_000.0 + 600.0
        schedule.state.last_wake = {"at": future, "reason": "sir_message"}
        schedule.state.wakes = [
            {"at": future + step, "reason": "sir_message"} for step in range(6)
        ]
        self.assertTrue(
            schedule.request_wake(1_000_000.0, "sir_message"),
            "records stamped in the future must not block or spend the quota",
        )


class PausedRoundTests(_Root):
    """rts2 medium: a deliberate pause is not an overdue round."""

    def _schedule(self, store: Any) -> ts.ThinkSchedule:
        return ts.ThinkSchedule(
            self.root,
            clock=lambda: 1_000_000.0,
            store=lambda: store,
            environ={"JARVIS_THINK_SCHEDULE": "on"},
        )

    def test_a_paused_round_moves_the_plan_and_says_why(self) -> None:
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        now = 1_004_000.0
        self.assertTrue(schedule.overdue(now), "without the pause this round would be owed")
        receipt = schedule.after_round(now, since_seq=0, skip_reason="cost_cap")
        assert receipt is not None
        self.assertEqual(receipt["status"], "no_call")
        self.assertTrue(receipt["paused"])
        self.assertEqual(receipt["pause_reason"], "cost_cap")
        self.assertEqual(schedule.state.next_due, now + ts.MIN_MINUTES * 60.0)
        self.assertEqual(
            receipt["next_due"] - now,
            ts.MIN_MINUTES * 60.0,
            "a planned pause retries at the floor, not at the refused interval",
        )
        self.assertEqual(schedule.state.expected_due, schedule.state.next_due)
        self.assertFalse(
            schedule.overdue(now),
            "a planned pause must not read as a stalled round",
        )
        self.assertFalse(schedule.overdue(schedule.state.next_due))
        status = schedule.status(now)
        self.assertTrue(status["paused"])
        self.assertEqual(status["pause_reason"], "cost_cap")

    def test_a_real_failure_still_grows_overdue(self) -> None:
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        # No model call at all, and nothing says the silence was deliberate.
        receipt = schedule.after_round(1_000_600.0, since_seq=0, skip_reason=None)
        assert receipt is not None
        self.assertEqual(receipt["status"], "no_call")
        self.assertNotIn("paused", receipt)
        self.assertTrue(schedule.overdue(1_000_600.0 + ts.ROUND_GRACE_SECONDS + 1.0))
        self.assertFalse(schedule.status(1_000_600.0)["paused"])

    def test_a_skip_that_is_not_a_gate_is_a_failure_not_a_pause(self) -> None:
        """rts3 medium: only the two gates pause; any other early return is owed.

        ``think()`` also returns before the model for a queued chat turn, a
        busy dialogue lane or a waiting sense retry. They are yields, not
        pauses (see YieldTests); anything else is a real failed round.
        """
        for skip in ("surprise", ""):
            store = _Store()
            schedule = self._schedule(store)
            schedule.start(1_000_000.0)
            receipt = schedule.after_round(1_000_600.0, since_seq=0, skip_reason=skip)
            assert receipt is not None
            self.assertNotIn("paused", receipt, skip)
            self.assertNotIn("yielded", receipt, skip)
            self.assertFalse(schedule.status(1_000_600.0)["paused"], skip)
            self.assertTrue(
                schedule.overdue(1_000_600.0 + ts.ROUND_GRACE_SECONDS + 1.0),
                f"{skip!r}: the round is still owed, so overdue must keep growing",
            )

    def test_a_successful_round_clears_the_paused_reason(self) -> None:
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        schedule.after_round(1_000_600.0, since_seq=0, skip_reason="budget")
        self.assertTrue(schedule.state.paused_reason)
        call = store.append("model_call", {"phase": "thought"})
        store.append("model_response", {"call_id": call["id"], "text": '{"next_think":{"minutes":30}}'})
        receipt = schedule.after_round(1_000_700.0, since_seq=0)
        assert receipt is not None
        self.assertEqual(receipt["status"], "ok")
        self.assertIsNone(schedule.state.paused_reason)
        self.assertFalse(schedule.status(1_000_700.0)["paused"])


class YieldTests(_Root):
    """rts4 medium: a busy lane is neither a plan nor a failed round.

    A long dialogue keeps ``think()`` returning before the model. Counted as a
    failed round, the owed time never moved and one conversation turned into a
    stall alarm (and a watchdog restart) mid-turn. Counted as a pause, the
    silence could last for ever. Hence: short retry, no overdue -- bounded.
    """

    def _schedule(self, store: Any, logs: list[str] | None = None) -> ts.ThinkSchedule:
        return ts.ThinkSchedule(
            self.root,
            clock=lambda: 1_000_000.0,
            store=lambda: store,
            log=(lambda event, **fields: logs.append(event)) if logs is not None else None,
            environ={"JARVIS_THINK_SCHEDULE": "on"},
        )

    def test_a_busy_lane_is_retried_short_and_is_not_overdue(self) -> None:
        for skip in sorted(ts.YIELD_SKIP_REASONS):
            # One state file per reason: the first iteration's yield would
            # otherwise give the next one a fresh owed time out of the box.
            ts.state_path(self.root).unlink(missing_ok=True)
            store = _Store()
            schedule = self._schedule(store)
            schedule.start(1_000_000.0)
            # The lane goes busy as the round comes due, not long after it is
            # already a stall: only an on-time round may hide behind the retry.
            now = 1_000_120.0
            self.assertLessEqual(schedule.state.next_due, now, "the round is due and unrun")
            receipt = schedule.after_round(now, since_seq=0, skip_reason=skip)
            assert receipt is not None
            self.assertEqual(receipt["status"], "no_call")
            self.assertTrue(receipt["yielded"], skip)
            self.assertFalse(receipt["yield_expired"], skip)
            self.assertEqual(receipt["yield_reason"], skip)
            self.assertEqual(
                receipt["next_due"],
                now + ts.YIELD_RETRY_SECONDS,
                f"{skip}: a busy lane is retried on the short floor",
            )
            self.assertEqual(schedule.state.next_due, now + ts.YIELD_RETRY_SECONDS, skip)
            self.assertFalse(schedule.overdue(now), f"{skip}: a busy lane is not a late round")
            self.assertFalse(schedule.overdue(now + 600.0), skip)
            status = schedule.status(now + 600.0)
            self.assertTrue(status["yielded"], skip)
            self.assertFalse(status["yield_expired"], skip)
            self.assertEqual(status["overdue_seconds"], 0.0, skip)
            self.assertEqual(status["yield_reason"], skip)

    def test_a_yield_chain_past_its_bound_is_owed_again(self) -> None:
        """The exemption must expire: a yield cannot silence him for ever."""
        store = _Store()
        logs: list[str] = []
        schedule = self._schedule(store, logs)
        schedule.start(1_000_000.0)
        # One continuous dialogue, started as the round came due.
        start = 1_000_120.0
        # 30 minutes of one continuous dialogue: every round yields, none alarms.
        for step in range(30):
            now = start + step * 60.0
            receipt = schedule.after_round(now, since_seq=0, skip_reason="dialogue_busy")
            assert receipt is not None
            self.assertTrue(receipt["yielded"], step)
            self.assertFalse(schedule.overdue(now), step)
        expired_at = start + ts.YIELD_MAX_SECONDS + 120.0
        receipt = schedule.after_round(expired_at, since_seq=0, skip_reason="dialogue_busy")
        assert receipt is not None
        self.assertFalse(receipt["yielded"])
        self.assertTrue(receipt["yield_expired"])
        self.assertIn("think_schedule_yield_expired", logs)
        self.assertTrue(
            schedule.overdue(expired_at),
            "past the bound the round is owed again, not silently yielded",
        )
        status = schedule.status(expired_at)
        self.assertTrue(status["yield_expired"])
        self.assertGreater(
            status["overdue_seconds"],
            300.0,
            "past the watchdog's 300 s threshold, so the alarm fires again",
        )
        self.assertEqual(
            schedule.state.next_due,
            expired_at + ts.MIN_MINUTES * 60.0,
            "an expired yield falls back to the ordinary failed-round floor",
        )

    def test_a_restored_yield_chain_from_the_future_is_not_sane(self) -> None:
        """rts6 low: a far-future chain would never expire and would hide overdue."""
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        for name in ("yield_since", "yield_owed"):
            setattr(schedule.state, name, 1_000_000.0 + ts.STATE_FUTURE_TOLERANCE_SECONDS + 1.0)
            self.assertEqual(schedule._restore_is_sane(1_000_000.0), f"{name}_in_the_future")
            setattr(schedule.state, name, 0.0)

    def test_scheduler_constants_keep_their_relations(self) -> None:
        self.assertGreater(ts.YIELD_MAX_SECONDS - ts.ROUND_GRACE_SECONDS, 300)

    def test_a_successful_round_ends_the_yield_chain(self) -> None:
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        schedule.after_round(1_000_600.0, since_seq=0, skip_reason="chat_queued")
        self.assertGreater(schedule.state.yield_since, 0.0)
        call = store.append("model_call", {"phase": "thought"})
        store.append(
            "model_response",
            {"call_id": call["id"], "text": '{"next_think":{"minutes":30}}'},
        )
        receipt = schedule.after_round(1_000_700.0, since_seq=0)
        assert receipt is not None
        self.assertEqual(receipt["status"], "ok")
        self.assertEqual(schedule.state.yield_since, 0.0)
        self.assertIsNone(schedule.state.yield_reason)
        self.assertFalse(schedule.status(1_000_700.0)["yielded"])

    def test_a_yield_does_not_zero_overdue_that_failures_built(self) -> None:
        """rts5 ②: a busy lane is not a fresh start for the owed round.

        Rounds that never answered left the owed time far behind. One
        ``dialogue_busy`` used to move ``expected_due`` to its own retry, which
        reported a minute of lateness where an hour had already accumulated --
        the stall disappeared from the alarm without ever being fixed.
        """
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        now = 1_012_000.0
        for step in range(3):  # real failures: the owed time does not move
            receipt = schedule.after_round(1_010_000.0 + step * 600.0, since_seq=0)
            assert receipt is not None
            self.assertNotIn("yielded", receipt)
        self.assertGreater(schedule.status(now)["overdue_seconds"], 300.0)
        owed = schedule.state.expected_due
        receipt = schedule.after_round(now, since_seq=0, skip_reason="dialogue_busy")
        assert receipt is not None
        self.assertTrue(receipt["yielded"])
        self.assertEqual(
            schedule.state.expected_due, owed, "the accumulated overdue is not wiped"
        )
        status = schedule.status(now)
        self.assertGreater(
            status["overdue_seconds"], 300.0, "the watchdog still sees the stall"
        )
        self.assertTrue(schedule.overdue(now))

    def test_failures_and_yields_alternating_still_reach_the_alarm(self) -> None:
        """rts5 ②: alternating failure/yield must not silence a stuck round.

        The failure branch clears the yield chain; clearing it without putting
        back the owed time it displaced reset the clock on every cycle, so a
        round that never succeeded was never reported.
        """
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        now = 1_010_000.0
        for step in range(6):
            failed = schedule.after_round(now, since_seq=0)
            self.assertIsNotNone(failed, step)
            now += 60.0
            yielded = schedule.after_round(now, since_seq=0, skip_reason="dialogue_busy")
            assert yielded is not None
            self.assertTrue(yielded["yielded"], step)
            now += ts.YIELD_RETRY_SECONDS
        self.assertGreater(
            schedule.status(now)["overdue_seconds"],
            300.0,
            "after alternating cycles the round is still reported as late",
        )
        self.assertTrue(schedule.overdue(now))

    def test_a_failed_round_puts_back_the_time_the_yield_displaced(self) -> None:
        """rts5 ②: the chain's owed time is restored before it is cleared."""
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        schedule.after_round(1_000_120.0, since_seq=0, skip_reason="dialogue_busy")
        owed = schedule.state.yield_owed
        self.assertEqual(owed, 1_000_000.0, "the chain displaced the round's own time")
        self.assertGreater(schedule.state.expected_due, owed)
        receipt = schedule.after_round(1_000_600.0, since_seq=0)
        assert receipt is not None
        self.assertEqual(
            schedule.state.expected_due, owed, "the failed round is measured from the start"
        )
        self.assertEqual(schedule.state.yield_owed, 0.0)
        self.assertEqual(schedule.state.yield_since, 0.0)
        self.assertFalse(schedule.status(1_000_600.0)["yielded"])


class AlertProducerIntegrationTests(_Root):
    """rts2 medium: the trusted alert pairs come from the writers themselves.

    No fixture that merely re-states the strings: the real
    HealthAlertManager and cost_ledger crossing paths write the rows, and the
    wake list has to recognise them.
    """

    def test_the_real_health_writer_closes_the_wake_list(self) -> None:
        from health_alert import CATEGORY, SOURCE, HealthAlertManager

        class _Graph:
            def add_node(self, *args: Any, **kwargs: Any) -> str:
                return "node-1"

            def auto_link_nodes(self, ids: list[str]) -> None:
                return None

        manager = HealthAlertManager(self.root, _Graph())  # type: ignore[arg-type]
        manager.process_alerts(
            [
                {
                    "severity": "critical",
                    "metric": "heart_rate",
                    "message": "静息心率异常",
                    "observed_at": "2026-10-30T12:00:00+00:00",
                }
            ]
        )
        rows = [row for row in MindStore(self.root).entries(category=CATEGORY, limit=10)]
        self.assertTrue(rows, "the real writer must have appended the alert")
        self.assertEqual(rows[-1]["source"], SOURCE)
        self.assertIn((CATEGORY, SOURCE), ts.TRUSTED_ALERT_PRODUCERS)
        self.assertEqual(ts.wake_reason_for(rows[-1]), "alert")

    def test_the_real_cost_cap_crossing_closes_the_wake_list(self) -> None:
        import cost_ledger

        store = MindStore(self.root)
        ledger = cost_ledger.DayLedger(day="2026-10-30", total_cny=42.0, by_purpose={"think": 42.0})
        decision = cost_ledger.Decision(
            mode="on",
            day="2026-10-30",
            cap_cny=30.0,
            spent_cny=42.0,
            percent=140.0,
            level="pause",
            would_level="pause",
            enforced=True,
            cadence_factor=2.0,
            allow_think=False,
            allow_delegation=False,
            delegation_priority="low",
            allow_moa=False,
            allow_image=False,
            allow_video=False,
            allow_memory=False,
        )
        events = cost_ledger.emit_crossings(store, ledger, decision, root=self.root)
        self.assertTrue(events, "the crossing must have been written")
        rows = store.entries(category=cost_ledger.EVENT_CATEGORY, limit=10)
        self.assertEqual(rows[-1]["source"], cost_ledger.SOURCE)
        self.assertIn(
            (cost_ledger.EVENT_CATEGORY, cost_ledger.SOURCE), ts.TRUSTED_ALERT_PRODUCERS
        )
        self.assertEqual(ts.wake_reason_for(rows[-1]), "alert")

    def test_the_trusted_set_is_read_from_the_writers(self) -> None:
        import cost_ledger
        import health_alert

        self.assertEqual(
            ts.TRUSTED_ALERT_PRODUCERS,
            frozenset(
                {
                    (health_alert.CATEGORY, health_alert.SOURCE),
                    (cost_ledger.EVENT_CATEGORY, cost_ledger.SOURCE),
                }
            ),
        )


class ParkedSlotTests(_Root):
    """rts3 high: one parked slot per reason -- a later refusal may not displace.

    A single slot let a fresh alert be parked *over* a Sir message that was
    already waiting out the 60 s gap, moving its retry to the alert's hourly
    release: up to an hour of silence for a message he had just sent. Both
    directions are covered, plus the v2 file that must migrate on read.
    """

    def _schedule(self, store: Any) -> ts.ThinkSchedule:
        return ts.ThinkSchedule(
            self.root,
            clock=lambda: 1_000_000.0,
            store=lambda: store,
            environ={"JARVIS_THINK_SCHEDULE": "on"},
        )

    @staticmethod
    def _spend_alert_quota(schedule: ts.ThinkSchedule) -> None:
        for step in range(ts.WAKE_MAX_PER_HOUR):
            assert schedule.request_wake(1_000_000.0 + step * 61.0, "alert"), step

    def test_a_refused_alert_does_not_displace_a_parked_sir_message(self) -> None:
        """The exact rts3 scenario: Sir parked by the gap, then a refused alert."""
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        self._spend_alert_quota(schedule)
        # Sir speaks 35 s after the last accepted wake: refused by the 60 s gap.
        self.assertFalse(schedule.request_wake(1_000_340.0, "sir_message"))
        self.assertIn("sir_message", schedule.state.pending_wakes)
        sir_retry = schedule.state.pending_wakes["sir_message"]["retry_at"]
        self.assertEqual(sir_retry, 1_000_365.0, "about 60 s after the last wake")
        # Ten seconds later a credible alert arrives with its own quota spent.
        self.assertFalse(schedule.request_wake(1_000_350.0, "alert"))
        self.assertEqual(
            set(schedule.state.pending_wakes),
            {"sir_message", "alert"},
            "the refused alert must get its own slot, not take Sir's",
        )
        self.assertEqual(
            schedule.state.pending_wakes["sir_message"]["retry_at"],
            sir_retry,
            "Sir's retry must not move to the alert's hourly release",
        )
        self.assertEqual(schedule.state.pending_wakes["alert"]["retry_at"], 1_003_600.0)
        # Sir is woken about a minute after he was refused, not an hour later.
        self.assertEqual(schedule.scan_wake(1_000_366.0), "sir_message")
        self.assertNotIn("sir_message", schedule.state.pending_wakes)
        self.assertIn("alert", schedule.state.pending_wakes, "the alert is still owed")
        # And the alert lands when its own hour frees up.
        self.assertEqual(schedule.scan_wake(1_003_600.0), "alert")
        self.assertEqual(schedule.state.pending_wakes, {})

    def test_a_refused_sir_message_does_not_displace_a_parked_alert(self) -> None:
        """The reverse order must lose nothing either."""
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        self._spend_alert_quota(schedule)
        self.assertFalse(schedule.request_wake(1_000_340.0, "alert"))
        alert_retry = schedule.state.pending_wakes["alert"]["retry_at"]
        self.assertEqual(alert_retry, 1_003_600.0)
        self.assertFalse(schedule.request_wake(1_000_350.0, "sir_message"))
        self.assertEqual(set(schedule.state.pending_wakes), {"alert", "sir_message"})
        self.assertEqual(schedule.state.pending_wakes["alert"]["retry_at"], alert_retry)
        # The strongest reason is retried first.
        self.assertEqual(schedule.scan_wake(1_000_366.0), "sir_message")
        self.assertIn("alert", schedule.state.pending_wakes)
        self.assertEqual(schedule.scan_wake(1_003_600.0), "alert")

    def test_a_v2_single_slot_file_is_migrated_not_dropped(self) -> None:
        """Upgrading the daemon must not cost Sir the wake already parked."""
        ts.state_path(self.root).write_text(
            json.dumps(
                {
                    "version": 2,
                    "interval_seconds": 1800.0,
                    "next_due": 1_000_000.0,
                    "expected_due": 1_000_000.0,
                    "cursor": 0,
                    "pending_wake": {
                        "reason": "sir_message",
                        "at": 999_000.0,
                        "seq": 0,
                        "retry_at": 1_000_030.0,
                        "reported": True,
                    },
                }
            ),
            encoding="utf-8",
        )
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        self.assertEqual(
            schedule.state.pending_wakes,
            {"sir_message": {"at": 999_000.0, "seq": 0, "retry_at": 1_000_030.0, "reported": True}},
        )
        self.assertEqual(schedule.scan_wake(1_000_030.0), "sir_message")

    def test_two_parked_reasons_survive_a_restart(self) -> None:
        """Per-reason slots are durable, not an in-memory nicety."""
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        self._spend_alert_quota(schedule)
        self.assertFalse(schedule.request_wake(1_000_340.0, "sir_message"))
        self.assertFalse(schedule.request_wake(1_000_350.0, "alert"))
        restarted = self._schedule(store)
        restarted.start(1_000_400.0)
        self.assertEqual(set(restarted.state.pending_wakes), {"sir_message", "alert"})
        self.assertEqual(restarted.scan_wake(1_000_401.0), "sir_message")


class DeferWakeTests(_Root):
    """rts3 medium: deferring a refused interrupt may not move the plan later
    than it already was, nor wipe out overdue that failures built up."""

    def _schedule(self, store: Any) -> ts.ThinkSchedule:
        return ts.ThinkSchedule(
            self.root,
            clock=lambda: 1_000_000.0,
            store=lambda: store,
            environ={"JARVIS_THINK_SCHEDULE": "on"},
        )

    def test_an_earlier_scheduled_round_is_not_pushed_to_the_release(self) -> None:
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        for step in range(ts.WAKE_MAX_PER_HOUR):
            assert schedule.request_wake(1_000_000.0 + step * 61.0, "sir_message"), step
        # The next scheduled round is due in 10 minutes; the quota frees in ~55.
        planned = 1_000_600.0
        schedule.state.next_due = planned
        schedule.state.expected_due = planned
        self.assertFalse(schedule.request_wake(1_000_400.0, "sir_message"))
        self.assertEqual(schedule.defer_wake(1_000_400.0), planned)
        self.assertEqual(schedule.state.next_due, planned, "min(original, release)")
        self.assertEqual(schedule.state.expected_due, planned)

    def _full_quota(self, schedule: ts.ThinkSchedule) -> None:
        for step in range(ts.WAKE_MAX_PER_HOUR):
            assert schedule.request_wake(1_000_000.0 + step * 61.0, "sir_message"), step

    def test_failed_rounds_and_refused_interrupts_cannot_reset_the_debt(self) -> None:
        """rts7: a young debt plus failures must still reach overdue."""
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        self._full_quota(schedule)
        schedule.state.next_due = 1_000_400.0
        schedule.state.expected_due = 1_000_400.0
        started = 1_000_400.0
        for _ in range(3):
            release = schedule.defer_wake(
                started + 30.0, "sir_message", round_started=started, round_ok=False
            )
            self.assertEqual(schedule.state.expected_due, 1_000_400.0)
            started = release
        later = 1_000_400.0 + ts.ROUND_GRACE_SECONDS + 600.0
        self.assertGreater(schedule.status(later)["overdue_seconds"], 0)

    def test_a_late_round_that_succeeded_clears_its_debt(self) -> None:
        """rts7 low: success pays the debt even when the round started overdue."""
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        self._full_quota(schedule)
        schedule.state.next_due = 1_000_400.0
        schedule.state.expected_due = 900_000.0
        release = schedule.defer_wake(
            1_000_430.0, "sir_message", round_started=1_000_400.0, round_ok=True
        )
        self.assertEqual(schedule.state.expected_due, release)
        self.assertFalse(schedule.overdue(release))

    def test_a_refused_interrupt_keeps_a_debt_that_predates_the_round(self) -> None:
        """rts6: a consumed plan must not wipe a stall that was already overdue."""
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        for step in range(ts.WAKE_MAX_PER_HOUR):
            assert schedule.request_wake(1_000_000.0 + step * 61.0, "sir_message"), step
        schedule.state.next_due = 1_000_400.0
        schedule.state.expected_due = 900_000.0
        before = schedule.status(1_000_400.0)["overdue_seconds"]
        self.assertGreater(before, 0)
        self.assertFalse(schedule.request_wake(1_000_400.0, "sir_message"))
        release = schedule.defer_wake(1_000_400.0, "sir_message", round_started=1_000_400.0)
        self.assertGreater(release, 1_000_400.0, "the consumed round is not run again")
        self.assertEqual(schedule.state.expected_due, 900_000.0)
        self.assertGreaterEqual(schedule.status(1_000_400.0)["overdue_seconds"], before)

    def test_a_long_healthy_round_is_not_overdue_while_waiting_for_the_quota(self) -> None:
        """A round's own runtime is not a debt: judging by now would raise a false alarm."""
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        for step in range(ts.WAKE_MAX_PER_HOUR):
            assert schedule.request_wake(1_000_000.0 + step * 61.0, "sir_message"), step
        schedule.state.next_due = 1_000_400.0
        schedule.state.expected_due = 1_000_400.0
        finished = 1_001_000.0
        self.assertFalse(schedule.request_wake(finished, "sir_message"))
        release = schedule.defer_wake(finished, "sir_message", round_started=1_000_400.0)
        self.assertEqual(schedule.state.expected_due, release)
        self.assertFalse(schedule.overdue(release))

    def test_a_refused_interrupt_does_not_reset_a_growing_overdue(self) -> None:
        """One refused interrupt must not silence a stall that already exists.

        rts4 ①: the plan is ``min(next_due, release)``. A round that was already
        due is taken at once -- deferring it to the release would postpone a
        round the daemon was entitled to run, and 10 minutes of a spent quota
        would look like punctuality.
        """
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        for step in range(ts.WAKE_MAX_PER_HOUR):
            assert schedule.request_wake(1_000_000.0 + step * 61.0, "sir_message"), step
        # A run of failed rounds left the owed round far behind.
        schedule.state.next_due = 1_000_400.0
        schedule.state.expected_due = 900_000.0
        self.assertTrue(schedule.overdue(1_000_400.0))
        self.assertFalse(schedule.request_wake(1_000_400.0, "sir_message"))
        release = schedule.defer_wake(1_000_400.0, "sir_message")
        self.assertLessEqual(release, 1_000_400.0, "an already-due round is not postponed")
        self.assertEqual(schedule.state.next_due, 1_000_400.0)
        self.assertEqual(
            schedule.state.expected_due,
            900_000.0,
            "an already-overdue round must not be moved forward",
        )
        self.assertTrue(
            schedule.overdue(1_000_400.0 + ts.ROUND_GRACE_SECONDS),
            "overdue keeps growing through the deferral",
        )

    def test_a_round_that_just_ran_does_not_leave_its_own_plan_due(self) -> None:
        """rts5 ①: the plan a finished round consumed is not owed again.

        Sir interrupts during a round while the hour's quota is spent. That
        round had already taken the scheduled round, but ``next_due`` still
        named it, so ``min(next_due, release)`` looked due and the next tick
        thought again -- once per interrupt, the quota meant nothing.
        """
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        for step in range(ts.WAKE_MAX_PER_HOUR):
            assert schedule.request_wake(1_000_000.0 + step * 61.0, "sir_message"), step
        round_started = 1_000_400.0
        schedule.state.next_due = round_started  # the round that just ran
        schedule.state.expected_due = round_started
        self.assertFalse(schedule.request_wake(1_000_430.0, "sir_message"))
        release = schedule.defer_wake(1_000_430.0, "sir_message", round_started=round_started)
        self.assertGreater(
            release, 1_000_430.0, "a round already consumed by the run is not due"
        )
        self.assertEqual(schedule.state.next_due, release)
        self.assertGreater(release, round_started + ts.WAKE_MIN_GAP_SECONDS)
        # A round that started *after* its plan is the same story: the plan was
        # consumed the moment the round ran.
        schedule.state.next_due = round_started - 90.0
        again = schedule.defer_wake(1_000_440.0, "sir_message", round_started=round_started)
        self.assertGreater(again, 1_000_440.0)
        self.assertEqual(schedule.state.next_due, again)

    def test_the_release_follows_the_refused_reason_not_the_newest_slot(self) -> None:
        """rts4 ②: a parked alert may not set Sir's release time.

        Sir is parked first (60 s gap) and that slot stays. Much later the
        alert's hour is spent, so its slot -- newer, and pinned ~54 min out --
        is refused again. The next Sir interrupt is refused by the same 60 s
        gap; its deferral must name that gap, not the alert's far release.
        """
        store = _Store()
        schedule = self._schedule(store)
        schedule.start(1_000_000.0)
        self.assertTrue(schedule.request_wake(1_000_000.0, "sir_message"))
        # Sir speaks again 10 s later: refused by the 60 s gap, parked at 60 s.
        self.assertFalse(schedule.request_wake(1_000_010.0, "sir_message"))
        self.assertEqual(schedule.state.pending_wakes["sir_message"]["retry_at"], 1_000_060.0)
        for step in range(ts.WAKE_MAX_PER_HOUR):
            assert schedule.request_wake(1_004_000.0 + step * 61.0, "alert"), step
        # The alert's own hour is spent: parked with a release ~54 min out, and
        # its slot is the newest one on the books.
        self.assertFalse(schedule.request_wake(1_004_390.0, "alert"))
        self.assertEqual(schedule.state.pending_wakes["alert"]["retry_at"], 1_007_600.0)
        self.assertGreater(
            schedule.state.pending_wakes["alert"]["at"],
            schedule.state.pending_wakes["sir_message"]["at"],
        )
        # A task result refreshes the global 60 s gap; Sir's slot survives it.
        self.assertTrue(schedule.request_wake(1_004_400.0, "task_result"))
        # Sir interrupts again; the gap (not the alert) refuses it.
        self.assertFalse(schedule.request_wake(1_004_420.0, "sir_message"))
        schedule.state.next_due = 1_010_000.0
        schedule.state.expected_due = 1_010_000.0
        release = schedule.defer_wake(1_004_420.0, "sir_message")
        self.assertAlmostEqual(release, 1_004_460.0, delta=1.0, msg="about 60 s later")
        self.assertEqual(schedule.state.next_due, release, "the plan names the release")
        # The alert's own release stays far away and untouched.
        self.assertEqual(schedule.state.pending_wakes["alert"]["retry_at"], 1_007_600.0)
        self.assertNotEqual(release, 1_007_600.0, "the alert's release is not Sir's")


if __name__ == "__main__":
    unittest.main()

