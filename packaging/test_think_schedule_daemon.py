"""End-to-end scheduler tests: the decision drives the real Daemon.tick().

Clock is injected, so "90 minutes from now" is asserted as a fact, not a
sleep. `off` must stay byte-identical to the pre-schedule cadence; `shadow`
must record the would-be interval and change nothing.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import think_schedule as ts
from jarvis_daemon import CST, Daemon

BASE = datetime(2026, 10, 30, 12, 0, tzinfo=CST).timestamp()


class FakeStore:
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

    def of(self, category: str) -> list[dict[str, object]]:
        return [r for r in self.rows if r["category"] == category]


class FakeHooks:
    def __init__(self, root: Path, *, reply: str = '{"thoughts":[]}') -> None:
        self.root = root
        self.timeline_id = "test-timeline"
        self.interrupt_event = threading.Event()
        self.thinking_event = threading.Event()
        self.reply = reply
        self.think_calls = 0
        self.polls = 0
        self.contacts = 0
        self.tasks_calls = 0
        self.dispatches = 0
        self.logs: list[tuple[str, dict[str, object]]] = []
        self.store = FakeStore()
        self.mind = SimpleNamespace(store=self.store, schedule_facts=None)
        self.poll_result = 0
        self.reflections: list[str] = []
        self.last_round_skip: str | None = None

    def poll_imessage(self) -> int:
        return 0

    def poll(self) -> int:
        self.polls += 1
        return self.poll_result

    def think(self) -> bool:
        self.think_calls += 1
        call = self.store.append("model_call", {"phase": "thought"})
        self.store.append("model_response", {"call_id": call["id"], "text": self.reply})
        return True

    def cognition_health(self) -> dict[str, object]:
        return {"status": "healthy", "consecutive_failures": 0}

    def activity_pending(self) -> bool:
        return False

    def thought_delay(self, active: bool) -> float:
        return 15.0 if active else 300.0

    def budget_status(self, phase: str = "thought") -> dict[str, object]:
        return {"allowed": True, "phase": phase}

    def contact(self) -> None:
        self.contacts += 1

    def tasks(self) -> None:
        self.tasks_calls += 1

    def dispatch(self) -> None:
        self.dispatches += 1

    def reflect(self, day: str) -> None:
        self.reflections.append(day)

    def once(self, key: str) -> bool:
        return True  # first claim wins, as the durable ledger does

    def log(self, event: str, **fields: object) -> None:
        self.logs.append((event, fields))

    def queue_accounting(self) -> dict[str, int]:
        return {"pending": 2}


class ScheduleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="jarvis-think-daemon-", dir="/tmp")
        self.addCleanup(self.temporary.cleanup)
        # acceptance=True 的生产约定：root 必须在 <BASE>/t/acceptance-* 下（validate_root 会校验）。
        _acc_base = Path(self.temporary.name).resolve() / "acc"
        _acc_t = _acc_base / "t"
        _acc_t.mkdir(parents=True, exist_ok=True)
        _acc_t.chmod(0o700)
        os.environ["JARVIS_ACCEPTANCE_BASE"] = str(_acc_base)
        self.root = _acc_t / "acceptance-think_schedule_daemon"
        self.root.mkdir(mode=0o700, exist_ok=True)
        self.now = [BASE]
        self.env = patch.dict(os.environ, {"JARVIS_THINK_SCHEDULE": "on"}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)

    def daemon(self, hooks: FakeHooks, root: Path | None = None) -> Daemon:
        return Daemon(hooks, clock=lambda: self.now[0], wall_clock=lambda: self.now[0])

    def hooks(self, reply: str = '{"thoughts":[]}') -> FakeHooks:
        return FakeHooks(self.root, reply=reply)

    def test_ninety_minutes_lands_ninety_minutes_later(self) -> None:
        hooks = self.hooks('{"thoughts":[],"next_think":{"minutes":90,"reason":"夜里安静"}}')
        daemon = self.daemon(hooks)
        daemon.tick()
        self.assertEqual(hooks.think_calls, 1)
        self.assertEqual(daemon.next_due["think"], BASE + 5400.0)

        self.now[0] = BASE + 5399.0
        daemon.tick()
        self.assertEqual(hooks.think_calls, 1, "must not think before the due time")

        self.now[0] = BASE + 5400.0
        daemon.tick()
        self.assertEqual(hooks.think_calls, 2)

    def test_one_minute_becomes_ten_and_the_receipt_says_so(self) -> None:
        hooks = self.hooks('{"next_think":{"minutes":1}}')
        daemon = self.daemon(hooks)
        daemon.tick()
        self.assertEqual(daemon.next_due["think"], BASE + 600.0)
        receipts = hooks.store.of("think_schedule")
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]["payload"]["effective_minutes"], 10.0)
        self.assertTrue(receipts[0]["payload"]["clamped"])

    def test_an_alert_wakes_him_early(self) -> None:
        hooks = self.hooks('{"next_think":{"minutes":90}}')
        daemon = self.daemon(hooks)
        daemon.tick()
        before = daemon.next_due["think"]
        self.now[0] = BASE + 600.0
        # health_alert.HealthAlertManager is the writer that owns this category.
        hooks.store.append("health_alert", {"kind": "disk"}, source="health_alert_manager")
        daemon.tick()
        self.assertEqual(hooks.think_calls, 2)
        self.assertGreater(daemon.next_due["think"], before)
        self.assertIn("alert", [r["payload"]["reason"] for r in hooks.store.of("think_wake")])

    def test_a_self_declared_alert_from_senses_does_not_wake_him(self) -> None:
        """A sensing payload cannot buy the alert quota (red-team rts1 #3)."""
        hooks = self.hooks('{"next_think":{"minutes":90}}')
        daemon = self.daemon(hooks)
        daemon.tick()
        self.now[0] = BASE + 600.0
        hooks.store.append("event", {"kind": "alert", "data": {}}, source="senses")
        daemon.tick()
        self.assertEqual(hooks.think_calls, 1)
        self.assertEqual(daemon.next_due["think"], BASE + 5400.0)
        self.assertFalse(hooks.store.of("think_wake"))

    def test_ordinary_sensing_does_not_wake_him(self) -> None:
        hooks = self.hooks('{"next_think":{"minutes":90}}')
        daemon = self.daemon(hooks)
        daemon.tick()
        self.now[0] = BASE + 600.0
        hooks.store.append(
            "event",
            {"kind": "heart_rate", "data": {"daemon_event_id": "s1", "value": 62}},
            source="senses",
        )
        daemon.tick()
        self.assertEqual(hooks.think_calls, 1)
        self.assertEqual(daemon.next_due["think"], BASE + 5400.0)

    def test_a_restart_does_not_buy_an_extra_round(self) -> None:
        hooks = self.hooks('{"next_think":{"minutes":90}}')
        self.daemon(hooks).tick()
        self.assertEqual(hooks.think_calls, 1)

        self.now[0] = BASE + 600.0
        restarted = self.daemon(hooks)  # same data root, new process
        restarted.tick()
        self.assertEqual(hooks.think_calls, 1, "restart must restore the due time")

        self.now[0] = BASE + 5400.0
        restarted.tick()
        self.assertEqual(hooks.think_calls, 2)

    def test_illegal_field_does_not_void_the_round(self) -> None:
        hooks = self.hooks('{"thoughts":[],"next_think":{"minutes":"soon"}}')
        daemon = self.daemon(hooks)
        daemon.tick()
        self.assertEqual(hooks.think_calls, 1)
        self.assertEqual(daemon.next_due["think"], BASE + ts.INITIAL_MINUTES * 60.0)
        self.assertEqual(hooks.store.of("think_schedule")[0]["payload"]["status"], "invalid")

    def test_shadow_records_and_leaves_the_cadence_alone(self) -> None:
        with patch.dict(os.environ, {"JARVIS_THINK_SCHEDULE": "shadow"}, clear=False):
            hooks = self.hooks('{"next_think":{"minutes":90}}')
            daemon = self.daemon(hooks)
            daemon.tick()
        self.assertEqual(daemon.next_due["think"], BASE + 300.0)  # thought_delay(False)
        receipts = hooks.store.of("think_schedule")
        self.assertEqual(receipts[0]["payload"]["effective_minutes"], 90.0)
        self.assertTrue(receipts[0]["payload"]["shadow"])
        self.assertIsNone(hooks.mind.schedule_facts, "shadow must not change the prompt")

    def test_off_mode_is_the_old_cadence_and_writes_no_state(self) -> None:
        with patch.dict(os.environ, {"JARVIS_THINK_SCHEDULE": ""}, clear=False):
            hooks = self.hooks('{"next_think":{"minutes":90}}')
            daemon = self.daemon(hooks)
            daemon.tick()
        self.assertEqual(hooks.think_calls, 1)
        self.assertEqual(daemon.next_due["think"], BASE + 300.0)
        self.assertFalse(ts.state_path(self.root).exists())
        self.assertFalse(hooks.store.of("think_schedule"))
        self.assertIsNone(hooks.mind.schedule_facts)

    def test_waiting_does_not_stop_the_other_lanes(self) -> None:
        hooks = self.hooks('{"next_think":{"minutes":90}}')
        daemon = self.daemon(hooks)
        daemon.tick()
        polls, contacts = hooks.polls, hooks.contacts
        self.now[0] = BASE + 900.0
        daemon.tick()
        self.assertEqual(hooks.think_calls, 1)
        self.assertGreater(hooks.polls, polls, "ingress must keep polling while waiting")
        self.assertGreater(hooks.contacts, contacts, "contact keeps running while waiting")
        self.assertGreaterEqual(hooks.tasks_calls, 1)
        self.assertGreaterEqual(hooks.dispatches, 1)

    def test_a_finished_task_result_wakes_him(self) -> None:
        hooks = self.hooks('{"next_think":{"minutes":90}}')
        daemon = self.daemon(hooks)
        daemon.tick()
        self.now[0] = BASE + 600.0
        hooks.store.append("k0_result", {"state": "SUCCEEDED"}, source="k0")
        daemon.tick()
        self.assertEqual(hooks.think_calls, 2)
        self.assertEqual(
            [r["payload"]["reason"] for r in hooks.store.of("think_wake")], ["task_result"]
        )

    def test_a_long_task_result_wakes_him(self) -> None:
        hooks = self.hooks('{"next_think":{"minutes":90}}')
        daemon = self.daemon(hooks)
        daemon.tick()
        self.now[0] = BASE + 600.0
        hooks.store.append("delegation_result", {"status": "finished"}, source="delegation")
        daemon.tick()
        self.assertEqual(hooks.think_calls, 2)

    def test_an_execution_fault_wakes_him(self) -> None:
        hooks = self.hooks('{"next_think":{"minutes":90}}')
        daemon = self.daemon(hooks)
        daemon.tick()
        self.now[0] = BASE + 600.0
        hooks.store.append("k0_result", {"state": "failed"}, source="k0")
        daemon.tick()
        self.assertEqual(hooks.think_calls, 2)
        self.assertEqual(
            [r["payload"]["reason"] for r in hooks.store.of("think_wake")], ["execution_fault"]
        )

    def test_a_sir_message_wakes_him(self) -> None:
        hooks = self.hooks('{"next_think":{"minutes":90}}')
        daemon = self.daemon(hooks)
        daemon.tick()
        self.now[0] = BASE + 600.0
        hooks.store.append(
            "event",
            {"kind": "conversation", "data": {"daemon_event_id": "s1"}},
            source="imessage",
        )
        daemon.tick()
        self.assertEqual(hooks.think_calls, 2)
        self.assertEqual(
            [r["payload"]["reason"] for r in hooks.store.of("think_wake")], ["sir_message"]
        )

    def test_shadow_keeps_the_input_pull_in(self) -> None:
        """Shadow records only: incoming input still pulls the round in as before."""
        with patch.dict(os.environ, {"JARVIS_THINK_SCHEDULE": "shadow"}, clear=False):
            hooks = self.hooks('{"next_think":{"minutes":90}}')
            daemon = self.daemon(hooks)
            daemon.tick()
            self.assertEqual(daemon.next_due["think"], BASE + 300.0)
            hooks.poll_result = 1
            self.now[0] = BASE + 30.0
            daemon.tick()
        self.assertEqual(daemon.next_due["think"], BASE + 30.0 + 15.0)
        self.assertEqual(hooks.think_calls, 1)

    def test_the_night_reflection_still_runs_while_waiting(self) -> None:
        hooks = self.hooks('{"next_think":{"minutes":90}}')
        daemon = self.daemon(hooks)
        self.now[0] = datetime(2026, 10, 30, 23, 35, tzinfo=CST).timestamp()
        daemon.tick()
        self.assertEqual(hooks.reflections, ["2026-10-30"])
        self.assertEqual(hooks.think_calls, 1)

    def test_facts_are_available_to_the_next_round(self) -> None:
        hooks = self.hooks('{"next_think":{"minutes":90}}')
        daemon = self.daemon(hooks)
        daemon.tick()
        # The first round is handed the *current* state (the 30-minute start).
        self.assertEqual(hooks.mind.schedule_facts["interval_min"], ts.INITIAL_MINUTES)
        self.now[0] = BASE + 5400.0
        daemon.tick()
        facts = hooks.mind.schedule_facts
        self.assertEqual(facts["interval_min"], 90.0)
        self.assertEqual(facts["backlog"], 2)
        self.assertLessEqual(
            len(json.dumps(facts, ensure_ascii=False, separators=(",", ":")).encode()), 300
        )

    def test_off_mode_never_reads_the_state_file(self) -> None:
        """Not even once: `off` must not depend on the data root at all."""
        calls: list[Path] = []
        original = ts.load_state

        def counting(root: Path) -> tuple[ts.ThinkState, str | None]:
            calls.append(root)
            return original(root)

        with patch.dict(os.environ, {"JARVIS_THINK_SCHEDULE": ""}, clear=False):
            with patch.object(ts, "load_state", counting):
                hooks = self.hooks('{"next_think":{"minutes":90}}')
                daemon = self.daemon(hooks)
                for _ in range(3):
                    daemon.tick()
        self.assertEqual(hooks.think_calls, 1)
        self.assertEqual(calls, [], "off must not touch the schedule state at all")

    def test_off_mode_survives_a_hostile_state_file(self) -> None:
        """A directory where the state file belongs cannot break `off`."""
        ts.state_path(self.root).mkdir(parents=True)

        def explode(root: Path) -> object:
            raise AssertionError("off must not read the schedule state")

        with patch.dict(os.environ, {"JARVIS_THINK_SCHEDULE": ""}, clear=False):
            with patch.object(ts, "load_state", explode):
                hooks = self.hooks('{"next_think":{"minutes":90}}')
                daemon = self.daemon(hooks)
                daemon.tick()
        self.assertEqual(hooks.think_calls, 1)
        self.assertEqual(daemon.next_due["think"], BASE + 300.0)

    def test_corrupt_state_falls_back_to_defaults_and_alarms(self) -> None:
        ts.state_path(self.root).write_text("{oops", encoding="utf-8")
        hooks = self.hooks('{"next_think":{"minutes":90}}')
        self.daemon(hooks).tick()
        self.assertIn("think_schedule_state_corrupt", [e for e, _ in hooks.logs])
        self.assertEqual(ts.load_state(self.root)[1], None, "the round rewrites a valid state")

    def test_a_refused_interrupt_wake_waits_for_the_quota_not_a_fixed_floor(self) -> None:
        """rts5 ①: the plan the interrupted round consumed is not owed again.

        The limiter still refuses the wake and keeps it parked with the hour's
        own release, never a fixed 60 s floor. But ``next_due`` still named the
        round that just ran, so ``min(next_due, release)`` used to look due and
        the very next tick thought again -- once per interrupt, inside a spent
        quota. ``round_started`` says that plan was consumed: only the release
        is left to wait for.
        """
        wakes = [
            {"at": BASE - 300.0 + step * 40.0, "reason": "sir_message"}
            for step in range(ts.WAKE_MAX_PER_HOUR)
        ]
        ts.save_state(
            self.root,
            ts.ThinkState(
                interval_seconds=5400.0,
                next_due=BASE,
                expected_due=BASE,
                last_wake=wakes[-1],
                wakes=wakes,
            ),
        )
        hooks = self.hooks('{"next_think":{"minutes":90}}')
        original = hooks.think
        rounds = {"n": 0}

        def think_then_message() -> bool:
            result = original()
            rounds["n"] += 1
            if rounds["n"] == 1:
                hooks.interrupt_event.set()  # Sir's message landed mid-round
            return result

        hooks.think = think_then_message  # type: ignore[method-assign]
        daemon = self.daemon(hooks)
        daemon.tick()
        self.assertEqual(hooks.think_calls, 1)
        # Refused (six Sir wakes already inside the hour) but kept pending, and
        # the plan names the moment the oldest of them ages out. The round that
        # just ran had already taken the plan it found, so that plan is not
        # owed a second time: no round is due before the release.
        schedule = daemon._think_schedule
        assert isinstance(schedule, ts.ThinkSchedule)
        self.assertIn("sir_message", schedule.state.pending_wakes)
        self.assertEqual(
            schedule.state.pending_wakes["sir_message"]["retry_at"],
            BASE + 3300.0,
            "the parked wake still waits for the hour, not a fixed floor",
        )
        self.assertEqual(
            daemon.next_due["think"],
            BASE + 3300.0,
            "the consumed round left only the limiter's release to wait for",
        )
        self.assertEqual(
            schedule.state.next_due,
            daemon.next_due["think"],
            "the daemon and the state file must agree on the plan",
        )
        # A minute later -- past the old fixed floor -- nothing has thought.
        self.now[0] = BASE + ts.WAKE_MIN_GAP_SECONDS
        daemon.tick()
        self.assertEqual(
            hooks.think_calls,
            1,
            "a refused interrupt may not buy a round inside a spent hour",
        )
        self.assertEqual(daemon.next_due["think"], BASE + 3300.0)
        # At the release the limiter itself frees the slot, and the round that
        # reads Sir's message discharges it.
        self.now[0] = BASE + 3300.0
        daemon.tick()
        self.assertEqual(hooks.think_calls, 2, "the release, and only it, buys the round")
        self.assertEqual(
            schedule.state.pending_wakes,
            {},
            "the round that read Sir's message discharges it",
        )
        suppressed = [
            row
            for row in hooks.store.of("think_wake_suppressed")
            if isinstance(row["payload"], dict) and row["payload"].get("reason") == "sir_message"
        ]
        self.assertEqual(
            len(suppressed), 1, "the refusal is recorded once, not once per tick"
        )
        self.assertFalse(hooks.store.of("think_wake"), "the refused wake was never accepted")

    def test_a_refused_interrupt_keeps_the_overdue_failures_built(self) -> None:
        """rts6: quota-full interrupts must not silence a stall on the heartbeat."""
        wakes = [
            {"at": BASE - 300.0 + step * 40.0, "reason": "sir_message"}
            for step in range(ts.WAKE_MAX_PER_HOUR)
        ]
        owed = BASE - 600.0  # inside grace: only the failure keeps it (rts7)
        ts.save_state(
            self.root,
            ts.ThinkState(
                interval_seconds=5400.0,
                next_due=BASE,
                expected_due=owed,
                last_wake=wakes[-1],
                wakes=wakes,
            ),
        )
        hooks = self.hooks('{"next_think":{"minutes":90}}')

        def failed_think_then_message() -> bool:
            # The model call is made but no reply lands: a failed round.
            hooks.think_calls += 1
            hooks.store.append("model_call", {"phase": "thought"})
            hooks.interrupt_event.set()
            return False

        hooks.think = failed_think_then_message  # type: ignore[method-assign]
        daemon = self.daemon(hooks)
        daemon.tick()
        schedule = daemon._think_schedule
        assert isinstance(schedule, ts.ThinkSchedule)
        self.assertEqual(hooks.think_calls, 1)
        self.assertEqual(schedule.state.expected_due, owed)
        self.assertGreater(schedule.status(BASE + ts.ROUND_GRACE_SECONDS)["overdue_seconds"], 300)

    def test_a_consumed_plan_survives_a_restart_without_an_extra_round(self) -> None:
        """rts5 ①: a restart is not evidence -- the consumed plan stays consumed.

        The refused interrupt leaves a plan that is only the limiter's release.
        A new process must read that same plan back: the round it already ran
        may not be re-run just because the daemon came up, and the parked wake
        is still discharged by the round the release buys.
        """
        wakes = [
            {"at": BASE - 300.0 + step * 40.0, "reason": "sir_message"}
            for step in range(ts.WAKE_MAX_PER_HOUR)
        ]
        ts.save_state(
            self.root,
            ts.ThinkState(
                interval_seconds=5400.0,
                next_due=BASE,
                expected_due=BASE,
                last_wake=wakes[-1],
                wakes=wakes,
            ),
        )
        hooks = self.hooks('{"next_think":{"minutes":90}}')
        original = hooks.think
        rounds = {"n": 0}

        def think_then_interrupt_once() -> bool:
            result = original()
            rounds["n"] += 1
            if rounds["n"] == 1:
                hooks.interrupt_event.set()  # Sir's message landed mid-round
            return result

        hooks.think = think_then_interrupt_once  # type: ignore[method-assign]
        self.daemon(hooks).tick()
        self.assertEqual(hooks.think_calls, 1)

        # Same data root, new process, a minute later.
        self.now[0] = BASE + ts.WAKE_MIN_GAP_SECONDS
        restarted = self.daemon(hooks)
        restarted.tick()
        self.assertEqual(hooks.think_calls, 1, "the restarted daemon re-ran a spent round")
        self.assertEqual(
            restarted.next_due["think"],
            BASE + 3300.0,
            "the release, not 'restart means think now'",
        )
        self.now[0] = BASE + 3300.0
        restarted.tick()
        self.assertEqual(hooks.think_calls, 2)
        schedule = restarted._think_schedule
        assert isinstance(schedule, ts.ThinkSchedule)
        self.assertEqual(schedule.state.pending_wakes, {})

    def test_a_long_dialogue_is_not_an_overdue_round(self) -> None:
        """rts4 medium: a busy dialogue lane must not look like a stall.

        Half an hour of one conversation: every tick yields before the model,
        the heartbeat stays healthy, ``overdue_seconds`` stays 0 (so the
        watchdog's 300 s self-heal does not fire and nothing restarts the
        daemon mid-dialogue), and the plan is retried every minute.
        """
        hooks = self.hooks()
        rounds = {"n": 0}

        def busy_dialogue() -> bool:
            rounds["n"] += 1
            hooks.last_round_skip = "dialogue_busy"
            return True

        hooks.think = busy_dialogue  # type: ignore[method-assign]
        daemon = self.daemon(hooks)
        daemon.tick()
        self.assertEqual(rounds["n"], 1, "the tick tried the round and yielded")
        schedule = daemon._think_schedule
        assert isinstance(schedule, ts.ThinkSchedule)
        for step in range(1, 31):  # 30 minutes of dialogue, one tick a minute
            self.now[0] = BASE + step * 60.0
            daemon.tick()
        self.assertEqual(rounds["n"], 31)
        status = schedule.status(self.now[0])
        self.assertTrue(status["yielded"])
        self.assertEqual(status["yield_reason"], "dialogue_busy")
        self.assertEqual(status["overdue_seconds"], 0.0, "a yield is not overdue")
        self.assertFalse(status["yield_expired"])
        daemon.heartbeat("idle", force=True)
        beat = json.loads((self.root / "daemon.heartbeat").read_text())
        self.assertEqual(beat["status"], "healthy")
        self.assertEqual(beat["think_schedule"]["overdue_seconds"], 0.0)
        self.assertTrue(beat["think_schedule"]["yielded"])

    def test_a_yield_chain_past_its_bound_alarms_again(self) -> None:
        """The yield is bounded: past it the heartbeat says degraded again."""
        hooks = self.hooks()

        def busy_dialogue() -> bool:
            hooks.last_round_skip = "dialogue_busy"
            return True

        hooks.think = busy_dialogue  # type: ignore[method-assign]
        daemon = self.daemon(hooks)
        daemon.tick()
        # Jump past the bound in one step: the lane never freed.
        self.now[0] = BASE + ts.YIELD_MAX_SECONDS + 900.0
        daemon.tick()
        schedule = daemon._think_schedule
        assert isinstance(schedule, ts.ThinkSchedule)
        status = schedule.status(self.now[0])
        self.assertTrue(status["yield_expired"])
        self.assertGreater(
            status["overdue_seconds"],
            300.0,
            "past the bound the watchdog's self-heal threshold is crossed",
        )
        daemon.heartbeat("idle", force=True)
        beat = json.loads((self.root / "daemon.heartbeat").read_text())
        self.assertEqual(beat["status"], "degraded")
        self.assertGreater(beat["think_schedule"]["overdue_seconds"], 300.0)

    def test_a_parked_alert_does_not_postpone_a_sir_message(self) -> None:
        """rts2 high1 end to end: the alert's spent quota is not Sir's."""
        wakes = [
            {"at": BASE - 300.0 + step * 40.0, "reason": "alert"}
            for step in range(ts.WAKE_MAX_PER_HOUR)
        ]
        ts.save_state(
            self.root,
            ts.ThinkState(
                interval_seconds=5400.0,
                next_due=BASE + 5400.0,
                expected_due=BASE + 5400.0,
                last_wake=wakes[-1],
                wakes=wakes,
                pending_wakes={
                    "alert": {"at": BASE, "seq": 0, "retry_at": BASE + 3600.0}
                },
            ),
        )
        hooks = self.hooks('{"next_think":{"minutes":90}}')
        daemon = self.daemon(hooks)
        self.now[0] = BASE + 15.0
        daemon.tick()
        self.assertEqual(hooks.think_calls, 0, "the parked alert alone does not pull a round in")
        # Sir speaks while that alert is still parked.
        hooks.store.append("voice_user", {"text": "在吗"}, source="speech")
        self.now[0] = BASE + 40.0
        daemon.tick()
        self.assertEqual(hooks.think_calls, 1, "a parked alert must not postpone Sir")
        reasons = [
            str(row["payload"].get("reason"))
            for row in hooks.store.of("think_wake")
            if isinstance(row["payload"], dict)
        ]
        self.assertIn("sir_message", reasons)

    def test_a_round_that_read_the_alert_does_not_think_again(self) -> None:
        """A due round acknowledges what it read; the next scan must not re-wake."""
        hooks = self.hooks('{"next_think":{"minutes":90}}')
        daemon = self.daemon(hooks)
        daemon.tick()
        self.assertEqual(hooks.think_calls, 1)
        # The alert lands exactly when the round is due, so the round reads it.
        self.now[0] = BASE + 5400.0
        hooks.store.append("health_alert", {"kind": "disk"}, source="health_alert_manager")
        daemon.tick()
        self.assertEqual(hooks.think_calls, 2)
        self.assertFalse(hooks.store.of("think_wake"), "a round that read it is not a wake")
        self.now[0] = BASE + 5400.0 + 61.0
        daemon.tick()
        self.assertEqual(
            hooks.think_calls, 2, "must not pull the round in for an alert it already read"
        )


class BacklogTests(unittest.TestCase):
    """Requirement 8: waiting must not fail, park or drop pending senses.

    Uses the real Wiring/MindStore (fixture, no model call): the queue, the
    receipt tables and finish_round are the production ones.
    """

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="jarvis-acceptance-think-backlog-", dir="/tmp")
        self.addCleanup(self.temporary.cleanup)
        # acceptance=True 的生产约定：root 必须在 <BASE>/t/acceptance-* 下（validate_root 会校验）。
        _acc_base = Path(self.temporary.name).resolve() / "acc"
        _acc_t = _acc_base / "t"
        _acc_t.mkdir(parents=True, exist_ok=True)
        _acc_t.chmod(0o700)
        os.environ["JARVIS_ACCEPTANCE_BASE"] = str(_acc_base)
        self.root = _acc_t / "acceptance-think_schedule_daemon"
        self.root.mkdir(mode=0o700, exist_ok=True)
        self.now = [BASE]
        self.env = patch.dict(os.environ, {"JARVIS_THINK_SCHEDULE": "on"}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)

    def _wiring(self):
        import daemon_wiring

        return daemon_wiring.Wiring.create(
            self.root, fixture=True, acceptance=True, clock=lambda: self.now[0]
        )

    def _senses(self, wiring, count: int) -> list[str]:
        ids = []
        for index in range(count):
            identity = f"sense-{index}"
            wiring.mind.ingest(
                "microphone",
                {
                    "daemon_event_id": identity,
                    "sense_event": {
                        "source": "senses",
                        "kind": "speech",
                        "observed_at": "2026-10-30T04:00:00+00:00",
                        "payload": {"index": index},
                    },
                },
                source="senses",
            )
            ids.append(identity)
        return ids

    def test_waiting_neither_fails_nor_drops_them(self) -> None:
        from daemon_wiring import sense_rows

        wiring = self._wiring()
        self._senses(wiring, 5)
        ts.save_state(
            self.root,
            ts.ThinkState(interval_seconds=5400.0, next_due=BASE + 5400.0, cursor=0),
        )
        daemon = Daemon(wiring, clock=lambda: self.now[0], wall_clock=lambda: self.now[0])
        for step in range(1, 5):
            self.now[0] = BASE + step * 600.0
            daemon.tick()
        pending = sense_rows(wiring.mind.store, 10)
        self.assertEqual([row["payload"]["data"]["daemon_event_id"] for row in pending],
                         [f"sense-{i}" for i in range(5)])
        with wiring.connect() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM sense_retry").fetchone()[0], 0,
                "a scheduled wait must not charge a perception failure",
            )
        self.assertEqual(wiring.mind.store.count("daemon_sense_suspended"), 0)


    def test_only_the_batch_that_entered_the_prompt_is_charged(self) -> None:
        """A bounded batch: rows the budget left out keep no charge at all."""
        import daemon_wiring
        from daemon_wiring import sense_rows

        wiring = self._wiring()
        self._senses(wiring, 4)
        # PENDING_SENSE_LIMIT is the production bound on how many pending rows
        # one round may carry; shrinking it is the same trim, not a new path.
        with patch.object(daemon_wiring, "PENDING_SENSE_LIMIT", 2):
            delivered = wiring.mind.context()["daemon_pending_senses"]
        delivered_ids = [row["id"] for row in delivered]
        self.assertEqual(len(delivered_ids), 2, "only the bounded batch is prompted")
        for identity in delivered_ids:
            wiring.mind.store.append(
                "daemon_sense_consumed", {"event_id": identity}, source="test:prompted"
            )
        wiring.finish_round(delivered, True, None)
        with wiring.connect() as db:
            charged = {
                row[0]
                for row in db.execute("SELECT event_id FROM sense_retry WHERE state='completed'")
            }
        self.assertEqual(charged, set(delivered_ids), "only the prompted rows are charged")
        remaining = sense_rows(wiring.mind.store, 10)
        self.assertEqual(len(remaining), 2, "only the unprompted rows stay queued")
        self.assertEqual(wiring.mind.store.count("daemon_sense_suspended"), 0)
        self.assertEqual(wiring.queue_accounting()["pending"], 2, "only trimmed rows remain pending")


class RealThinkSkipTests(unittest.TestCase):
    """rts3 medium: after_round believes think()'s own statement, not a probe.

    Drives the *real* ``Wiring.think()`` (fixture acceptance root, real cost
    ledger, real budget gate) and the real ``Daemon`` -- the previous design
    probed the two gates after the fact, so a round that died before the model
    call while the cap happened to be reached was reported as a planned pause.
    """

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(
            prefix="jarvis-acceptance-think-skip-", dir="/tmp"
        )
        self.addCleanup(self.temporary.cleanup)
        # acceptance=True 的生产约定：root 必须在 <BASE>/t/acceptance-* 下（validate_root 会校验）。
        _acc_base = Path(self.temporary.name).resolve() / "acc"
        _acc_t = _acc_base / "t"
        _acc_t.mkdir(parents=True, exist_ok=True)
        _acc_t.chmod(0o700)
        os.environ["JARVIS_ACCEPTANCE_BASE"] = str(_acc_base)
        self.root = _acc_t / "acceptance-think_schedule_daemon"
        self.root.mkdir(mode=0o700, exist_ok=True)
        self.now = [BASE]
        import cost_ledger

        cost_ledger._FILE_CACHE.clear()
        cost_ledger._LEDGER_CACHE.clear()
        self.addCleanup(cost_ledger._FILE_CACHE.clear)
        self.addCleanup(cost_ledger._LEDGER_CACHE.clear)

    def _wiring(self):
        import daemon_wiring

        return daemon_wiring.Wiring.create(
            self.root, fixture=True, acceptance=True, clock=lambda: self.now[0]
        )

    def _after(self, wiring, *, mode: str):
        """The real Daemon reading the real hooks, then after_round's verdict."""
        daemon = Daemon(wiring, clock=lambda: self.now[0], wall_clock=lambda: self.now[0])
        schedule = ts.ThinkSchedule(
            self.root,
            clock=lambda: self.now[0],
            store=lambda: wiring.mind.store,
            environ={"JARVIS_THINK_SCHEDULE": "on"},
        )
        schedule.start(self.now[0])
        receipt = schedule.after_round(
            self.now[0] + 600.0, since_seq=0, skip_reason=daemon._round_skip_reason()
        )
        assert receipt is not None
        return daemon, schedule, receipt

    def test_the_real_cost_cap_is_reported_as_a_pause(self) -> None:
        import cost_ledger

        directory = self.root / cost_ledger.TRACE_DIRNAME
        directory.mkdir(parents=True, exist_ok=True)
        record = {
            "ts": cost_ledger.beijing_now().isoformat(),
            "phase": "inner",
            "provider": "deepseek",
            "model": "deepseek-flash",
            "usage": {"prompt_tokens": 1_000_000, "completion_tokens": 1_000_000},
        }
        (directory / "current.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
        env = {
            "JARVIS_LOOP_DATA": str(self.root),
            cost_ledger.MODE_ENV: "on",
            cost_ledger.CAP_ENV: "10.0",
        }
        with patch.dict(os.environ, env, clear=False):
            wiring = self._wiring()
            self.assertFalse(wiring.think(), "the cap must stop the round")
            self.assertEqual(wiring.last_round_skip, "cost_cap")
            _, schedule, receipt = self._after(wiring, mode="on")
        self.assertEqual(receipt["status"], "no_call")
        self.assertTrue(receipt["paused"])
        self.assertEqual(receipt["pause_reason"], "cost_cap")
        self.assertTrue(schedule.status(self.now[0])["paused"])

    def test_the_real_budget_gate_is_reported_as_a_pause(self) -> None:
        with patch.dict(os.environ, {"JARVIS_COST_CAP_MODE": "off"}, clear=False):
            wiring = self._wiring()
            wiring.budget_status = lambda phase="thought": {  # type: ignore[method-assign]
                "allowed": False,
                "unknown": False,
                "remaining": 0,
            }
            self.assertFalse(wiring.think(), "the budget must stop the round")
            self.assertEqual(wiring.last_round_skip, "budget")
            _, _, receipt = self._after(wiring, mode="on")
        self.assertTrue(receipt["paused"])
        self.assertEqual(receipt["pause_reason"], "budget")

    def test_a_fault_before_the_model_call_is_not_a_pause(self) -> None:
        """The gates are reached, but the round never asked: not a planned pause."""
        with patch.dict(os.environ, {"JARVIS_COST_CAP_MODE": "off"}, clear=False):
            wiring = self._wiring()
            # Both gates would say "no" if probed -- exactly what the old code
            # trusted. A dead round must still not be reported as a plan.
            wiring.budget_status = lambda phase="thought": {  # type: ignore[method-assign]
                "allowed": False,
                "unknown": False,
                "remaining": 0,
            }

            def explode() -> None:
                raise RuntimeError("compact failed before the model call")

            wiring.compact_pending = explode  # type: ignore[method-assign]
            with self.assertRaises(RuntimeError):
                wiring.think()
            self.assertIsNone(wiring.last_round_skip, "a fault is not a stated pause")
            daemon, schedule, receipt = self._after(wiring, mode="on")
            self.assertIsNone(daemon._round_skip_reason())
        self.assertEqual(receipt["status"], "no_call")
        self.assertNotIn("paused", receipt)
        self.assertTrue(
            schedule.overdue(self.now[0] + 600.0 + ts.ROUND_GRACE_SECONDS + 1.0),
            "the round is still owed, so the stall alarm must keep working",
        )


if __name__ == "__main__":
    unittest.main()
