"""A worker whose own bookkeeping fails must not strand the task row."""

from __future__ import annotations

import contextlib
import importlib
import threading
import unittest


class _BrokenLedger:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.transitions: list[tuple] = []

    def get(self, tid: str):
        return type("Task", (), {"state": "running", "revision": 1, "task_id": tid})()

    def attempt(self, aid: str):
        return type("Attempt", (), {"revision": 1, "attempt_id": aid})()

    def finish_attempt(self, aid: str, state: str, error: str = "") -> None:
        raise RuntimeError("database or disk is full")

    def transaction(self):
        raise RuntimeError("database or disk is full")

    @contextlib.contextmanager
    def connection(self):
        raise RuntimeError("database or disk is full")


class _FailingExecutor:
    class settings:
        mode = "off"

    def run(self, task, attempt):
        raise RuntimeError("engine unavailable")


class WorkerBookkeepingTests(unittest.TestCase):
    def test_run_survives_a_failing_ledger_and_logs(self) -> None:
        workers = importlib.import_module("task_workers")
        pool = workers.TaskPool(
            ledger=_BrokenLedger(),
            executor=_FailingExecutor(),
            gate=lambda root: None,
            resources=lambda: 1,
            poll_seconds=0.01,
        )
        with self.assertLogs("task_workers", level="ERROR") as logs:
            pool._run("t-1", "a-1", None)  # must return, not raise
        joined = "\n".join(logs.output)
        self.assertIn("task_attempt_failed", joined)
        self.assertIn("task_failure_bookkeeping_failed", joined)


if __name__ == "__main__":
    unittest.main()
