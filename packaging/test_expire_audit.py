"""到期扫描必须留审计并递 revision（审计 B2 finding 17）。

夹具最小化：只给 `SpendLedger` 它启动时真正需要的东西——一个 0600 的预算文件、
一个 devices 文件和能力目录；不碰网络、不碰执行器。
"""

from __future__ import annotations

import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import spend_ledger


class ExpireAuditTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.db_path = root / "state.db"
        self.budget_path = root / "budget.json"
        self.budget_path.write_text(json.dumps({"monthly_cap_cents": 500_000}), encoding="utf-8")
        self.budget_path.chmod(0o600)
        self.ledger = spend_ledger.SpendLedger(self.db_path, budget_path=self.budget_path)

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def test_expiring_a_request_writes_an_event_and_bumps_revision(self) -> None:
        request = self.ledger.create_request(
            amount_cents=100,
            payee={"name": "某某店", "platform": "pinduoduo"},
            purpose="测试",
        )
        spend_id = request["spend_id"]
        with self._conn() as conn:
            before = conn.execute(
                "SELECT revision FROM requests WHERE spend_id=?", (spend_id,)).fetchone()
            conn.execute("UPDATE requests SET expires_at=? WHERE spend_id=?",
                         ("2000-01-01T00:00:00Z", spend_id))

        # 没有公开的 sweep 入口；生产里由读路径在同一个事务内触发，这里直接调内部实现。
        with self._conn() as conn:
            self.ledger._sweep_expired(conn)  # noqa: SLF001 - 专测过期语义
            conn.commit()

        with self._conn() as conn:
            row = conn.execute(
                "SELECT state, revision FROM requests WHERE spend_id=?", (spend_id,)).fetchone()
            event = conn.execute(
                "SELECT actor, event, from_state, to_state, detail_json FROM spend_events"
                " WHERE spend_id=? AND event='expired'", (spend_id,)).fetchone()

        self.assertEqual(row["state"], "expired")
        self.assertEqual(int(row["revision"]), int(before["revision"]) + 1, "到期必须递 revision")
        self.assertIsNotNone(event, "到期必须留 spend_events 记录")
        self.assertEqual(event["actor"], "jarvis:system")
        self.assertEqual(event["from_state"], "pending")
        self.assertEqual(event["to_state"], "expired")
        self.assertEqual(json.loads(event["detail_json"])["reason"], "ttl_expired")


    def test_request_expiring_this_second_counts_as_expired(self) -> None:
        """复审 finding 18：expires_at 恰好等于当前秒时，必须已经算过期。"""

        request = self.ledger.create_request(
            amount_cents=100, payee={"name": "某某店", "platform": "pinduoduo"}, purpose="测试")
        spend_id = request["spend_id"]
        now_text = spend_ledger._utc_s(spend_ledger._now())  # noqa: SLF001
        with self._conn() as conn:
            conn.execute("UPDATE requests SET expires_at=? WHERE spend_id=?", (now_text, spend_id))
        with self._conn() as conn:
            self.ledger._sweep_expired(conn)  # noqa: SLF001
            conn.commit()
        with self._conn() as conn:
            state = conn.execute("SELECT state FROM requests WHERE spend_id=?",
                                 (spend_id,)).fetchone()["state"]
        self.assertEqual(state, "expired")


if __name__ == "__main__":
    unittest.main()
