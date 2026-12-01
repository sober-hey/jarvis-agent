"""A deadline must reclaim the whole process group, not just the direct child."""

from __future__ import annotations

import os
import shlex
import sys
import tempfile
import time
import unittest
from pathlib import Path

from shell_executor import ShellExecutor

GRANDCHILD = 'import pathlib,sys,time\np=pathlib.Path(sys.argv[1])\nwhile True:\n    p.write_text(str(time.time()))\n    time.sleep(0.05)\n'
CHILD = "import subprocess,sys,time\nsubprocess.Popen([sys.executable,'-c',sys.argv[1],sys.argv[2]])\ntime.sleep(30)\n"


class ProcessGroupCleanupTests(unittest.TestCase):
    def test_timeout_kills_backgrounded_grandchildren(self) -> None:
        with tempfile.TemporaryDirectory(dir=Path(os.environ["TMPDIR"]).resolve()) as tmp:
            heartbeat = Path(tmp) / "heartbeat.txt"
            command = shlex.join([sys.executable, "-c", CHILD, GRANDCHILD, str(heartbeat)])
            executor = ShellExecutor(default_timeout=1)
            result = executor.execute(command, cwd=str(Path(tmp).resolve()), timeout=1)
            self.assertTrue(result["timed_out"], result)

            # The grandchild heartbeats every 50 ms. If it survived the deadline it
            # keeps writing; a reclaimed process group goes quiet.
            deadline = time.monotonic() + 5
            while not heartbeat.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(heartbeat.exists(), "fixture grandchild never started")
            first = heartbeat.stat().st_mtime_ns
            time.sleep(0.6)
            second = heartbeat.stat().st_mtime_ns
            self.assertEqual(
                first,
                second,
                "a backgrounded grandchild survived the deadline and kept running",
            )


if __name__ == "__main__":
    unittest.main()
