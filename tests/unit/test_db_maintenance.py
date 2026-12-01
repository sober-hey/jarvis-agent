"""scripts/db_maintenance.py 的正控/负控测试。

每个用例都在临时目录里自建最小库，不接触 /var/lib/jarvis。
"""

from __future__ import annotations

import gzip
import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "db_maintenance", REPO / "scripts" / "db_maintenance.py"
)
dbm = importlib.util.module_from_spec(SPEC)
sys.modules["db_maintenance"] = dbm
SPEC.loader.exec_module(dbm)

NOW = 1_790_000_000.0
DAY = 86400.0
OLD = "2020-01-01T00:00:00+00:00"


def _mind_schema(db: sqlite3.Connection) -> None:
    db.executescript(
        """
        CREATE TABLE entries (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
            category TEXT NOT NULL, created_at TEXT NOT NULL,
            source TEXT NOT NULL, payload TEXT NOT NULL, refs TEXT NOT NULL
        );
        CREATE TRIGGER no_update BEFORE UPDATE ON entries
            BEGIN SELECT RAISE(ABORT,'append only'); END;
        CREATE TRIGGER no_delete BEFORE DELETE ON entries
            BEGIN SELECT RAISE(ABORT,'append only'); END;
        CREATE TABLE belief_versions (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, belief_id TEXT NOT NULL,
            revision INTEGER NOT NULL, subject TEXT NOT NULL, attribute TEXT NOT NULL,
            value TEXT NOT NULL, source TEXT NOT NULL, obtained_at TEXT NOT NULL,
            confidence REAL NOT NULL, last_verified TEXT NOT NULL,
            importance REAL NOT NULL, memory_id TEXT, refs TEXT NOT NULL
        );
        """
    )


def _add(
    db: sqlite3.Connection, id_: str, category: str, payload: dict, created_at: str = OLD
) -> None:
    db.execute(
        "INSERT INTO entries(id,category,created_at,source,payload,refs) VALUES(?,?,?,?,?,?)",
        (id_, category, created_at, "test", json.dumps(payload), "[]"),
    )


def _mind_fixture(path: Path) -> dict[str, int]:
    db = sqlite3.connect(path)
    try:
        _mind_schema(db)
        # 已结算感知：两种事件 + 各自凭证
        _add(db, "sense-a", "event", {"kind": "time", "data": {"daemon_event_id": "a"}})
        _add(db, "sense-b", "event", {"kind": "file_result", "data": {"daemon_event_id": "b"}})
        _add(db, "rcpt-a", "daemon_sense_merged", {"event_id": "sense-a", "summary_id": "s1"})
        _add(db, "rcpt-b", "daemon_sense_consumed", {"event_id": "sense-b"})
        # 未结算感知（旧的也不行：必须有凭证才动）
        _add(db, "sense-pending", "event", {"kind": "time", "data": {"daemon_event_id": "c"}})
        # 新的已结算感知（不到 14 天）
        fresh = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(NOW - DAY))
        _add(db, "sense-new", "event", {"kind": "time", "data": {"daemon_event_id": "d"}}, fresh)
        _add(db, "rcpt-new", "daemon_sense_merged", {"event_id": "sense-new"}, fresh)
        # 内部轮次事件（生产形状：kind=time + 顶层 round）
        for i in range(5):
            _add(db, f"round-{i}", "event", {"kind": "time", "round": i, "phase": "think"})
        # 受保护内容：Sir 的话 + 信念溯源（都不允许删）
        _add(db, "owner-1", "conversation", {"kind": "conversation", "data": {"text": "记住这句"}})
        _add(db, "belief-1", "belief_origin", {"belief_id": "b1", "origin_id": "o1"})
        db.commit()
        counts = {
            "entries": db.execute("SELECT count(*) FROM entries").fetchone()[0],
        }
    finally:
        db.close()
    return counts


def _daemon_fixture(path: Path) -> None:
    db = sqlite3.connect(path)
    try:
        db.executescript(
            """
            CREATE TABLE log(id INTEGER PRIMARY KEY, timestamp REAL, message TEXT);
            CREATE TABLE budget(id INTEGER PRIMARY KEY, dispatched_at REAL, day TEXT);
            CREATE TABLE cognitive_rounds(id INTEGER PRIMARY KEY, timestamp REAL);
            CREATE TABLE inbox(id INTEGER PRIMARY KEY, delivered INTEGER, payload TEXT);
            CREATE TABLE backfill_seen(id TEXT PRIMARY KEY);
            CREATE TABLE once_keys(key TEXT PRIMARY KEY);
            CREATE TABLE summary_groups(signature TEXT PRIMARY KEY, groups_json TEXT);
            """
        )
        old = NOW - 90 * DAY
        for _ in range(30):
            db.execute("INSERT INTO log(timestamp,message) VALUES(?,?)", (old, "old"))
            db.execute("INSERT INTO budget(dispatched_at,day) VALUES(?,?)", (old, "2020-01-01"))
            db.execute("INSERT INTO cognitive_rounds(timestamp) VALUES(?)", (old,))
        db.execute("INSERT INTO log(timestamp,message) VALUES(?,?)", (NOW, "new"))
        for i in range(100):
            db.execute("INSERT INTO inbox(delivered,payload) VALUES(1,?)", ("x",))
            db.execute("INSERT INTO backfill_seen(id) VALUES(?)", (f"h{i}",))
            db.execute(
                "INSERT INTO summary_groups(signature,groups_json) VALUES(?,?)",
                (f"s{i}", "z" * 200),
            )
        db.commit()
    finally:
        db.close()


def _reflection_fixture(path: Path, blob_chars: int = 200_000) -> str:
    db = sqlite3.connect(path)
    try:
        db.execute("CREATE TABLE reflections(day TEXT PRIMARY KEY, source_digest TEXT)")
        blob = "原料" * (blob_chars // 2)
        db.execute("INSERT INTO reflections(day,source_digest) VALUES(?,?)", ("2026-10-20", blob))
        db.commit()
    finally:
        db.close()
    import hashlib

    return hashlib.sha256(("原料" * (blob_chars // 2)).encode()).hexdigest()


def _count(path: Path, sql: str) -> int:
    db = sqlite3.connect(path)
    try:
        return int(db.execute(sql).fetchone()[0])
    finally:
        db.close()


class DryRunTest(unittest.TestCase):
    def test_dry_run_changes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "loop-data"
            root.mkdir()
            _mind_fixture(root / "mind.db")
            _daemon_fixture(root / "daemon.db")
            _reflection_fixture(root / "reflection.db")
            before = _count(root / "mind.db", "SELECT count(*) FROM entries")
            report = dbm.run(root, apply=False, now=NOW)
            self.assertEqual(_count(root / "mind.db", "SELECT count(*) FROM entries"), before)
            self.assertFalse((Path(tmp) / "archive").exists())
            self.assertEqual(report["mode"], "dry-run")
            mind = [d for d in report["databases"] if d["name"] == "mind.db"][0]
            rules = {action["rule"]: action["rows"] for action in mind["actions"]}
            self.assertEqual(rules.get("settled_sense"), 2)
            self.assertEqual(rules.get("internal_round"), 5)

    def test_dry_run_reports_legacy_digest_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "loop-data"
            root.mkdir()
            _reflection_fixture(root / "reflection.db")
            report = dbm.run(root, apply=False, now=NOW)
            entry = [d for d in report["databases"] if d["name"] == "reflection.db"][0]
            self.assertEqual(entry["actions"][0]["rows"], 1)
            self.assertGreater(entry["actions"][0]["bytes"], 64 * 1024)


class MindApplyTest(unittest.TestCase):
    def test_settled_sense_deleted_with_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "loop-data"
            root.mkdir()
            _mind_fixture(root / "mind.db")
            dbm.run(root, apply=True, now=NOW)
            remaining = {
                row[0]
                for row in sqlite3.connect(root / "mind.db").execute("SELECT id FROM entries")
            }
            # 正控：事件与凭证同时消失
            self.assertNotIn("sense-a", remaining)
            self.assertNotIn("rcpt-a", remaining)
            self.assertNotIn("sense-b", remaining)
            self.assertNotIn("rcpt-b", remaining)
            # 未结算的、新的、受保护的都在
            for keep in ("sense-pending", "sense-new", "rcpt-new", "owner-1", "belief-1"):
                self.assertIn(keep, remaining)
            self.assertEqual(
                len([i for i in remaining if i.startswith("round-")]),
                0,
                "内部轮次事件应被保留期清理",
            )

    def test_guard_trigger_restored_after_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "loop-data"
            root.mkdir()
            _mind_fixture(root / "mind.db")
            dbm.run(root, apply=True, now=NOW)
            db = sqlite3.connect(root / "mind.db")
            try:
                with self.assertRaises(sqlite3.DatabaseError):
                    db.execute("DELETE FROM entries WHERE id='owner-1'")
                trigger = db.execute(
                    "SELECT name FROM sqlite_master WHERE type='trigger' AND name='no_delete'"
                ).fetchone()
                self.assertIsNotNone(trigger)
            finally:
                db.close()

    def test_pending_sense_does_not_increase_after_cleanup(self) -> None:
        """负控：只删凭证不删事件会让未结算感知变多。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "loop-data"
            root.mkdir()
            _mind_fixture(root / "mind.db")
            query = (
                "SELECT count(*) FROM entries e WHERE "
                + dbm.SENSE_EVENT_SQL
                + " AND NOT EXISTS(SELECT 1 FROM entries r WHERE r.category IN "
                "('daemon_sense_consumed','daemon_sense_suspended','daemon_sense_merged') "
                "AND json_extract(r.payload,'$.event_id')=+e.id)"
            )
            before = _count(root / "mind.db", query)
            dbm.run(root, apply=True, now=NOW)
            after = _count(root / "mind.db", query)
            self.assertEqual(before, 1)
            self.assertEqual(after, before)

    def test_protected_categories_never_deleted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "loop-data"
            root.mkdir()
            path = root / "mind.db"
            db = sqlite3.connect(path)
            try:
                _mind_schema(db)
                # 伪装成内部轮次事件，但类别受保护：必须原样保留
                db.execute(
                    "INSERT INTO entries(id,category,created_at,source,payload,refs)"
                    " VALUES('c1','conversation',?,'owner',?, '[]')",
                    (OLD, json.dumps({"round": 1, "text": "Sir 的原话"})),
                )
                db.commit()
            finally:
                db.close()
            dbm.run(root, apply=True, now=NOW)
            self.assertEqual(_count(path, "SELECT count(*) FROM entries"), 1)
            with self.assertRaises(dbm.MaintenanceError):
                dbm._assert_not_protected(["conversation"])
            with self.assertRaises(dbm.MaintenanceError):
                dbm._assert_compactable(["memory"])


class ArchiveFailureTest(unittest.TestCase):
    def test_archive_failure_blocks_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "loop-data"
            root.mkdir()
            _mind_fixture(root / "mind.db")
            before = _count(root / "mind.db", "SELECT count(*) FROM entries")
            original = dbm.archive_rows

            def boom(*args, **kwargs):
                raise dbm.MaintenanceError("模拟归档写盘失败")

            dbm.archive_rows = boom
            try:
                with self.assertRaises(dbm.MaintenanceError):
                    dbm.run(root, apply=True, now=NOW)
            finally:
                dbm.archive_rows = original
            self.assertEqual(_count(root / "mind.db", "SELECT count(*) FROM entries"), before)

    def test_truncated_archive_blocks_delete(self) -> None:
        """归档文件被截断（磁盘写坏）时必须中止，一行都不能删。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "loop-data"
            root.mkdir()
            _mind_fixture(root / "mind.db")
            before = _count(root / "mind.db", "SELECT count(*) FROM entries")
            real_replace = dbm.os.replace

            def truncating_replace(src, dst, *args, **kwargs):
                real_replace(src, dst, *args, **kwargs)
                size = os.path.getsize(dst)
                with open(dst, "r+b") as handle:
                    handle.truncate(size // 2)

            dbm.os.replace = truncating_replace
            try:
                with self.assertRaises(dbm.MaintenanceError):
                    dbm.run(root, apply=True, now=NOW)
            finally:
                dbm.os.replace = real_replace
            self.assertEqual(_count(root / "mind.db", "SELECT count(*) FROM entries"), before)


class DaemonApplyTest(unittest.TestCase):
    def test_age_and_bounded_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "loop-data"
            root.mkdir()
            _daemon_fixture(root / "daemon.db")
            dbm.run(root, apply=True, now=NOW)
            self.assertEqual(_count(root / "daemon.db", "SELECT count(*) FROM log"), 1)
            self.assertEqual(_count(root / "daemon.db", "SELECT count(*) FROM budget"), 0)
            self.assertEqual(_count(root / "daemon.db", "SELECT count(*) FROM cognitive_rounds"), 0)
            self.assertEqual(
                _count(root / "daemon.db", "SELECT count(*) FROM backfill_seen"),
                dbm.Policy.identity_keep if 100 > dbm.Policy.identity_keep else 100,
            )
            self.assertEqual(
                _count(root / "daemon.db", "SELECT count(*) FROM summary_groups"),
                dbm.Policy.summary_group_keep,
            )
            self.assertLessEqual(
                _count(root / "daemon.db", "SELECT count(*) FROM inbox"), dbm.Policy.inbox_keep
            )

    def test_rollup_written_to_archive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "loop-data"
            root.mkdir()
            _daemon_fixture(root / "daemon.db")
            report = dbm.run(root, apply=True, now=NOW, archive_root=Path(tmp) / "archive")
            paths = [
                a["archive"] for d in report["databases"] for a in d["actions"] if a["archive"]
            ]
            budget = [p for p in paths if "daemon-budget" in p]
            self.assertTrue(budget, paths)
            with gzip.open(budget[0], "rt", encoding="utf-8") as handle:
                meta = json.loads(handle.readline())["meta"]
            self.assertIn("rollup_cst_daily", meta)
            self.assertEqual(
                meta["rollup_cst_daily"],
                {datetime.fromtimestamp(NOW - 90 * DAY, dbm.CST).date().isoformat(): 30},
            )


class SummaryGroupReferenceTest(unittest.TestCase):
    def test_signature_still_referenced_by_mind_is_kept(self) -> None:
        """mind 里还有感知事件指着 s3 时，s3 虽然很旧也必须留。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "loop-data"
            root.mkdir()
            _mind_fixture(root / "mind.db")
            _daemon_fixture(root / "daemon.db")
            db = sqlite3.connect(root / "mind.db")
            try:
                _add(
                    db,
                    "backlog-1",
                    "event",
                    {
                        "data": {
                            "daemon_event_id": "backlog",
                            "sense_event": {
                                "kind": "backlog_summary",
                                "payload": {"group_signature": "s3", "groups": []},
                            },
                        }
                    },
                )
                db.commit()
            finally:
                db.close()
            report = dbm.run(root, apply=True, now=NOW, archive_root=Path(tmp) / "archive")
            signatures = {
                row[0]
                for row in sqlite3.connect(root / "daemon.db").execute(
                    "SELECT signature FROM summary_groups"
                )
            }
            self.assertIn("s3", signatures)
            self.assertEqual(len(signatures), dbm.Policy.summary_group_keep + 1)
            daemon = [d for d in report["databases"] if d["name"] == "daemon.db"][0]
            self.assertEqual(
                {a["table"]: a["rows"] for a in daemon["actions"]}["summary_groups"],
                100 - dbm.Policy.summary_group_keep - 1,
            )


class CuriosityOrphanTest(unittest.TestCase):
    """curiosity_pending_v1 里 JOIN 不到 entries 的行：可删，且归档可回读。"""

    def _fixture(self, root: Path) -> None:
        db = sqlite3.connect(root / "mind.db")
        try:
            _mind_schema(db)
            db.execute(
                "CREATE TABLE curiosity_pending_v1 (catalog TEXT NOT NULL, seq INTEGER NOT NULL,"
                " id TEXT NOT NULL, identity TEXT NOT NULL, verified TEXT NOT NULL,"
                " evidence TEXT, PRIMARY KEY(catalog,seq))"
            )
            # 会被维护保留的行（非感知事件、非轮次事件）
            _add(db, "th-keep", "thought", {"text": "记住这件事"})
            alive = db.execute("SELECT seq FROM entries WHERE id='th-keep'").fetchone()[0]
            # 指向活着的条目：必须保留
            db.execute(
                "INSERT INTO curiosity_pending_v1 VALUES('default',?, 'th-keep','id-a','v',NULL)",
                (alive,),
            )
            # 指向不存在的 seq：JOIN 读不到，可删
            db.execute(
                "INSERT INTO curiosity_pending_v1 VALUES('default',99991,'ghost-1','id-b','v','ev')"
            )
            db.execute(
                "INSERT INTO curiosity_pending_v1 VALUES('other',99992,'ghost-2','id-c','v',NULL)"
            )
            db.commit()
        finally:
            db.close()

    def test_orphan_removed_and_referenced_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "loop-data"
            root.mkdir()
            self._fixture(root)
            report = dbm.run(
                root,
                apply=True,
                archive_root=Path(tmp) / "archive",
                snapshot_root=Path(tmp) / "snap",
                policy=dbm.Policy(),
            )
            self.assertEqual(report["databases"][0]["integrity"], "ok")
            db = sqlite3.connect(root / "mind.db")
            try:
                left = [
                    row[0]
                    for row in db.execute("SELECT seq FROM curiosity_pending_v1 ORDER BY seq")
                ]
            finally:
                db.close()
            self.assertNotIn(99991, left)
            self.assertNotIn(99992, left)
            self.assertTrue(any(seq < 99991 for seq in left))
            # 归档里能找回被删的两行
            archives = list((Path(tmp) / "archive").rglob("mind-curiosity-orphans.jsonl.gz"))
            self.assertEqual(len(archives), 1)
            lines = []
            with gzip.open(archives[0], "rt", encoding="utf-8") as fh:
                for line in fh:
                    lines.append(json.loads(line))
            found = [row for row in lines[1:] if "id" in row]  # 首行是归档容器 meta
            self.assertEqual(lines[0]["meta"]["rule"], "curiosity_orphan")
            self.assertEqual(len(found), 2)
            self.assertEqual({row["id"] for row in found}, {"ghost-1", "ghost-2"})

    def test_dry_run_does_not_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "loop-data"
            root.mkdir()
            self._fixture(root)
            before = _count(root / "mind.db", "SELECT count(*) FROM curiosity_pending_v1")
            report = dbm.run(
                root, apply=False, archive_root=None, snapshot_root=None, policy=dbm.Policy()
            )
            after = _count(root / "mind.db", "SELECT count(*) FROM curiosity_pending_v1")
            self.assertEqual(before, after)
            rules = [a["rule"] for entry in report["databases"] for a in entry["actions"]]
            self.assertIn("curiosity_orphan", rules)


class SystemdUnitTest(unittest.TestCase):
    """维护单元：每天 04:30、默认干跑、--apply 才动手、路径都在可写白名单里。"""

    def _read(self, name: str) -> str:
        return (REPO / "deploy" / "systemd" / name).read_text(encoding="utf-8")

    def test_timer_runs_daily_at_0430(self) -> None:
        timer = self._read("jarvis-db-maintenance.timer")
        self.assertIn("OnCalendar=*-*-* 04:30:00", timer)
        self.assertIn("Unit=jarvis-db-maintenance.service", timer)
        self.assertIn("WantedBy=timers.target", timer)
        self.assertIn("Persistent=true", timer)

    def test_service_is_apply_but_guarded(self) -> None:
        service = self._read("jarvis-db-maintenance.service")
        self.assertIn("User=jarvis", service)
        self.assertIn("--root /var/lib/jarvis/loop-data", service)
        self.assertIn("--archive-root /var/lib/jarvis/archive", service)
        self.assertIn("--snapshot-root /var/lib/jarvis/backups/db", service)
        exec_lines = [line for line in service.splitlines() if line.startswith("ExecStart=")]
        self.assertEqual(len(exec_lines), 1)
        self.assertTrue(exec_lines[0].rstrip().endswith("--apply"), "ExecStart 最后必须是 --apply")
        self.assertIn("ReadWritePaths=/var/lib/jarvis", service)
        self.assertIn("ProtectSystem=strict", service)
        self.assertIn("Type=oneshot", service)
        # 干跑选项不能被写死成默认行为；脚本侧默认是干跑，这里必须显式给 --apply。
        self.assertNotIn("--skip-integrity", service)


class ReflectionTest(unittest.TestCase):
    def test_legacy_digest_replaced_with_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "loop-data"
            root.mkdir()
            expected = _reflection_fixture(root / "reflection.db")
            dbm.run(root, apply=True, now=NOW, archive_root=Path(tmp) / "archive")
            db = sqlite3.connect(root / "reflection.db")
            try:
                stored = db.execute("SELECT source_digest FROM reflections").fetchone()[0]
            finally:
                db.close()
            self.assertLess(len(stored.encode()), 64 * 1024)
            payload = json.loads(stored)
            self.assertEqual(payload["sha256"], expected)
            self.assertGreater(payload["chars"], 64 * 1024)

    def test_apply_reflection_works_on_plain_connection(self) -> None:
        """直接调用（不经过 run()）也不能依赖调用方设置 row_factory。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "loop-data"
            root.mkdir()
            expected = _reflection_fixture(root / "reflection.db")
            db = sqlite3.connect(root / "reflection.db")  # 故意不设 row_factory
            try:
                self.assertEqual(len(dbm.plan_reflection(db, NOW, dbm.Policy())), 1)
                dbm.apply_reflection(db, NOW, dbm.Policy(), Path(tmp) / "archive")
                stored = db.execute("SELECT source_digest FROM reflections").fetchone()[0]
            finally:
                db.close()
            self.assertEqual(json.loads(stored)["sha256"], expected)

    def test_archive_is_recoverable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "loop-data"
            root.mkdir()
            expected = _reflection_fixture(root / "reflection.db")
            dbm.run(root, apply=True, now=NOW, archive_root=Path(tmp) / "archive")
            found = list((Path(tmp) / "archive").rglob("reflection-legacy-digests.jsonl.gz"))
            self.assertEqual(len(found), 1)
            body = b""
            with gzip.open(found[0], "rb") as handle:
                handle.readline()  # 容器说明
                while True:
                    line = handle.readline()
                    if not line:
                        break
                    info = json.loads(line.decode())["meta"]  # 每行一条 meta，后跟原文
                    body += handle.read(int(info["bytes"]))
            self.assertEqual(hashlib.sha256(body).hexdigest(), expected)

    def test_small_digest_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "loop-data"
            root.mkdir()
            path = root / "reflection.db"
            db = sqlite3.connect(path)
            db.execute("CREATE TABLE reflections(day TEXT PRIMARY KEY, source_digest TEXT)")
            db.execute("INSERT INTO reflections VALUES('2026-10-20','{\"sha256\":\"x\"}')")
            db.commit()
            db.close()
            dbm.run(root, apply=True, now=NOW)
            self.assertEqual(
                _count(
                    path, 'SELECT count(*) FROM reflections WHERE source_digest=\'{"sha256":"x"}\''
                ),
                1,
            )


class IdempotencyTest(unittest.TestCase):
    def test_second_apply_deletes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "loop-data"
            root.mkdir()
            _mind_fixture(root / "mind.db")
            _daemon_fixture(root / "daemon.db")
            _reflection_fixture(root / "reflection.db")
            dbm.run(root, apply=True, now=NOW)
            counts = {
                p.name: _count(p, f"SELECT count(*) FROM {t}")
                for p, t in (
                    (root / "mind.db", "entries"),
                    (root / "daemon.db", "log"),
                    (root / "daemon.db", "summary_groups"),
                    (root / "reflection.db", "reflections"),
                )
            }
            second = dbm.run(root, apply=True, now=NOW)
            again = {
                p.name: _count(p, f"SELECT count(*) FROM {t}")
                for p, t in (
                    (root / "mind.db", "entries"),
                    (root / "daemon.db", "log"),
                    (root / "daemon.db", "summary_groups"),
                    (root / "reflection.db", "reflections"),
                )
            }
            self.assertEqual(counts, again)
            applied = [a for d in second["databases"] for a in d["actions"] if a["applied"]]
            self.assertEqual(applied, [])


class VacuumTest(unittest.TestCase):
    def test_vacuum_only_above_threshold(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "loop-data"
            root.mkdir()
            path = root / "daemon.db"
            _daemon_fixture(path)
            db = sqlite3.connect(path)
            db.execute("DELETE FROM log WHERE 1")
            db.execute("DELETE FROM summary_groups")
            # 造出真实的空闲页：灌满再删，freelist 比例才会超过 20% 阈值
            db.execute("CREATE TABLE junk(x BLOB)")
            db.executemany("INSERT INTO junk VALUES(randomblob(8000))", [()] * 200)
            db.commit()
            db.execute("DELETE FROM junk")
            db.commit()
            db.commit()
            db.close()
            report = dbm.run(root, apply=True, now=NOW)
            daemon = [d for d in report["databases"] if d["name"] == "daemon.db"][0]
            self.assertGreater(daemon["freelist_ratio_before"], 0.2)
            self.assertEqual(daemon["vacuum"], "done")
            self.assertLess(daemon["freelist_ratio"], 0.2)
            self.assertLess(daemon["bytes_after"], daemon["bytes_before"])

    def test_no_vacuum_when_compact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "loop-data"
            root.mkdir()
            _mind_fixture(root / "mind.db")
            report = dbm.run(root, apply=True, now=NOW)
            mind = [d for d in report["databases"] if d["name"] == "mind.db"][0]
            if mind["freelist_ratio"] <= 0.2:
                self.assertEqual(mind["vacuum"], "skipped")


class IndexTest(unittest.TestCase):
    def test_sense_index_created_and_used(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "loop-data"
            root.mkdir()
            _mind_fixture(root / "mind.db")
            db = sqlite3.connect(root / "mind.db")
            try:
                created = dbm.ensure_indexes(db)
                self.assertIn("entries_sense_seq_v1", created)
                plan = db.execute(
                    "EXPLAIN QUERY PLAN SELECT e.* FROM entries e "
                    "INDEXED BY entries_sense_seq_v1 WHERE "
                    + dbm.SENSE_EVENT_SQL
                    + " ORDER BY e.seq DESC LIMIT 32"
                ).fetchall()
                text = " ".join(str(row[-1]) for row in plan)
                self.assertIn("entries_sense_seq_v1", text)
                self.assertNotIn("TEMP B-TREE", text.upper())
                self.assertEqual(dbm.ensure_indexes(db), [])
            finally:
                db.close()

    def test_index_and_case_predicate_agree(self) -> None:
        """部分索引的候选集合必须覆盖 CASE 接受的全部行，且不多算出错行。

        索引谓词只是 `json_extract(...) IS NOT NULL`（CASE 的超集），所以只要
        ORDER BY seq 走索引，多出来的 ''/[]/{} 行仍会被 CASE 过滤；一旦索引
        漏掉 CASE 接受的行（例如换成更窄的谓词），两边结果就会不同。
        """
        payloads = [
            {"data": {"daemon_event_id": "evt-1"}},
            {"data": {"daemon_event_id": ""}},
            {"data": {"daemon_event_id": None}},
            {"data": {"daemon_event_id": []}},
            {"data": {"daemon_event_id": {}}},
            {"data": {"daemon_event_id": {"x": 1}}},
            {"data": {"daemon_event_id": 0}},
            {"data": {"daemon_event_id": 5}},
            {"data": {"daemon_event_id": True}},
            {"data": {"daemon_event_id": ["x"]}},
            {"round": 1},
            {"data": {}},
            {},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mind.db"
            _mind_fixture(path)
            db = sqlite3.connect(path)
            try:
                dbm.ensure_indexes(db)
                for i, payload in enumerate(payloads):
                    _add(db, f"pay-{i}", "event", payload, "2026-10-20T00:00:00+00:00")
                # 非 event 类别即使带 daemon_event_id 也不能进
                _add(
                    db,
                    "not-event",
                    "memory",
                    {"data": {"daemon_event_id": "not-an-event"}},
                    "2026-10-20T00:00:00+00:00",
                )
                db.commit()
                plain = [
                    r[0]
                    for r in db.execute(
                        "SELECT e.id FROM entries e WHERE "
                        + dbm.SENSE_EVENT_SQL
                        + " ORDER BY e.seq DESC"
                    )
                ]
                indexed = [
                    r[0]
                    for r in db.execute(
                        "SELECT e.id FROM entries e INDEXED BY entries_sense_seq_v1 WHERE "
                        + dbm.SENSE_EVENT_SQL
                        + " ORDER BY e.seq DESC"
                    )
                ]
                # 期望集合按 CASE 语义手算：0/''/None/[]/{}/{"round":1}/{"data":{}}/缺字段
                # 都不算感知；5/True/["x"]/{"x":1}/"evt-1" 算。
                expected = {"sense-a", "sense-b", "sense-pending", "sense-new"} | {
                    f"pay-{i}" for i in (0, 5, 7, 8, 9)
                }
                self.assertEqual(set(plain), set(indexed))
                self.assertEqual(set(plain), expected)
            finally:
                db.close()

    def test_maintenance_index_matches_runtime_schema(self) -> None:
        """脚本里建的部分索引必须和 inner_loop 里的完全一致，否则运行时
        INDEXED BY 找不到索引会直接报错；daemon_wiring 的谓词同理。"""
        repo = Path(__file__).resolve().parents[2]
        runtime = (repo / "packaging" / "inner_loop.py").read_text(encoding="utf-8")
        wiring = (repo / "packaging" / "daemon_wiring.py").read_text(encoding="utf-8")

        def norm(text: str) -> str:
            # 源码里长 DDL 是分片字符串拼接的，去掉引号-换行-引号这类拼接痕迹再比
            return " ".join(re.sub(r'"\s*"', "", text).split())

        self.assertIn(norm(dbm.SENSE_INDEX_SQL), norm(runtime))
        self.assertIn(norm(dbm.SENSE_FLAG_SQL), norm(wiring))
        self.assertIn("INDEXED BY {SENSE_INDEX}", norm(wiring))


class LockTest(unittest.TestCase):
    def test_second_process_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fd = dbm._lock(root)
            try:
                with self.assertRaises(dbm.MaintenanceError):
                    dbm._lock(root)
            finally:
                import os

                os.close(fd)


class RoundEventShapeTest(unittest.TestCase):
    """内部轮次事件：只有 category='event' 且 kind='time' 的 round 才是时钟标记。"""

    def _apply(self, rows: list[tuple]) -> set[str]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "loop-data"
            root.mkdir()
            db = sqlite3.connect(root / "mind.db")
            try:
                _mind_schema(db)
                for row in rows:
                    id_, payload = row[0], row[1]
                    category = row[2] if len(row) > 2 else "event"
                    _add(db, id_, category, payload)
                db.commit()
            finally:
                db.close()
            dbm.run(root, apply=True, now=NOW)
            db = sqlite3.connect(root / "mind.db")
            try:
                return {row[0] for row in db.execute("SELECT id FROM entries")}
            finally:
                db.close()

    def test_production_time_round_deleted(self) -> None:
        """真实形状：inner_runtime.ingest("time", {"round": N}) 写出的事件。"""
        remaining = self._apply([("prod-round", {"kind": "time", "data": {"round": 5493}})])
        self.assertEqual(remaining, set())

    def test_legacy_top_level_round_deleted(self) -> None:
        """历史/兼容形状：round 在顶层（kind 仍是 time），仍然删。"""
        remaining = self._apply(
            [("legacy-round", {"kind": "time", "round": 5493, "phase": "context"})]
        )
        self.assertEqual(remaining, set())

    def test_thought_top_level_round_kept(self) -> None:
        """顶层 round 不是轮次标记的证据：thought 行也带它，绝不能删。

        真实副本实测：顶层 $.round 命中 59,625 行，thought 11,023 / recall 22,539…
        """
        remaining = self._apply(
            [
                ("thought-round", {"round": 5493, "thought": "Sir 的长期目标"}, "thought"),
                ("recall-round", {"round": 5493, "hits": []}, "recall"),
                ("model-round", {"round": 5493, "model": "x"}, "model_call"),
            ]
        )
        self.assertEqual(remaining, {"thought-round", "recall-round", "model-round"})

    def test_pending_sense_event_kept(self) -> None:
        """感知事件带 round 也仍是感知事件（data.daemon_event_id 非空），不许当轮次删。"""
        remaining = self._apply(
            [("sense-round", {"kind": "time", "data": {"daemon_event_id": "e1", "round": 7}})]
        )
        self.assertEqual(remaining, {"sense-round"})

    def test_non_time_kind_round_kept(self) -> None:
        """防御性用例：只有 kind=time 的 data.round 是时钟标记，其它 kind 不删。"""
        remaining = self._apply(
            [("tool-round", {"kind": "tool_result", "data": {"round": 9, "result": {"ok": True}}})]
        )
        self.assertEqual(remaining, {"tool-round"})

    def test_non_time_kind_top_level_round_kept(self) -> None:
        """顶层 round 也必须过 kind='time'：tool_result 带顶层 round 不许删。

        收紧前这一行会被当成轮次标记删掉（负控：去掉 kind 条件 → 本用例变红）。
        """
        remaining = self._apply(
            [("tool-top-round", {"kind": "tool_result", "round": 9, "tool": "exec"})]
        )
        self.assertEqual(remaining, {"tool-top-round"})

    def test_top_level_round_without_kind_kept(self) -> None:
        """无 kind 的顶层 round 来源不明，按“删不掉”处理（宁可留，不可误删）。"""
        remaining = self._apply([("bare-top-round", {"round": 5493})])
        self.assertEqual(remaining, {"bare-top-round"})


class ArchiveBatchingTest(unittest.TestCase):
    """归档分批：真实副本 99,285 条已结算感知会撞 SQLite 的 32,766 变量上限。"""

    def test_archive_rows_batches_params_into_one_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "t.db"
            db = sqlite3.connect(path)
            db.row_factory = sqlite3.Row
            try:
                db.execute(
                    "CREATE TABLE entries(seq INTEGER PRIMARY KEY, id TEXT UNIQUE, payload TEXT)"
                )
                rows = [(i, f"id-{i:05d}", "p" * 10) for i in range(1000)]
                db.executemany("INSERT INTO entries(seq,id,payload) VALUES(?,?,?)", rows)
                db.commit()
                ids = [r[1] for r in rows]
                target = Path(tmp) / "out" / "events.jsonl.gz"
                arch = dbm.archive_rows(
                    db,
                    "SELECT * FROM entries WHERE id IN ({marks}) ORDER BY seq",
                    ids,
                    target,
                    meta={"rule": "test"},
                    batch_size=100,
                )
                self.assertEqual(arch.rows, 1000)
                self.assertEqual([p.name for p in target.parent.iterdir()], ["events.jsonl.gz"])
                with gzip.open(target, "rb") as handle:
                    lines = handle.read().splitlines()
                self.assertEqual(len(lines), 1001)  # 头行 meta + 1000 行
                meta = json.loads(lines[0])["meta"]
                self.assertEqual(meta, {"rule": "test"})
                digest = hashlib.sha256()
                for line in lines[1:]:
                    digest.update(line + b"\n")
                self.assertEqual(digest.hexdigest(), arch.sha256)
                seqs = [json.loads(line)["seq"] for line in lines[1:]]
                self.assertEqual(seqs, sorted(seqs))  # 分批仍保持全局 seq 序
            finally:
                db.close()

    def test_apply_archives_more_ids_than_sqlite_variable_limit(self) -> None:
        """负控：batch_size 缺省为 0 时，sanity 断言旧写法必炸；调用点已传 400。

        33,000 条已结算感知 > 32,766（SQLITE_MAX_VARIABLE_NUMBER），
        未分批的 `id IN (?,…)` 会抛 "too many SQL variables"。
        """
        pairs = 33_000
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "loop-data"
            root.mkdir()
            db = sqlite3.connect(root / "mind.db")
            try:
                _mind_schema(db)
                db.executemany(
                    "INSERT INTO entries(id,category,created_at,source,payload,refs) VALUES(?,?,?,?,?,?)",
                    [
                        (
                            f"sense-{i}",
                            "event",
                            OLD,
                            "test",
                            json.dumps({"kind": "time", "data": {"daemon_event_id": f"e{i}"}}),
                            "[]",
                        )
                        for i in range(pairs)
                    ]
                    + [
                        (
                            f"rcpt-{i}",
                            "daemon_sense_merged",
                            OLD,
                            "test",
                            json.dumps({"event_id": f"sense-{i}"}),
                            "[]",
                        )
                        for i in range(pairs)
                    ],
                )
                db.commit()
                # 生产库有这两条索引；缺了会退化成 O(n²) 全表 json_extract。
                db.execute(
                    "CREATE INDEX entries_receipt_event ON entries"
                    "(category, json_extract(payload,'$.event_id'))"
                )
                db.execute(
                    "CREATE INDEX entries_data_daemon_event_id ON entries"
                    "(json_extract(payload,'$.data.daemon_event_id'))"
                )
                db.commit()
            finally:
                db.close()
            report = dbm.run(root, apply=True, now=NOW)
            self.assertEqual(_count(root / "mind.db", "SELECT count(*) FROM entries"), 0)
            actions = {a["rule"]: a for a in report["databases"][0]["actions"]}
            self.assertEqual(actions["settled_sense"]["rows"], pairs)
            self.assertIn(f"凭证 {pairs} 成对", actions["settled_sense"]["detail"])
            events = next((Path(tmp) / "archive").rglob("mind-settled-sense-events.jsonl.gz"))
            with gzip.open(events, "rb") as handle:
                self.assertEqual(len(handle.read().splitlines()), pairs + 1)

            # 负控：同一批 ids、batch_size=0 → 必须抛变量上限
            db = sqlite3.connect(root / "mind.db")
            db.row_factory = sqlite3.Row
            try:
                ids = [f"n-{i}" for i in range(pairs)]
                with self.assertRaises(sqlite3.OperationalError) as ctx:
                    dbm.archive_rows(
                        db,
                        "SELECT * FROM entries WHERE id IN ({marks})",
                        ids,
                        Path(tmp) / "neg" / "x.jsonl.gz",
                        meta={"rule": "neg"},
                    )
                self.assertIn("too many SQL variables", str(ctx.exception))
            finally:
                db.close()


class FramedArchiveUnicodeTest(unittest.TestCase):
    """framed-v2 归档回读必须按 UTF-8 字符边界解码。

    真实 reflection.db 的 ``source_digest`` 单行 135~204 MB 中文原料，归档时按 4 MB
    字节块回读校验；只要多字节字符正好跨在块边界上，旧实现 ``chunk.decode()`` 会抛
    UnicodeDecodeError，被包成 ``MaintenanceError("归档回读失败")``，整次维护在"删除
    之前"中止（2026-10-28 真实副本演练现场）。
    """

    def _write_framed(self, path: Path, payloads: list[bytes]) -> None:
        import hashlib
        import json

        path.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(path, "wb") as gz:
            header = (
                json.dumps(
                    {
                        "meta": {
                            "database": "reflection.db",
                            "table": "reflections",
                            "rule": "legacy_digest",
                            "format": "framed-v2",
                        }
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
                + "\n"
            )
            gz.write(header.encode())
            for i, payload in enumerate(payloads):
                record = (
                    json.dumps(
                        {
                            "meta": {
                                "day": f"2026-10-{20 + i:02d}",
                                "sha256": hashlib.sha256(payload).hexdigest(),
                                "chars": len(payload.decode()),
                                "bytes": len(payload),
                                "archived_at": "2026-10-28T00:00:00+00:00",
                            }
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    )
                    + "\n"
                )
                gz.write(record.encode())
                gz.write(payload)

    def test_multibyte_char_across_chunk_boundary_verifies(self):
        # 4 MB 块边界正好落在"中"的 3 个字节中间：前 4,194,304 字节只含它的首字节
        payload = b"a" * (dbm.HASH_CHUNK - 1) + "中".encode()
        self.assertEqual(len(payload), dbm.HASH_CHUNK + 2)
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "archive" / "reflection-legacy-digests.jsonl.gz"
            self._write_framed(target, [payload])
            self.assertEqual(dbm._verify_framed_archive(target), 1)

    def test_truncated_payload_still_detected(self):
        # 修 Unicode 边界不能削弱校验：字节数对、内容被改 → 必须抛
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "archive" / "x.jsonl.gz"
            self._write_framed(target, [b"a" * 100 + "中文".encode()])
            raw = gzip.open(target, "rb").read()
            bad = raw.replace(b"aaa", b"aab", 1)
            with gzip.open(target, "wb") as gz:
                gz.write(bad)
            with self.assertRaises(dbm.MaintenanceError):
                dbm._verify_framed_archive(target)

    def test_char_count_mismatch_detected(self):
        # chars 字段被篡改 → 校验必须失败（防"只比 sha 不比字符数"的回退）
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "archive" / "y.jsonl.gz"
            self._write_framed(target, [b"abc"])
            raw = gzip.open(target, "rb").read().replace(b'"chars": 3', b'"chars": 4')
            with gzip.open(target, "wb") as gz:
                gz.write(raw)
            with self.assertRaises(dbm.MaintenanceError):
                dbm._verify_framed_archive(target)


class OrphanCascadePredictionTest(unittest.TestCase):
    """dry-run 必须预告「本轮删事件后连带变成孤儿」的待消化问题。

    真实副本 2026-10-28 实测：dry-run 报 curiosity_orphan 0 行，`--apply` 却删了
    122,656 行（`curiosity_pending_v1` 13 万行里 122,688 行指向已结算感知事件）。
    原因：apply 先删事件再判孤儿，dry-run 只判「当下就 JOIN 不到」的行。
    """

    def _fixture(self, root: Path) -> None:
        db = sqlite3.connect(root / "mind.db")
        try:
            _mind_schema(db)
            db.execute(
                "CREATE TABLE curiosity_pending_v1 (catalog TEXT NOT NULL, seq INTEGER NOT NULL,"
                " id TEXT NOT NULL, identity TEXT NOT NULL, verified TEXT NOT NULL,"
                " evidence TEXT, PRIMARY KEY(catalog,seq))"
            )
            # 已结算感知事件：本轮会被删 → 指向它的待消化问题会连带成孤儿
            _add(db, "sense-a", "event", {"kind": "time", "data": {"daemon_event_id": "a"}})
            _add(db, "rcpt-a", "daemon_sense_merged", {"event_id": "sense-a"})
            sense_seq = db.execute("SELECT seq FROM entries WHERE id='sense-a'").fetchone()[0]
            db.execute(
                "INSERT INTO curiosity_pending_v1 VALUES('default',?,'q-sense','i1','v','ev')",
                (sense_seq,),
            )
            # 指向活着的 thought：必须保留
            _add(db, "th-keep", "thought", {"text": "记住这件事"})
            live_seq = db.execute("SELECT seq FROM entries WHERE id='th-keep'").fetchone()[0]
            db.execute(
                "INSERT INTO curiosity_pending_v1 VALUES('default',?,'q-live','i2','v',NULL)",
                (live_seq,),
            )
            # 真孤儿：当下就 JOIN 不到
            db.execute(
                "INSERT INTO curiosity_pending_v1 VALUES('default',99991,'q-ghost','i3','v',NULL)"
            )
            db.commit()
        finally:
            db.close()

    def _planned(self, root: Path) -> dict[str, int]:
        report = dbm.run(
            root, apply=False, archive_root=None, snapshot_root=None, policy=dbm.Policy()
        )
        return {a["rule"]: a["rows"] for entry in report["databases"] for a in entry["actions"]}

    def test_dry_run_counts_orphans_caused_by_this_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "loop-data"
            root.mkdir()
            self._fixture(root)
            planned = self._planned(root)
            self.assertEqual(planned.get("settled_sense"), 1)
            # 幽灵 + 指向已结算感知的 = 2；指向 thought 的不能算进来
            self.assertEqual(planned.get("curiosity_orphan"), 2)

    def test_apply_deletes_exactly_what_dry_run_predicted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "loop-data"
            root.mkdir()
            self._fixture(root)
            planned = self._planned(root)
            before = _count(root / "mind.db", "SELECT count(*) FROM curiosity_pending_v1")
            dbm.run(
                root,
                apply=True,
                archive_root=Path(tmp) / "archive",
                snapshot_root=Path(tmp) / "snap",
                policy=dbm.Policy(),
            )
            after = _count(root / "mind.db", "SELECT count(*) FROM curiosity_pending_v1")
            self.assertEqual(before - after, planned.get("curiosity_orphan"))
            self.assertEqual(after, 1)  # 只剩指向 thought 的那条

    def test_cascade_count_materializes_victims_once(self) -> None:
        """回归：级联判定必须物化一次受害行集合，不能每行一次相关 EXISTS。

        2026-10-28 真实副本上用相关 EXISTS（`=+e.id` 让索引失效）写这版时，
        dry-run 从 34 s 涨到 >5 min；这条断言守的是查询形状，不是耗时。
        """
        sql = dbm.CASCADE_ORPHAN_COUNT_SQL
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        _mind_schema(db)
        db.execute(
            "CREATE TABLE curiosity_pending_v1 (catalog TEXT NOT NULL, seq INTEGER NOT NULL,"
            " id TEXT NOT NULL, identity TEXT NOT NULL, verified TEXT NOT NULL,"
            " evidence TEXT, PRIMARY KEY(catalog,seq))"
        )
        self.assertIn(
            "MATERIALIZE",
            " ".join(str(row[3]) for row in db.execute("EXPLAIN QUERY PLAN " + sql, ("c", "c"))),
        )
        self.assertNotIn("=+e.id", sql)
        self.assertIn("IN (SELECT seq FROM victims)", sql)


if __name__ == "__main__":
    unittest.main()
