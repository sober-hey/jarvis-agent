"""A model-driven tool must not start out inside the operator's home directory."""

from __future__ import annotations

import importlib
import stat
import subprocess
import unittest
from pathlib import Path

REAL_HOME = str(Path.home())


class ToolHomeIsolationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env_mod = importlib.import_module("subprocess_env")

    def test_sandbox_home_is_empty_private_and_not_the_real_one(self) -> None:
        home = self.env_mod.sandbox_home()
        self.assertNotEqual(str(home), REAL_HOME)
        self.assertEqual(stat.S_IMODE(home.stat().st_mode), 0o700)
        self.assertFalse((home / ".jarvis").exists())
        self.assertFalse((home / ".ssh").exists())

    def test_tilde_in_a_tool_subprocess_does_not_reach_credentials(self) -> None:
        env = self.env_mod.scrubbed_env({"PATH": "/usr/bin:/bin"}, home="sandbox")
        probe = subprocess.run(
            ["/bin/sh", "-c", 'printf "HOME=%s\\n" "$HOME"; '
             'test -e "$HOME/.jarvis/api.key" && echo LEAK'],
            env=env, capture_output=True, text=True, timeout=30,
        )
        self.assertIn("HOME=", probe.stdout)
        self.assertNotIn(f"HOME={REAL_HOME}\n", probe.stdout)
        self.assertNotIn("LEAK", probe.stdout)

    def test_explicit_home_still_wins_for_the_products_own_children(self) -> None:
        env = self.env_mod.scrubbed_env({}, home="/tmp/a-job-home")
        self.assertEqual(env["HOME"], "/tmp/a-job-home")


if __name__ == "__main__":
    unittest.main()
