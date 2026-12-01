"""configured_health_db 的三条分支（life-memory A 包 A5）。

健康日报读的是这个路径。上传融合写的是 <JARVIS_SENSES_ROOT>/health/health.db
（health_upload 的 JARVIS_SENSES_HEALTH_DB），日报却只认 JARVIS_HOME，两边读
的不是一个库——A5 让 JARVIS_SENSES_ROOT 成为中间那档。

Run from packaging/: python3 -m pytest test_configured_health_db.py -q
"""
from __future__ import annotations

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import daemon_wiring

ENV = ("JARVIS_HEALTH_DB", "JARVIS_SENSES_ROOT", "JARVIS_HOME")


class ConfiguredHealthDbTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = TemporaryDirectory(prefix="health-db-path-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def resolve(self, **env: str) -> Path:
        with patch.dict(os.environ, env, clear=False):
            for name in ENV:
                if name not in env:
                    os.environ.pop(name, None)
            return daemon_wiring.configured_health_db()

    def test_explicit_override_wins(self) -> None:
        explicit = self.root / "custom" / "h.db"
        resolved = self.resolve(
            JARVIS_HEALTH_DB=str(explicit),
            JARVIS_SENSES_ROOT=str(self.root / "senses"),
            JARVIS_HOME=str(self.root / "home"),
        )
        self.assertEqual(resolved, explicit)

    def test_senses_root_is_the_middle_branch(self) -> None:
        resolved = self.resolve(
            JARVIS_SENSES_ROOT=str(self.root / "senses"),
            JARVIS_HOME=str(self.root / "home"),
        )
        self.assertEqual(resolved, self.root / "senses" / "health" / "health.db")

    def test_home_is_the_last_branch(self) -> None:
        resolved = self.resolve(JARVIS_HOME=str(self.root / "home"))
        self.assertEqual(resolved, self.root / "home" / "health" / "health.db")

    def test_expands_a_tilde_in_the_override(self) -> None:
        resolved = self.resolve(JARVIS_HEALTH_DB="~/jarvis/health.db")
        self.assertEqual(resolved, Path.home() / "jarvis" / "health.db")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
