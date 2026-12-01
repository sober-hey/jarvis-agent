"""A hung attempt must be killable: its slot has to come back."""

from __future__ import annotations

import os
import time
import unittest

import process_runner


def double(value: int) -> int:
    return value * 2


def boom() -> str:
    raise RuntimeError("engine exploded")


def hang(seconds: float) -> str:
    time.sleep(seconds)
    return "late"


class RunIsolatedTests(unittest.TestCase):
    def test_result_comes_back(self) -> None:
        outcome = process_runner.run_isolated(double, (21,), timeout_s=10)
        self.assertEqual(outcome.status, "ok")
        self.assertEqual(outcome.payload, 42)

    def test_child_exception_is_reported_not_raised(self) -> None:
        outcome = process_runner.run_isolated(boom, (), timeout_s=10)
        self.assertEqual(outcome.status, "error")
        self.assertIn("RuntimeError", outcome.error)

    def test_hung_child_is_killed_at_the_deadline(self) -> None:
        started = time.monotonic()
        outcome = process_runner.run_isolated(hang, (30.0,), timeout_s=0.4, grace_s=1.0)
        elapsed = time.monotonic() - started
        self.assertEqual(outcome.status, "timeout")
        self.assertLess(elapsed, 5.0, "the caller must regain control at the deadline")

    def test_closure_runs_without_pickling(self) -> None:
        captured: list[int] = []

        def closure(value: int) -> str:
            captured.append(value)
            return f"seen-{value}"

        outcome = process_runner.run_isolated(closure, (7,), timeout_s=10)
        self.assertEqual(outcome.payload, "seen-7")
        self.assertEqual(captured, [], "the child owns its own copy; the parent stays untouched")

    def test_zero_timeout_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            process_runner.run_isolated(double, (1,), timeout_s=0)


if __name__ == "__main__":
    unittest.main()
