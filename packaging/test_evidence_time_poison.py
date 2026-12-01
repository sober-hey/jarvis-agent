"""回归：未来时间戳的证据不得让整轮认知失败（事故 20261029-230053）。

两处独立防线，分别对应事故的两半：
  1. 生产端：senses 摘要把「未来」的 sampled_at 钳到摄入时刻（并留证
     sampled_at_reported / clock_skew_clamped），不再产出一条永远无法
     用于信念更新的证据行。
  2. 消费端：即便账本里已经躺着一条（历史遗留的）未来时间证据行，
     curiosity.update 只丢这一条并留审计+回执，不能把整轮所有信念更新
     （以及内心独白）一起炸掉、并因为没回执而每轮重犯。
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

import capabilities
from curiosity import Curiosity
from inner_loop import MindStore

FUTURE = (datetime.now(UTC) + timedelta(days=365)).isoformat()
# 合理的时钟漂移/周期末戳：日内摘要的 23:59:59 或设备时钟走快几小时。
PLAUSIBLE_SKEW = (datetime.now(UTC) + timedelta(hours=9)).isoformat()


class FutureStampProducedBySensesTests(unittest.TestCase):
    """防线 1：摘要层不得把未来时间戳当 sampled_at 交出去。"""

    def test_future_sensor_stamp_is_clamped_to_ingest_moment(self) -> None:
        summary = capabilities.summarize_event("activitywatch", "app_usage", {}, PLAUSIBLE_SKEW)
        self.assertEqual(summary["status"], "available")
        sampled = datetime.fromisoformat(summary["sampled_at"])
        self.assertLessEqual(
            sampled,
            datetime.now(UTC),
            "未来 sampled_at 必须被钳制，否则证据校验必然拒绝（Invalid evidence time）",
        )
        # 不能悄悄丢证据：原始上报值与钳制标记都要留痕，供审计/复盘核对跳变。
        self.assertEqual(summary["sampled_at_reported"], PLAUSIBLE_SKEW)
        self.assertIs(summary["clock_skew_clamped"], True)

    def test_period_end_digest_stamp_is_clamped_not_refused(self) -> None:
        """生产形状：health_daily 按 day T23:59:59Z 打戳，当天生成必然在未来。"""
        day = datetime.now(UTC).date().isoformat()
        reported = f"{day}T23:59:59+00:00"
        summary = capabilities.summarize_event("digest:health", "health_daily", {"day": day}, reported)
        self.assertEqual(summary["status"], "available", "周期末戳是预期形状，不能被判成故障")
        self.assertLessEqual(datetime.fromisoformat(summary["sampled_at"]), datetime.now(UTC))
        if datetime.fromisoformat(reported) > datetime.now(UTC):
            self.assertEqual(summary["sampled_at_reported"], reported)
            self.assertIs(summary["clock_skew_clamped"], True)

    def test_absurd_future_stamp_is_refused_but_keeps_comparable_stamp(self) -> None:
        """钳制必须有上界（否则伪造的远期戳等于「现在」的有效证据），
        但拒收不能表现为 sampled_at=None：既有契约要求未来戳返回可比较的
        字符串（test_inner_loop.CapabilityTests 里 `assertLess(future["sampled_at"], "2999")`），
        可用性只由 status/reason 决定。"""
        summary = capabilities.summarize_event("activitywatch", "app_usage", {}, FUTURE)
        self.assertEqual(summary["status"], "unavailable")
        self.assertEqual(summary["reason"], "clock_skew_exceeds_bound")
        self.assertIsInstance(summary["sampled_at"], str, "拒收也要给出可比较的字符串")
        self.assertLessEqual(datetime.fromisoformat(summary["sampled_at"]), datetime.now(UTC))
        self.assertLess(summary["sampled_at"], FUTURE)
        self.assertIs(summary["sampled_at_informational"], True, "这个戳只是信息性的，不是采样事实")
        self.assertFalse(summary.get("clock_skew_clamped", False))
        self.assertEqual(summary["sampled_at_reported"], FUTURE, "越界戳仍要留痕供排查")


class _MindFixture(unittest.TestCase):
    """MindStore + Curiosity 的公共装配（复刻生产 context 形状）。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(dir=Path.home())
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.root.chmod(0o700)
        self.store = MindStore(self.root)
        self.catalog = capabilities.catalog(adapters=[])
        self.curiosity = Curiosity(self.store)

    def _context(self):
        # 复刻生产装配：inner_runtime.py:1247-1257 把 catalog 以
        # "capabilities" 混进 curiosity 的 context 流，event_evidence 靠它
        # 反查能力；少了这一项就不是生产形状。
        context = self.curiosity.context([], self.catalog, 1)
        context["capabilities"] = self.catalog
        return context

    def _relevance(self, context):
        """按 validate_matrix 的要求给出完整矩阵（候选 × 全部能力）。"""
        candidates = [r["belief_id"] for r in context["relevance_candidates"]]
        caps = [c["id"] for c in self.catalog]
        return [
            {
                "belief_id": belief_id,
                "capability_id": cap_id,
                "score": 0.5,
                "reason": "test matrix",
            }
            for belief_id in candidates
            for cap_id in caps
        ]


class PoisonedEvidenceRowIsolationTests(_MindFixture):
    """防线 2：单条坏证据行只降级自己，不能拖垮整轮。"""

    def _legacy_poison_row(self) -> str:
        """模拟修复前已落库的一行：activitywatch 证据的 sampled_at 在未来。

        直接 store.ingest（绕过 summarize_event 的钳制），因为要复现的是
        账本里已经存在的历史坏行，而不是此后的生产路径。
        """
        payload = {
            "sense_event": {
                "source": "activitywatch",
                "kind": "app_usage",
                "observed_at": FUTURE,
                "payload": {
                    "source": "activitywatch",
                    "kind": "app_usage",
                    "status": "available",
                    "sampled_at": FUTURE,
                },
                "background_only": False,
            }
        }
        event = self.store.ingest("tool_result", payload, source="senses:activitywatch")
        return str(event["id"])

    def test_bad_evidence_row_does_not_abort_round_and_is_acknowledged(self) -> None:
        poison_id = self._legacy_poison_row()
        good = self.store.ingest("conversation", {"text": "我今天在写自愈补丁"}, source="chat")
        good_id = str(good["id"])

        context = self._context()
        pending = {o["id"]: o for o in context["pending_observations"]}
        self.assertIn(poison_id, pending)
        poison_belief = pending[poison_id]["payload"]["data"]["belief_id"]
        good_belief = pending[good_id]["payload"]["data"]["belief_id"]

        poison_update = {
            "origin_id": poison_id,
            "belief_id": poison_belief,
            "subject": "person",
            "attribute": "activity",
            "value": "coding",
            "importance": 0.7,
            "conflict": False,
        }
        good_update = {
            "origin_id": good_id,
            "belief_id": good_belief,
            "subject": "person",
            "attribute": "current_work",
            "value": "写自愈补丁",
            "importance": 0.6,
            "conflict": False,
        }

        # 关键断言：坏行在前也不能抛出，且好行照常生效。
        self.curiosity.update(
            [poison_update, good_update], context, relevance=self._relevance(context)
        )

        values = {b["value"] for b in self.store.beliefs()}
        self.assertIn("写自愈补丁", values, "同轮的正常更新必须照常落库")

        degraded = self.store.recent("validation_degraded", 20)
        reasons = [d["payload"].get("reason") for d in degraded]
        self.assertIn("Invalid evidence time", reasons, "坏行必须留审计，不能静默吞掉")
        entry = next(d for d in degraded if d["payload"].get("reason") == "Invalid evidence time")
        self.assertEqual(entry["payload"]["action"], "belief_update_dropped")
        self.assertEqual(entry["payload"]["origin_id"], poison_id)

        acks = [
            a
            for a in self.store.recent("belief_origin", 20)
            if a["payload"].get("origin_id") == poison_id
        ]
        self.assertEqual(len(acks), 1)
        self.assertEqual(acks[0]["payload"]["status"], "rejected_invalid_evidence")

        # 回执必须让该行不再被下一轮选中，否则每轮都重犯。
        next_context = self._context()
        self.assertNotIn(poison_id, {o["id"] for o in next_context["pending_observations"]})

    def test_unavailable_summary_row_is_inert_not_poisonous(self) -> None:
        """拒收路径的产物（status=unavailable / observed_at=None）不得成为待处理观察。

        生产摄入路径不管 summary["status"] 都会落账，所以账本里会出现
        observed_at=None 的行；context 必须把它判成"无证据"，既不能塞给模型
        当样本，也不能在解析 None 时崩掉整轮。
        """
        payload = {
            "sense_event": {
                "source": "activitywatch",
                "kind": "app_usage",
                "observed_at": None,
                "payload": {
                    "source": "activitywatch",
                    "kind": "app_usage",
                    "status": "unavailable",
                    "reason": "clock_skew_exceeds_bound",
                    "sampled_at": None,
                    "sampled_at_reported": FUTURE,
                },
                "background_only": False,
            }
        }
        event = self.store.ingest("tool_result", payload, source="senses:activitywatch")
        event_id = str(event["id"])
        good = self.store.ingest("conversation", {"text": "继续自愈"}, source="chat")
        good_id = str(good["id"])

        context = self._context()
        pending_ids = {o["id"] for o in context["pending_observations"]}
        self.assertNotIn(event_id, pending_ids, "无有效时间的摘要行不能当证据喂给模型")
        self.assertIn(good_id, pending_ids)

        self.curiosity.update(
            [
                {
                    "origin_id": good_id,
                    "belief_id": next(
                        o["payload"]["data"]["belief_id"]
                        for o in context["pending_observations"]
                        if o["id"] == good_id
                    ),
                    "subject": "person",
                    "attribute": "current_work",
                    "value": "继续自愈",
                    "importance": 0.6,
                    "conflict": False,
                }
            ],
            context,
            relevance=self._relevance(context),
        )
        self.assertIn("继续自愈", {b["value"] for b in self.store.beliefs()})

    def test_tool_result_for_missing_belief_is_dropped_not_fatal(self) -> None:
        """工具结果指向一个已不存在/从未建立的信念：同一类「单条坏行拖垮整轮」。

        旧代码此处 `next(b for b ...)` 抛 StopIteration，绕过所有 ValueError
        处理，整轮认知连带内心独白一起失败，且每轮重试都重犯。
        """
        stale_id = "tool:" + "1" * 24
        event = self.store.ingest(
            "tool_result",
            {
                "belief_id": stale_id,
                "result": {"status": "available", "sampled_at": "2026-10-29T00:00:00+00:00"},
            },
            source="web_search",
        )
        event_id = str(event["id"])
        good = self.store.ingest("conversation", {"text": "我在修自愈"}, source="chat")
        good_id = str(good["id"])

        context = self._context()
        pending = {o["id"]: o for o in context["pending_observations"]}
        self.assertIn(event_id, pending)
        self.assertNotIn(stale_id, {b["belief_id"] for b in self.store.beliefs()})

        self.curiosity.update(
            [
                {
                    "origin_id": event_id,
                    "belief_id": stale_id,
                    "subject": "person",
                    "attribute": "web",
                    "value": "stale",
                    "importance": 0.5,
                    "conflict": False,
                },
                {
                    "origin_id": good_id,
                    "belief_id": pending[good_id]["payload"]["data"]["belief_id"],
                    "subject": "person",
                    "attribute": "current_work",
                    "value": "我在修自愈",
                    "importance": 0.6,
                    "conflict": False,
                },
            ],
            context,
            relevance=self._relevance(context),
        )

        self.assertIn("我在修自愈", {b["value"] for b in self.store.beliefs()})
        reasons = [d["payload"].get("reason") for d in self.store.recent("validation_degraded", 20)]
        self.assertIn("Unknown observation target", reasons)
        acks = [
            a
            for a in self.store.recent("belief_origin", 20)
            if a["payload"].get("origin_id") == event_id
        ]
        self.assertEqual([a["payload"]["status"] for a in acks], ["rejected_invalid_evidence"])


class RefusedSummaryIsNeverEvidenceTests(_MindFixture):
    """拒收摘要（越界未来戳）：仍给可比较的 sampled_at，但绝不成为证据。

    第 2 轮复审要求两件事同时成立：既有断言
    `assertLess(future["sampled_at"], "2999")` 原样通过（所以拒收也必须
    返回字符串），而这条摘要不能变成待处理观察（所以可用性只由
    status/reason 决定）。
    """

    def test_refused_summary_is_stamped_but_not_pending_evidence(self) -> None:
        summary = capabilities.summarize_event(
            "digest:health", "health_daily", {"day": "2999-01-01"}, FUTURE
        )
        # 1) 既有契约：未来戳的 sampled_at 必须是与 "2999" 可比较的字符串，
        #    且不得仍停留在未来（否则等于把伪造戳当事实）。
        self.assertIsInstance(summary["sampled_at"], str)
        self.assertLess(summary["sampled_at"], "2999")
        self.assertLessEqual(datetime.fromisoformat(summary["sampled_at"]), datetime.now(UTC))
        # 2) fail-closed：可归因 + 不可用。
        self.assertEqual(summary["status"], "unavailable")
        self.assertEqual(summary["reason"], "clock_skew_exceeds_bound")
        self.assertIs(summary["sampled_at_informational"], True)

        # 按生产摄入形状落账（inner_runtime.InnerLoop.ingest 用 sampled_at 当 observed_at）。
        event = self.store.ingest(
            "tool_result",
            {
                "sense_event": {
                    "source": summary["source"],
                    "kind": summary.get("kind", "health_daily"),
                    "observed_at": summary["sampled_at"],
                    "payload": summary,
                    "background_only": False,
                }
            },
            source="senses:" + summary["source"],
        )
        event_id = str(event["id"])
        good = self.store.ingest("conversation", {"text": "越界戳之后照常认知"}, source="chat")
        good_id = str(good["id"])

        # 3) 不是证据：context 不把它当待处理观察，同批其他行照常。
        context = self._context()
        pending = {o["id"]: o for o in context["pending_observations"]}
        self.assertNotIn(event_id, pending, "status!=available 的摘要不得进入待处理证据")
        self.assertIn(good_id, pending)

        self.curiosity.update(
            [
                {
                    "origin_id": good_id,
                    "belief_id": pending[good_id]["payload"]["data"]["belief_id"],
                    "subject": "person",
                    "attribute": "current_work",
                    "value": "越界戳之后照常认知",
                    "importance": 0.6,
                    "conflict": False,
                }
            ],
            context,
            relevance=self._relevance(context),
        )
        self.assertIn("越界戳之后照常认知", {b["value"] for b in self.store.beliefs()})


class ProductionDigestRowReplayTests(_MindFixture):
    """回放生产正在重复犯的那一行（事故 20261029-230053）。

    形状：digest:health / health_daily / 生产者按 UTC 日末打的
    `day T23:59:59Z`——CST 凌晨产出当日摘要时，这个戳比摄入时刻超前约
    8.75 小时。账本里已经躺着的这种行（修复前落库）不能每轮重犯：
    拒一次即回执、下一轮不再重试、同批其他行照常更新。
    """

    def _production_shape_stamp(self) -> tuple[str, str]:
        """造一个「当前时刻之后若干小时」的 day T23:59:59Z 戳。"""
        now = datetime.now(UTC)
        day = now.date() if now.hour < 17 else (now + timedelta(days=1)).date()
        return day.isoformat(), f"{day.isoformat()}T23:59:59+00:00"

    def test_production_digest_row_is_rejected_once_and_not_retried(self) -> None:
        day, stamp = self._production_shape_stamp()
        advance = datetime.fromisoformat(stamp) - datetime.now(UTC)
        self.assertGreater(advance, timedelta(hours=6), "回放前提：这是未来戳")
        self.assertLess(advance, timedelta(hours=48), "回放前提：仍在钳制上界内")

        # 新行不会再这样产生：生产路径把周期末戳钳到摄入时刻后判可用。
        fresh = capabilities.summarize_event("digest:health", "health_daily", {"day": day}, stamp)
        self.assertEqual(fresh["status"], "available", "周期末戳不是故障，应被钳制而不是拒收")
        self.assertLessEqual(datetime.fromisoformat(fresh["sampled_at"]), datetime.now(UTC))

        # 历史坏行：修复前已落库，verified_at=未来戳（绕开钳制直接落账）。
        poison = self.store.ingest(
            "tool_result",
            {
                "sense_event": {
                    "source": "digest:health",
                    "kind": "health_daily",
                    "observed_at": stamp,
                    "payload": {
                        "source": "digest:health",
                        "kind": "health_daily",
                        "status": "available",
                        "sampled_at": stamp,
                        "digest": {"day": day},
                    },
                    "background_only": False,
                }
            },
            source="senses:digest:health",
        )
        poison_id = str(poison["id"])
        good = self.store.ingest("conversation", {"text": "日摘要坏行不挡我"}, source="chat")
        good_id = str(good["id"])

        context = self._context()
        pending = {o["id"]: o for o in context["pending_observations"]}
        self.assertIn(poison_id, pending, "历史坏行本来就在待处理里（这就是事故形状）")
        poison_belief = pending[poison_id]["payload"]["data"]["belief_id"]
        good_belief = pending[good_id]["payload"]["data"]["belief_id"]

        self.curiosity.update(
            [
                {
                    "origin_id": poison_id,
                    "belief_id": poison_belief,
                    "subject": "person",
                    "attribute": "health",
                    "value": "日摘要",
                    "importance": 0.5,
                    "conflict": False,
                },
                {
                    "origin_id": good_id,
                    "belief_id": good_belief,
                    "subject": "person",
                    "attribute": "current_work",
                    "value": "日摘要坏行不挡我",
                    "importance": 0.6,
                    "conflict": False,
                },
            ],
            context,
            relevance=self._relevance(context),
        )

        # 1) 同批其他行照常更新。
        self.assertIn("日摘要坏行不挡我", {b["value"] for b in self.store.beliefs()})
        # 2) 坏行只被拒一次，且留审计、有回执。
        degraded = self.store.recent("validation_degraded", 20)
        reasons = [d["payload"].get("reason") for d in degraded]
        self.assertIn("Invalid evidence time", reasons)
        entry = next(d for d in degraded if d["payload"].get("reason") == "Invalid evidence time")
        self.assertEqual(entry["payload"]["origin_id"], poison_id)
        acks = [
            a["payload"]
            for a in self.store.recent("belief_origin", 20)
            if a["payload"].get("origin_id") == poison_id
        ]
        self.assertEqual([a["status"] for a in acks], ["rejected_invalid_evidence"])
        # 3) 下一轮不再重试（回执把它从待处理里去掉）。
        self.assertNotIn(poison_id, {o["id"] for o in self._context()["pending_observations"]})


if __name__ == "__main__":
    unittest.main()
