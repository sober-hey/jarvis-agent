"""Seatbelt must not let a worker read the operator's home directory.

Sir verified on his Terminal (2026-11-25) that a profile built this way keeps
exec and write-in working while ``ls $HOME`` is denied -- so the deny list, not
the allow-all default, is what protects ``~/.jarvis/api.key``.
"""

from __future__ import annotations

import importlib
import unittest
from pathlib import Path


class HomeDenyProfileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.module = importlib.import_module("mac_sandbox")

    def test_home_is_in_the_deny_list_even_without_jarvis_base(self) -> None:
        roots = self.module.deny_read_roots({"HOME": str(Path.home())})
        self.assertIn(str(Path.home().resolve()), roots)
        self.assertIn("/Users", roots)
        self.assertIn("/Volumes", roots)

    def test_profile_text_denies_home_reads(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder).resolve()
            profile = self.module.build_profile(
                [work], network=False, deny_read=self.module.deny_read_roots({"HOME": str(Path.home())})
            )
        self.assertIn("(allow default)", profile)
        self.assertIn("(deny network*)", profile)
        self.assertIn(f'(deny file-read* file-write* (subpath "{Path.home().resolve()}"))', profile)
        self.assertIn('(allow file-write* (literal "/dev/null")', profile)

    def test_no_deny_entry_ever_targets_root(self) -> None:
        for path in self.module.deny_read_roots({"HOME": "/"}):
            self.assertNotEqual(Path(path).resolve(), Path("/"))


if __name__ == "__main__":
    unittest.main()
