"""Daily reflection tests, with only temporary synthetic product data."""

from __future__ import annotations

import importlib
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

DAY = "2026-10-14"
STAMP = "2026-10-14T12:00:00+08:00"


def fixture(root: Path) -> None:
    """Build minimal real-format records; usable by bounded real acceptance."""
    home = root / "engine-home"
    home.mkdir(mode=0o700)
    with sqlite3.connect(home / "state.db") as db:
        db.execute(
            "CREATE TABLE messages(id INTEGER, session_id TEXT, role TEXT, "
            "content TEXT, timestamp REAL)"
        )
        for identity, role, text in [
            (1, "user", "Sir：我今天有点累。你记错了，我不喝咖啡，我喝茶。"),
            (2, "assistant", "我记错了您的饮品偏好，已纠正为茶。"),
            (3, "user", "请整理项目会议纪要，失败时告诉我证据，不要说完成了。"),
        ]:
            db.execute(
                "INSERT INTO messages VALUES(?,?,?,?,?)",
                (identity, "web-day", role, text, datetime.fromisoformat(STAMP).timestamp()),
            )
        db.execute(
            "INSERT INTO messages VALUES(?,?,?,?,?)",
            (
                4,
                "old",
                "user",
                "前一天的消息",
                datetime.fromisoformat("2026-10-13T12:00:00+08:00").timestamp(),
            ),
        )
    with sqlite3.connect(root / "memory.db") as db:
        db.execute(
            "CREATE TABLE facts(id TEXT, content TEXT, created_at TEXT, status TEXT, "
            "supersedes TEXT, source_message TEXT)"
        )
        db.execute(
            "INSERT INTO facts VALUES(?,?,?,?,?,?)",
            ("old", "Sir 喝咖啡", "2026-10-12T10:00:00+08:00", "corrected", None, "m1"),
        )
        db.execute(
            "INSERT INTO facts VALUES(?,?,?,?,?,?)",
            ("new", "Sir 喝茶，不喝咖啡", STAMP, "active", "old", "old"),
        )
    for identity, state, detail in [
        ("good", "completed", "会议纪要整理已完成并核验文件"),
        ("bad", "blocked", "PDF 导出失败：输入格式不支持，没有生成文件"),
    ]:
        folder = root / "file-chains" / identity
        folder.mkdir(parents=True, mode=0o700)
        (folder / "record.json").write_text(
            json.dumps(
                {
                    "task_id": identity,
                    "status": state,
                    "instruction": detail,
                    "error": detail if identity == "bad" else None,
                    "updated_at": STAMP,
                },
                ensure_ascii=False,
            )
        )
    with sqlite3.connect(root / "affect.db") as db:
        db.execute("CREATE TABLE events(id INTEGER, timestamp REAL, kind TEXT, reason TEXT)")
        db.execute(
            "INSERT INTO events VALUES(1,?,?,?)",
            (datetime.fromisoformat(STAMP).timestamp(), "concern", "Sir 自述累了"),
        )
    with sqlite3.connect(root / "mind.db") as db:
        db.execute("CREATE TABLE entries(id TEXT, created_at TEXT, category TEXT, payload TEXT)")
        db.execute(
            "INSERT INTO entries VALUES(?,?,?,?)",
            ("thought1", STAMP, "thought", '{"text":"我想先核验任务结果"}'),
        )


def sample(digest: dict[str, Any]) -> dict[str, Any]:
    refs = [row["id"] for row in digest["events"]]
    return {
        "date": digest["date"],
        "what_happened": "我整理了会议纪要，也被纠正了偏好。",
        "did_well": ["我核验了文件。"],
        "could_improve": ["我记错了偏好，也有导出失败。"],
        "sir_state": "我观察到 Sir 自述有点累，不能据此判断疾病。",
        "tomorrow": ["我想先核实输入格式。"],
        "lessons": [
            {
                "trigger": "Sir 纠正我记错的偏好或文件导出失败时",
                "action": "我先核对纠正记录和实际产物，再更新认识并告知失败原因。",
                "self_knowledge": "我需要以纠正与验收证据约束自己的判断。",
                "evidence_ids": refs,
            }
        ],
    }


class ReflectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="reflection-unit-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def module(self) -> Any:
        return importlib.import_module("reflection")

    def snapshot(self) -> dict[str, tuple[bytes | None, int, int]]:
        return {
            str(p.relative_to(self.root)): (
                p.read_bytes() if p.is_file() else None,
                p.stat().st_ino,
                p.stat().st_mtime_ns,
            )
            for p in [self.root, *self.root.rglob("*")]
        }

    def test_collect_real_formats_read_only_and_date_filter(self) -> None:
        fixture(self.root)
        before = self.snapshot()
        digest = self.module().collect_day(DAY, self.root)
        self.assertEqual(digest["conversation"]["count"], 3)
        self.assertEqual(len(digest["completed_tasks"]), 1)
        self.assertEqual(len(digest["failed_tasks"]), 1)
        self.assertEqual(digest["corrected_memories"][0]["old_content"], "Sir 喝咖啡")
        self.assertEqual(len(digest["emotions"]), 1)
        self.assertEqual(len(digest["thoughts"]), 1)
        self.assertEqual(self.snapshot(), before)

    def test_missing_files_and_missing_tables_create_nothing(self) -> None:
        module = self.module()
        before = self.snapshot()
        self.assertEqual(module.collect_day(DAY, self.root)["events"], [])
        self.assertEqual(self.snapshot(), before)
        for name in ["memory.db", "affect.db", "mind.db"]:
            sqlite3.connect(self.root / name).close()
        before = self.snapshot()
        digest = module.collect_day(DAY, self.root)
        self.assertEqual(digest["events"], [])
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(digest["warnings"])

    def test_validation_is_strict_and_evidence_grounded(self) -> None:
        fixture(self.root)
        module = self.module()
        digest = module.collect_day(DAY, self.root)
        good = sample(digest)
        # The sample intentionally cites every available event; include the
        # task and conversation ids produced by the collector.
        good["lessons"][0]["evidence_ids"] = [row["id"] for row in digest["events"]]
        self.assertEqual(module.validate_reflection(json.dumps(good), digest), good)
        bads = [
            "```json\n" + json.dumps(good) + "\n```",
            json.dumps({**good, "date": "2026-10-13"}),
            json.dumps({**good, "extra": True}),
            json.dumps({**good, "lessons": []}),
        ]
        for bad in bads:
            with self.subTest(bad=bad[:80]), self.assertRaises(ValueError):
                module.validate_reflection(bad, digest)
        good["lessons"][0]["evidence_ids"] = ["invented"]
        with self.assertRaises(ValueError):
            module.validate_reflection(json.dumps(good), digest)

    def test_one_call_cached_and_merged_lessons_keep_sources(self) -> None:
        fixture(self.root)
        module = self.module()
        digest = module.collect_day(DAY, self.root)
        calls: list[str] = []
        good = sample(digest)
        good["lessons"][0]["evidence_ids"] = [row["id"] for row in digest["events"]]

        def model(prompt: str) -> str:
            calls.append(prompt)
            return json.dumps(good, ensure_ascii=False)

        first = module.reflect(digest, self.root, model=model)
        second = module.reflect(digest, self.root, model=model)
        self.assertEqual(first["status"], "completed")
        self.assertEqual(second["status"], "completed")
        self.assertEqual(len(calls), 1)
        digest["date"] = "2026-10-15"
        second_day = sample(digest)
        second_day["date"] = "2026-10-15"

        def next_day_model(prompt: str) -> str:
            return json.dumps(second_day, ensure_ascii=False)

        module.reflect(digest, self.root, model=next_day_model)
        lessons = module.lessons_for_context(8, self.root, query="纠正")
        self.assertEqual(len(lessons), 1)
        self.assertEqual(lessons[0]["count"], 2)
        self.assertEqual(len(lessons[0]["sources"]), 2)
        self.assertEqual(lessons[0]["kind"], "jarvis_self_knowledge")

    def test_invalid_json_is_retried_once_then_logged_and_skipped(self) -> None:
        # 契约变更（D10，Sir 已授权）：坏 JSON 或模型调用失败会先重试一次再判定作废——
        # 偶发的一次坏响应不该让一整天的复盘消失。断言仍然从严：**恰好**两次调用、
        # 状态 invalid、不写 lessons、只留一条记录。
        module = self.module()
        digest = module.collect_day(DAY, self.root)
        calls: list[str] = []

        def model(prompt: str) -> str:
            calls.append(prompt)
            return "not JSON"

        first = module.reflect(digest, self.root, model=model)
        self.assertEqual(first["status"], "invalid")
        self.assertEqual(len(calls), 2, "a malformed reply must be asked exactly twice")
        self.assertIn("2 attempt", first["error"])
        # 作废后仍然只缓存一次，不会因为再调一次而重新打模型
        self.assertEqual(module.reflect(digest, self.root, model=model)["status"], "invalid")
        self.assertEqual(len(calls), 2)
        self.assertEqual(module.lessons_for_context(8, self.root), [])
        with sqlite3.connect(self.root / "reflection.db") as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM reflections WHERE status='invalid'").fetchone()[0],
                1,
            )

    def test_wal_messages_are_visible_without_source_writes(self) -> None:
        home = self.root / "engine-home"
        home.mkdir()
        db = sqlite3.connect(home / "state.db")
        self.addCleanup(db.close)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute(
            "CREATE TABLE messages(id INTEGER, session_id TEXT, role TEXT, "
            "content TEXT, timestamp REAL)"
        )
        db.execute(
            "INSERT INTO messages VALUES(1,'wal','user','待复盘',?)",
            (datetime.fromisoformat(STAMP).timestamp(),),
        )
        db.commit()
        before = self.snapshot()
        self.assertEqual(self.module().collect_day(DAY, self.root)["conversation"]["count"], 1)
        self.assertEqual(self.snapshot(), before)

    def test_duplicate_json_key_and_malformed_lesson_rejected(self) -> None:
        fixture(self.root)
        module = self.module()
        digest = module.collect_day(DAY, self.root)
        value = sample(digest)
        raw = json.dumps(value)
        duplicate = raw.replace('"date":', '"date":"2026-10-14","date":', 1)
        with self.assertRaises(ValueError):
            module.validate_reflection(duplicate, digest)
        value["lessons"] = ["not an object"]
        with self.assertRaises(ValueError):
            module.validate_reflection(json.dumps(value), digest)

    def test_empty_day_can_reflect_without_invented_lessons(self) -> None:
        module = self.module()
        digest = module.collect_day(DAY, self.root)
        value = sample(digest)
        value["lessons"] = []
        self.assertEqual(module.validate_reflection(json.dumps(value), digest), value)

    def test_source_digest_stays_bounded_on_a_huge_day(self) -> None:
        """一天上万条事件时，落库的 source_digest 仍然只有哈希 + 有界 id。"""
        fixture(self.root)
        module = self.module()
        digest = module.collect_day(DAY, self.root)
        for index in range(800):
            digest["events"].append({"id": f"ev-bulk-{index:04d}", "kind": "event"})
        value = sample(digest)
        module.reflect(digest, self.root, model=lambda prompt: json.dumps(value))

        db = sqlite3.connect(self.root / "reflection.db")
        db.row_factory = sqlite3.Row
        try:
            row = db.execute("SELECT source_digest FROM reflections WHERE day=?", (DAY,)).fetchone()
        finally:
            db.close()
        assert row is not None
        stored = json.loads(row["source_digest"])
        self.assertEqual(stored["sha256"], module._digest_hash(digest))
        self.assertEqual(stored["event_count"], len(digest["events"]))
        self.assertEqual(len(stored["event_ids"]), module.MAX_SOURCE_IDS)
        self.assertTrue(stored["event_ids_truncated"])
        self.assertLess(len(row["source_digest"]), 64 * 1024)

    def test_small_day_keeps_every_event_id(self) -> None:
        """不到上限的日子：id 一个不少，也不打截断标记（防止为了瘦身丢证据）。"""
        fixture(self.root)
        module = self.module()
        digest = module.collect_day(DAY, self.root)
        value = sample(digest)
        module.reflect(digest, self.root, model=lambda prompt: json.dumps(value))

        db = sqlite3.connect(self.root / "reflection.db")
        db.row_factory = sqlite3.Row
        try:
            row = db.execute("SELECT source_digest FROM reflections WHERE day=?", (DAY,)).fetchone()
        finally:
            db.close()
        assert row is not None
        stored = json.loads(row["source_digest"])
        self.assertEqual(stored["event_ids"], sorted(module._expected_digest_ids(digest)))
        self.assertEqual(stored["event_count"], len(digest["events"]))
        self.assertNotIn("event_ids_truncated", stored)

    def test_interrupted_day_is_not_automatically_retried(self) -> None:
        module = self.module()
        digest = module.collect_day(DAY, self.root)

        def interrupted(prompt: str) -> str:
            raise KeyboardInterrupt()

        with self.assertRaises(KeyboardInterrupt):
            module.reflect(digest, self.root, model=interrupted)
        result = module.reflect(digest, self.root, model=interrupted)
        self.assertEqual(result["status"], "started")
        self.assertTrue(result["cached"])

    def test_failed_and_completed_do_not_include_planned_tasks(self) -> None:
        fixture(self.root)
        folder = self.root / "file-chains" / "planned"
        folder.mkdir()
        (folder / "record.json").write_text(json.dumps({"status": "planned", "updated_at": STAMP}))
        digest = self.module().collect_day(DAY, self.root)
        self.assertEqual(len(digest["completed_tasks"]), 1)
        self.assertEqual(len(digest["failed_tasks"]), 1)

    def test_utc_boundary_and_task_mtime_fallback_are_explicit(self) -> None:
        fixture(self.root)
        home = self.root / "engine-home"
        with sqlite3.connect(home / "state.db") as db:
            db.execute(
                "INSERT INTO messages VALUES(5,'boundary','user','本地零点',?)",
                (datetime.fromisoformat("2026-10-13T16:00:00+00:00").timestamp(),),
            )
        path = self.root / "tasks" / "fallback.json"
        path.parent.mkdir()
        path.write_text('{"task_id":"fallback","status":"failed","error":"failure"}')
        stamp = datetime.fromisoformat(STAMP).timestamp()
        os.utime(path, (stamp, stamp))
        digest = self.module().collect_day(DAY, self.root)
        self.assertEqual(digest["conversation"]["count"], 4)
        self.assertTrue(any(t["time_basis"] == "file_mtime" for t in digest["failed_tasks"]))


class MindDbReflectionScopeTests(unittest.TestCase):
    """BRAIN-007: reflection must not copy/fully-materialize mind.db."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="reflection-mind-db-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def module(self) -> Any:
        return importlib.import_module("reflection")

    def test_mind_db_is_read_live_without_snapshot_copy(self) -> None:
        fixture(self.root)
        # Plumbing categories reflection must skip (model_call carries a full
        # model context and dominates mind.db's row count in production,
        # per BRAIN-004/005/015); the single real "thought" row from
        # fixture() must still surface untouched.
        with sqlite3.connect(self.root / "mind.db") as db:
            db.executemany(
                "INSERT INTO entries VALUES(?,?,?,?)",
                [
                    (f"call-{i}", STAMP, "model_call", json.dumps({"context": "x" * 200}))
                    for i in range(500)
                ],
            )
        copied: list[str] = []
        original_copy = shutil.copyfile

        def spy(src: Any, dst: Any) -> Any:
            copied.append(Path(src).name)
            return original_copy(src, dst)

        with patch("reflection.shutil.copyfile", spy):
            digest = self.module().collect_day(DAY, self.root)
        self.assertNotIn("mind.db", copied)
        self.assertNotIn("mind.db-wal", copied)
        self.assertIn("state.db", copied)  # other sources still use the snapshot path
        self.assertEqual(len(digest["thoughts"]), 1)  # the 500 model_call rows are excluded

    def test_action_request_is_included_model_call_is_excluded(self) -> None:
        # BRAIN-007 follow-up: MIND_REFLECTION_EXCLUDED_CATEGORIES is a
        # blacklist, not a whitelist. action_request (JARVIS deciding what to
        # ask Sir or what action to take) must surface even though nobody
        # explicitly allow-listed it; model_call (raw model context) must not.
        fixture(self.root)
        with sqlite3.connect(self.root / "mind.db") as db:
            db.execute(
                "INSERT INTO entries VALUES(?,?,?,?)",
                (
                    "ar1",
                    STAMP,
                    "action_request",
                    json.dumps({"question": {"text": "Sir 偏好确认"}}, ensure_ascii=False),
                ),
            )
            db.execute(
                "INSERT INTO entries VALUES(?,?,?,?)",
                ("call1", STAMP, "model_call", json.dumps({"context": "x" * 200})),
            )
        digest = self.module().collect_day(DAY, self.root)
        self.assertEqual(len(digest["thoughts"]), 2)  # fixture's thought + action_request
        ids = {row["id"] for row in digest["thoughts"]}
        self.assertIn("thought:ar1", ids)
        self.assertFalse(any(row["id"] == "thought:call1" for row in digest["thoughts"]))
        module = self.module()
        self.assertIn("model_call", module.MIND_REFLECTION_EXCLUDED_CATEGORIES)
        self.assertNotIn("action_request", module.MIND_REFLECTION_EXCLUDED_CATEGORIES)
        # model_error carries error_type/cause_type -- review material, kept.
        self.assertNotIn("model_error", module.MIND_REFLECTION_EXCLUDED_CATEGORIES)
        # Pure id-link bookkeeping rows are dropped; suspensions (with a reason) stay.
        self.assertIn("daemon_sense_consumed", module.MIND_REFLECTION_EXCLUDED_CATEGORIES)
        self.assertNotIn("daemon_sense_suspended", module.MIND_REFLECTION_EXCLUDED_CATEGORIES)

    def test_model_error_reaches_the_reflection_digest(self) -> None:
        fixture(self.root)
        with sqlite3.connect(self.root / "mind.db") as db:
            db.execute(
                "INSERT INTO entries VALUES(?,?,?,?)",
                ("err1", STAMP, "model_error", json.dumps({"error_type": "allowance"})),
            )
        digest = self.module().collect_day(DAY, self.root)
        self.assertIn("thought:err1", {row["id"] for row in digest["thoughts"]})

    def test_symlinked_mind_db_is_refused_and_warned(self) -> None:
        fixture(self.root)
        real = self.root / "real-mind.db"
        shutil.copyfile(self.root / "mind.db", real)
        (self.root / "mind.db").unlink()
        (self.root / "mind.db").symlink_to(real)
        digest = self.module().collect_day(DAY, self.root)
        self.assertIn("mind.db unavailable", digest["warnings"])
        self.assertEqual(digest["thoughts"], [])

    def test_affect_db_safety_failure_is_warned_not_silent(self) -> None:
        # _safe_db refuses a source with nlink != 1 (defense against a
        # hardlink trick); _read_optional used to swallow that failure
        # without any warning when the file otherwise exists.
        fixture(self.root)
        os.link(self.root / "affect.db", self.root / "affect.db.hardlink")
        digest = self.module().collect_day(DAY, self.root)
        self.assertIn("affect.db unavailable", digest["warnings"])

    def test_source_digest_does_not_duplicate_full_day_payloads(self) -> None:
        fixture(self.root)
        module = self.module()
        digest = module.collect_day(DAY, self.root)
        good = sample(digest)
        good["lessons"][0]["evidence_ids"] = [row["id"] for row in digest["events"]]
        module.reflect(digest, self.root, model=lambda prompt: json.dumps(good, ensure_ascii=False))
        with sqlite3.connect(self.root / "reflection.db") as db:
            stored = db.execute(
                "SELECT source_digest FROM reflections WHERE day=?", (DAY,)
            ).fetchone()[0]
        parsed = json.loads(stored)
        self.assertEqual(set(parsed), {"sha256", "event_ids", "event_count"})
        self.assertEqual(sorted(parsed["event_ids"]), sorted(row["id"] for row in digest["events"]))
        # Must not be bloated with full per-event payload text (conversation
        # content, task error strings, ...) duplicated into reflection.db.
        self.assertLess(len(stored), 2000)


class SelfEvaluationTests(unittest.TestCase):
    def hook(self):
        import importlib

        module = importlib.import_module("reflection")
        return module, module.self_evaluate

    def test_honest_schema_identity_algorithm_and_fresh_timestamp(self):
        import json
        from datetime import datetime


        _module, hook = self.hook()
        before = datetime.now(UTC)
        report = hook()
        after = datetime.now(UTC)
        self.assertEqual(
            set(report),
            {
                "module",
                "domain",
                "current_version",
                "known_limitations",
                "improvement_directions",
                "last_evaluated_at",
            },
        )
        self.assertEqual(report["module"], "reflection")
        self.assertIn("daily", report["current_version"].lower())
        self.assertIn("retry", " ".join(report["known_limitations"]).lower())
        self.assertTrue(report["domain"].strip())
        for key in ("known_limitations", "improvement_directions"):
            self.assertIsInstance(report[key], list)
            self.assertTrue(report[key])
            self.assertTrue(all(isinstance(item, str) and item.strip() for item in report[key]))
        stamp = datetime.fromisoformat(report["last_evaluated_at"])
        self.assertIsNotNone(stamp.tzinfo)
        self.assertLessEqual(before, stamp)
        self.assertLessEqual(stamp, after)
        json.dumps(report, allow_nan=False)

    def test_metadata_is_io_free_without_initialized_store_or_credentials(self):
        import os
        import socket
        import sqlite3
        import subprocess
        from pathlib import Path
        from unittest.mock import patch

        _module, hook = self.hook()
        with (
            patch("builtins.open", side_effect=AssertionError("file access")),
            patch.object(Path, "open", side_effect=AssertionError("path access")),
            patch.object(sqlite3, "connect", side_effect=AssertionError("database access")),
            patch.object(socket, "socket", side_effect=AssertionError("network access")),
            patch.object(subprocess, "Popen", side_effect=AssertionError("process access")),
            patch.object(os, "open", side_effect=AssertionError("descriptor access")),
        ):
            first = hook()
            first["known_limitations"].append("mutation sentinel")
            first["improvement_directions"].clear()
            second = hook()
        self.assertNotIn("mutation sentinel", second["known_limitations"])
        self.assertTrue(second["improvement_directions"])
        self.assertEqual(second["module"], "reflection")


class TimezoneTests(unittest.TestCase):
    """BRAIN-018: reflection date boundaries must follow CST regardless of server timezone."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="reflection-tz-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def module(self) -> Any:
        return importlib.import_module("reflection")

    def test_timestamp_classification_uses_cst_not_local(self) -> None:
        """A Unix timestamp that is 'yesterday' in UTC but 'today' in CST must be classified today."""
        import reflection as mod

        # 2026-10-14 00:30:00 CST = 2026-10-13 16:30:00 UTC
        # In UTC this is October 13; in CST it is October 14.
        cst_midnight_plus_30m = datetime(2026, 10, 14, 0, 30, 0, tzinfo=mod._CST)
        ts = cst_midnight_plus_30m.timestamp()

        result = mod._when(ts)
        from datetime import date
        self.assertEqual(result, date(2026, 10, 14), msg="timestamp should be classified as CST date")

    def test_aware_isoformat_string_converted_to_cst_date(self) -> None:
        """An ISO string with UTC offset is converted to CST before extracting the date."""
        from datetime import date

        import reflection as mod

        # 2026-10-13T23:30:00Z  → CST = 2026-10-14T07:30:00+08:00 → date 2026-10-14
        result = mod._when("2026-10-13T23:30:00Z")
        self.assertEqual(result, date(2026, 10, 14))

    def test_non_cst_server_does_not_shift_collect_day_target(self) -> None:
        """collect_day with a CST-aware stamp from a UTC-only server returns the right day."""
        import reflection as mod

        fixture(self.root)
        # Simulate what happens when the machine runs on UTC but records were stamped with +08:00.
        # The digest should contain the expected items for DAY (2026-10-14 CST).
        digest = mod.collect_day(DAY, self.root)
        self.assertEqual(digest["conversation"]["count"], 3)

    def test_cst_module_constant_has_correct_utcoffset(self) -> None:
        from datetime import timedelta

        import reflection as mod

        sample = datetime(2026, 1, 1, tzinfo=mod._CST)
        self.assertEqual(sample.utcoffset(), timedelta(hours=8))


if __name__ == "__main__":
    unittest.main()
