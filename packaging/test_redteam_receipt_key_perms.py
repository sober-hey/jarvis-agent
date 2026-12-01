"""The receipt HMAC key is a trust root: refuse weak file permissions."""

from __future__ import annotations

import importlib
import os
import stat
import tempfile
import unittest
from pathlib import Path


class ReceiptKeyPermissionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.gate = importlib.import_module("redteam_gate")
        self._folder = tempfile.TemporaryDirectory(
            dir=Path(os.environ["TMPDIR"]).resolve(), prefix="receipt-key-"
        )
        self.addCleanup(self._folder.cleanup)
        self.path = Path(self._folder.name) / "redteam.key"
        self.env = {self.gate.RECEIPT_KEY_ENV: str(self.path)}

    def _write(self, mode: int) -> None:
        self.path.write_text("ab" * 32 + "\n", encoding="ascii")
        os.chmod(self.path, mode)

    def test_owner_only_key_is_accepted(self) -> None:
        self._write(0o600)
        key = self.gate.load_receipt_key(self.env, create=False)
        self.assertEqual(len(key), 32)

    def test_group_or_world_readable_key_is_refused(self) -> None:
        for mode in (0o644, 0o640, 0o604):
            with self.subTest(mode=oct(mode)):
                self._write(mode)
                with self.assertRaises(self.gate.ReceiptKeyUnavailable) as raised:
                    self.gate.load_receipt_key(self.env, create=False)
                self.assertEqual(str(raised.exception), "key_insecure_permissions")

    def test_symlinked_key_is_refused(self) -> None:
        real = Path(self._folder.name) / "real.key"
        real.write_text("cd" * 32 + "\n", encoding="ascii")
        os.chmod(real, 0o600)
        self.path.symlink_to(real)
        with self.assertRaises(self.gate.ReceiptKeyUnavailable) as raised:
            self.gate.load_receipt_key(self.env, create=False)
        self.assertTrue(str(raised.exception).startswith("read_failed:"))


if __name__ == "__main__":
    unittest.main()
