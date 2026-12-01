"""退款可以分几次退到退完（Sir 2026-11-15 令）。"""

from __future__ import annotations

import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import spend_ledger


class PartialRefundTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.db_path = root / "state.db"
        budget = root / "budget.json"
        budget.write_text(json.dumps({"monthly_cap_cents": 500_000}), encoding="utf-8")
        budget.chmod(0o600)
        self.ledger = spend_ledger.SpendLedger(self.db_path, budget_path=budget)
        created = self.ledger.create_request(
            amount_cents=10_000, payee={"name": "某店", "platform": "pdd"}, purpose="t")
        self.spend_id = created["spend_id"]
        # 直接置为 charged（真实流程里由结算写入）
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("UPDATE requests SET state='charged' WHERE spend_id=?", (self.spend_id,))

    def _state(self) -> tuple[str, int]:
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT state, refunded_total_cents FROM requests WHERE spend_id=?",
                (self.spend_id,)).fetchone()
        return row[0], int(row[1])

    def test_partial_then_remainder_closes_the_case(self) -> None:
        self.ledger.refund(self.spend_id, 100)
        state, total = self._state()
        self.assertEqual(state, "charged", "没退完不能进终态")
        self.assertEqual(total, 100)

        self.ledger.refund(self.spend_id, 9_900)  # 退余款
        state, total = self._state()
        self.assertEqual(state, "refunded", "退满才进终态")
        self.assertEqual(total, 10_000)

        # 退完之后再退必须被拒
        with self.assertRaises(spend_ledger.SpendError):
            self.ledger.refund(self.spend_id, 1)

    def test_refund_cannot_exceed_remaining(self) -> None:
        self.ledger.refund(self.spend_id, 9_000)
        with self.assertRaises(spend_ledger.SpendError):
            self.ledger.refund(self.spend_id, 1_001)  # 超出剩余 1000

    def test_each_refund_is_audited(self) -> None:
        self.ledger.refund(self.spend_id, 500)
        self.ledger.refund(self.spend_id, 500)
        with sqlite3.connect(self.db_path) as conn:
            rows = conn.execute(
                "SELECT to_state, detail_json FROM spend_events"
                " WHERE spend_id=? AND event='refund'", (self.spend_id,)).fetchall()
        self.assertEqual(len(rows), 2, "每次退款都要留审计")
        self.assertEqual(rows[0][0], "charged")   # 部分退款：状态未变
        self.assertEqual(json.loads(rows[1][1])["refunded_total_cents"], 1_000)


    def test_monthly_figures_sum_every_refund_not_just_the_last(self) -> None:
        """b2k-2：月度退款额必须按流水逐笔累加，不能只取最后一次。"""

        self.ledger.refund(self.spend_id, 400)
        self.ledger.refund(self.spend_id, 600)
        with sqlite3.connect(self.db_path) as conn:
            month = conn.execute(
                "SELECT budget_month FROM requests WHERE spend_id=?",
                (self.spend_id,)).fetchone()[0]
            figures = self.ledger._month_figures(conn, month, 500_000)  # noqa: SLF001
        # 本笔 charged 10000，已退 400+600=1000 → 净支出必须 9000。
        # 若月度只取"最后一笔退款"（600），这里会是 9400。
        self.assertEqual(figures["month_spent_cents"], 9_000,
                         "两笔退款必须合计 1000，而不是只剩最后一笔 600")


    def test_same_idempotency_key_refunds_once(self) -> None:
        """b2m-21：同一把幂等键重试不得重复退钱。"""

        self.ledger.refund(self.spend_id, 1_000, idempotency_key="re-001")
        self.ledger.refund(self.spend_id, 1_000, idempotency_key="re-001")  # 重试
        _, total = self._state()
        self.assertEqual(total, 1_000, "重试不得累加")
        with sqlite3.connect(self.db_path) as conn:
            n = conn.execute("SELECT count(*) FROM spend_events WHERE spend_id=?"
                             " AND event='refund'", (self.spend_id,)).fetchone()[0]
        self.assertEqual(n, 1, "只应有一条退款审计")

    def test_different_keys_refund_twice(self) -> None:
        self.ledger.refund(self.spend_id, 1_000, idempotency_key="re-a")
        self.ledger.refund(self.spend_id, 1_000, idempotency_key="re-b")
        _, total = self._state()
        self.assertEqual(total, 2_000)


if __name__ == "__main__":
    unittest.main()
