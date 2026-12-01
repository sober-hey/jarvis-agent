"""Wiring tests: the cost gate actually gates the daemon's think loop and the
delegation lane.  These exercise the *integration* lines, not just cost_ledger's
own unit tests (test_cost_ledger.py).

A trace file is fabricated under a temp JARVIS_LOOP_DATA root so the gate sees a
known spend; the cap is then set relative to it to reach >=80 % / 100 %.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import importlib.util

PACKAGING = Path(__file__).resolve().parent


def _load(name: str):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, PACKAGING / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


cl = _load("cost_ledger")
dl = _load("delegation_lane")
dw = _load("daemon_wiring")


class _Store:
    def __init__(self) -> None:
        self.events = []

    def append(self, category, payload=None, **kwargs):
        self.events.append((category, payload, kwargs))


def _write_trace(root: Path, *, prompt: int, completion: int, model: str = "deepseek-flash",
                 provider: str = "deepseek", phase: str = "inner") -> None:
    directory = root / cl.TRACE_DIRNAME
    directory.mkdir(parents=True, exist_ok=True)
    stamp = cl.beijing_now().isoformat()
    record = {
        "ts": stamp,
        "phase": phase,
        "provider": provider,
        "model": model,
        "usage": {"prompt_tokens": prompt, "completion_tokens": completion},
    }
    (directory / "current.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        cl._FILE_CACHE.clear()
        cl._LEDGER_CACHE.clear()

    def tearDown(self) -> None:
        self._tmp.cleanup()
        cl._FILE_CACHE.clear()
        cl._LEDGER_CACHE.clear()

    def env(self, *, mode: str = "on", cap: float = 10.0) -> dict:
        return {
            "JARVIS_LOOP_DATA": str(self.root),
            cl.MODE_ENV: mode,
            cl.CAP_ENV: str(cap),
        }


class ThoughtDelayWiringTests(_Base):
    def _wiring(self) -> "dw.Wiring":
        wiring = dw.Wiring.__new__(dw.Wiring)
        wiring.root = self.root
        wiring.budget_status = lambda: {  # type: ignore[assignment]
            "wait_seconds": 0.0,
            "interval_seconds": 60.0,
        }
        return wiring

    def test_shadow_leaves_delay_unchanged_at_100pct(self) -> None:
        # 1M in + 1M out deepseek-flash = 2 + 8 = 10 CNY -> exactly the cap.
        _write_trace(self.root, prompt=1_000_000, completion=1_000_000)
        with mock.patch.dict(os.environ, self.env(mode="shadow", cap=10.0), clear=False):
            self.assertEqual(self._wiring().thought_delay(True), 60.0)

    def test_on_stretches_delay_past_midnight_when_paused(self) -> None:
        _write_trace(self.root, prompt=1_000_000, completion=1_000_000)
        with mock.patch.dict(os.environ, self.env(mode="on", cap=10.0), clear=False):
            with mock.patch.object(cl, "seconds_until_beijing_midnight", return_value=21_600.0):
                delay = self._wiring().thought_delay(False)
        # A fixed clock proves the next round is parked beyond Beijing midnight.
        self.assertEqual(delay, 21_605.0)

    def test_on_stretches_by_factor_when_active(self) -> None:
        _write_trace(self.root, prompt=1_000_000, completion=1_000_000)
        env = self.env(mode="on", cap=10.0)
        env["JARVIS_COST_CAP_CADENCE_FACTOR"] = "3"
        with mock.patch.dict(os.environ, env, clear=False):
            delay = self._wiring().thought_delay(True)
        self.assertAlmostEqual(delay, 180.0, places=3)


class ThinkGateTests(_Base):
    def _wiring(self) -> "dw.Wiring":
        wiring = dw.Wiring.__new__(dw.Wiring)
        wiring.root = self.root
        # think() consults the round-level channel backoff before the body, and
        # that lane reads cognitive_rounds out of the daemon DB; a __new__ fake
        # has to carry the same schema the constructor would have created.
        wiring.path = self.root / "daemon.db"
        with wiring.connect() as db:
            db.executescript(
                "CREATE TABLE IF NOT EXISTS cognitive_rounds("
                "seq INTEGER PRIMARY KEY, timestamp REAL, success INTEGER, error_type TEXT);"
            )
        wiring.clock = lambda: 0.0  # type: ignore[assignment]
        wiring._next_sense_reopen_at = float("inf")
        wiring.socket_server = None
        wiring.conversation = None
        wiring.fixture = False
        wiring.mind = types.SimpleNamespace(store=_Store())
        wiring.compact_pending = lambda: None  # type: ignore[assignment]
        wiring.budget_status = lambda: {  # type: ignore[assignment]
            "allowed": True,
            "unknown": False,
            "wait_seconds": 0.0,
            "interval_seconds": 60.0,
        }

        def _must_not_run():
            raise AssertionError("think() kept running past the 100% gate")

        wiring._think_body = _must_not_run
        return wiring

    def test_think_is_paused_at_100pct_when_enforced(self) -> None:
        _write_trace(self.root, prompt=1_000_000, completion=1_000_000)
        wiring = self._wiring()
        with mock.patch.dict(os.environ, self.env(mode="on", cap=10.0), clear=False):
            self.assertFalse(wiring.think())
        # a crossing mind event (source=cost) was recorded on the way through
        sources = [kwargs.get("source") for _cat, _p, kwargs in wiring.mind.store.events]
        self.assertIn("cost", sources)

    def test_think_not_paused_at_100pct_in_shadow(self) -> None:
        _write_trace(self.root, prompt=1_000_000, completion=1_000_000)
        wiring = self._wiring()
        # shadow must not gate: replace the rest of think() with a sentinel that
        # proves execution continued past the gate check.
        wiring.compact_pending = lambda: (_ for _ in ()).throw(RuntimeError("reached-body"))
        with mock.patch.dict(os.environ, self.env(mode="shadow", cap=10.0), clear=False):
            with self.assertRaises(RuntimeError):
                wiring.think()


class DelegationGateTests(_Base):
    def _service(self) -> "dl.DelegationService":
        settings = dl.Settings(mode="on", delegation_root=self.root / "delegation")
        return dl.DelegationService(settings=settings, session_id="test")

    def test_dispatch_blocked_at_100pct(self) -> None:
        _write_trace(self.root, prompt=1_000_000, completion=1_000_000)
        service = self._service()
        calls = []
        with mock.patch.object(dl, "dispatch_detached", lambda *a, **k: calls.append((a, k)) or {}):
            with mock.patch.dict(os.environ, self.env(mode="on", cap=10.0), clear=False):
                result = service.dispatch("do a thing")
        self.assertFalse(result.get("dispatched"))
        self.assertEqual(result.get("reason"), "cost_cap_pause")
        self.assertEqual(calls, [])

    def test_dispatch_allows_high_priority_at_throttle(self) -> None:
        # 8 CNY of 10 = 80 % -> throttle: normal blocked, high priority allowed.
        _write_trace(self.root, prompt=400_000, completion=900_000)
        service = self._service()
        calls = []
        with mock.patch.object(dl, "dispatch_detached", lambda *a, **k: calls.append((a, k)) or {"dispatched": True}):
            with mock.patch.dict(os.environ, self.env(mode="on", cap=10.0), clear=False):
                blocked = service.dispatch("normal work")
                allowed = service.dispatch("urgent work", priority="high")
        self.assertFalse(blocked.get("dispatched"))
        self.assertEqual(blocked.get("reason"), "cost_cap_throttle")
        self.assertTrue(allowed.get("dispatched"))
        self.assertEqual(len(calls), 1)

    def test_dispatch_unchanged_in_shadow(self) -> None:
        _write_trace(self.root, prompt=1_000_000, completion=1_000_000)
        service = self._service()
        calls = []
        with mock.patch.object(dl, "dispatch_detached", lambda *a, **k: calls.append((a, k)) or {"dispatched": True}):
            with mock.patch.dict(os.environ, self.env(mode="shadow", cap=10.0), clear=False):
                result = service.dispatch("do a thing")
        self.assertTrue(result.get("dispatched"))
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
