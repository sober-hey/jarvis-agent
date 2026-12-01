"""An optional background pool must never prevent the dialogue lane from starting."""

from __future__ import annotations

import importlib
import os
import tempfile
import unittest
from pathlib import Path


class ExplodingPool:
    def start(self) -> None:
        raise RuntimeError("task_pool_already_owned")

    def stop(self, timeout: float = 5) -> None:
        return None


class _Server:
    def __init__(self) -> None:
        self.records: list[str] = []

    def log(self, event: str, **fields: object) -> None:
        self.records.append(event)


class ConversationStartTests(unittest.TestCase):
    def setUp(self) -> None:
        self._previous = os.environ.get("JARVIS_TASK_WORKERS")
        os.environ["JARVIS_TASK_WORKERS"] = "1"

    def tearDown(self) -> None:
        if self._previous is None:
            os.environ.pop("JARVIS_TASK_WORKERS", None)
        else:
            os.environ["JARVIS_TASK_WORKERS"] = self._previous

    def test_pool_start_failure_still_spawns_dialogue_threads(self) -> None:
        conversation = importlib.import_module("conversation_worker")
        server = _Server()
        workers = importlib.import_module("task_workers")
        original_enabled = workers.enabled
        workers.enabled = lambda: True  # the pool path must actually be exercised
        self.addCleanup(setattr, workers, "enabled", original_enabled)
        worker = conversation.ConversationWorker(
            server,
            background_pool=ExplodingPool(),
            max_inflight=1,
        )
        self.addCleanup(worker.stop)
        worker.start()
        self.assertEqual(len(worker._dialogue_threads), 1, "dialogue must start even if the pool cannot")
        self.assertEqual(worker._dialogue_threads[0].name, "dialogue-0")


class PoolRestartTests(unittest.TestCase):
    def setUp(self) -> None:
        self._previous = os.environ.get("JARVIS_TASK_WORKERS")
        os.environ["JARVIS_TASK_WORKERS"] = "1"
        self._folder = tempfile.TemporaryDirectory(
            dir=Path(os.environ["TMPDIR"]).resolve(), prefix="pool-restart-"
        )
        self.addCleanup(self._folder.cleanup)

    def tearDown(self) -> None:
        if self._previous is None:
            os.environ.pop("JARVIS_TASK_WORKERS", None)
        else:
            os.environ["JARVIS_TASK_WORKERS"] = self._previous

    def test_stop_then_start_respawns_the_pool_thread(self) -> None:
        workers = importlib.import_module("task_workers")
        pool = workers.TaskPool(root=Path(self._folder.name), poll_seconds=0.01)
        self.addCleanup(pool.stop)
        pool.start()
        first = pool.thread
        self.assertIsNotNone(first)
        pool.stop(timeout=2)
        self.assertIsNone(pool.thread, "a stopped pool must clear its thread handle")
        pool.start()
        self.assertIsNotNone(pool.thread)
        self.assertIsNot(pool.thread, first, "a restart must spawn a fresh polling thread")
        self.assertTrue(pool.thread.is_alive())


if __name__ == "__main__":
    unittest.main()
