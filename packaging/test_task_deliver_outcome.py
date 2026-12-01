"""A delivery that never happened must not look like "maybe already sent"."""

from __future__ import annotations

import importlib
import os
import tempfile
import unittest
from pathlib import Path


class DeliverOutcomeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tw = importlib.import_module("task_workers")
        self._folder = tempfile.TemporaryDirectory(
            dir=Path(os.environ["TMPDIR"]).resolve(), prefix="deliver-outcome-"
        )
        self.addCleanup(self._folder.cleanup)
        self.root = Path(self._folder.name)
        self.ledger = self.tw.open_ledger(self.root)
        self._previous_reply = os.environ.get("JARVIS_TASK_REPLY")

    def tearDown(self) -> None:
        if self._previous_reply is None:
            os.environ.pop("JARVIS_TASK_REPLY", None)
        else:
            os.environ["JARVIS_TASK_REPLY"] = self._previous_reply

    def _task(self, channel: str):
        tid = self.ledger.create_task("msg-1", "整理一下磁盘", channel=channel, lane="background")
        aid = "attempt-1"
        self.ledger.start_attempt(tid, aid)
        return self.ledger.get(tid), aid

    @staticmethod
    def _row(task) -> dict:
        # release_waiting() 与 _delivered_before() 用的是 dict 形态的账本行（见 sir_confirm_task）
        return {"task_id": task.task_id, "revision": task.revision}

    def _events(self, tid: str) -> list[str]:
        return [getattr(row, "event", None) for row in self.ledger.events(tid)]

    def test_email_delivery_is_delegated_not_finished(self) -> None:
        os.environ["JARVIS_TASK_REPLY"] = "on"
        task, aid = self._task("email")
        outcome = self.tw.deliver(self.ledger, self.root, task, aid, {"summary": "done"})
        self.assertEqual(outcome, "delegated", outcome)
        events = self._events(task.task_id)
        self.assertNotIn("review_delivery_started", events)
        self.assertNotIn("review_delivery_finished", events)
        self.assertFalse(
            self.tw._delivered_before(self.ledger, self._row(task), aid),
            "a delegated (never sent) result must not block a later release",
        )

    def test_reply_disabled_is_skipped_and_blocks_nothing(self) -> None:
        os.environ["JARVIS_TASK_REPLY"] = "off"
        task, aid = self._task("socket")
        outcome = self.tw.deliver(self.ledger, self.root, task, aid, {"summary": "done"})
        self.assertEqual(outcome, "skipped", outcome)
        events = self._events(task.task_id)
        self.assertNotIn("review_delivery_started", events)
        self.assertFalse(self.tw._delivered_before(self.ledger, self._row(task), aid))


if __name__ == "__main__":
    unittest.main()
