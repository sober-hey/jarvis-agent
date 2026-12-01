"""Sir 的当地时间与外联新鲜度（2026-10-28「午夜已过」事故）。

事故两面：
  * 内循环 clock 事件只带 UTC 时间戳，模型把 00:24 UTC 当成午夜；
  * 08:24 生成那条 intent 时，2.5 小时前的 low 观察仍被当成现况发出。

这些测试钉住两侧：clock 事件必须带 Asia/Shanghai 的 local 字段，
low/normal intent 过期后不得进入作者阶段，high 必须带着产生时刻与
当前北京时间交给作者。
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

import local_clock
import outreach
from inner_loop import MindStore
from inner_runtime import INSTRUCTIONS, InnerLoop
from outreach import Outreach


def _local(hour: int, minute: int = 0, *, day: int = 28) -> datetime:
    return datetime(2026, 10, day, hour, minute, tzinfo=local_clock.LOCAL_TZ)


def _intent(identity: str, urgency: str = "low") -> dict[str, object]:
    return {
        "id": identity,
        "reason": "Sir 此刻仍在活动",
        "evidence": ["evidence-1"],
        "urgency": urgency,
        "needs_response": False,
    }


def _status(root: Path, identity: str) -> str:
    with sqlite3.connect(root / "outreach.db") as db:
        return str(db.execute("SELECT status FROM intents WHERE id=?", (identity,)).fetchone()[0])


class LocalClockTests(unittest.TestCase):
    def test_utc_0024_is_0824_beijing(self) -> None:
        """故障时刻本身：00:24:01Z 是周三上午八点二十四分，不是午夜。"""
        fields = local_clock.clock_fields(datetime(2026, 10, 28, 0, 24, 1, tzinfo=UTC))
        self.assertEqual(fields, {"local": "2026-10-28 08:24 周三", "tz": "Asia/Shanghai"})

    def test_naive_stamp_is_read_as_utc(self) -> None:
        self.assertEqual(
            local_clock.local_stamp(datetime(2026, 10, 27, 16, 30)), "2026-10-28 00:30 周三"
        )

    def test_inner_prompt_says_utc_and_points_at_local(self) -> None:
        self.assertIn("UTC", INSTRUCTIONS)
        self.assertIn("data.local", INSTRUCTIONS)
        self.assertIn("北京时间", INSTRUCTIONS)


class ClockEventTests(unittest.TestCase):
    def test_step_ingests_round_and_beijing_local_together(self) -> None:
        with tempfile.TemporaryDirectory(dir=Path.home(), prefix="jarvis-clock-") as temp:
            store = MindStore(Path(temp))
            loop = InnerLoop(
                store, lambda _: {"text": "{}"}, catalog=[], max_rounds=1, executor=lambda _: {}
            )
            # The round does not need a model answer to prove what it recorded.
            loop.context = lambda **_: {"events": []}  # type: ignore[method-assign]
            loop.call_model = lambda *a, **k: None  # type: ignore[method-assign]
            loop.step()

            clock = [
                row for row in store.entries("event", 5) if row["payload"]["kind"] == "time"
            ][-1]
            data = clock["payload"]["data"]
            self.assertEqual(data["round"], 1)
            self.assertEqual(data["tz"], "Asia/Shanghai")
            # Local must describe this very entry's UTC created_at, not a constant.
            self.assertEqual(
                data["local"],
                local_clock.local_stamp(datetime.fromisoformat(clock["created_at"])),
            )
            self.assertIn("+00:00", clock["created_at"])


class IntentFreshnessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(dir=Path.home(), prefix="jarvis-fresh-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.queue = Outreach(self.root)
        self.rendered: list[dict[str, object]] = []

    def _author(self, intent: dict[str, object]) -> dict[str, object]:
        self.rendered.append(intent)
        return {"text": "Sir，有件旧事。", "generation_degraded": False}

    def _deliveries(self) -> int:
        with sqlite3.connect(self.root / "outreach.db") as db:
            return int(db.execute("SELECT count(*) FROM deliveries").fetchone()[0])

    def test_stale_low_intent_is_expired_and_never_rendered(self) -> None:
        key = self.queue.enqueue_intent(_intent("stale-low", "low"), now=_local(8, 0))
        sent = self.queue.dispatch_intents(_local(9, 1), render=self._author)

        self.assertEqual(sent, [])
        self.assertEqual(self.rendered, [], "过期想法不得进入作者阶段")
        self.assertEqual(self._deliveries(), 0)
        self.assertEqual(_status(self.root, key), "expired")
        expired = [e for e in self.queue.intent_history(key) if e["status"] == "expired"]
        self.assertEqual(len(expired), 1)
        self.assertEqual(expired[0]["reason"], "stale")
        self.assertEqual(expired[0]["ttl_minutes"], 60)
        self.assertGreaterEqual(expired[0]["age_minutes"], 60)
        self.assertEqual(expired[0]["now_local"], "2026-10-28 09:01 周三")

    def test_fresh_normal_intent_is_sent_with_its_clock(self) -> None:
        key = self.queue.enqueue_intent(_intent("fresh-normal", "normal"), now=_local(8, 0))
        sent = self.queue.dispatch_intents(_local(8, 30), render=self._author)

        self.assertEqual(len(sent), 1)
        self.assertEqual(_status(self.root, key), "sent")
        self.assertEqual(len(self.rendered), 1)
        handed = self.rendered[0]
        self.assertEqual(handed["age_minutes"], 30)
        self.assertEqual(handed["now_local"], "2026-10-28 08:30 周三")
        self.assertEqual(handed["queued_at"], _local(8, 0).isoformat())

    def test_late_high_intent_still_sends_but_is_told_when_it_was_formed(self) -> None:
        key = self.queue.enqueue_intent(_intent("late-high", "high"), now=_local(8, 0))
        sent = self.queue.dispatch_intents(_local(13, 0), render=self._author)

        self.assertEqual(len(sent), 1, "急事不过期")
        self.assertEqual(_status(self.root, key), "sent")
        handed = self.rendered[0]
        self.assertEqual(handed["age_minutes"], 300)
        self.assertEqual(handed["now_local"], "2026-10-28 13:00 周三")
        self.assertEqual(handed["queued_at"], _local(8, 0).isoformat())

    def test_shipped_ttls_match_the_incident(self) -> None:
        self.assertEqual(outreach.LOW_INTENT_TTL, timedelta(minutes=60))
        self.assertEqual(outreach.NORMAL_INTENT_TTL, timedelta(minutes=180))
        self.assertIsNone(outreach.INTENT_TTL["high"])
        self.assertIsNone(outreach.INTENT_TTL["emergency"])
        # The 2026-10-28 intent sat 2.5 hours: low must not have been sendable.
        self.assertGreater(timedelta(hours=2, minutes=30), outreach.LOW_INTENT_TTL)


if __name__ == "__main__":
    unittest.main()
