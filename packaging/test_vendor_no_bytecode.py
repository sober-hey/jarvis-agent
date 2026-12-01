"""The vendor tree must never collect bytecode again.

Incident 2026-11-14: an in-process import wrote five ``.pyc`` files into
``components/agent_engine/upstream``. ``verify_vendor`` compares the tree against a
fixed manifest, so every dialogue turn then died inside the child with a
``RuntimeError`` whose diagnostics are suppressed — the daemon sat ``degraded`` for
hours and the only visible symptom was ``launcher_unknown … error_type=RuntimeError``.

Two layers now prevent that:

* structural — importing anything that leads to ``engine_entry`` (and every pytest
  process, via ``conftest``) sets ``sys.dont_write_bytecode``, and child processes
  get ``PYTHONPYCACHEPREFIX`` outside the tree, so caches are never written beside
  vendor source;
* repair — ``verify_vendor`` sweeps real bytecode and re-hashes once (covered by
  ``test_vendor_bytecode_selfheal.py``).

These tests pin the structural layer, not the repair.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import engine_entry


class BytecodeGuardTests(unittest.TestCase):
    def test_importing_the_gatekeeper_disables_bytecode_writes(self) -> None:
        self.assertTrue(
            sys.dont_write_bytecode,
            "engine_entry must set sys.dont_write_bytecode at import time",
        )

    def test_conftest_sends_caches_outside_the_tree(self) -> None:
        """pytest itself must not write beside vendor source."""

        package_dir = Path(__file__).resolve().parent
        conftest = (package_dir / "conftest.py").read_text(encoding="utf-8")
        self.assertIn("sys.dont_write_bytecode = True", conftest)
        self.assertIn("PYTHONPYCACHEPREFIX", conftest)

    def test_a_plain_child_import_writes_no_bytecode_into_the_vendor_tree(self) -> None:
        """The property that actually failed: no ``.pyc`` appears under VENDOR."""

        vendor = Path(engine_entry.VENDOR)
        if not vendor.is_dir():
            self.skipTest("vendor tree not present in this checkout")
        before = {path for path in vendor.rglob("*.pyc")}
        with tempfile.TemporaryDirectory(prefix="pycache-guard-") as cache_dir:
            env = {
                "PATH": "/usr/bin:/bin",
                "HOME": tempfile.gettempdir(),
                "PYTHONPYCACHEPREFIX": cache_dir,
                "PYTHONPATH": str(vendor),
            }
            module = "hermes_constants"
            if not (vendor / f"{module}.py").exists():
                self.skipTest(f"{module} not present in this vendor tree")
            done = subprocess.run(
                [sys.executable, "-c", f"import {module}; print('ok')"],
                capture_output=True,
                text=True,
                env=env,
                timeout=120,
            )
            self.assertEqual(done.returncode, 0, done.stderr[-400:])
            self.assertIn("ok", done.stdout)
            self.assertTrue(
                any(Path(cache_dir).rglob("*.pyc")),
                "the child should have cached bytecode in the prefix, not in the tree",
            )
        after = {path for path in vendor.rglob("*.pyc")}
        self.assertEqual(after - before, set(), "no new bytecode may appear in the vendor tree")

    def test_cache_prefix_is_private_and_outside_the_tree(self) -> None:
        """r1 findings 1/2: not a predictable shared path, not inside VENDOR."""

        prefix = os.environ.get("PYTHONPYCACHEPREFIX")
        self.assertTrue(prefix, "conftest must set a bytecode cache prefix")
        path = Path(prefix)
        info = path.stat()
        self.assertTrue(stat.S_ISDIR(info.st_mode))
        self.assertEqual(info.st_uid, os.geteuid())
        self.assertEqual(info.st_mode & 0o077, 0, "prefix must be private to this user")
        vendor = Path(engine_entry.VENDOR).resolve()
        self.assertNotEqual(path.resolve(), vendor)
        self.assertNotIn(vendor, path.resolve().parents)

    def test_the_interpreter_flag_is_required_by_the_gatekeeper(self) -> None:
        """The engine child contract (-I -S -B) is unchanged by this fix."""

        source = (Path(__file__).resolve().parent / "engine_entry.py").read_text(encoding="utf-8")
        self.assertIn("sys.dont_write_bytecode", source)
        self.assertIn("Requires -I -S -B", source)


if __name__ == "__main__":
    unittest.main()
