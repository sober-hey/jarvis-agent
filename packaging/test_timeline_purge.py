"""Purge-script tests: only the listed acceptance turns, never Sir's own words.

The script under test lives in ``scripts/`` (not importable as a package
module), so it is loaded by path. Every case uses a throwaway data root: no test
touches a real transcript.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "timeline_purge_selftests.py"
_spec = importlib.util.spec_from_file_location("timeline_purge_selftests", SCRIPT)
assert _spec is not None and _spec.loader is not None
purge = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = purge  # dataclasses resolves cls.__module__ through sys.modules
_spec.loader.exec_module(purge)

CST = timezone(timedelta(hours=8))
SIR_TEXTS = (
    "你给我发送了两条邮件，第一封是报告，第二封是提醒，内容我都看了。",
    "第一封信内容是运转台的巡检结果，没有异常。",
    "好，看一下现在我的个人运转台的地址什么。",
)
TESTS = (
    "网页新界面验收，回一句短话",
    "统一入口验收，回一句短话",
    "收尾自检，回一句短话",
    "（Hermes 部署后验收）回一句短话",
)
LOOKALIKE = "收尾自检，回一句短话。"  # one extra 全角句号: not in the list


def _at(hour: int, minute: int) -> float:
    return datetime(2026, 10, 28, hour, minute, tzinfo=CST).timestamp()


class PurgeScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = Path(tempfile.mkdtemp(prefix="jarvis-purge-")).resolve()
        self.folder.chmod(0o700)
        self.root = self.folder / "loop-data"
        (self.root / "engine-home").mkdir(parents=True)
        self.database = self.root / "engine-home" / "state.db"
        self.kept_ids: list[int] = []
        self.test_ids: list[int] = []
        self._build()

    def tearDown(self) -> None:
        import shutil

        shutil.rmtree(self.folder)

    def _build(self) -> None:
        db = sqlite3.connect(self.database)
        db.executescript(
            """
            CREATE TABLE sessions(id TEXT PRIMARY KEY, source TEXT NOT NULL,
                                  started_at REAL NOT NULL, message_count INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE messages(id INTEGER PRIMARY KEY AUTOINCREMENT,
                                  session_id TEXT NOT NULL REFERENCES sessions(id),
                                  role TEXT NOT NULL, content TEXT, timestamp REAL NOT NULL,
                                  display_metadata TEXT);
            """
        )
        db.execute("INSERT INTO sessions VALUES('jarvis-timeline-x','jarvis-text-chat',?,0)", (_at(9, 0),))
        db.execute("INSERT INTO sessions VALUES('selftest-abc','jarvis-text-chat',?,0)", (_at(11, 4),))
        timeline = "jarvis-timeline-x"

        def add(session: str, role: str, content: str, moment: float) -> int:
            cursor = db.execute(
                "INSERT INTO messages(session_id,role,content,timestamp) VALUES(?,?,?,?)",
                (session, role, content, moment),
            )
            db.execute("UPDATE sessions SET message_count=message_count+1 WHERE id=?", (session,))
            assert cursor.lastrowid is not None
            return int(cursor.lastrowid)

        # Sir's three real messages, inside the purge window, each with a reply.
        for text, moment in (
            (SIR_TEXTS[0], _at(11, 10)),
            (SIR_TEXTS[1], _at(12, 5)),
            (SIR_TEXTS[2], _at(13, 0)),
        ):
            self.kept_ids.append(add(timeline, "user", text, moment))
            self.kept_ids.append(add(timeline, "assistant", "收到，Sir。", moment + 5))
        # Acceptance turns, two in Sir's timeline and two in a selftest session.
        for text, moment, session in (
            (TESTS[0], _at(11, 6), timeline),
            (TESTS[1], _at(11, 20), timeline),
            (TESTS[2], _at(12, 30), timeline),
            (TESTS[3], _at(12, 40), timeline),
        ):
            self.test_ids.append(add(session, "user", text, moment))
            self.test_ids.append(add(session, "assistant", "这是验收回复。", moment + 4))
        # Lookalike inside the window, and one exact prompt outside it: kept.
        self.kept_ids.append(add(timeline, "user", LOOKALIKE, _at(12, 10)))
        self.kept_ids.append(add(timeline, "assistant", "这是验收回复。", _at(12, 11)))
        self.kept_ids.append(add(timeline, "user", "安全更新后自检，回一句短话", _at(10, 30)))
        self.kept_ids.append(add(timeline, "assistant", "这是验收回复。", _at(10, 31)))
        db.commit()
        db.close()

        (self.root / "timeline.json").write_text(
            json.dumps({"version": 1, "session_id": "jarvis-timeline-x"}), encoding="utf-8"
        )
        memory = sqlite3.connect(self.root / "memory.db")
        memory.executescript(
            """
            CREATE TABLE facts(id TEXT PRIMARY KEY, content TEXT NOT NULL,
                               source_session TEXT NOT NULL, source_message TEXT NOT NULL);
            CREATE TABLE boundaries(session TEXT PRIMARY KEY, revision INTEGER NOT NULL,
                                    cutoff INTEGER NOT NULL);
            """
        )
        # 12 rows in the public timeline; the boundary sits after Sir's 2nd reply.
        memory.execute("INSERT INTO boundaries VALUES('jarvis-timeline-x',3,10)")
        memory.execute(
            "INSERT INTO facts VALUES('f1','Sir 的运转台在 8899','jarvis-timeline-x',?)",
            (str(self.test_ids[0]),),
        )
        memory.commit()
        memory.close()

    def _rows(self) -> set[int]:
        db = sqlite3.connect(f"file:{self.database}?mode=ro", uri=True)
        try:
            return {int(row[0]) for row in db.execute("SELECT id FROM messages")}
        finally:
            db.close()

    def _contents(self) -> list[str]:
        db = sqlite3.connect(f"file:{self.database}?mode=ro", uri=True)
        try:
            return [str(row[0]) for row in db.execute("SELECT content FROM messages ORDER BY id")]
        finally:
            db.close()

    def test_matcher_is_exact_and_prefix_only(self) -> None:
        for text in TESTS:
            self.assertTrue(purge.is_selftest_prompt(text), text)
        for text in SIR_TEXTS:
            self.assertFalse(purge.is_selftest_prompt(text), text)
        self.assertFalse(purge.is_selftest_prompt(LOOKALIKE))
        self.assertFalse(purge.is_selftest_prompt("第一封信内容是……"))

    def test_dry_run_lists_the_turns_and_changes_nothing(self) -> None:
        before = hashlib.sha256(self.database.read_bytes()).hexdigest()
        rows = self._rows()
        report = purge.run(self.root, apply=False)
        self.assertEqual(report["mode"], "dry-run")
        self.assertEqual(report["matched_turns"], len(TESTS))
        self.assertEqual(report["matched_rows"], len(self.test_ids))
        self.assertEqual({turn["user_id"] for turn in report["turns"]},
                         set(self.test_ids[0::2]))
        self.assertEqual(hashlib.sha256(self.database.read_bytes()).hexdigest(), before)
        self.assertEqual(self._rows(), rows)
        self.assertEqual(report["derived"]["memory_facts_sourced_from_turns"], 1)

    def test_apply_deletes_only_the_listed_turns_and_keeps_sir_words(self) -> None:
        archive = self.folder / "archive"
        report = purge.run(self.root, apply=True, archive_dir=archive)
        self.assertEqual(report["deleted_rows"], len(self.test_ids))
        self.assertEqual(self._rows(), set(self.kept_ids))
        surviving = self._contents()
        for text in SIR_TEXTS:
            self.assertIn(text, surviving)
        self.assertIn(LOOKALIKE, surviving)
        for text in TESTS:
            self.assertNotIn(text, surviving)

        folders = list(archive.glob("timeline-purge-*"))
        self.assertEqual(len(folders), 1)
        manifest = json.loads((folders[0] / "manifest.json").read_text(encoding="utf-8"))
        self.assertTrue(manifest["files"])
        for item in manifest["files"]:
            copy = folders[0] / item["name"]
            self.assertEqual(hashlib.sha256(copy.read_bytes()).hexdigest(), item["sha256"])
        self.assertEqual(manifest["planned_turns"][0]["content"], TESTS[0])

    def test_boundary_cutoff_shifts_past_the_removed_rows(self) -> None:
        purge.run(self.root, apply=True, archive_dir=self.folder / "archive")
        memory = sqlite3.connect(f"file:{self.root / 'memory.db'}?mode=ro", uri=True)
        try:
            cutoff = memory.execute(
                "SELECT cutoff FROM boundaries WHERE session='jarvis-timeline-x'"
            ).fetchone()[0]
        finally:
            memory.close()
        # The public timeline had 17 rows and the cutoff sat at 10; four deleted
        # rows (two user prompts plus their replies) were before it, so the
        # remaining prefix keeps its meaning only at 10 - 4 = 6.
        self.assertEqual(cutoff, 6)

    def test_second_dry_run_finds_nothing_left(self) -> None:
        purge.run(self.root, apply=True, archive_dir=self.folder / "archive")
        self.assertEqual(purge.run(self.root, apply=False)["matched_turns"], 0)


if __name__ == "__main__":
    unittest.main()
