"""The vendored engine tree must stay byte-identical to its pinned manifest.

Anything that imports from components/ without PYTHONDONTWRITEBYTECODE writes
__pycache__ into the vendor tree, which changes the hash the engine verifies at
startup: every test that spawns the engine child then fails with
"Fixed vendor manifest mismatch". One stray pytest run used to cost 60+ tests.
"""

from __future__ import annotations

import unittest
from pathlib import Path

VENDOR = Path(__file__).resolve().parents[1] / "components" / "agent_engine" / "upstream"


class VendorTreeHygieneTests(unittest.TestCase):
    def test_no_bytecode_is_written_into_the_vendor_tree(self) -> None:
        if not VENDOR.is_dir():
            self.skipTest("vendor tree not present in this checkout")
        stray = sorted(p for p in VENDOR.rglob("__pycache__") if p.is_dir())
        self.assertEqual(
            stray,
            [],
            "found __pycache__ inside the vendored engine tree; delete it and set "
            "PYTHONDONTWRITEBYTECODE=1, or the engine's fixed manifest hash stops matching",
        )


if __name__ == "__main__":
    unittest.main()
