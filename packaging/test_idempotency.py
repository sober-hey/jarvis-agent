"""调用方幂等键：同一笔重复提交不得生成第二笔待批（审计 B2 finding 16）。"""

from __future__ import annotations

import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import spend_ledger


class IdempotencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.db_path = root / "state.db"
        budget = root / "budget.json"
        budget.write_text(json.dumps({"monthly_cap_cents": 500_000}), encoding="utf-8")
        budget.chmod(0o600)
        self.ledger = spend_ledger.SpendLedger(self.db_path, budget_path=budget)

    def _create(self, key: str | None, amount: int = 100) -> dict:
        return self.ledger.create_request(
            amount_cents=amount,
            payee={"name": "某某店", "platform": "pinduoduo"},
            purpose="测试",
            idempotency_key=key,
        )

    def _rows(self) -> int:
        with sqlite3.connect(self.db_path) as conn:
            return conn.execute("SELECT count(*) FROM requests").fetchone()[0]

    def test_same_key_returns_the_same_request(self) -> None:
        first = self._create("order-20261115-001")
        second = self._create("order-20261115-001")
        self.assertEqual(first["spend_id"], second["spend_id"], "同一把键必须返回同一笔")
        self.assertEqual(self._rows(), 1, "不得生成第二笔待批")

    def test_different_keys_create_separate_requests(self) -> None:
        self._create("order-a")
        self._create("order-b")
        self.assertEqual(self._rows(), 2)

    def test_without_key_behaviour_is_unchanged(self) -> None:
        self._create(None)
        self._create(None)
        self.assertEqual(self._rows(), 2, "不传键时保持原有行为")

    def test_malformed_key_is_rejected(self) -> None:
        for bad in ("", "has space", "x" * 200, "bad\nkey"):
            with self.subTest(key=bad):
                with self.assertRaises(spend_ledger.SpendError):
                    self._create(bad)


if __name__ == "__main__":
    unittest.main()
