"""Where the health-upload store points, and what happens when it points away.

The store must be able to live in the shared senses database (data/senses/health/
health.db) so uploaded samples reach the digest, but the supervisor fixes a
service's environment when it spawns, so the location is chosen by a small file
next to the gateway state instead: ``data-watch/health_store.json``.

Run from packaging/: python3 -m pytest test_health_store_target.py -q
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import watch_gateway as wg  # noqa: E402


class HealthStoreTargetCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="wg-store-"))
        self.state = self.tmp / "data-watch"
        self.state.mkdir(mode=0o700)

    def write(self, payload) -> None:
        (self.state / "health_store.json").write_text(
            payload if isinstance(payload, str) else json.dumps(payload), encoding="utf-8")

    def test_missing_file_keeps_the_private_store(self) -> None:
        self.assertEqual(wg._health_store_target(self.state),
                         self.state / "health" / "health_upload.sqlite3")

    def test_config_file_points_at_the_shared_database(self) -> None:
        target = str(self.tmp / "senses" / "health" / "health.db")
        self.write({"database": target})
        self.assertEqual(wg._health_store_target(self.state), Path(target))

    def test_broken_or_empty_config_falls_back(self) -> None:
        for payload in ("{not json", {"database": ""}, {"database": 7}, [], {"other": 1}):
            with self.subTest(payload=payload):
                self.write(payload)
                self.assertEqual(wg._health_store_target(self.state),
                                 self.state / "health" / "health_upload.sqlite3")

    def test_environment_wins_over_the_file(self) -> None:
        import os
        target = str(self.tmp / "from-env.db")
        self.write({"database": str(self.tmp / "from-file.db")})
        saved = os.environ.get("JARVIS_SENSES_HEALTH_DB")
        os.environ["JARVIS_SENSES_HEALTH_DB"] = target
        try:
            gateway = wg.Gateway(devices=wg.DeviceStore(str(self.tmp / "devices.json")),
                                 pairs=wg.PairCodes(str(self.state)),
                                 upstream="127.0.0.1:1")
            self.assertEqual(Path(gateway.health.path), Path(target))
        finally:
            if saved is None:
                os.environ.pop("JARVIS_SENSES_HEALTH_DB", None)
            else:
                os.environ["JARVIS_SENSES_HEALTH_DB"] = saved


if __name__ == "__main__":
    unittest.main()
