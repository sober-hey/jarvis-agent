"""暂停通知节流的契约：同类问题 6 小时内只发一封，但事实一条不丢。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import notice_throttle as nt

T0 = 1_800_000_000.0


class ThrottleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_first_notice_is_allowed(self) -> None:
        self.assertTrue(nt.allow(self.root, "redteam_rejected", now=T0))

    def test_same_reason_within_window_is_suppressed(self) -> None:
        self.assertTrue(nt.allow(self.root, "redteam_rejected", now=T0))
        for i in range(1, 5):  # 今天就是这样：5 个任务 → 5 封邮件
            self.assertFalse(nt.allow(self.root, "redteam_rejected", now=T0 + i * 10))

    def test_different_reason_is_its_own_bucket(self) -> None:
        self.assertTrue(nt.allow(self.root, "redteam_rejected", now=T0))
        self.assertTrue(nt.allow(self.root, "worker_crash_exhausted", now=T0 + 5))

    def test_window_expiry_allows_again_and_carries_count(self) -> None:
        self.assertTrue(nt.allow(self.root, "redteam_rejected", now=T0))
        nt.allow(self.root, "redteam_rejected", now=T0 + 60)
        nt.allow(self.root, "redteam_rejected", now=T0 + 120)
        later = T0 + nt.DEFAULT_WINDOW_SECONDS + 1
        self.assertTrue(nt.allow(self.root, "redteam_rejected", now=later))
        state = nt.summary(self.root)["redteam_rejected"]
        self.assertEqual(state["carried_from_previous"], 2)  # 被压下去的 2 条有账
        self.assertEqual(state["suppressed"], 0)

    def test_dry_run_does_not_record(self) -> None:
        nt.allow(self.root, "x", now=T0)
        self.assertFalse(nt.allow(self.root, "x", now=T0 + 1, record_suppression=False))
        self.assertEqual(nt.summary(self.root)["x"]["suppressed"], 0)

    def test_corrupt_state_does_not_block_notifications(self) -> None:
        nt.state_path(self.root).write_text("not json", encoding="utf-8")
        self.assertTrue(nt.allow(self.root, "redteam_rejected", now=T0))

    def test_unwritable_root_fails_open(self) -> None:
        """状态写不进去 → 宁可多一封，不可漏一封。"""
        ro = Path(self.tmp.name) / "ro"
        ro.mkdir()
        (ro / nt.STATE_NAME).mkdir()  # 让 replace 失败
        self.assertTrue(nt.allow(ro, "redteam_rejected", now=T0))


if __name__ == "__main__":
    unittest.main()
