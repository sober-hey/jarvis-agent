"""Release heartbeat regressions; isolated roots, no model/credentials/services."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import jarvis_daemon as jd


class HeartbeatReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="heartbeat-release-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.events = []
        self.hooks = SimpleNamespace(
            root=self.root, timeline_id="isolated-heartbeat", interrupt_event=threading.Event(),
            thinking_event=threading.Event(), cognition_health=lambda: {"status": "healthy"},
            log=lambda event, **fields: self.events.append((event, fields)),
        )
        self.daemon = jd.Daemon(self.hooks)
        self.target = self.root / "daemon.heartbeat"

    def test_real_default_cadence_keeps_json_and_mtime_under_30s_during_35s_stage(self):
        self.daemon.heartbeat("think", force=True)
        initial = json.loads(self.target.read_text())
        samples = []
        def slow():
            deadline = time.monotonic() + 35.2
            while time.monotonic() < deadline:
                time.sleep(0.2)
                beat = json.loads(self.target.read_text())
                samples.append((time.time() - beat["wall_time"], time.time() - self.target.stat().st_mtime))
        self.daemon.stage("think", slow, 40)
        self.assertGreater(len(samples), 100)
        self.assertLess(max(row[0] for row in samples), 30)
        self.assertLess(max(row[1] for row in samples), 30)
        self.assertGreater(json.loads(self.target.read_text())["wall_time"], initial["wall_time"])
        self.assertFalse(any(t.name == "stage-beat:think" for t in threading.enumerate()))

    def test_run_writes_own_generation_before_first_tick(self):
        self.target.write_text('{"pid":1,"wall_time":1,"status":"healthy"}')
        os.utime(self.target, (1, 1))
        seen = []
        def first_tick():
            seen.append(json.loads(self.target.read_text()))
            self.daemon.stopping.set()
        self.daemon.tick = first_tick
        self.assertEqual(self.daemon.run(), 0)
        self.assertEqual(seen[0]["pid"], os.getpid())
        self.assertEqual(seen[0]["phase"], "starting")
        self.assertLess(time.time() - seen[0]["wall_time"], 1)
        self.assertEqual(json.loads(self.target.read_text())["phase"], "stopped")

    def test_old_file_is_never_refreshed_without_own_observation(self):
        self.target.write_text('{"pid":1,"wall_time":1,"status":"healthy"}')
        os.utime(self.target, (1, 1))
        before = self.target.read_bytes(), self.target.stat().st_mtime_ns
        self.daemon._refresh_stage_heartbeat()
        self.assertEqual((self.target.read_bytes(), self.target.stat().st_mtime_ns), before)

    def test_failed_observation_revokes_cached_snapshot(self):
        self.daemon.heartbeat("healthy", force=True)
        before = self.target.read_bytes(), self.target.stat().st_mtime_ns
        with patch.object(self.hooks, "cognition_health", side_effect=RuntimeError("isolated failure")):
            self.daemon.heartbeat("broken", force=True)
        self.daemon._refresh_stage_heartbeat()
        self.assertEqual((self.target.read_bytes(), self.target.stat().st_mtime_ns), before)

    def test_refresh_never_upgrades_degraded_status_or_wrong_pid(self):
        self.hooks.cognition_health = lambda: {"status": "degraded"}
        self.daemon.heartbeat("think", force=True)
        self.daemon._refresh_stage_heartbeat()
        payload = json.loads(self.target.read_text())
        self.assertEqual(payload["status"], "degraded")
        self.assertEqual(payload["pid"], os.getpid())

    def test_atomic_refresh_does_not_expose_partial_json_or_pending_file(self):
        self.daemon.heartbeat("think", force=True)
        for _ in range(30):
            self.daemon._refresh_stage_heartbeat()
            self.assertEqual(json.loads(self.target.read_text())["pid"], os.getpid())
        self.assertFalse(self.target.with_suffix(".pending").exists())

    def test_unchanged_release_gate_rejects_stale_invalid_wrong_generation_and_degraded(self):
        script = Path(__file__).resolve().parents[1] / "docs/reports/rel16-local-evidence/deploy-local.sh"
        code = script.read_text().split("<<'PYTHON'\n", 1)[1].rsplit("\nPYTHON", 1)[0]
        gate = {"__name__": "isolated_release_gate"}
        exec(compile(code, str(script), "exec"), gate)
        self.assertEqual(gate["HEARTBEAT_MAX_AGE"], 30)
        data = self.root / "data/loop-data"
        data.mkdir(parents=True)
        target = data / "daemon.heartbeat"
        now = time.time()
        healthy = {"pid": os.getpid(), "wall_time": now, "status": "healthy"}
        target.write_text(json.dumps(healthy))
        self.assertEqual(gate["heartbeat"](self.root, os.getpid(), now - 1), now)
        cases = {
            "stale": {**healthy, "wall_time": now - 31},
            "wrong-pid": {**healthy, "pid": 1},
            "previous-generation": {**healthy, "wall_time": now - 2},
            "nan": {**healthy, "wall_time": float("nan")},
            "infinite": {**healthy, "wall_time": float("inf")},
            "future": {**healthy, "wall_time": now + 60},
            "degraded": {**healthy, "status": "degraded"},
            "missing-time": {"pid": os.getpid(), "status": "healthy"},
            "string-time": {**healthy, "wall_time": str(now)},
        }
        for name, payload in cases.items():
            with self.subTest(case=name):
                target.write_text(json.dumps(payload))
                os.utime(target, None)  # fresh mtime cannot rescue old/invalid JSON
                with self.assertRaises(RuntimeError):
                    gate["heartbeat"](self.root, os.getpid(), now - 1)
        target.write_text("{malformed")
        with self.assertRaises(ValueError):
            gate["heartbeat"](self.root, os.getpid(), now - 1)


if __name__ == "__main__":
    unittest.main()
