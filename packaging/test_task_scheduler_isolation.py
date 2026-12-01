"""A hung attempt must be killed so its concurrency slot comes back."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

import task_scheduler as protocol
from agent_protocol import ExecutorType, TaskMessage, TaskResult


def hang_forever(message: TaskMessage) -> TaskResult:  # module level: survives fork
    time.sleep(30)
    return TaskResult(message.task_id, "completed", output="late")


class IsolatedAttemptTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(
            dir=Path(os.environ["TMPDIR"]).resolve(), prefix="sched-isolate-"
        )
        self.addCleanup(folder.cleanup)
        self.scheduler = protocol.TaskScheduler(
            Path(folder.name), SimpleNamespace(), max_concurrent=1, isolate_attempts=True
        )
        self.addCleanup(self.scheduler.shutdown)
        self.endpoint = SimpleNamespace(
            calls=[],
            execute=hang_forever,
            health_check=lambda: True,
        )
        self.scheduler.executors = {kind: self.endpoint for kind in ExecutorType}

    def test_hung_attempt_is_killed_and_reported_as_timeout(self) -> None:
        self.scheduler.submit(TaskMessage(task_id="hang", description="hang", timeout_seconds=1))
        started = time.monotonic()
        self.scheduler.schedule(block=True)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 15.0, "the scheduler must regain control at the deadline")
        results = self.scheduler.collect_results()
        self.assertEqual([(r.task_id, r.status) for r in results], [("hang", "timeout")])
        self.assertEqual(self.scheduler.status()["running"], 0, "the slot must be free again")
        self.assertEqual(self.scheduler.status()["overdue"], 0)

    def test_next_task_still_dispatches_after_a_timeout(self) -> None:
        self.scheduler.submit(TaskMessage(task_id="hang", description="hang", timeout_seconds=1))
        self.scheduler.schedule(block=True)
        self.scheduler.submit(TaskMessage(task_id="next", description="next", timeout_seconds=1))
        self.scheduler.schedule(block=True)
        results = [(r.task_id, r.status) for r in self.scheduler.collect_results()]
        self.assertIn(("hang", "timeout"), results)
        self.assertIn("next", [tid for tid, _ in results], "a killed attempt must not block the queue")


if __name__ == "__main__":
    unittest.main()
