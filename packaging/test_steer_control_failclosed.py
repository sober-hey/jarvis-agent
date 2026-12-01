"""An unverifiable revision must never publish or dispatch (fail closed)."""

from __future__ import annotations

import unittest

import chat_launcher
import steer_control


class _Lock:
    def __enter__(self) -> "_Lock":
        return self

    def __exit__(self, *args: object) -> None:
        return None


class _Ledger:
    def __init__(self, *, can_deliver_error: bool = False, get_error: bool = False) -> None:
        self.lock = _Lock()
        self.can_deliver_error = can_deliver_error
        self.get_error = get_error
        self.events: list[tuple] = []

    def can_deliver(self, task_id: str, attempt_id: str):
        if self.can_deliver_error:
            raise RuntimeError("ledger is locked")
        return True, ""

    def get(self, task_id: str):
        if self.get_error:
            raise RuntimeError("ledger is locked")
        return type("Task", (), {"revision": 1, "state": "running"})()

    def start_attempt(self, task_id: str, attempt_id: str) -> int:
        return 1

    def event(self, *args: object) -> None:
        self.events.append(args)

    def transition(self, *args: object) -> None:
        return None


class FailClosedTests(unittest.TestCase):
    def test_unverifiable_delivery_is_refused(self) -> None:
        ledger = _Ledger(can_deliver_error=True)
        controller = steer_control.SteerController(ledger)
        ctx = controller.begin("t-1", "a-1")
        sent: list[bool] = []
        outcome = controller.deliver(ctx, lambda: sent.append(True) or True)
        self.assertFalse(outcome, "publishing without a verified revision must be refused")
        self.assertEqual(sent, [], "nothing may be sent when the ledger cannot confirm the revision")

    def test_unverifiable_dispatch_aborts(self) -> None:
        ledger = _Ledger(get_error=True)
        controller = steer_control.SteerController(ledger)
        ctx = controller.begin("t-1", "a-1")
        with self.assertRaises(chat_launcher.AttemptAborted) as raised:
            with ctx.dispatch_guard():
                pass
        self.assertEqual(raised.exception.args[0], "dispatch_unverified")


if __name__ == "__main__":
    unittest.main()
