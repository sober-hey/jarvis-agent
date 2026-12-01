"""The cron engine must not cache bytecode inside the vendored tree.

Incident 2026-11-14: ``.pyc`` files appeared under ``components/agent_engine/upstream``
and ``verify_vendor`` — which compares the tree against a fixed manifest — then failed
on every dialogue turn. One of the writers is this module: ``_engine()`` puts VENDOR on
``sys.path`` and imports ``cron.jobs`` / ``cron.scheduler_tick`` from it, so CPython
cached them beside the source.

These tests pin that importing those modules leaves the tree unchanged: the cache goes
to a private prefix under the data root (or nowhere at all, if no prefix is usable).
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cron_runner


class BytecodePrefixTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="cron-cache-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.addCleanup(setattr, sys, "pycache_prefix", sys.pycache_prefix)
        self.addCleanup(setattr, sys, "dont_write_bytecode", sys.dont_write_bytecode)

    def test_prefix_lands_under_the_data_root(self) -> None:
        with patch.dict(os.environ, {"JARVIS_DATA_ROOT": str(self.root), "JARVIS_CRON_HOME": ""}):
            sys.pycache_prefix = None
            cron_runner._keep_bytecode_out_of_vendor()
        self.assertEqual(sys.pycache_prefix, str(self.root / "pycache"))
        self.assertEqual((self.root / "pycache").stat().st_mode & 0o077, 0)

    def test_cron_home_wins_when_present(self) -> None:
        cron_home = self.root / "cron-home"
        with patch.dict(os.environ, {"JARVIS_CRON_HOME": str(cron_home), "JARVIS_DATA_ROOT": str(self.root)}):
            sys.pycache_prefix = None
            cron_runner._keep_bytecode_out_of_vendor()
        self.assertEqual(sys.pycache_prefix, str(cron_home / "pycache"))

    def test_product_data_root_is_the_last_resort_candidate(self) -> None:
        """装机环境只有 JARVIS_BASE：缓存应落在它的 data/loop-data 下，而不是关掉。"""

        base = self.root / "product"
        with patch.dict(
            os.environ,
            {"JARVIS_CRON_HOME": "", "JARVIS_DATA_ROOT": "", "JARVIS_BASE": str(base)},
        ):
            sys.pycache_prefix = None
            sys.dont_write_bytecode = False
            cron_runner._keep_bytecode_out_of_vendor()
        self.assertEqual(sys.pycache_prefix, str(base / "data" / "loop-data" / "pycache"))
        self.assertFalse(sys.dont_write_bytecode)

    def test_no_usable_directory_means_no_bytecode_at_all(self) -> None:
        """Falling back to "write nothing" is always better than writing into vendor."""

        with patch.dict(
            os.environ, {"JARVIS_CRON_HOME": "", "JARVIS_DATA_ROOT": "", "JARVIS_BASE": ""}
        ):
            sys.pycache_prefix = None
            sys.dont_write_bytecode = False
            cron_runner._keep_bytecode_out_of_vendor()
        self.assertTrue(sys.dont_write_bytecode)
        self.assertIsNone(sys.pycache_prefix)

    def test_cache_moves_out_of_the_tree_when_writing_is_enabled(self) -> None:
        """r1 finding 3: prove caching is *on* and still lands outside the tree.

        Under pytest the interpreter usually runs with ``-B``, which would make a
        "no new .pyc" assertion meaningless. So bytecode writing is switched on
        explicitly, and the test asserts both halves: caches appear under the
        private prefix *and* nothing new appears under VENDOR.
        """

        vendor = Path(cron_runner.VENDOR)
        if not (vendor / "cron" / "jobs.py").exists():
            self.skipTest("vendor cron package not present in this checkout")
        prefix = self.root / "pycache"
        before = {path for path in vendor.rglob("*.pyc")}
        sys.dont_write_bytecode = False
        sys.pycache_prefix = None
        with patch.dict(
            os.environ,
            {
                "JARVIS_DATA_ROOT": str(self.root),
                "JARVIS_CRON_HOME": "",
                "HERMES_HOME": str(self.root / "engine-home"),
            },
        ):
            try:
                cron_runner._engine()
            except Exception:  # an import failure is not what this test is about
                pass
        self.assertEqual(sys.pycache_prefix, str(prefix), "cron must redirect the cache")
        self.assertFalse(sys.dont_write_bytecode, "writing stays enabled; only the path moved")
        cached = list(prefix.rglob("*.pyc")) if prefix.exists() else []
        self.assertTrue(cached, "bytecode caching must still work, just outside the tree")
        after = {path for path in vendor.rglob("*.pyc")}
        self.assertEqual(after - before, set(), "no bytecode may appear in the vendor tree")

    def test_a_later_usable_directory_restores_writing(self) -> None:
        """r4 finding 1: a temporary failure must not disable caching forever."""

        sys.pycache_prefix = None
        sys.dont_write_bytecode = False
        with patch.dict(os.environ, {"JARVIS_CRON_HOME": "", "JARVIS_DATA_ROOT": ""}):
            cron_runner._keep_bytecode_out_of_vendor()
        self.assertTrue(sys.dont_write_bytecode)

        with patch.dict(os.environ, {"JARVIS_CRON_HOME": "", "JARVIS_DATA_ROOT": str(self.root)}):
            cron_runner._keep_bytecode_out_of_vendor()
        self.assertFalse(sys.dont_write_bytecode, "writing is restored once a prefix exists")
        self.assertEqual(sys.pycache_prefix, str(self.root / "pycache"))

    def test_vendor_inside_or_relative_candidates_are_refused(self) -> None:
        """r2 finding 2: never create the cache inside the tree we protect."""

        vendor = Path(cron_runner.VENDOR).resolve()
        sys.dont_write_bytecode = False
        sys.pycache_prefix = None
        with patch.dict(os.environ, {"JARVIS_CRON_HOME": str(vendor), "JARVIS_DATA_ROOT": ""}):
            cron_runner._keep_bytecode_out_of_vendor()
        self.assertFalse((vendor / "pycache").exists())
        self.assertTrue(sys.dont_write_bytecode, "no usable candidate means no caching")

        with patch.dict(os.environ, {"JARVIS_CRON_HOME": "", "JARVIS_DATA_ROOT": str(self.root)}):
            sys.pycache_prefix = None
            cron_runner._keep_bytecode_out_of_vendor()
        self.assertEqual(sys.pycache_prefix, str(self.root / "pycache"), "must be absolute")

    def test_a_group_writable_volume_above_the_base_is_not_fatal(self) -> None:
        """This machine: /Volumes/扩展硬盘 is drwxrwxr-x — the check must stop at the base."""

        base = self.root / "product" / "data" / "loop-data"
        prefix = base / "pycache"
        real_stat = os.stat

        def fake_stat(path: object, *args: object, **kwargs: object) -> object:
            info = real_stat(path, *args, **kwargs)
            if str(path) == str(self.root):  # an ancestor above the base
                values = list(info)
                values[0] = info.st_mode | 0o020  # group-writable (index 0 = st_mode)
                return os.stat_result(values)
            return info

        with patch.object(cron_runner.os, "stat", side_effect=fake_stat):
            self.assertTrue(cron_runner._verified_private_dir(prefix, boundary=base))
            self.assertFalse(cron_runner._verified_private_dir(prefix))

    def test_bad_boundary_fails_closed(self) -> None:
        """r6 finding 1: a boundary that is not a strict ancestor must not skip checks."""

        base = self.root / "product" / "data" / "loop-data"
        prefix = base / "pycache"
        for bogus in (prefix, prefix / "child", self.root / "elsewhere", "not-a-path"):
            self.assertFalse(
                cron_runner._verified_private_dir(prefix, boundary=bogus), bogus  # type: ignore[arg-type]
            )

    def test_ancestor_owned_by_another_user_is_rejected(self) -> None:
        """r3 finding 1: a foreign 0755 ancestor can rename the subtree away."""

        target = self.root / "owned-elsewhere" / "pycache"
        target.parent.mkdir(parents=True)
        real_stat = os.stat

        def fake_stat(path: object, *args: object, **kwargs: object) -> object:
            info = real_stat(path, *args, **kwargs)
            if str(path) == str(target.parent):
                values = list(info)
                values[4] = os.geteuid() + 4242  # st_uid: someone else
                return os.stat_result(values)
            return info

        with patch.object(cron_runner.os, "stat", side_effect=fake_stat):
            self.assertFalse(cron_runner._verified_private_dir(target))

    def test_existing_wide_or_unwritable_directory_is_rejected(self) -> None:
        """r1 findings 1-2: an existing directory is verified, not assumed."""

        wide = self.root / "wide-pycache"
        wide.mkdir(mode=0o755)
        os.chmod(wide, 0o755)
        self.assertTrue(cron_runner._verified_private_dir(wide))
        self.assertEqual(wide.stat().st_mode & 0o077, 0, "a wide directory is tightened")

        link = self.root / "link-pycache"
        link.symlink_to(self.root / "wide-pycache", target_is_directory=True)
        self.assertFalse(cron_runner._verified_private_dir(link), "a symlink is refused")

        unwritable = self.root / "ro-pycache"
        unwritable.mkdir(mode=0o500)
        os.chmod(unwritable, 0o500)
        self.addCleanup(os.chmod, unwritable, 0o700)
        self.assertFalse(cron_runner._verified_private_dir(unwritable), "a read-only dir is refused")
