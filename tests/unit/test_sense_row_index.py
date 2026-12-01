"""DBM-003：sense_rows 读取面索引 entries_sense_row_v1 的等价性与计划守护。

生产现象：`sense_rows(pending=True)` 走 entries_sense_seq_v1 时，索引只存 seq，
反连接要用 id、CASE 要用两个 JSON 表达式，全部得回表；待结算的感知行恰是十万
条里最老的几十条，`ORDER BY seq DESC LIMIT 32` 要扫近十万索引并逐条随机回表读
2KB 大 payload，冷缓存下走穿 JARVIS_SQL_TIME_LIMIT_MS，日志里就是
OperationalError: interrupted / StepTimeout。

这组用例守三件事：
  1. 新路径与 origin/main 的旧路径在同一份合成数据上逐行、逐字段相等
     （含大 payload、已结算凭证、非感知干扰行、json 类型边界）；
  2. EXPLAIN QUERY PLAN 必须命中 entries_sense_row_v1（表达式与 v1 谓词逐字一致
     才会被计划器认）；
  3. 老库没有 v2 索引时必须退回 v1，不能因为少一个索引就 "no query solution"。

负控锚点：把 daemon_wiring.SENSE_ROW_INDEX 改成不存在的索引名，第 2 组用例
必须变红（报告里贴原始输出）。
"""

from __future__ import annotations

import ast
import contextlib
import json
import re
import sqlite3
import sys
import unittest
from pathlib import Path

_PACKAGING = Path(__file__).resolve().parents[2] / "packaging"
if str(_PACKAGING) not in sys.path:
    sys.path.insert(0, str(_PACKAGING))

import daemon_wiring  # noqa: E402
from daemon_wiring import PENDING_SQL, SENSE_EVENT_SQL, SENSE_INDEX  # noqa: E402

SCHEMA = """
CREATE TABLE entries(
    id TEXT PRIMARY KEY,
    seq INTEGER,
    category TEXT NOT NULL,
    created_at TEXT NOT NULL,
    payload TEXT NOT NULL,
    refs TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX entries_sense_seq_v1 ON entries(seq)
    WHERE category='event'
      AND json_extract(payload,'$.data.daemon_event_id') IS NOT NULL;
CREATE INDEX entries_sense_row_v1 ON entries(
    seq, id,
    json_type(payload,'$.data.daemon_event_id'),
    json_extract(payload,'$.data.daemon_event_id'))
    WHERE category='event'
      AND json_extract(payload,'$.data.daemon_event_id') IS NOT NULL;
CREATE INDEX daemon_receipt_event ON entries(
    category, json_extract(payload,'$.event_id'));
"""

RECEIPT_CATEGORIES = (
    "daemon_sense_consumed",
    "daemon_sense_suspended",
    "daemon_sense_merged",
)
BIG = "x" * 2048  # 与生产同形的大 payload，逼出「回表读大字段」的代价


class _Store:
    """最小 MindStore 替身：sense_rows 用到 connection() 与 read()（有界重试走真实 MindStore）。"""

    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db

    @contextlib.contextmanager
    def connection(self, **_kwargs):
        yield self.db

    def read(self, db, sql, params=(), *, point="", fetch="all"):
        cursor = db.execute(sql, params)
        return cursor.fetchone() if fetch == "one" else cursor.fetchall()


def _db(*, with_row_index: bool = True) -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    if not with_row_index:
        db.execute("DROP INDEX entries_sense_row_v1")
    return db


def _add(db: sqlite3.Connection, id_: str, category: str, payload: str, seq: int) -> None:
    db.execute(
        "INSERT INTO entries(id,seq,category,created_at,payload,refs)"
        " VALUES(?,?,?,?,?,'{\"v\":1}')",
        (id_, seq, category, "2026-10-27T00:00:00Z", payload),
    )


def _seed(db: sqlite3.Connection, *, sense: int = 240, settled: int = 200) -> None:
    for i in range(sense):
        _add(
            db,
            f"sense-{i:04d}",
            "event",
            json.dumps(
                {
                    "kind": "time",
                    "blob": BIG,
                    "data": {"daemon_event_id": f"e{i:04d}", "at": "2026-10-27T01:02:03Z"},
                }
            ),
            i,
        )
        if i < settled:
            _add(
                db,
                f"rcpt-{i:04d}",
                RECEIPT_CATEGORIES[i % 3],
                json.dumps({"event_id": f"sense-{i:04d}", "blob": BIG}),
                10_000 + i,
            )
    # 干扰行：非感知 event / thought / recall / 空 event_id / 数组 event_id
    _add(db, "tool-event", "event", '{"kind":"tool_result","data":{"ok":true}}', 20_000)
    _add(db, "thought-round", "thought", '{"round":7,"thought":"x"}', 20_001)
    _add(db, "recall-round", "recall", '{"round":7,"hits":[]}', 20_002)
    _add(db, "sense-empty", "event", '{"kind":"time","data":{"daemon_event_id":""}}', 20_003)
    _add(db, "sense-array", "event", '{"kind":"time","data":{"daemon_event_id":["e1"]}}', 20_004)


def _old_sense_rows(db: sqlite3.Connection, limit: int, *, pending: bool = True) -> list[dict]:
    """origin/main 原样口径：INDEXED BY entries_sense_seq_v1 + 逐行 json.loads。"""
    sql = (
        f"SELECT e.* FROM entries e INDEXED BY {SENSE_INDEX} WHERE {SENSE_EVENT_SQL} "
        + (f"AND {PENDING_SQL} " if pending else "")
        + "ORDER BY e.seq DESC LIMIT ?"
    )
    rows = db.execute(sql, (limit,)).fetchall()
    return [
        {**dict(row), "payload": json.loads(row["payload"]), "refs": json.loads(row["refs"])}
        for row in reversed(rows)
    ]


def _ddl_from(path: Path, index_name: str) -> str | None:
    """从源码里取出一条建索引 DDL（隐式字符串拼接在 AST 里是单个 Constant）。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    needle = f"CREATE INDEX IF NOT EXISTS {index_name}"
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and needle in node.value:
            return node.value
    return None


def _plan(db: sqlite3.Connection, index: str) -> str:
    sql = (
        f"EXPLAIN QUERY PLAN SELECT e.* FROM entries e INDEXED BY {index} "
        f"WHERE {SENSE_EVENT_SQL} AND {PENDING_SQL} ORDER BY e.seq DESC LIMIT 32"
    )
    return "\n".join(row[3] for row in db.execute(sql))


class SenseRowEquivalenceTest(unittest.TestCase):
    def test_pending_rows_identical_to_old_path(self) -> None:
        db = _db()
        try:
            _seed(db)
            old = _old_sense_rows(db, 32)
            new = daemon_wiring.sense_rows(_Store(db), 32)
        finally:
            db.close()
        self.assertEqual(len(new), 32)
        self.assertEqual(new, old, "改前改后必须逐项相等（id/seq/payload/refs 全字段）")

    def test_latest_row_identical_to_old_path(self) -> None:
        db = _db()
        try:
            _seed(db)
            old = _old_sense_rows(db, 1, pending=False)
            new = daemon_wiring.sense_rows(_Store(db), 1, pending=False)
        finally:
            db.close()
        self.assertEqual(new, old)

    def test_unsettled_set_is_exactly_the_oldest_forty(self) -> None:
        db = _db()
        try:
            _seed(db)
            new = daemon_wiring.sense_rows(_Store(db), 100)
        finally:
            db.close()
        # sense-array 的 daemon_event_id 是 ["e1"]：CASE 的 array 分支为真，算感知行
        self.assertEqual(
            [row["id"] for row in new],
            [f"sense-{i:04d}" for i in range(200, 240)] + ["sense-array"],
        )

    def test_falls_back_to_v1_when_v2_index_missing(self) -> None:
        db = _db(with_row_index=False)
        try:
            _seed(db)
            old = _old_sense_rows(db, 8)
            new = daemon_wiring.sense_rows(_Store(db), 8)  # 老库：没有 v2 也不能炸
        finally:
            db.close()
        self.assertEqual(new, old)


class SenseRowPlanTest(unittest.TestCase):
    def test_plan_uses_row_cover_index(self) -> None:
        db = _db()
        try:
            plan = _plan(db, daemon_wiring.SENSE_ROW_INDEX)
        finally:
            db.close()
        self.assertIn(
            f"USING INDEX {daemon_wiring.SENSE_ROW_INDEX}",
            plan,
            "计划必须命中 v2 索引（表达式与 v1 谓词逐字一致）:\n" + plan,
        )
        self.assertNotIn(f"USING INDEX {SENSE_INDEX}\n", plan)
        self.assertNotIn("TEMP B-TREE", plan, "索引已按 seq 有序，不该再排序:\n" + plan)

    def test_v2_index_exists_in_schema(self) -> None:
        self.assertEqual(daemon_wiring.SENSE_ROW_INDEX, "entries_sense_row_v1")
        self.assertIn("entries_sense_row_v1", SCHEMA)

    def test_registered_ddl_matches_query_predicate(self) -> None:
        """三处登记（建房 inner_loop / 维护 db_maintenance / 实际 sqlite_master）
        的 DDL 必须逐字一致，且索引表达式必须逐字出现在查询谓词里。

        SQLite 不会因为"索引表达式与谓词不一致"报错——它只是悄悄不用这个索引，
        退化回扫 10 万行（正是这次 StepTimeout 的成因）。所以只有源码级断言能
        在漂移发生的第一时间变红。
        """
        root = Path(__file__).resolve().parents[2]
        ddl_inner = _ddl_from(root / "packaging" / "inner_loop.py", "entries_sense_row_v1")
        ddl_maint = _ddl_from(root / "scripts" / "db_maintenance.py", "entries_sense_row_v1")
        self.assertIsNotNone(ddl_inner, "inner_loop.py 里找不到 v2 建索引语句")
        self.assertIsNotNone(ddl_maint, "db_maintenance.py 里找不到 v2 建索引语句")

        def norm(s: str) -> str:
            # sqlite_master 会重排空白（"entries(" -> "entries( "），DDL 比较一律
            # 忽略全部空白，只比字符序列。
            return re.sub(r"\s+", "", s)

        self.assertEqual(norm(ddl_inner), norm(ddl_maint), "建库与维护两处 DDL 漂移了")
        expected_cols = norm(
            "ON entries(seq, id, json_type(payload,'$.data.daemon_event_id'), "
            "json_extract(payload,'$.data.daemon_event_id'))"
        )
        self.assertIn(expected_cols, norm(ddl_inner))
        # 部分索引谓词必须与 v1 逐字相同（v1 DDL 已在上面 SCHEMA/维护脚本里固定）
        self.assertTrue(
            norm(ddl_inner).endswith(
                norm(
                    "WHERE category='event' AND "
                    "json_extract(payload,'$.data.daemon_event_id') IS NOT NULL"
                )
            ),
            norm(ddl_inner),
        )
        predicate = norm(SENSE_EVENT_SQL.replace("e.payload", "payload"))
        for expr in (
            "json_type(payload,'$.data.daemon_event_id')",
            "json_extract(payload,'$.data.daemon_event_id')",
        ):
            self.assertIn(expr, predicate, f"索引表达式 {expr} 不在查询谓词里")

        db = _db()
        try:
            live = db.execute(
                "SELECT sql FROM sqlite_master WHERE name=?", (daemon_wiring.SENSE_ROW_INDEX,)
            ).fetchone()[0]
        finally:
            db.close()
        self.assertEqual(
            norm(live).replace("IFNOTEXISTS", ""),
            norm(ddl_inner).replace("IFNOTEXISTS", ""),
            "sqlite_master 里的索引定义与源码登记不一致",
        )


if __name__ == "__main__":
    unittest.main()
