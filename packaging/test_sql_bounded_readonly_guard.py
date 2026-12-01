"""bounded_read must reject statements whose retry could replay a write."""

from __future__ import annotations

import sqlite3
import unittest

import sql_bounded as sb


class ReadOnlyGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = sqlite3.connect(":memory:")
        self.db.execute("CREATE TABLE t(a INTEGER)")
        self.db.execute("INSERT INTO t VALUES (1)")

    def test_cte_that_writes_is_rejected_and_changes_nothing(self) -> None:
        with self.assertRaises(sb.ReadNotIdempotent):
            sb.bounded_read(self.db, "WITH c AS (SELECT 1) DELETE FROM t", point="test")
        self.assertEqual(self.db.execute("SELECT count(*) FROM t").fetchone()[0], 1)

    def test_write_shaped_pragma_is_rejected(self) -> None:
        with self.assertRaises(sb.ReadNotIdempotent):
            sb.bounded_read(self.db, "PRAGMA journal_mode=wal", point="test")

    def test_read_only_pragma_and_cte_reads_still_work(self) -> None:
        rows = sb.bounded_read(self.db, "PRAGMA table_info(t)", point="test", fetch="all")
        self.assertTrue(rows)
        rows = sb.bounded_read(
            self.db, "WITH c AS (SELECT 1 AS x) SELECT x FROM c", point="test", fetch="all"
        )
        self.assertEqual(list(rows[0])[0], 1)


if __name__ == "__main__":
    unittest.main()
