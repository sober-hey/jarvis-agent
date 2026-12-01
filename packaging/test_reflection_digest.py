"""Tests for the source_digest -> digest-summary-v1 migration."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import reflection_digest

SCHEMA = """
CREATE TABLE reflections (
    day TEXT PRIMARY KEY, status TEXT NOT NULL, response TEXT, error TEXT,
    created_at TEXT NOT NULL, source_digest TEXT NOT NULL
);
CREATE TABLE lessons (
    lesson_key TEXT PRIMARY KEY, trigger TEXT NOT NULL, action TEXT NOT NULL,
    self_knowledge TEXT NOT NULL, count INTEGER NOT NULL, sources TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def legacy_digest(day: str, events: int = 3, filler: int = 200) -> dict:
    rows = [
        {"id": f"conversation:{n}", "kind": "conversation", "role": "user", "text": "x" * filler}
        for n in range(1, events + 1)
    ]
    return {
        "sha256": hashlib.sha256(f"digest-{day}".encode()).hexdigest(),
        "digest": {
            "date": day,
            "events": rows,
            "conversation": {"count": 1, "sessions": 1, "topics": ["t"], "messages": []},
            "completed_tasks": [],
            "failed_tasks": [],
            "corrected_memories": [],
            "emotions": [],
            "thoughts": [{"id": "thought:1"}],
            "warnings": [],
        },
    }


class MigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "reflection.db"
        with sqlite3.connect(self.db_path) as db:
            db.executescript(SCHEMA)
            self.response = json.dumps({"date": "2026-10-18", "lessons": [{"trigger": "t"}]})
            db.execute(
                "INSERT INTO reflections VALUES(?,?,?,?,?,?)",
                (
                    "2026-10-18",
                    "completed",
                    self.response,
                    None,
                    "2026-10-18T23:30:00+08:00",
                    json.dumps(legacy_digest("2026-10-18", events=4), ensure_ascii=False),
                ),
            )
            db.execute(
                "INSERT INTO reflections VALUES(?,?,?,?,?,?)",
                (
                    "2026-10-26",
                    "invalid",
                    None,
                    "model call failed; no automatic retry",
                    "2026-10-26T23:32:32+08:00",
                    json.dumps(legacy_digest("2026-10-26", events=1), ensure_ascii=False),
                ),
            )
            db.execute(
                "INSERT INTO lessons VALUES(?,?,?,?,?,?,?)",
                ("k1", "trig", "act", "know", 1, '[{"day": "2026-10-18"}]', "2026-10-18T23:30:00+08:00"),
            )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _rows(self) -> dict:
        with sqlite3.connect(self.db_path) as db:
            db.row_factory = sqlite3.Row
            return {
                row["day"]: dict(row)
                for row in db.execute("SELECT * FROM reflections")
            }

    def test_summary_keeps_provenance_and_drops_payload(self) -> None:
        raw = json.dumps(legacy_digest("2026-10-18", events=40, filler=2000), ensure_ascii=False)
        summary = reflection_digest.summarize_source(raw, "2026-10-18")
        self.assertEqual(summary["format"], reflection_digest.SUMMARY_FORMAT)
        self.assertEqual(summary["source_sha256"], hashlib.sha256(raw.encode()).hexdigest())
        self.assertEqual(summary["source_bytes"], len(raw.encode()))
        self.assertEqual(summary["event_count"], 40)
        self.assertEqual(summary["kind_counts"], {"conversation": 40})
        self.assertEqual(summary["counts"]["conversation_events"], 40)
        self.assertEqual(summary["counts"]["thoughts"], 1)
        self.assertEqual(summary["event_ids"]["first"], [f"conversation:{n}" for n in range(1, 21)])
        self.assertEqual(summary["event_ids"]["last"], [f"conversation:{n}" for n in range(21, 41)])
        self.assertEqual(summary["window"]["from"], "2026-10-18T00:00:00+08:00")
        self.assertEqual(summary["window"]["to"], "2026-10-19T00:00:00+08:00")
        self.assertNotIn("digest", summary)
        self.assertEqual(summary["digest_sha256"], legacy_digest("2026-10-18")["sha256"])
        self.assertLess(len(json.dumps(summary, ensure_ascii=False)), len(raw) // 4)

    def test_already_summary_raises(self) -> None:
        raw = json.dumps(legacy_digest("2026-10-18"))
        summary = reflection_digest.summarize_source(raw, "2026-10-18")
        with self.assertRaises(reflection_digest.AlreadyMigrated):
            reflection_digest.summarize_source(json.dumps(summary), "2026-10-18")

    def test_migrate_preserves_response_and_lessons_then_is_idempotent(self) -> None:
        before = self._rows()
        with sqlite3.connect(self.db_path) as db:
            lessons_before = [tuple(r) for r in db.execute("SELECT * FROM lessons ORDER BY lesson_key")]
        report = reflection_digest.migrate_database(self.db_path, backup_dir=self.root / "backup")
        self.assertEqual([row["day"] for row in report["migrated"]], ["2026-10-18", "2026-10-26"])
        self.assertTrue(Path(report["backup"]).is_file())
        self.assertTrue(Path(report["manifest"]).is_file())
        self.assertEqual(report["quick_check"], "ok")
        after = self._rows()
        for day, old in before.items():
            self.assertEqual(after[day]["response"], old["response"])
            self.assertEqual(after[day]["status"], old["status"])
            self.assertEqual(after[day]["error"], old["error"])
            self.assertEqual(after[day]["created_at"], old["created_at"])
            self.assertEqual(json.loads(after[day]["source_digest"])["format"], reflection_digest.SUMMARY_FORMAT)
        with sqlite3.connect(self.db_path) as db:
            lessons_after = [tuple(r) for r in db.execute("SELECT * FROM lessons ORDER BY lesson_key")]
        self.assertEqual(lessons_before, lessons_after)

        again = reflection_digest.migrate_database(self.db_path)
        self.assertEqual(again["migrated"], [])
        self.assertEqual({row["reason"] for row in again["skipped"]}, {"already-summary"})
        self.assertEqual(self._rows(), after)

    def test_dry_run_writes_nothing(self) -> None:
        before = self.db_path.read_bytes()
        report = reflection_digest.migrate_database(self.db_path, dry_run=True, backup_dir=self.root / "backup")
        self.assertEqual(len(report["migrated"]), 2)
        self.assertIsNone(report["backup"])
        self.assertEqual(self.db_path.read_bytes(), before)

    def test_unknown_format_is_skipped_and_left_alone(self) -> None:
        with sqlite3.connect(self.db_path) as db:
            db.execute(
                "INSERT INTO reflections VALUES(?,?,?,?,?,?)",
                ("2026-10-27", "completed", "{}", None, "2026-10-27T23:31:00+08:00", '{"unexpected": 1}'),
            )
        report = reflection_digest.migrate_database(self.db_path)
        self.assertIn({"day": "2026-10-27", "reason": "source_digest has neither digest nor event_ids"}, report["skipped"])
        self.assertEqual(self._rows()["2026-10-27"]["source_digest"], '{"unexpected": 1}')

    def test_migrates_event_ids_only_row(self) -> None:
        payload = json.dumps({"sha256": "a" * 64, "event_ids": [f"conversation:{i}" for i in range(1, 31)]})
        with sqlite3.connect(self.db_path) as db:
            db.execute(
                "INSERT INTO reflections VALUES(?,?,?,?,?,?)",
                ("2026-10-28", "completed", "keep me", None, "2026-10-28T23:31:00+08:00", payload),
            )
        report = reflection_digest.migrate_database(self.db_path)
        self.assertIn("2026-10-28", [row["day"] for row in report["migrated"]])
        after = self._rows()["2026-10-28"]
        self.assertEqual(after["response"], "keep me")
        summary = json.loads(after["source_digest"])
        self.assertEqual(summary["format"], reflection_digest.SUMMARY_FORMAT)
        self.assertEqual(summary["source_sha256"], hashlib.sha256(payload.encode()).hexdigest())
        self.assertEqual(summary["prior_format"], "event-ids-v1")
        self.assertEqual(summary["event_count"], 30)
        self.assertEqual(summary["event_ids"]["first"], [f"conversation:{i}" for i in range(1, 21)])

    def test_preservation_failure_rolls_back(self) -> None:
        before = self._rows()
        with sqlite3.connect(self.db_path) as db:
            lessons_before = [tuple(r) for r in db.execute("SELECT * FROM lessons ORDER BY lesson_key")]
        with patch.object(reflection_digest, "_assert_preserved", side_effect=RuntimeError("injected")):
            with self.assertRaises(RuntimeError):
                reflection_digest.migrate_database(self.db_path)
        self.assertEqual(self._rows(), before)
        with sqlite3.connect(self.db_path) as db:
            self.assertEqual(
                [tuple(r) for r in db.execute("SELECT * FROM lessons ORDER BY lesson_key")], lessons_before
            )

    def test_verify_manifest_detects_a_tampered_summary(self) -> None:
        report = reflection_digest.migrate_database(self.db_path, backup_dir=self.root / "backup")
        good = reflection_digest.verify_manifest(report["backup"], report["manifest"])
        self.assertTrue(good["ok"], good)
        with sqlite3.connect(self.db_path) as db:
            stored = json.loads(
                db.execute("SELECT source_digest FROM reflections WHERE day='2026-10-18'").fetchone()[0]
            )
            stored["source_sha256"] = "0" * 64
            db.execute(
                "UPDATE reflections SET source_digest=? WHERE day='2026-10-18'",
                (json.dumps(stored),),
            )
        bad = reflection_digest.verify_manifest(report["backup"], report["manifest"])
        self.assertFalse(bad["ok"])
        self.assertFalse([row for row in bad["rows"] if row["day"] == "2026-10-18"][0]["ok"])


if __name__ == "__main__":
    unittest.main()
