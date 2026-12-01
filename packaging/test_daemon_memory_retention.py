"""Offline retention regressions: real SQLite, disposable roots, no model calls."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import tracemalloc
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import daemon_wiring

DAY = 86400.0


class DaemonRetentionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"], prefix="daemon-retention-")
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.now = 1_800_000_000.0
        self.wiring: Any = daemon_wiring.Wiring.__new__(daemon_wiring.Wiring)
        self.wiring.path = root / "daemon.db"
        self.wiring.clock = lambda: self.now
        self.wiring.mind = SimpleNamespace(store=SimpleNamespace(path=root / "mind.db"))
        self.wiring.mind.store.connection = lambda: daemon_wiring.sqlite_connection(root / "mind.db")
        self.env = patch.dict(os.environ, {"JARVIS_DAEMON_RETENTION": "on", "JARVIS_MEMORY_TTL": "on"})
        self.env.start()
        self.addCleanup(self.env.stop)
        with self.wiring.mind.store.connection() as db:
            db.execute("CREATE TABLE entries(id TEXT, category TEXT, payload TEXT)")
        with self.wiring.connect() as db:
            db.executescript("""
                CREATE TABLE summary_groups(signature TEXT PRIMARY KEY, groups_json TEXT NOT NULL);
                CREATE TABLE backfill_seen(id TEXT PRIMARY KEY);
                CREATE TABLE log(seq INTEGER PRIMARY KEY, timestamp REAL, event TEXT, fields TEXT);
                CREATE TABLE budget(dispatched_at REAL);
                CREATE TABLE cognitive_rounds(timestamp REAL);
                CREATE TABLE sense_retry(next_at REAL, state TEXT);
                CREATE TABLE inbox(id TEXT PRIMARY KEY, delivered INTEGER);
                CREATE TABLE once_keys(key TEXT PRIMARY KEY);
            """)

    def event(self, identity):
        with self.wiring.mind.store.connection() as db:
            db.execute("INSERT INTO entries VALUES(?,'event',?)", (identity, json.dumps({"data": {"daemon_event_id": identity}})))

    def counts(self):
        with self.wiring.connect() as db:
            return tuple(db.execute("SELECT count(*) FROM " + table).fetchone()[0] for table in ("summary_groups", "backfill_seen"))

    def test_legacy_rows_get_thirty_days_from_first_maintenance(self):
        self.event("legacy")
        with self.wiring.connect() as db:
            db.execute("INSERT INTO summary_groups VALUES('legacy','[]')")
            db.execute("INSERT INTO backfill_seen VALUES('legacy')")
        self.assertTrue(self.wiring.prune_daemon_db())
        self.now += 30 * DAY
        self.assertTrue(self.wiring.prune_daemon_db())
        self.assertEqual(self.counts(), (1, 1))
        self.now += 1
        self.assertTrue(self.wiring.prune_daemon_db())
        self.assertEqual(self.counts(), (0, 0))
        with self.wiring.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM retention_seen").fetchone()[0], 0)
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(len(db.execute("PRAGMA table_info(summary_groups)").fetchall()), 2)
            self.assertEqual(len(db.execute("PRAGMA table_info(backfill_seen)").fetchall()), 1)

    def test_backfill_absence_from_mind_preserved_until_ttl(self):
        self.event("live")
        with self.wiring.mind.store.connection() as db:
            db.execute("INSERT INTO entries VALUES('broken','event','invalid json')")
        with self.wiring.connect() as db:
            db.executemany("INSERT INTO backfill_seen VALUES(?)", [("live",), ("orphan",)])
        self.assertTrue(self.wiring.prune_daemon_db())
        with self.wiring.connect() as db:
            self.assertEqual(db.execute("SELECT id FROM backfill_seen ORDER BY id").fetchall(), [("live",), ("orphan",)])

    def test_delete_batches_are_small_committed_and_do_not_vacuum(self):
        with self.wiring.connect() as db:
            db.executemany("INSERT INTO summary_groups VALUES(?, '[]')", ((str(i),) for i in range(12001)))
            db.executemany("INSERT INTO log(timestamp,event,fields) VALUES(?,'old','{}')", ((self.now - 40 * DAY,) for _ in range(12001)))
            db.execute("INSERT INTO sense_retry VALUES(?, 'pending')", (self.now - 40 * DAY,))
        self.assertTrue(self.wiring.prune_daemon_db())
        self.now += 31 * DAY
        original = daemon_wiring.sql_bounded_write.bounded_write
        deleted = []
        def observed(db, sql, *args, **kwargs):
            self.assertNotIn("VACUUM", sql.upper())
            cursor = original(db, sql, *args, **kwargs)
            if sql.startswith("DELETE"):
                self.assertLessEqual(cursor.rowcount, 5000)
                self.assertTrue(kwargs.get("commit"))
                self.assertFalse(db.in_transaction)
                deleted.append(cursor.rowcount)
            return cursor
        with patch.object(daemon_wiring.sql_bounded_write, "bounded_write", observed):
            self.assertTrue(self.wiring.prune_daemon_db())
        self.assertIn(5000, deleted)
        self.assertEqual(self.counts(), (0, 0))
        with self.wiring.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM sense_retry").fetchone()[0], 1)

    def test_prune_failure_then_success_same_day_and_new_day(self):
        maintain = Mock(return_value={"deleted": 0})
        with patch.dict(sys.modules, {"memory_retention": SimpleNamespace(maintain_mind=maintain)}):
            with patch.object(self.wiring, "prune_daemon_db", side_effect=[False, True]):
                self.assertFalse(self.wiring.daily_memory_maintenance())
                maintain.assert_not_called()
                self.assertTrue(self.wiring.daily_memory_maintenance())
            self.assertFalse(self.wiring.daily_memory_maintenance())
            self.now += DAY
            self.assertTrue(self.wiring.daily_memory_maintenance())
        self.assertEqual(maintain.call_count, 2)

    def test_non_dict_mind_result_does_not_write_daily_success_key(self):
        maintain = Mock(return_value=None)
        with patch.dict(sys.modules, {"memory_retention": SimpleNamespace(maintain_mind=maintain)}):
            self.assertFalse(self.wiring.daily_memory_maintenance())
            with self.wiring.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM once_keys").fetchone()[0], 0)
        maintain.assert_called_with(self.wiring.mind.store, now=self.now, keep_days=7, batch_size=5000)

    def test_mind_failure_has_no_success_key_and_retries(self):
        maintain = Mock(side_effect=[OSError("injected"), {}])
        with patch.dict(sys.modules, {"memory_retention": SimpleNamespace(maintain_mind=maintain)}):
            self.assertFalse(self.wiring.daily_memory_maintenance())
            with self.wiring.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM once_keys").fetchone()[0], 0)
            self.assertTrue(self.wiring.daily_memory_maintenance())
        self.assertEqual(maintain.call_count, 2)

    def test_retryable_mind_result_does_not_write_daily_success_key(self):
        maintain = Mock(side_effect=[{"retryable": True, "reason": "projector_lock_held"}, {}])
        with patch.dict(sys.modules, {"memory_retention": SimpleNamespace(maintain_mind=maintain)}):
            self.assertFalse(self.wiring.daily_memory_maintenance())
            with self.wiring.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM once_keys").fetchone()[0], 0)
            self.assertTrue(self.wiring.daily_memory_maintenance())
        self.assertEqual(maintain.call_count, 2)

    def test_default_on_and_independent_off_switches(self):
        maintain = Mock(return_value={})
        with self.wiring.connect() as db:
            db.execute("INSERT INTO log(timestamp,event,fields) VALUES(?,'old','{}')", (self.now - 40 * DAY,))
        with patch.dict(sys.modules, {"memory_retention": SimpleNamespace(maintain_mind=maintain)}):
            os.environ.pop("JARVIS_DAEMON_RETENTION")
            os.environ.pop("JARVIS_MEMORY_TTL")
            self.assertTrue(self.wiring.daily_memory_maintenance())
            maintain.assert_called_once()
            with self.wiring.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM log WHERE event='old'").fetchone()[0], 0)
            self.now += DAY
            os.environ["JARVIS_MEMORY_TTL"] = "off"
            self.assertTrue(self.wiring.daily_memory_maintenance())
            self.assertEqual(maintain.call_count, 1)
            self.now += DAY
            os.environ["JARVIS_DAEMON_RETENTION"] = "0"
            os.environ["JARVIS_MEMORY_TTL"] = "on"
            with self.wiring.connect() as db:
                db.execute("INSERT INTO summary_groups VALUES('keep','[]')")
            self.assertTrue(self.wiring.daily_memory_maintenance())
            self.assertEqual(self.counts(), (1, 0))
            self.assertEqual(maintain.call_count, 2)

    def test_actual_sqlite_error_returns_failure_then_retry(self):
        with patch.object(self.wiring, "connect", side_effect=sqlite3.OperationalError("injected")):
            with patch.object(self.wiring, "log") as log:
                self.assertFalse(self.wiring.prune_daemon_db())
                log.assert_called_once()
        self.assertTrue(self.wiring.prune_daemon_db())

    def test_real_wiring_initializes_sidecar_and_mind_store(self):
        root = Path(self.temp.name) / "product"
        root.mkdir(mode=0o700)
        # Product acceptance roots hard-code /tmp; this test uses the required scratch root.
        import inner_loop
        with patch.object(daemon_wiring.launcher, "launch", side_effect=AssertionError("model forbidden")), patch.object(
            daemon_wiring.launcher.chat.home, "validate_root", side_effect=lambda path, **kwargs: path
        ), patch.object(inner_loop.product_home, "validate_root", side_effect=lambda path, **kwargs: path):
            wiring = daemon_wiring.Wiring.create(root, fixture=True, acceptance=True, clock=lambda: self.now)
        self.assertIsInstance(wiring.mind.store, daemon_wiring.MindStore)
        self.assertTrue(wiring.prune_daemon_db())
        with wiring.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM retention_seen").fetchone()[0], 0)
        maintain = Mock(return_value={})
        with patch.dict(sys.modules, {"memory_retention": SimpleNamespace(maintain_mind=maintain)}), patch.object(
            wiring, "publish_deliveries"
        ), patch.object(wiring, "refresh_busy_acks"), patch.object(wiring, "model", side_effect=AssertionError("model forbidden")):
            wiring.dispatch()
            wiring.dispatch()
        maintain.assert_called_once_with(wiring.mind.store, now=self.now, keep_days=7, batch_size=5000)

    def test_streaming_memory_bound_and_materialization_negative_control(self):
        total = 20000
        with self.wiring.mind.store.connection() as db:
            db.executemany("INSERT INTO entries VALUES(?,'event',?)", ((str(i), json.dumps({"data": {"daemon_event_id": str(i)}, "padding": "x" * 4096})) for i in range(total)))
        tracemalloc.start()
        try:
            self.assertTrue(self.wiring.prune_daemon_db())
            _, streaming_peak = tracemalloc.get_traced_memory()
            tracemalloc.reset_peak()
            with self.wiring.mind.store.connection() as db:
                all_rows = db.execute("SELECT * FROM entries").fetchall()
            _, materialized_peak = tracemalloc.get_traced_memory()
            self.assertEqual(len(all_rows), total)
            self.assertLess(streaming_peak, 8 * 1024 * 1024)
            self.assertGreater(materialized_peak, 64 * 1024 * 1024)
            print(json.dumps({"rows": total, "streaming_peak_bytes": streaming_peak, "negative_control_peak_bytes": materialized_peak}))
        finally:
            tracemalloc.stop()


if __name__ == "__main__":
    unittest.main()
