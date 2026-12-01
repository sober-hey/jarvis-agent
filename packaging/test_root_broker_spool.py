"""The spool reader must never block, follow links, or trust a second stat."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

BROKER = Path(__file__).resolve().parents[1] / "scripts" / "jarvis-root-broker"


def _load_broker():
    loader = importlib.machinery.SourceFileLoader("jarvis_root_broker_spool_test", str(BROKER))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = module
    loader.exec_module(module)
    return module


class SpoolReaderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.broker = _load_broker()

    def setUp(self) -> None:
        self._folder = tempfile.TemporaryDirectory(
            dir=Path(os.environ["TMPDIR"]).resolve(), prefix="broker-spool-"
        )
        self.addCleanup(self._folder.cleanup)
        self.root = Path(self._folder.name)
        self.uid = os.getuid()

    def test_regular_file_is_read(self) -> None:
        target = self.root / "a.json"
        target.write_text('{"id": "x"}')
        raw, error = self.broker._read_bounded(target, uid=self.uid)
        self.assertIsNone(error)
        self.assertEqual(raw, b'{"id": "x"}')

    def test_fifo_is_refused_without_blocking(self) -> None:
        fifo = self.root / "fifo.json"
        os.mkfifo(fifo)
        started = time.monotonic()
        raw, error = self.broker._read_bounded(fifo, uid=self.uid)
        elapsed = time.monotonic() - started
        self.assertEqual(raw, b"")
        self.assertEqual(error, "not_regular_file")
        self.assertLess(elapsed, 1.0, "opening a FIFO must not block the single-threaded broker")

    def test_foreign_owner_is_refused_on_the_same_fd(self) -> None:
        target = self.root / "b.json"
        target.write_text('{"id": "y"}')
        raw, error = self.broker._read_bounded(target, uid=self.uid + 1)
        self.assertEqual(raw, b"")
        self.assertEqual(error, "wrong_owner")

    def test_symlink_is_refused(self) -> None:
        real = self.root / "real.json"
        real.write_text("{}")
        link = self.root / "link.json"
        link.symlink_to(real)
        raw, error = self.broker._read_bounded(link, uid=self.uid)
        self.assertEqual(raw, b"")
        self.assertIsNotNone(error)


if __name__ == "__main__":
    unittest.main()
