"""Regression tests for daily-reflection scheduling (INCIDENT 2026-10-23..10-26).

Evidence for the incident is in docs/reports/SELFDEV_memory_hygiene.md. The two
defects covered here:

1. `Daemon.tick()` only ever named *today* (jarvis_daemon.py, REFLECTION_HOUR
   block), so every night the process was stopped left a permanent hole. Measured
   in daemon.db: the process exited 2026-10-23T00:00:08 and restarted only
   2026-10-26T19:44:06, so days 10-23/24/25 have no reflections row and no
   `reflection:<day>` once-key.
2. `reflect_once()` reserved `reflection:<day>` before the model call and the
   error path said "no automatic retry", so the single 2026-10-26 model failure
   (`status='invalid'`) could never be retried.

These tests fail on the pre-fix code (no catch-up scan, no retry) and pass after.
"""

from __future__ import annotations

import os
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import reflection
from jarvis_daemon import CST, REFLECTION_LOOKBACK_DAYS, REFLECTION_MAX_ATTEMPTS, Daemon


class PendingDaySelectionTests(unittest.TestCase):
    """reflection.pending_days(): which missed days are worth re-reflecting."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="jarvis-reflection-pending-", dir="/tmp")
        self.addCleanup(self.temporary.cleanup)
        # acceptance=True 的生产约定：root 必须在 <BASE>/t/acceptance-* 下（validate_root 会校验）。
        _acc_base = Path(self.temporary.name).resolve() / "acc"
        _acc_t = _acc_base / "t"
        _acc_t.mkdir(parents=True, exist_ok=True)
        _acc_t.chmod(0o700)
        os.environ["JARVIS_ACCEPTANCE_BASE"] = str(_acc_base)
        self.root = _acc_t / "acceptance-reflection_backfill"
        self.root.mkdir(mode=0o700, exist_ok=True)

    def _seed(self, rows: list[tuple[str, str]]) -> None:
        db = reflection._reflection_db(self.root)  # noqa: SLF001 - test setup of own table
        try:
            db.executemany(
                "INSERT INTO reflections VALUES(?,?,?,?,?,?)",
                [(day, status, None, None, "2026-10-28T00:00:00+00:00", "{}") for day, status in rows],
            )
            db.commit()
        finally:
            db.close()

    def test_reports_oldest_first_and_skips_completed_and_empty_days(self) -> None:
        self._seed([("2026-10-25", "completed"), ("2026-10-24", "invalid")])
        with_data = {"2026-10-23", "2026-10-24", "2026-10-25", "2026-10-26"}
        with patch.object(
            reflection,
            "collect_day",
            side_effect=lambda day, root: {"date": day, "events": [{"id": day}] if day in with_data else []},
        ):
            days = reflection.pending_days(self.root, "2026-10-26", 7)
        # 10-19/20/21/22 have no source events, 10-25 is completed, 10-26 is today.
        self.assertEqual(days, ["2026-10-23", "2026-10-24"])

    def test_missing_reflection_table_treats_every_day_with_data_as_pending(self) -> None:
        # First run on a fresh data root: nothing recorded yet, so repair the days
        # that do have source events instead of pretending they were reflected.
        with patch.object(
            reflection,
            "collect_day",
            side_effect=lambda day, root: {"date": day, "events": [{"id": day}]},
        ):
            days = reflection.pending_days(self.root, "2026-10-26", 7)
        self.assertEqual(days, [f"2026-10-{n}" for n in range(19, 26)])

    def test_lookback_bounds_the_window_and_rejects_nonsense(self) -> None:
        with patch.object(
            reflection,
            "collect_day",
            side_effect=lambda day, root: {"date": day, "events": [{"id": day}]},
        ):
            self._seed([])
            self.assertEqual(
                reflection.pending_days(self.root, "2026-10-26", 2), ["2026-10-24", "2026-10-25"]
            )
        with self.assertRaises(ValueError):
            reflection.pending_days(self.root, "2026-10-26", 0)


class FakeHooks:
    """Minimal Hooks implementation that records reflection dispatches."""

    def __init__(
        self,
        root: Path,
        *,
        pending: str | None,
        attempts: int = 0,
        pending_days: list[str] | None = None,
        attempts_by_day: dict[str, int] | None = None,
    ) -> None:
        self.root = root
        self.timeline_id = "test-timeline"
        self.interrupt_event = threading.Event()
        self.thinking_event = threading.Event()
        self.pending = pending
        self.attempts = attempts
        self.pending_days = pending_days
        self.attempts_by_day = attempts_by_day
        self.lookback: int | None = None
        self.reflected: list[str] = []
        self.keys: list[str] = []
        self.logs: list[tuple[str, dict[str, object]]] = []

    def poll_imessage(self) -> int:
        return 0

    def poll(self) -> int:
        return 0

    def think(self) -> bool:
        return False

    def cognition_health(self) -> dict[str, object]:
        return {"stage": "idle", "status": "ok"}

    def activity_pending(self) -> bool:
        return False

    def thought_delay(self, active: bool) -> float:
        return 300.0

    def budget_status(self, phase: str = "thought") -> dict[str, object]:
        return {"allowed": True, "phase": phase}

    def contact(self) -> None:
        return None

    def tasks(self) -> None:
        return None

    def dispatch(self) -> None:
        return None

    def reflect(self, day: str) -> None:
        self.reflected.append(day)

    def once(self, key: str) -> bool:
        if key in self.keys:
            return False
        self.keys.append(key)
        return True

    def log(self, event: str, **fields: object) -> None:
        self.logs.append((event, fields))

    def pending_reflection_days(self, lookback_days: int) -> list[str]:
        self.lookback = lookback_days
        if self.pending_days is not None:
            return list(self.pending_days)
        return [self.pending] if self.pending else []

    def pending_reflection_day(self, lookback_days: int) -> str | None:
        self.lookback = lookback_days
        return self.pending

    def reflection_attempts(self, day: str) -> int:
        if self.attempts_by_day is not None:
            return self.attempts_by_day.get(day, self.attempts)
        return self.attempts


class ReflectCatchUpTests(unittest.TestCase):
    """Daemon.tick() must repair a past day instead of waiting for that night."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="jarvis-reflection-catchup-", dir="/tmp")
        self.addCleanup(self.temporary.cleanup)
        # acceptance=True 的生产约定：root 必须在 <BASE>/t/acceptance-* 下（validate_root 会校验）。
        _acc_base = Path(self.temporary.name).resolve() / "acc"
        _acc_t = _acc_base / "t"
        _acc_t.mkdir(parents=True, exist_ok=True)
        _acc_t.chmod(0o700)
        os.environ["JARVIS_ACCEPTANCE_BASE"] = str(_acc_base)
        self.root = _acc_t / "acceptance-reflection_backfill"
        self.root.mkdir(mode=0o700, exist_ok=True)

    def _daemon(self, hooks: FakeHooks, moment: datetime) -> Daemon:
        now = moment.timestamp()
        return Daemon(hooks, clock=lambda: now, wall_clock=lambda: now)

    def test_tick_reflects_a_day_missed_while_stopped(self) -> None:
        hooks = FakeHooks(self.root, pending="2026-10-25")
        # Midday: the nightly >=23:30 block cannot fire, so only catch-up can.
        self._daemon(hooks, datetime(2026, 10, 26, 12, 0, tzinfo=CST)).tick()
        self.assertEqual(hooks.reflected, ["2026-10-25"])
        self.assertEqual(hooks.lookback, REFLECTION_LOOKBACK_DAYS)

    def test_catch_up_is_rate_limited_not_repeated_every_tick(self) -> None:
        hooks = FakeHooks(self.root, pending="2026-10-25")
        daemon = self._daemon(hooks, datetime(2026, 10, 26, 12, 0, tzinfo=CST))
        daemon.tick()
        daemon.tick()
        # Second tick is 0.s later: the scan is throttled, and the once-key
        # would block a duplicate dispatch anyway.
        self.assertEqual(hooks.reflected, ["2026-10-25"])
        self.assertEqual(hooks.keys, ["reflection:2026-10-25"])

    def test_no_pending_day_means_no_model_call(self) -> None:
        hooks = FakeHooks(self.root, pending=None)
        self._daemon(hooks, datetime(2026, 10, 26, 12, 0, tzinfo=CST)).tick()
        self.assertEqual(hooks.reflected, [])
        self.assertEqual(hooks.keys, [])


class ReflectRetryTests(unittest.TestCase):
    """A failed day is retried a bounded number of times (was: never)."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="jarvis-reflection-retry-", dir="/tmp")
        self.addCleanup(self.temporary.cleanup)
        # acceptance=True 的生产约定：root 必须在 <BASE>/t/acceptance-* 下（validate_root 会校验）。
        _acc_base = Path(self.temporary.name).resolve() / "acc"
        _acc_t = _acc_base / "t"
        _acc_t.mkdir(parents=True, exist_ok=True)
        _acc_t.chmod(0o700)
        os.environ["JARVIS_ACCEPTANCE_BASE"] = str(_acc_base)
        self.root = _acc_t / "acceptance-reflection_backfill"
        self.root.mkdir(mode=0o700, exist_ok=True)

    def _daemon(self, hooks: FakeHooks) -> Daemon:
        now = datetime(2026, 10, 26, 23, 40, tzinfo=CST).timestamp()
        return Daemon(hooks, clock=lambda: now, wall_clock=lambda: now)

    def test_failed_day_is_retried_with_a_distinct_once_key(self) -> None:
        hooks = FakeHooks(self.root, pending=None, attempts=1)
        self._daemon(hooks).reflect_once("2026-10-26")
        self.assertEqual(hooks.reflected, ["2026-10-26"])
        self.assertEqual(hooks.keys, ["reflection:2026-10-26#2"])

    def test_first_attempt_keeps_the_historical_key(self) -> None:
        hooks = FakeHooks(self.root, pending=None, attempts=0)
        self._daemon(hooks).reflect_once("2026-10-26")
        self.assertEqual(hooks.keys, ["reflection:2026-10-26"])

    def test_attempts_are_bounded(self) -> None:
        hooks = FakeHooks(self.root, pending=None, attempts=REFLECTION_MAX_ATTEMPTS)
        self._daemon(hooks).reflect_once("2026-10-26")
        self.assertEqual(hooks.reflected, [])
        self.assertEqual(hooks.keys, [])


class ReflectExhaustedDayTests(unittest.TestCase):
    """A day that burned all retries must not wedge the catch-up scan.

    Incident shape: 10-23/24/25 all pending, 10-23's model call fails 3x. If the
    scan keeps re-selecting the oldest (exhausted) day, 10-24/10-25 are never
    reflected until 10-23 ages out of the window.
    """

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(
            prefix="jarvis-reflection-exhausted-", dir="/tmp"
        )
        self.addCleanup(self.temporary.cleanup)
        # acceptance=True 的生产约定：root 必须在 <BASE>/t/acceptance-* 下（validate_root 会校验）。
        _acc_base = Path(self.temporary.name).resolve() / "acc"
        _acc_t = _acc_base / "t"
        _acc_t.mkdir(parents=True, exist_ok=True)
        _acc_t.chmod(0o700)
        os.environ["JARVIS_ACCEPTANCE_BASE"] = str(_acc_base)
        self.root = _acc_t / "acceptance-reflection_backfill"
        self.root.mkdir(mode=0o700, exist_ok=True)

    def _daemon(self, hooks: FakeHooks, moment: datetime) -> Daemon:
        now = moment.timestamp()
        return Daemon(hooks, clock=lambda: now, wall_clock=lambda: now)

    def test_exhausted_oldest_day_is_skipped_for_the_next_attemptable_day(self) -> None:
        hooks = FakeHooks(
            self.root,
            pending=None,
            pending_days=["2026-10-23", "2026-10-24", "2026-10-25"],
            attempts_by_day={"2026-10-23": REFLECTION_MAX_ATTEMPTS, "2026-10-24": 0, "2026-10-25": 0},
        )
        # Midday: the nightly >=23:30 block cannot fire, so only catch-up can.
        self._daemon(hooks, datetime(2026, 10, 26, 12, 0, tzinfo=CST)).tick()
        self.assertEqual(hooks.reflected, ["2026-10-24"])
        self.assertEqual(hooks.keys, ["reflection:2026-10-24"])

    def test_all_days_exhausted_makes_no_model_call_and_keeps_next_due_clean(self) -> None:
        hooks = FakeHooks(
            self.root,
            pending=None,
            pending_days=["2026-10-23", "2026-10-24"],
            attempts_by_day={"2026-10-23": REFLECTION_MAX_ATTEMPTS, "2026-10-24": REFLECTION_MAX_ATTEMPTS},
        )
        daemon = self._daemon(hooks, datetime(2026, 10, 26, 12, 0, tzinfo=CST))
        daemon.reflect_pending()
        # No empty model dispatch and no once-key reservation.
        self.assertEqual(hooks.reflected, [])
        self.assertEqual(hooks.keys, [])
        # reflect_pending must not touch scheduling state (no idle busy-loop).
        self.assertEqual(daemon.next_due, {})
        # But the give-up must be observable, once per exhausted day.
        gave_up = [fields["day"] for event, fields in hooks.logs if event == "reflection_gave_up"]
        self.assertEqual(gave_up, ["2026-10-23", "2026-10-24"])

    def test_gave_up_is_logged_once_per_process_not_every_scan(self) -> None:
        hooks = FakeHooks(
            self.root,
            pending=None,
            pending_days=["2026-10-23"],
            attempts_by_day={"2026-10-23": REFLECTION_MAX_ATTEMPTS},
        )
        daemon = self._daemon(hooks, datetime(2026, 10, 26, 12, 0, tzinfo=CST))
        daemon.reflect_pending()
        daemon.reflect_pending()
        daemon.reflect_pending()
        gave_up = [event for event, _ in hooks.logs if event == "reflection_gave_up"]
        self.assertEqual(len(gave_up), 1)

    def test_reflect_once_on_an_exhausted_day_logs_gave_up_without_calling_model(self) -> None:
        # The nightly "today" block can still name an exhausted day directly.
        hooks = FakeHooks(self.root, pending=None, attempts=REFLECTION_MAX_ATTEMPTS)
        self._daemon(hooks, datetime(2026, 10, 26, 23, 40, tzinfo=CST)).reflect_once("2026-10-26")
        self.assertEqual(hooks.reflected, [])
        self.assertEqual(hooks.keys, [])
        gave_up = [fields for event, fields in hooks.logs if event == "reflection_gave_up"]
        self.assertEqual(gave_up, [{"day": "2026-10-26", "attempts": REFLECTION_MAX_ATTEMPTS}])


class WiringReflectionHooksTests(unittest.TestCase):
    """The durable once-key counter wiring exposes to the scheduler."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(
            prefix="jarvis-acceptance-reflection-hooks-", dir="/tmp"
        )
        self.addCleanup(self.temporary.cleanup)
        # acceptance=True 的生产约定：root 必须在 <BASE>/t/acceptance-* 下（validate_root 会校验）。
        _acc_base = Path(self.temporary.name).resolve() / "acc"
        _acc_t = _acc_base / "t"
        _acc_t.mkdir(parents=True, exist_ok=True)
        _acc_t.chmod(0o700)
        os.environ["JARVIS_ACCEPTANCE_BASE"] = str(_acc_base)
        self.root = _acc_t / "acceptance-reflection_backfill"
        self.root.mkdir(mode=0o700, exist_ok=True)
        self.now = datetime(2026, 10, 26, 12, 0, tzinfo=CST).timestamp()

    def wiring(self):  # noqa: ANN201 - test helper, mirrors DaemonTests.wiring
        import daemon_wiring

        return daemon_wiring.Wiring.create(
            self.root, fixture=True, acceptance=True, clock=lambda: self.now
        )

    def test_attempts_count_survives_restart_and_counts_retries(self) -> None:
        wiring = self.wiring()
        self.assertEqual(wiring.reflection_attempts("2026-10-26"), 0)
        self.assertTrue(wiring.once("reflection:2026-10-26"))
        self.assertEqual(wiring.reflection_attempts("2026-10-26"), 1)
        self.assertTrue(wiring.once("reflection:2026-10-26#2"))
        # A different Wiring over the same daemon.db sees the same durable count.
        self.assertEqual(self.wiring().reflection_attempts("2026-10-26"), 2)

    def test_pending_reflection_day_skips_days_without_source_events(self) -> None:
        wiring = self.wiring()
        self.assertIsNone(wiring.pending_reflection_day(REFLECTION_LOOKBACK_DAYS))

    def test_pending_reflection_day_finds_a_day_with_events(self) -> None:
        from inner_loop import MindStore

        with patch("inner_loop.datetime") as store_datetime:
            store_datetime.now.return_value = datetime(2026, 10, 25, 20, 0, tzinfo=CST)
            store = MindStore(self.root)
            store.append("thought", {"text": "yesterday's thought"}, source="test")
        wiring = self.wiring()
        day = wiring.pending_reflection_day(REFLECTION_LOOKBACK_DAYS)
        self.assertEqual(day, "2026-10-25")

    def test_pending_reflection_days_returns_all_missing_days_oldest_first(self) -> None:
        from inner_loop import MindStore

        for day, hour in ((25, 20), (24, 20)):
            with patch("inner_loop.datetime") as store_datetime:
                store_datetime.now.return_value = datetime(2026, 10, day, hour, 0, tzinfo=CST)
                store = MindStore(self.root)
                store.append("thought", {"text": f"thought on 10-{day}"}, source="test")
        wiring = self.wiring()
        days = wiring.pending_reflection_days(REFLECTION_LOOKBACK_DAYS)
        self.assertEqual(days, ["2026-10-24", "2026-10-25"])
        # The single-day accessor stays a thin wrapper over the ordered list.
        self.assertEqual(wiring.pending_reflection_day(REFLECTION_LOOKBACK_DAYS), days[0])


if __name__ == "__main__":
    unittest.main()
