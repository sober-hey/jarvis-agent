"""macOS K0 backend: memory/file-size ceilings must be real, not refused."""

from __future__ import annotations

import importlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class SeatbeltRlimitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.module = importlib.import_module("seatbelt_sandbox")
        self.backend = self.module.SeatbeltBackend()

    def _command(self, **limits):
        return self.backend.command(
            ["/bin/sh", "-c", "true"],
            bind_dir="/tmp",
            workdir="/tmp",
            network=False,
            **limits,
        )

    def test_memory_ceiling_is_applied_through_a_trampoline(self) -> None:
        argv = self._command(memory_mb=64)
        self.assertEqual(argv[0], sys.executable)
        self.assertIn("RLIMIT_AS", argv[2])
        self.assertEqual(argv[3], str(64 * 1024 * 1024))

    def test_file_size_ceiling_is_applied_through_a_trampoline(self) -> None:
        argv = self._command(fsize_bytes=1024)
        self.assertEqual(argv[4], "1024")

    def test_process_ceiling_is_still_refused(self) -> None:
        # macOS counts RLIMIT_NPROC per real uid: capping it for one job would
        # also throttle the operator's own processes, so this stays fail-closed.
        with self.assertRaises(self.module.SeatbeltUnavailable):
            self._command(procs=16)

    def test_no_ceiling_means_no_trampoline(self) -> None:
        argv = self._command()
        self.assertNotEqual(argv[0], sys.executable)

    def test_trampoline_really_execs_and_really_enforces_the_file_ceiling(self) -> None:
        trampoline = self.module._RLIMIT_TRAMPOLINE
        ok = subprocess.run(
            [sys.executable, "-c", trampoline, "0", "0", "/bin/sh", "-c", "printf ok"],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(ok.stdout, "ok", ok)
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "big"
            hit = subprocess.run(
                [sys.executable, "-c", trampoline, "0", "1024", "/bin/sh", "-c",
                 f"head -c 200000 /dev/zero > {target}"],
                capture_output=True, text=True, timeout=30,
            )
        self.assertNotEqual(hit.returncode, 0, "RLIMIT_FSIZE did not stop the write")
        self.assertTrue(hit.returncode < 0 or hit.returncode in (152, 153, 1), hit)


if __name__ == "__main__":
    unittest.main()
