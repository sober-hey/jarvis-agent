"""Equivalence probe: `off` must reproduce the base cadence exactly.

Runs the same scripted timeline against jarvis_daemon.Daemon with an injected
clock and no schedule configured (JARVIS_THINK_SCHEDULE unset). The printed
trace is the evidence: run this same file on 49fbc26c (base) and on the
think-schedule branch and diff the two traces.

Deliberately imports nothing from think_schedule and defines its own fake
hooks, so it runs unchanged on the pre-schedule commit.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path

from jarvis_daemon import CST, Daemon

BASE = datetime(2026, 10, 30, 12, 0, tzinfo=CST).timestamp()
TICK = 15.0
HORIZON = 3 * 3600.0


class Store:
    def __init__(self) -> None:
        self.rows: list[dict[str, object]] = []
        self.seq = 0

    def append(self, category: str, payload: dict, source: str = "") -> dict[str, object]:
        self.seq += 1
        row = {"id": f"e{self.seq}", "seq": self.seq, "category": category,
               "source": source, "payload": payload}
        self.rows.append(row)
        return row

    def iter_entries(self, category=None, *, after_seq=0, **_):
        return iter([r for r in self.rows if int(r["seq"]) > after_seq
                     and (category is None or r["category"] == category)])

    def latest_seq(self, category=None) -> int:
        return max((int(r["seq"]) for r in self.rows
                    if category is None or r["category"] == category), default=0)


class Hooks:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.timeline_id = "probe"
        self.interrupt_event = threading.Event()
        self.thinking_event = threading.Event()
        self.store = Store()
        self.now = BASE
        self.think_calls = 0
        self.polls = 0
        self.think_at: list[float] = []
        self.poll_script: dict[float, int] = {}

    def poll_imessage(self) -> int:
        return 0

    def poll(self) -> int:
        self.polls += 1
        return self.poll_script.get(self.now, 0)

    def think(self) -> bool:
        self.think_calls += 1
        self.think_at.append(self.now)
        call = self.store.append("model_call", {"phase": "thought"})
        self.store.append("model_response", {"call_id": call["id"], "text": '{"thoughts":[]}'})
        return True

    def cognition_health(self):
        return {"status": "healthy", "consecutive_failures": 0}

    def activity_pending(self) -> bool:
        return 600.0 <= self.now - BASE < 615.0

    def thought_delay(self, active: bool) -> float:
        return 15.0 if active else 300.0

    def budget_status(self, phase="thought"):
        return {"allowed": True, "phase": phase}

    def contact(self) -> None:
        pass

    def tasks(self) -> None:
        pass

    def dispatch(self) -> None:
        pass

    def reflect(self, day: str) -> None:
        pass

    def once(self, key: str) -> bool:
        return True

    def log(self, event: str, **fields) -> None:
        pass

    def queue_accounting(self):
        return {"pending": 0}


class Probe(unittest.TestCase):
    def test_off_mode_trace(self) -> None:
        os.environ.pop("JARVIS_THINK_SCHEDULE", None)
        with tempfile.TemporaryDirectory(prefix="probe-off-", dir="/tmp") as tmp:
            root = Path(tmp).resolve() / "data"
            root.mkdir(mode=0o700)
            hooks = Hooks(root)
            now = [BASE]
            daemon = Daemon(hooks, clock=lambda: now[0], wall_clock=time.time)
            dues: list[list[float]] = []
            step = 0
            while now[0] <= BASE + HORIZON:
                hooks.now = now[0]
                # Scripted ingress: one message burst, then one active tick.
                hooks.poll_script[now[0]] = 1 if step in (3, 4, 40) else 0
                daemon.tick()
                dues.append([round(now[0] - BASE, 3), round(daemon.next_due["think"] - BASE, 3)])
                now[0] += TICK
                step += 1
            trace = {
                "think_offsets": [round(t - BASE, 3) for t in hooks.think_at],
                "think_calls": hooks.think_calls,
                "polls": hooks.polls,
                "first_dues": dues[:8],
                "last_due": dues[-1],
                "state_file": sorted(p.name for p in root.iterdir()),
            }
        print("PROBE " + json.dumps(trace, sort_keys=True, ensure_ascii=False))
        self.assertGreaterEqual(len(hooks.think_at), 2, "the probe must exercise a second round")


class OffModeImportsTests(unittest.TestCase):
    """rts3 medium: `off` must not drag the writers' stacks in on import.

    ``think_schedule`` used to read the trusted (category, source) pairs by
    importing ``health_alert`` (-> ``inner_loop`` -> the mind stack) and
    ``cost_ledger`` at import time, so even the default `off` mode no longer
    imported a plain, side-effect-free module. The identities now live in
    ``mind_sources``, which imports nothing.
    """

    def _fresh_import(self, mode: str | None) -> set[str]:
        import subprocess
        import sys

        packaging = Path(__file__).resolve().parent
        script = (
            "import sys, importlib\n"
            f"sys.path.insert(0, {str(packaging)!r})\n"
            "import think_schedule\n"
            "print(sorted(sys.modules))\n"
        )
        env = dict(os.environ)
        env.pop("JARVIS_THINK_SCHEDULE", None)
        if mode is not None:
            env["JARVIS_THINK_SCHEDULE"] = mode
        out = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(packaging),
            check=False,
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        return set(eval(out.stdout.strip()))

    def test_off_mode_does_not_import_the_alert_or_cost_writers(self) -> None:
        loaded = self._fresh_import(None)
        for name in ("health_alert", "cost_ledger", "inner_loop"):
            self.assertNotIn(name, loaded, f"off mode must not import {name}")
        self.assertIn("mind_sources", loaded, "the shared identities are the only import")

    def test_the_real_writers_still_declare_the_shared_pairs(self) -> None:
        import cost_ledger
        import health_alert
        import mind_sources

        self.assertEqual(
            (health_alert.CATEGORY, health_alert.SOURCE),
            (mind_sources.HEALTH_ALERT_CATEGORY, mind_sources.HEALTH_ALERT_SOURCE),
        )
        self.assertEqual(
            (cost_ledger.EVENT_CATEGORY, cost_ledger.SOURCE),
            (mind_sources.COST_EVENT_CATEGORY, mind_sources.COST_EVENT_SOURCE),
        )
        self.assertEqual(
            mind_sources.TRUSTED_ALERT_PRODUCERS,
            frozenset(
                {
                    (health_alert.CATEGORY, health_alert.SOURCE),
                    (cost_ledger.EVENT_CATEGORY, cost_ledger.SOURCE),
                }
            ),
            "the reader's whitelist must be exactly what the writers write",
        )


if __name__ == "__main__":
    unittest.main()
