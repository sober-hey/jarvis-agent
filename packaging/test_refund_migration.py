"""旧版「一次部分退款即终态」的记录，迁移后必须恢复可退（b2m-18）。"""

from __future__ import annotations

import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import spend_ledger


class LegacyRefundMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.db_path = root / "state.db"
        self.budget = root / "budget.json"
        self.budget.write_text(json.dumps({"monthly_cap_cents": 500_000}), encoding="utf-8")
        self.budget.chmod(0o600)
        self.ledger = spend_ledger.SpendLedger(self.db_path, budget_path=self.budget)

    def _make_legacy_row(self) -> str:
        """造一条"旧版"记录：把累计列删掉、状态设成 refunded 但只退过 100。"""
        created = self.ledger.create_request(
            amount_cents=10_000, payee={"name": "某店", "platform": "pdd"}, purpose="t")
        spend_id = created["spend_id"]
        with sqlite3.connect(self.db_path) as conn:
            # 模拟旧 schema：删掉后加的累计列
            conn.execute("ALTER TABLE requests DROP COLUMN refunded_total_cents")
            conn.execute(
                "UPDATE requests SET state='refunded', refund_amount_cents=100,"
                " refund_month='2026-11' WHERE spend_id=?", (spend_id,))
        return spend_id

    def test_legacy_partial_refund_is_restored_to_refundable(self) -> None:
        spend_id = self._make_legacy_row()
        # 重新打开 → 触发迁移（补列 + 回填 + 恢复状态）
        ledger = spend_ledger.SpendLedger(self.db_path, budget_path=self.budget)
        ledger._connect()  # 触发 schema 迁移（迁移在首次连接时执行）  # noqa: SLF001
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT state, refunded_total_cents FROM requests WHERE spend_id=?",
                (spend_id,)).fetchone()
        self.assertEqual(int(row[1]), 100, "累计额应从旧字段回填")
        self.assertEqual(row[0], "charged", "未退满的旧记录必须恢复成可退")
        # 余款可以继续退
        ledger.refund(spend_id, 9_900)
        with sqlite3.connect(self.db_path) as conn:
            state = conn.execute("SELECT state FROM requests WHERE spend_id=?",
                                 (spend_id,)).fetchone()[0]
        self.assertEqual(state, "refunded")


if __name__ == "__main__":
    unittest.main()
