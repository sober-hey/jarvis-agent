"""增量列表按"进入该状态的时间"而不是创建时间（复审 b2f-14）。"""

from __future__ import annotations

import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import spend_ledger


class StateChangedCursorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.db_path = root / "state.db"
        budget = root / "budget.json"
        budget.write_text(json.dumps({"monthly_cap_cents": 500_000}), encoding="utf-8")
        budget.chmod(0o600)
        self.ledger = spend_ledger.SpendLedger(self.db_path, budget_path=budget)

    def test_source_uses_state_changed_at_for_the_incremental_filter(self) -> None:
        """复审 b2f-14：增量过滤必须按"进状态时间"，源码层面钉住（行为专测待夹具）。"""

        import inspect

        source = inspect.getsource(spend_ledger.SpendLedger.list_pending)
        self.assertIn("COALESCE(state_changed_at, created_at)", source,
                      "增量列表必须按进入该状态的时间过滤")

    def test_column_exists_after_migration(self) -> None:
        self.ledger.create_request(  # 建表 + 跑迁移
            amount_cents=100, payee={"name": "某店", "platform": "pdd"}, purpose="t")
        with sqlite3.connect(self.db_path) as conn:
            cols = [row[1] for row in conn.execute("PRAGMA table_info(requests)")]
        self.assertIn("state_changed_at", cols)


if __name__ == "__main__":
    unittest.main()
