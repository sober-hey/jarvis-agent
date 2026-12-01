"""One broken task must never starve the background dispatch queue."""

from __future__ import annotations

import contextlib
import importlib
import os
import tempfile
import threading
import unittest
from pathlib import Path


class FakeTask:
    def __init__(self, tid: str) -> None:
        self.task_id = tid
        self.revision = 1
        self.dispatch_ready = True
        self.retry_after = 0.0
        self.state = "queued"


class FakeDecision:
    day = "2026-11-24"

    def allows(self, purpose: object, when: str) -> bool:
        return True


class _Rows:
    def fetchall(self) -> list[object]:
        return []


class _Db:
    def execute(self, *args: object, **kwargs: object) -> _Rows:
        return _Rows()


class FakeLedger:
    def __init__(self, tids: list[str], broken: set[str]) -> None:
        self.tids = tids
        self.broken = broken
        self.started: list[str] = []
        self.transitions: list[tuple[str, str, str]] = []
        self.events: list[tuple[str, str]] = []
        self.lock = threading.RLock()

    def recoverable(self, lane: str = "background") -> list[str]:
        return list(self.tids)

    def get(self, tid: str) -> FakeTask:
        if tid in self.broken:
            raise RuntimeError("ledger row is corrupt")
        return FakeTask(tid)

    def revisions(self, tid: str) -> list[dict[str, str]]:
        return []

    def attempts(self, tid: str) -> list[object]:
        return []

    def start_attempt(self, tid: str, aid: str) -> None:
        self.started.append(tid)

    def transition(self, tid: str, state: str, reason: str = "") -> None:
        self.transitions.append((tid, state, reason))

    def _event(self, db: object, tid: str, revision: int, event: str, payload: object = None) -> None:
        self.events.append((tid, event))

    @contextlib.contextmanager
    def transaction(self):
        yield _Db()

    @contextlib.contextmanager
    def connection(self):
        yield _Db()


class DispatchIsolationTests(unittest.TestCase):
    def setUp(self) -> None:
        # workers_count() gates the whole dispatch loop; the default is 0 (disabled).
        self._previous = os.environ.get("JARVIS_TASK_WORKERS")
        os.environ["JARVIS_TASK_WORKERS"] = "3"

    def tearDown(self) -> None:
        if self._previous is None:
            os.environ.pop("JARVIS_TASK_WORKERS", None)
        else:
            os.environ["JARVIS_TASK_WORKERS"] = self._previous

    def _pool(self, ledger: FakeLedger, tmp: str):
        workers = importlib.import_module("task_workers")
        pool = workers.TaskPool(
            root=Path(tmp),
            ledger=ledger,
            gate=lambda root: FakeDecision(),
            resources=lambda: 5,
            poll_seconds=0.01,
        )
        started: list[str] = []
        pool._run = lambda tid, aid, decision: started.append(tid)  # type: ignore[method-assign]
        return pool, started

    def test_broken_task_does_not_block_the_next_one(self) -> None:
        ledger = FakeLedger(["bad", "good"], {"bad"})
        with tempfile.TemporaryDirectory() as tmp:
            pool, started = self._pool(ledger, tmp)
            pool.pump()
        self.assertEqual(ledger.started, ["good"], "the queue must keep moving past a broken task")
        self.assertIn(("bad", "dispatch_failed"), ledger.events)

    def test_repeated_failures_back_off_then_pause_the_task(self) -> None:
        ledger = FakeLedger(["bad"], {"bad"})
        with tempfile.TemporaryDirectory() as tmp:
            pool, _started = self._pool(ledger, tmp)
            for _ in range(pool.DISPATCH_FAILURE_LIMIT):
                pool.pump()
        self.assertIn(
            ("bad", "waiting_sir", "dispatch_failed"),
            ledger.transitions,
            "a permanently broken task must be paused for Sir instead of retrying forever",
        )


if __name__ == "__main__":
    unittest.main()
