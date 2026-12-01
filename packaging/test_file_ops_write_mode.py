"""New files must not be world-readable; existing modes must be preserved."""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path

from file_ops import FileOps


class WriteModeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._folder = tempfile.TemporaryDirectory(
            dir=Path(os.environ["TMPDIR"]).resolve(), prefix="file-ops-mode-"
        )
        self.addCleanup(self._folder.cleanup)
        self.root = Path(self._folder.name)
        self.ops = FileOps()

    def _mode(self, name: str) -> int:
        return stat.S_IMODE(os.stat(self.root / name).st_mode)

    def test_new_file_is_owner_only(self) -> None:
        self.ops.write_file(str(self.root / "secret.txt"), "sk-fixture")
        self.assertEqual(self._mode("secret.txt"), 0o600)

    def test_explicit_mode_is_honoured(self) -> None:
        self.ops.write_file(str(self.root / "shared.txt"), "hello", mode=0o640)
        self.assertEqual(self._mode("shared.txt"), 0o640)

    def test_existing_mode_is_preserved(self) -> None:
        target = self.root / "existing.txt"
        target.write_text("v1")
        os.chmod(target, 0o644)
        self.ops.write_file(str(target), "v2")
        self.assertEqual(self._mode("existing.txt"), 0o644, "an existing file keeps its own mode")
        self.assertEqual(target.read_text(), "v2")


if __name__ == "__main__":
    unittest.main()
