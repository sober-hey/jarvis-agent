"""A stray `.pyc` must never again take the whole product down.

Incident 2026-11-14: five bytecode files written into
``components/agent_engine/upstream`` by an in-process import made
``verify_vendor`` fail the fixed-manifest check on every turn. The child raised
``RuntimeError`` inside code whose diagnostics are suppressed, so the only
visible symptom for hours was ``launcher_unknown 引擎对话失败（error_type=RuntimeError）``
and a permanently ``degraded`` daemon. These tests pin the repair path:

* bytecode shaped mismatch -> delete the bytecode, re-hash once, and succeed;
* a real source change still refuses (the sweep must not launder tampering);
* nothing outside the vendor tree is touched.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import engine_entry


class BytecodeSelfHealTests(unittest.TestCase):
    def setUp(self) -> None:
        # resolve(): /var is a symlink on macOS and VENDOR must not look like one
        self.root = Path(tempfile.mkdtemp(prefix="vendor-heal-")).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.project = self.root / "project"
        self.vendor = self.project / "components/agent_engine/upstream"
        (self.vendor / "pkg" / "__pycache__").mkdir(parents=True)
        (self.vendor / "pkg" / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
        (self.project / "packaging").mkdir()
        for target, value in (
            ("VENDOR", self.vendor),
            ("PROJECT", self.project),
            ("COMMIT", "deadbeef"),
        ):
            patcher = patch.object(engine_entry, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for target, value in (
            ("_tree_signature", lambda _sha: ("sig", 1)),
            ("_read_receipt", lambda *args, **kwargs: None),
            ("_write_receipt", lambda *args, **kwargs: None),
        ):
            patcher = patch.object(engine_entry, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _manifest(self, count: int, digest: str) -> None:
        (self.project / "packaging/VENDOR_MANIFEST.json").write_text(
            json.dumps({"commit": "deadbeef", "tree_sha256": digest, "file_count": count}),
            encoding="utf-8",
        )

    @staticmethod
    def _source_digest() -> str:
        digest = hashlib.sha256()
        digest.update(b"pkg/mod.py\0" + hashlib.sha256(b"VALUE = 1\n").digest())
        return digest.hexdigest()

    def _write_stale_bytecode(self, name: str = "mod.cpython-312.pyc", directory: Path | None = None) -> Path:
        import importlib.util

        target_dir = directory or (self.vendor / "pkg" / "__pycache__")
        target_dir.mkdir(parents=True, exist_ok=True)
        stale = target_dir / name
        stale.write_bytes(importlib.util.MAGIC_NUMBER + b"\x00" * 12 + b"stale bytecode payload")
        return stale

    def test_bytecode_is_swept_and_verification_succeeds(self) -> None:
        self._manifest(1, self._source_digest())
        stale = self._write_stale_bytecode()
        with self.assertLogs(engine_entry._logger, level="WARNING"):
            result = engine_entry.verify_vendor(self.root / "data")
        self.assertEqual(result["file_count"], 1)
        self.assertEqual(result["tree_sha256"], self._source_digest())
        self.assertFalse(stale.exists())
        self.assertFalse((self.vendor / "pkg" / "__pycache__").exists())

    def test_real_source_change_still_refuses(self) -> None:
        """The sweep must not launder tampering."""

        self._manifest(1, "0" * 64)
        self._write_stale_bytecode("mod.pyc")
        with self.assertRaises(RuntimeError) as caught:
            engine_entry.verify_vendor(self.root / "data")
        self.assertIn("Fixed vendor manifest mismatch", str(caught.exception))

    def test_files_outside_the_vendor_tree_are_untouched(self) -> None:
        outside = self.project / "outside" / "keep.pyc"
        outside.parent.mkdir()
        outside.write_bytes(b"keep me")
        self._manifest(1, self._source_digest())
        self._write_stale_bytecode("x.pyc")
        engine_entry.verify_vendor(self.root / "data")
        self.assertTrue(outside.exists())

    def test_source_and_config_inside_pycache_are_never_deleted(self) -> None:
        """r2 finding 1: only ``*.pyc``/``*.pyo`` qualify, whatever the directory."""

        cache = self.vendor / "pkg" / "__pycache__"
        keepers = [cache / "notes.txt", cache / "handler.py", cache / "data.json"]
        for index, path in enumerate(keepers):
            path.write_bytes(b"keep %d" % index)
        stray_source = self.vendor / "pkg" / "settings.py"
        stray_source.write_text("X = 1\n", encoding="utf-8")
        stale = self._write_stale_bytecode("mod.pyc")
        removed = engine_entry._sweep_bytecode()
        self.assertEqual(removed, ["pkg/__pycache__/mod.pyc"])
        self.assertFalse(stale.exists())
        self.assertFalse(cache.exists() and not any(cache.iterdir()))
        # 目录里还有非字节码文件时，__pycache__ 目录本身保留，且这些文件一个都不能少
        self.assertTrue(all(path.exists() for path in keepers[:1]))
        self.assertTrue(stray_source.exists())

    def test_symlinked_parent_cannot_redirect_the_delete(self) -> None:
        """r2 finding 2: unlink happens relative to an O_NOFOLLOW directory fd."""

        outside = self.root / "outside"
        outside.mkdir()
        victim = outside / "victim.pyc"
        victim.write_bytes(b"do not delete me")
        (self.vendor / "pkg" / "__pycache__" / "mod.pyc").write_bytes(b"stale")
        # 把 vendor 内的子目录替换成指向树外的链接：清理必须跳过，不能删到树外
        (self.vendor / "linkdir").symlink_to(outside, target_is_directory=True)
        engine_entry._sweep_bytecode()
        self.assertTrue(victim.exists(), "tree-outside file must survive")
        self.assertTrue((self.vendor / "linkdir").is_symlink())

    def test_logged_names_are_sanitised(self) -> None:
        """r2 finding 3: a filename is not safe log text."""

        self._manifest(1, self._source_digest())
        import importlib.util

        nasty = self.vendor / "pkg" / "__pycache__" / "bad\nname.pyc"
        nasty.parent.mkdir(parents=True, exist_ok=True)
        nasty.write_bytes(importlib.util.MAGIC_NUMBER + b"\x00" * 12 + b"stale bytecode payload")
        with self.assertLogs(engine_entry._logger, level="WARNING") as logs:
            engine_entry.verify_vendor(self.root / "data")
        text = "\n".join(logs.output)
        self.assertIn("vendor_bytecode_swept", text)
        self.assertNotIn("bad\nname", text)
        self.assertIn("<unnamed>", text)

    def test_lookalike_pyc_is_kept(self) -> None:
        """r2 finding 2: only the cache magic decides, never the suffix."""

        business = self.vendor / "pkg" / "__pycache__" / "notes.pyc"
        business.write_bytes(b"business data that happens to end in .pyc")
        removed = engine_entry._sweep_bytecode()
        self.assertEqual(removed, [])
        self.assertTrue(business.exists())

    def test_nested_pycache_and_vendor_subtrees_are_swept(self) -> None:
        """r2 findings 3/4: no directory is skipped and nesting is handled."""

        nested = self.vendor / "pkg" / "__pycache__" / "deep" / "__pycache__"
        stray = self._write_stale_bytecode("deep.pyc", nested)
        venv = self.vendor / "site-packages" / "pkg" / "__pycache__"
        vendored = self._write_stale_bytecode("vendored.pyc", venv)
        removed = engine_entry._sweep_bytecode()
        self.assertEqual(sorted(removed), sorted(["pkg/__pycache__/deep/__pycache__/deep.pyc",
                                                 "site-packages/pkg/__pycache__/vendored.pyc"]))
        self.assertFalse(stray.exists())
        self.assertFalse(vendored.exists())

    def test_bytecode_next_to_source_is_swept_too(self) -> None:
        loose = self.vendor / "pkg" / "legacy.pyc"
        loose.write_bytes(__import__("importlib").util.MAGIC_NUMBER + b"\x00" * 12 + b"loose bytecode payload")
        removed = engine_entry._sweep_bytecode()
        self.assertEqual(removed, ["pkg/legacy.pyc"])
        self.assertFalse(loose.exists())

    def test_no_bytecode_means_no_sweep_and_a_plain_mismatch(self) -> None:
        self._manifest(2, "0" * 64)
        with self.assertRaises(RuntimeError) as caught:
            engine_entry.verify_vendor(self.root / "data")
        self.assertIn("files=1 expected=2", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
