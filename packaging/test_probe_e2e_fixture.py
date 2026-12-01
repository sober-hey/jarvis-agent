"""End-to-end probe: a real offline wiring + the real Daemon, injected clock.

The model is the product's own `FixtureModel` (offline launcher path), extended
only to carry a `next_think` decision in the thought envelope -- exactly the
shape a real provider reply has. No fake hooks, no fake store, no fake
scheduler: `ThinkSchedule` reads its decision back out of the sqlite ledger the
real `InnerLoop` wrote.

Printed traces are the evidence for requirement 9.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from typing import Any

import think_schedule as ts  # noqa: F401  (ensures the module under test imports)
from jarvis_daemon import CST, Daemon

BASE = datetime(2026, 10, 30, 12, 0, tzinfo=CST).timestamp()


def _is_thought_envelope(prompt: str) -> dict[str, Any] | None:
    try:
        context = json.loads(prompt)
    except ValueError:
        return None
    if isinstance(context, dict) and "instructions" in context and "events" in context:
        return context
    return None


class Harness:
    def __init__(self, root: Path, now: list[float], decision: dict[str, Any] | None) -> None:
        import daemon_wiring

        original = daemon_wiring.FixtureModel

        class Model(original):  # type: ignore[misc,valid-type]
            def __call__(self, prompt: str) -> dict[str, Any]:
                result = super().__call__(prompt)
                if decision is not None and _is_thought_envelope(prompt) is not None:
                    value = json.loads(result["text"])
                    value["next_think"] = decision
                    return {**result, "text": json.dumps(value)}
                return result

        daemon_wiring.FixtureModel = Model
        try:
            self.wiring = daemon_wiring.Wiring.create(
                root, fixture=True, acceptance=True, clock=lambda: now[0]
            )
        finally:
            daemon_wiring.FixtureModel = original
        self.calls = 0
        original_think = self.wiring.think

        def counted() -> bool:
            self.calls += 1
            return bool(original_think())

        self.wiring.think = counted  # type: ignore[method-assign]
        self.now = now
        self.daemon = self.new_daemon()

    def new_daemon(self) -> Daemon:
        return Daemon(self.wiring, clock=lambda: self.now[0], wall_clock=time.time)

    def tick(self) -> None:
        self.daemon.tick()

    def due(self) -> float:
        return float(self.daemon.next_due["think"])


class EndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(
            prefix="jarvis-acceptance-e2e-think-", dir="/tmp"
        )
        self.addCleanup(self.temporary.cleanup)
        # acceptance=True 的生产约定：root 必须在 <BASE>/t/acceptance-* 下（validate_root 会校验）。
        _acc_base = Path(self.temporary.name).resolve() / "acc"
        _acc_t = _acc_base / "t"
        _acc_t.mkdir(parents=True, exist_ok=True)
        _acc_t.chmod(0o700)
        os.environ["JARVIS_ACCEPTANCE_BASE"] = str(_acc_base)
        self.root = _acc_t / "acceptance-probe_e2e_fixture"
        self.root.mkdir(mode=0o700, exist_ok=True)
        self.now = [BASE]
        self.env = dict(os.environ)
        os.environ["JARVIS_THINK_SCHEDULE"] = "on"
        self.addCleanup(self._restore_env)

    def _restore_env(self) -> None:
        os.environ.clear()
        os.environ.update(self.env)

    def harness(self, decision: dict[str, Any] | None) -> Harness:
        return Harness(self.root, self.now, decision)

    def test_90_minutes_lands_at_plus_5400(self) -> None:
        h = self.harness({"minutes": 90, "reason": "夜里安静"})
        h.tick()
        self.assertEqual(h.calls, 1)
        self.assertEqual(h.due() - BASE, 5400.0)
        self.now[0] = BASE + 5399.0
        h.tick()
        self.assertEqual(h.calls, 1)
        trace = {"round1": "t+0", "due": h.due() - BASE, "rounds_after_t+5399": h.calls}
        self.now[0] = BASE + 5400.0
        h.tick()
        trace["rounds_after_t+5400"] = h.calls
        trace["next_due"] = h.due() - BASE
        print("E2E-90 " + json.dumps(trace, sort_keys=True))
        self.assertEqual(h.calls, 2)

    def test_1_minute_is_raised_to_600(self) -> None:
        h = self.harness({"minutes": 1})
        h.tick()
        receipts = [r["payload"] for r in h.wiring.mind.store.iter_entries("think_schedule")]
        trace = {"due": h.due() - BASE, "receipt": receipts[-1]}
        print("E2E-1M " + json.dumps(trace, sort_keys=True, ensure_ascii=False))
        self.assertEqual(h.due() - BASE, 600.0)
        self.assertTrue(receipts[-1]["clamped"])

    def test_an_alert_pulls_the_round_in(self) -> None:
        h = self.harness({"minutes": 90})
        h.tick()
        before = h.due()
        self.now[0] = BASE + 600.0
        # The health sentinel's own writer; a sensing row that merely says
        # kind=alert does not qualify (red-team rts1 #3).
        h.wiring.mind.store.append(
            "health_alert", {"kind": "disk"}, source="health_alert_manager"
        )
        h.tick()
        wakes = [r["payload"] for r in h.wiring.mind.store.iter_entries("think_wake")]
        print("E2E-ALERT " + json.dumps(
            {"before": before - BASE, "calls": h.calls, "wake": wakes}, sort_keys=True))
        self.assertEqual(h.calls, 2)
        self.assertEqual(wakes[-1]["reason"], "alert")

    def test_ordinary_sensing_does_not_pull_the_round_in(self) -> None:
        h = self.harness({"minutes": 90})
        h.tick()
        self.now[0] = BASE + 600.0
        h.wiring.mind.ingest(
            "microphone",
            {
                "daemon_event_id": "e2e-sense",
                "sense_event": {
                    "source": "senses",
                    "kind": "speech",
                    "observed_at": "2026-10-30T04:10:00+00:00",
                    "payload": {"index": 1},
                },
            },
            source="senses",
        )
        h.tick()
        pending = h.wiring.queue_accounting()["pending"]
        print("E2E-SENSE " + json.dumps(
            {"calls": h.calls, "due": h.due() - BASE, "pending": pending}, sort_keys=True))
        self.assertEqual(h.calls, 1)
        self.assertEqual(h.due() - BASE, 5400.0)
        self.assertEqual(pending, 1, "the sense waits for the round, it is not dropped")

    def test_a_restart_does_not_think_again(self) -> None:
        h = self.harness({"minutes": 90})
        h.tick()
        self.assertEqual(h.calls, 1)
        self.now[0] = BASE + 600.0
        restarted = h.new_daemon()  # new process, same data root
        restarted.tick()
        trace = {"calls_after_restart": h.calls, "restored_due": restarted.next_due["think"] - BASE}
        self.now[0] = BASE + 5400.0
        restarted.tick()
        trace["calls_at_due"] = h.calls
        print("E2E-RESTART " + json.dumps(trace, sort_keys=True))
        self.assertEqual(trace["calls_after_restart"], 1)
        self.assertEqual(trace["calls_at_due"], 2)


if __name__ == "__main__":
    unittest.main()
