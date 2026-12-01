"""DBM-002：待结算感知查询的形态与查询计划守护。

背景：真实生产 mind.db（2026-10-28 副本，entries 334,841 行、其中 99,282 行
daemon_sense_merged）上，`sense_rows(pending=True)` 用 `NOT EXISTS` 相关子查询时
`count(*)` 要 1.4s、冷缓存首跑 28s，`ORDER BY seq DESC LIMIT 32` 也拿不到提前
终止。改成 `NOT IN (…已结算 event_id…)` 反连接后 1.42s→1.01s、批次 1.26s→0.93s，
结果逐行相同。

这组用例只守两件小而硬的事：
  1. 新形态与旧形态在真实形状的数据上逐行等价（缺一行算失败）；
  2. 计划里不再出现"每行探一次凭证表"的相关标量子查询，且生产代码确实用新常量。
"""

from __future__ import annotations

import inspect
import sqlite3
import sys
import unittest
from pathlib import Path

_PACKAGING = Path(__file__).resolve().parents[2] / "packaging"
if str(_PACKAGING) not in sys.path:
    sys.path.insert(0, str(_PACKAGING))

import daemon_wiring  # noqa: E402
from daemon_wiring import PENDING_SQL, SENSE_EVENT_SQL, SETTLED_SQL  # noqa: E402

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
CREATE INDEX daemon_receipt_event ON entries(
    category, json_extract(payload,'$.event_id'));
"""

RECEIPT_CATEGORIES = (
    "daemon_sense_consumed",
    "daemon_sense_suspended",
    "daemon_sense_merged",
)


def _db() -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.executescript(SCHEMA)
    return db


def _add(db: sqlite3.Connection, id_: str, category: str, payload: str, seq: int) -> None:
    db.execute(
        "INSERT INTO entries(id,seq,category,created_at,payload,refs) VALUES(?,?,?,?,?,'{}')",
        (id_, seq, category, "2026-10-27T00:00:00Z", payload),
    )


def _seed(db: sqlite3.Connection, *, sense: int = 60, settled: int = 45) -> set[str]:
    """建 sense 条感知事件，其中前 settled 条已结算；返回应留下的未结算 id。"""
    for i in range(sense):
        _add(
            db,
            f"sense-{i:03d}",
            "event",
            f'{{"kind":"time","data":{{"daemon_event_id":"e{i}"}}}}',
            i,
        )
        if i < settled:
            cat = RECEIPT_CATEGORIES[i % 3]
            _add(db, f"rcpt-{i:03d}", cat, f'{{"event_id":"sense-{i:03d}"}}', 1000 + i)
    # 干扰行：非感知 event、thought/recall 带顶层 round、无 event_id 的 event
    _add(db, "thought-round", "thought", '{"round":7,"thought":"x"}', 5000)
    _add(db, "recall-round", "recall", '{"round":7,"hits":[]}', 5001)
    _add(db, "tool-event", "event", '{"kind":"tool_result","data":{"ok":true}}', 5002)
    return {f"sense-{i:03d}" for i in range(settled, sense)}


def _ids(db: sqlite3.Connection, settlement: str) -> list[str]:
    sql = f"SELECT e.id FROM entries e WHERE {SENSE_EVENT_SQL} AND {settlement} ORDER BY e.seq"
    return [row[0] for row in db.execute(sql)]


def _plan(db: sqlite3.Connection, settlement: str) -> str:
    sql = f"EXPLAIN QUERY PLAN SELECT e.id FROM entries e WHERE {SENSE_EVENT_SQL} AND {settlement}"
    return "\n".join(row[3] for row in db.execute(sql))


class PendingSenseEquivalenceTest(unittest.TestCase):
    def test_same_rows_as_old_not_exists(self) -> None:
        db = _db()
        try:
            expected = _seed(db)
            old = _ids(db, f"NOT {SETTLED_SQL}")
            new = _ids(db, PENDING_SQL)
        finally:
            db.close()
        self.assertEqual(sorted(new), sorted(old))
        self.assertEqual(sorted(new), sorted(expected), "待结算集合必须恰好是这 15 行")

    def test_null_or_empty_receipt_event_id_does_not_hide_rows(self) -> None:
        """凭证里 event_id 为 NULL/空串时，NOT IN 的 NULL 语义不能把结果变成空集。"""
        db = _db()
        try:
            expected = _seed(db, sense=10, settled=3)
            _add(db, "rcpt-null", "daemon_sense_merged", '{"event_id":null}', 2000)
            _add(db, "rcpt-empty", "daemon_sense_merged", '{"summary_id":"s"}', 2001)
            old = _ids(db, f"NOT {SETTLED_SQL}")
            new = _ids(db, PENDING_SQL)
        finally:
            db.close()
        self.assertEqual(sorted(new), sorted(expected))
        self.assertEqual(sorted(new), sorted(old))

    def test_rows_are_subset_of_sense_events_only(self) -> None:
        db = _db()
        try:
            _seed(db)
            new = set(_ids(db, PENDING_SQL))
        finally:
            db.close()
        self.assertNotIn("thought-round", new)
        self.assertNotIn("recall-round", new)
        self.assertNotIn("tool-event", new)


class PendingSensePlanTest(unittest.TestCase):
    def test_new_form_has_no_correlated_receipt_probe(self) -> None:
        db = _db()
        try:
            new_plan = _plan(db, PENDING_SQL)
            old_plan = _plan(db, f"NOT {SETTLED_SQL}")
        finally:
            db.close()
        self.assertIn("LIST SUBQUERY", new_plan)
        self.assertEqual(
            new_plan.count("CORRELATED SCALAR SUBQUERY"),
            2,
            "只允许 json_each 和 park 重开凭证各一个（后者只对已 park 的事件执行，成本随 park 数，"
            "不随 10 万条已消费凭证）；多出来的就是逐行探凭证表:\n" + new_plan,
        )
        self.assertIn("SEARCH reopened", new_plan)
        self.assertGreaterEqual(
            old_plan.count("CORRELATED SCALAR SUBQUERY"),
            2,
            "旧形态应当有两个相关子查询（json_each + 凭证），这是负控的锚点",
        )

    def test_production_call_sites_use_pending_sql(self) -> None:
        source = inspect.getsource(daemon_wiring.sense_rows)
        self.assertIn("PENDING_SQL", source)
        self.assertNotIn("NOT {SETTLED_SQL}", source)


if __name__ == "__main__":
    unittest.main()
