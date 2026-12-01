"""R4 regressions for signing with an external supervisor TMPDIR."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import shortcut_studio as ss


class SigningTempdirTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="r4-sign-test-"))
        self.external_tmp = self.root / "external-tmp"
        self.external_tmp.mkdir()

    def test_explicit_sign_tmp_ignores_external_tmpdir(self):
        chosen = self.root / "chosen"
        seen = []
        modes = []

        def signer(unsigned, signed):
            seen.append((Path(unsigned), Path(signed)))
            modes.append((Path(unsigned).parent.stat().st_mode & 0o777,
                          Path(unsigned).stat().st_mode & 0o777))
            Path(signed).write_bytes(b"signed")

        with mock.patch.dict(os.environ, {"TMPDIR": str(self.external_tmp),
                                         "JARVIS_SHORTCUT_SIGN_TMP": str(chosen)}):
            studio = ss.ShortcutStudio(self.root / "store", signer=signer)
            self.assertEqual(studio._sign_bytes(b"plist"), b"signed")
        self.assertEqual(len(seen), 1)
        # R6 owner decision removes the old override; it must be ignored.
        self.assertEqual(seen[0][0].parent.parent, Path('/private/tmp'))
        self.assertEqual(seen[0][1].parent, seen[0][0].parent)
        self.assertEqual(modes, [(0o700, 0o600)])
        self.assertFalse(seen[0][0].parent.exists())

    def test_default_sign_tmp_is_internal_even_with_external_tmpdir(self):
        seen = []

        def signer(unsigned, signed):
            seen.append(Path(unsigned))
            Path(signed).write_bytes(b"signed")

        with mock.patch.dict(os.environ, {"TMPDIR": str(self.external_tmp)}, clear=False):
            os.environ.pop("JARVIS_SHORTCUT_SIGN_TMP", None)
            studio = ss.ShortcutStudio(self.root / "store", signer=signer)
            self.assertEqual(studio._sign_bytes(b"plist"), b"signed")
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].parent.parent, Path(ss.DEFAULT_SIGN_TMP))
        self.assertFalse(seen[0].parent.exists())

    def test_exception_cleans_sign_directory(self):
        observed = []

        def signer(unsigned, signed):
            observed.append(Path(unsigned).parent)
            raise RuntimeError("signer failed")

        with mock.patch.dict(os.environ, {"TMPDIR": str(self.external_tmp),
                                         "JARVIS_SHORTCUT_SIGN_TMP": str(self.root)}):
            studio = ss.ShortcutStudio(self.root / "store", signer=signer)
            with self.assertRaises(RuntimeError):
                studio._sign_bytes(b"plist")
        self.assertEqual(len(observed), 1)
        self.assertFalse(observed[0].exists())

    def test_health_sign_error_is_fixed_code_only(self):
        def fail(*_):
            raise OSError("private path /secret and stderr details")
        studio = ss.ShortcutStudio(self.root / "store", signer=fail)
        result = studio.health()
        self.assertFalse(result["sign"])
        self.assertEqual(result.get("sign_error"), "sign_failed")
        self.assertNotIn("/secret", repr(result))
        self.assertNotIn("stderr", repr(result))

    @unittest.skipUnless(sys.platform == "darwin", "requires macOS shortcuts")
    def test_real_sign_with_external_tmpdir(self):
        with mock.patch.dict(os.environ, {"TMPDIR": str(self.external_tmp),
                                         "JARVIS_SHORTCUT_SIGN_TMP": "/private/tmp"}):
            studio = ss.ShortcutStudio(self.root / "store")
            data = studio._sign_bytes(ss.build_plist("r4", [ss.a_text("ok")]))
        self.assertTrue(data)
        self.assertGreater(len(data), 1000)


if __name__ == "__main__":
    unittest.main()
