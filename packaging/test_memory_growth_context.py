"""Real SQLite regressions for adjacent context-scan suppression."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from inner_loop import MindStore


class ContextScanGrowthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"])
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.root.chmod(0o700)
        guard = patch("product_home.protected_paths", return_value=())
        guard.start()
        self.addCleanup(guard.stop)
        self.store = MindStore(self.root)

    def scan(self, round=1, *, source="inner_loop", refs=None, **changes):
        payload = {"round": round, "phase": "thought", "full_context_hits": [], "static_violations": []}
        payload.update(changes)
        return self.store.append("context_scan", payload, source=source, refs=refs)

    def test_adjacent_round_only_change_returns_existing_row(self):
        first = self.scan()
        duplicate = self.scan(2)
        self.assertEqual(duplicate, first)
        self.assertEqual(len(self.store.entries("context_scan")), 1)
        self.assertEqual(self.store.entries("context_scan")[0]["payload"]["round"], 1)

    def test_restart_deduplicates_against_sqlite(self):
        first = self.scan()
        self.store = MindStore(self.root)
        self.assertEqual(self.scan(17)["id"], first["id"])
        self.assertEqual(len(self.store.entries("context_scan")), 1)

    def test_only_round_is_ignored_all_other_fields_and_nested_round_preserved(self):
        self.scan()
        self.scan(2, phase="action")
        self.scan(3, phase="action", full_context_hits=["system"])
        self.scan(4, phase="action", full_context_hits=["system"], static_violations=["a"])
        self.scan(5, phase="action", full_context_hits=["system"], static_violations=["a"], extra={"round": 1})
        self.scan(6, phase="action", full_context_hits=["system"], static_violations=["a"], extra={"round": 2})
        self.assertEqual(len(self.store.entries("context_scan")), 6)

    def test_a_b_a_all_retained_and_other_categories_do_not_break_scan_adjacency(self):
        self.scan(1)
        self.scan(2, phase="action")
        last = self.scan(3)
        self.store.append("thought", {"round": 4}, source="test")
        self.assertEqual(self.scan(4)["id"], last["id"])
        self.assertEqual(len(self.store.entries("context_scan")), 3)

    def test_order_independent_json_but_list_order_source_refs_matter(self):
        first = self.scan(1, extra={"b": 2, "a": 1})
        self.assertEqual(self.scan(2, extra={"a": 1, "b": 2})["id"], first["id"])
        self.scan(3, full_context_hits=["a", "b"])
        self.scan(4, full_context_hits=["b", "a"])
        self.scan(5, full_context_hits=["b", "a"], source="other")
        self.scan(6, full_context_hits=["b", "a"], source="other", refs=["proof"])
        self.assertEqual(len(self.store.entries("context_scan")), 5)

    def test_switch_off_and_other_categories_keep_writing(self):
        with patch.dict(os.environ, {"JARVIS_MEMORY_STOP_GROWTH": "off"}):
            self.scan(1)
            self.scan(2)
        self.scan(3)
        self.assertEqual(len(self.store.entries("context_scan")), 2)
        for _ in range(2):
            self.store.append("thought", {"round": 1}, source="test")
        self.assertEqual(len(self.store.entries("thought")), 2)

    def test_concurrent_connections_only_write_once(self):
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = list(pool.map(lambda n: self.scan(n)["id"], range(8)))
        self.assertEqual(len(set(ids)), 1)
        with self.store.connection() as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "append only"):
                db.execute("DELETE FROM entries")

    def test_validation_still_rejects_nan_and_oversize(self):
        self.scan(1)
        for extra in (float("nan"), "x" * 524289):
            with self.assertRaises(ValueError):
                self.scan(2, extra=extra)
        self.assertEqual(len(self.store.entries("context_scan")), 1)


if __name__ == "__main__":
    unittest.main()


class UnreadablePreviousScanTests(unittest.TestCase):
    def test_unreadable_previous_scan_does_not_suppress_or_raise(self):
        import sqlite3, memory_growth
        db = sqlite3.connect(":memory:"); db.row_factory = sqlite3.Row
        db.execute("CREATE TABLE entries(seq INTEGER PRIMARY KEY, id TEXT, category TEXT, created_at TEXT, source TEXT, payload TEXT, refs TEXT)")
        db.execute("INSERT INTO entries(id,category,created_at,source,payload,refs) VALUES('a','context_scan','t','s','{bad','[]')")
        self.assertIsNone(memory_growth.previous_scan(db, {"x": 1}, "s", []))
        db.execute("INSERT INTO entries(id,category,created_at,source,payload,refs) VALUES('b','context_scan','t','s','{}','not json')")
        self.assertIsNone(memory_growth.previous_scan(db, {}, "s", []))

    def test_non_finite_previous_scan_does_not_raise(self):
        import sqlite3, memory_growth
        db = sqlite3.connect(":memory:"); db.row_factory = sqlite3.Row
        db.execute("CREATE TABLE entries(seq INTEGER PRIMARY KEY, id TEXT, category TEXT, created_at TEXT, source TEXT, payload TEXT, refs TEXT)")
        db.execute("INSERT INTO entries(id,category,created_at,source,payload,refs) VALUES('a','context_scan','t','s','{\"x\":NaN}','[]')")
        self.assertIsNone(memory_growth.previous_scan(db, {"x": 1}, "s", []))
