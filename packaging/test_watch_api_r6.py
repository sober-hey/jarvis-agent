"""R6: legacy origin indexes and fail-closed signing cleanup root."""
from __future__ import annotations

import contextlib
import io
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import tempfile
import time
import unittest
from unittest import mock

import shortcut_studio as ss
from watch_chat_origin import ChatOrigin


class LegacyOriginIndexTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="r6-origin-"))
        self.addCleanup(shutil.rmtree, self.root)

    def check_migration(self, with_status):
        path = self.root / "origin.sqlite"
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE origin(attempt_id TEXT PRIMARY KEY, device_id TEXT NOT NULL, "
                       "prompt_sha TEXT NOT NULL, ts REAL NOT NULL" +
                       (", status TEXT NOT NULL" if with_status else "") + ")")
            db.execute("CREATE INDEX origin_ts ON origin(ts)")
            values = ("old-attempt", "old-device", "old-digest", 1000.0)
            if with_status:
                values += ("confirmed",)
            db.execute("INSERT INTO origin VALUES(" + ",".join("?" * len(values)) + ")", values)
        store = ChatOrigin(path, clock=lambda: 1001.0)
        self.assertEqual(store.count(), 1)
        # Inspect through a distinct connection, then reopen the public store.
        with sqlite3.connect(path) as db:
            indexes = {row[1] for row in db.execute("PRAGMA index_list(origin)")}
            self.assertIn("origin_ts", indexes)
            self.assertIn("origin_attempt", indexes)
            self.assertEqual([row[2] for row in db.execute("PRAGMA index_info(origin_ts)")], ["ts"])
            self.assertEqual(db.execute("SELECT origin_id,attempt_id,device_id,prompt_sha,ts,status,ambiguous "
                                        "FROM origin").fetchone(),
                             ("legacy:old-attempt", "old-attempt", "old-device", "old-digest", 1000.0,
                              "unconfirmed", 0))
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='origin_legacy'").fetchone())
            plan = " ".join(row[3] for row in db.execute("EXPLAIN QUERY PLAN SELECT * FROM origin WHERE ts < ?", (1001,)))
            self.assertIn("origin_ts", plan)
        self.assertEqual(ChatOrigin(path, clock=lambda: 1001.0).count(), 1)

    def test_legacy_status_table_preserves_ts_index(self):
        self.check_migration(True)

    def test_legacy_prestatus_table_preserves_ts_index(self):
        self.check_migration(False)


class CleanupRootTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="r6-cleanup-"))
        self.addCleanup(shutil.rmtree, self.root)

    def test_startup_never_traverses_or_deletes_private_tmp_directories(self):
        stale = self.root / "jarvis-shortcut-stale"
        stale.mkdir()
        (stale / "unsigned.shortcut").write_bytes(b"private")
        real_stat, real_open, real_scandir = os.stat, os.open, os.scandir
        with mock.patch.object(ss.os, "stat", wraps=real_stat) as stat_call, \
             mock.patch.object(ss.os, "open", wraps=real_open) as open_call, \
             mock.patch.object(ss.os, "scandir", wraps=real_scandir) as scandir_call, \
             mock.patch.object(ss.shutil, "rmtree", wraps=shutil.rmtree) as rmtree_call:
            studio = ss.ShortcutStudio(self.root / "store", signer=lambda *_: None)
        for call in (stat_call, open_call):
            self.assertFalse(any(args and str(args[0]) == "/private/tmp"
                                 for args, kwargs in call.call_args_list))
        scandir_call.assert_not_called()
        rmtree_call.assert_not_called()
        self.assertTrue(stale.exists())
        self.assertEqual(studio._cleanup_failures, 0)


if __name__ == "__main__":
    unittest.main()
