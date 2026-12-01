"""Status/log failures must never kill the supervisor or orphan its children."""

from __future__ import annotations

import importlib
import os
import tempfile
import unittest
from pathlib import Path


class SupervisorIsolationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = importlib.import_module("supervisor")
        self._folder = tempfile.TemporaryDirectory(
            dir=Path(os.environ["TMPDIR"]).resolve(), prefix="supervisor-log-"
        )
        self.addCleanup(self._folder.cleanup)
        self.supervisor = object.__new__(self.mod.Supervisor)
        self.supervisor.root = Path(self._folder.name)

    def test_event_does_not_raise_when_the_log_file_cannot_be_opened(self) -> None:
        self.supervisor.root = Path(self._folder.name) / "missing-dir"
        self.supervisor.event("cleanup_error", component="x", reason="boom")

    def test_event_survives_a_read_only_root(self) -> None:
        read_only = Path(self._folder.name) / "ro"
        read_only.mkdir()
        os.chmod(read_only, 0o500)
        self.addCleanup(os.chmod, read_only, 0o700)
        self.supervisor.root = read_only
        self.supervisor.event("supervisor_error", reason="disk full")

    def test_safe_snapshot_reports_instead_of_raising(self) -> None:
        seen: list[str] = []
        self.supervisor.snapshot = lambda: (_ for _ in ()).throw(OSError("No space left on device"))
        self.supervisor.event = lambda event, **fields: seen.append(event)
        self.supervisor._safe_snapshot()
        self.assertEqual(seen, ["snapshot_failed"])


if __name__ == "__main__":
    unittest.main()
