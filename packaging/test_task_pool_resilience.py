"""The task-pool scheduler thread must survive its own ledger failing."""

from __future__ import annotations

import importlib
import tempfile
import threading
import time
import unittest
from pathlib import Path


class ExplodingLedger:
    """A ledger whose writes fail, exactly like a full or locked mind.db."""

    def event(self, *args: object, **kwargs: object) -> None:
        raise RuntimeError("database or disk is full")


class TaskPoolLoopTests(unittest.TestCase):
    def test_scheduler_thread_survives_a_failing_pump_and_ledger(self) -> None:
        workers = importlib.import_module("task_workers")
        with tempfile.TemporaryDirectory() as tmp:
            pool = workers.TaskPool(
                root=Path(tmp),
                ledger=ExplodingLedger(),
                gate=lambda root: None,
                resources=lambda: 1,
                poll_seconds=0.01,
            )

            def boom() -> None:
                raise RuntimeError("database or disk is full")

            pool.pump = boom  # type: ignore[method-assign]
            with self.assertLogs("task_workers", level="ERROR") as logs:
                thread = threading.Thread(target=pool._loop, name="task-pool", daemon=True)
                thread.start()
                time.sleep(0.3)
                alive = thread.is_alive()
                pool.stop_event.set()
                thread.join(2)
        self.assertTrue(alive, "a ledger failure must never end the scheduler thread")
        self.assertIn("task_pool_error", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()
