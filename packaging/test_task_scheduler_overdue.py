"""A stuck worker holds its slot by design - but the stall must be visible."""

from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

import task_scheduler as protocol
from agent_protocol import ExecutorType, TaskMessage, TaskResult


class BlockingEndpoint:
    def __init__(self) -> None:
        self.gate = threading.Event()
        self.entered = threading.Event()
        self.calls: list[str] = []

    def execute(self, message: TaskMessage) -> TaskResult:
        self.calls.append(message.task_id)
        self.entered.set()
        self.gate.wait(5)
        return TaskResult(message.task_id, "completed", output="late")

    def health_check(self) -> bool:
        return True


class OverdueVisibilityTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(dir=Path(os.environ["TMPDIR"]).resolve(), prefix="sched-overdue-")
        self.addCleanup(folder.cleanup)
        self.scheduler = protocol.TaskScheduler(Path(folder.name), SimpleNamespace(), max_concurrent=1)
        self.addCleanup(self.scheduler.shutdown)
        self.endpoint = BlockingEndpoint()
        self.scheduler.executors = {kind: self.endpoint for kind in ExecutorType}
        self.addCleanup(self.endpoint.gate.set)

    def test_overdue_worker_is_reported_in_status(self) -> None:
        self.scheduler.submit(TaskMessage(task_id="slow", description="slow", timeout_seconds=1))
        self.scheduler.schedule(block=False)
        self.assertTrue(self.endpoint.entered.wait(2))

        time.sleep(1.3)  # the deadline passes while the worker is still blocked
        with self.assertLogs("task_scheduler", level="ERROR") as logs:
            status = self.scheduler.status()

        self.assertEqual(status["overdue"], 1, "a stuck worker must be visible, not silent")
        self.assertEqual(status["running"], 1, "the slot is intentionally retained (no over-subscription)")
        self.assertIn("task_worker_overdue", "\n".join(logs.output))

        self.endpoint.gate.set()
        deadline = time.monotonic() + 3
        while self.scheduler.status()["overdue"] and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(self.scheduler.status()["overdue"], 0, "a finished worker must clear the flag")


if __name__ == "__main__":
    unittest.main()
