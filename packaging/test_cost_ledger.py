"""cost_ledger: 汇总正确性 / 北京时间切日 / 未知价格 / 三档闸门 / 负控锚点。

数值全部手算对拍（元）：
  qwen-flash     输入 0.15 元/M，输出 1.5 元/M
  deepseek-flash 输入 2.0 元/M，输出 8 元/M
  wan2.6-t2i     0.2 元/张
  wan2.6-t2v     720P 0.6 元/秒，1080P 1.0 元/秒
未知模型默认 2.0 / 8.0 元/M（并标 price_unknown）。
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

ENTRY = Path(__file__).with_name("cost_ledger.py")
_spec = importlib.util.spec_from_file_location("cost_ledger_under_test", ENTRY)
if _spec is None or _spec.loader is None:
    raise RuntimeError("cost_ledger module missing")
cl = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = cl  # dataclasses 需要模块已登记，否则 __module__ 解析失败
_spec.loader.exec_module(cl)


def freeze_ledger_day(test: unittest.TestCase) -> None:
    # 5af6e886 bills the Beijing day, not the day the suite happens to run.
    clock = mock.patch.object(cl, "beijing_now", return_value=cl.parse_ts("2026-10-29T12:00:00+08:00"))
    clock.start()
    test.addCleanup(clock.stop)


def repo_book() -> Any:
    """仓库内 deploy/model-prices.yaml 的真实价格表（测试主口径）。"""
    return cl.PriceBook.from_file(cl.default_price_path())


def ev(ts: str, provider: str, model: str, purpose: str, **kw: Any) -> Any:
    return cl.UsageEvent(
        ts=cl.parse_ts(ts),
        provider=provider,
        model=model,
        purpose=purpose,
        **kw,
    )


class FakeStore:
    def __init__(self) -> None:
        self.items: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    def append(self, category: str, payload: dict[str, Any], **kw: Any) -> None:
        self.items.append((category, payload, kw))


class AggregateTests(unittest.TestCase):
    def test_hand_computed_total_and_splits(self) -> None:
        book = repo_book()
        events = [
            ev("2026-10-29T02:00:00+00:00", "jarvis-dashscope", "qwen-flash", "chat",
               input_tokens=1_500_000, output_tokens=500_000),
            ev("2026-10-29T03:00:00+00:00", "jarvis-deepseek", "deepseek-flash", "think",
               input_tokens=200_000, output_tokens=100_000),
            ev("2026-10-29T04:00:00+00:00", "jarvis-dashscope", "wan2.6-t2i", "image",
               units=3, unit_kind="image"),
            ev("2026-10-29T05:00:00+00:00", "jarvis-dashscope", "wan2.6-t2v", "video",
               units=10, unit_kind="second", resolution="1080P"),
        ]
        ledger = cl.aggregate(events, book)
        # 0.975 + 1.2 + 0.6 + 10.0 = 12.775
        self.assertAlmostEqual(ledger.total_cny, 12.775, places=6)
        self.assertAlmostEqual(ledger.by_purpose["chat"], 0.975, places=6)
        self.assertAlmostEqual(ledger.by_purpose["think"], 1.2, places=6)
        self.assertAlmostEqual(ledger.by_purpose["image"], 0.6, places=6)
        self.assertAlmostEqual(ledger.by_purpose["video"], 10.0, places=6)
        self.assertEqual(ledger.calls, 4)
        self.assertEqual(ledger.images, 3)
        self.assertAlmostEqual(ledger.video_seconds, 10.0, places=6)
        self.assertEqual(ledger.day, "2026-10-29")
        self.assertAlmostEqual(ledger.share("chat"), 0.975 / 12.775, places=6)

    def test_beijing_day_boundary_at_utc_1600(self) -> None:
        self.assertEqual(cl.beijing_day("2026-10-28T15:59:59+00:00"), "2026-10-28")
        self.assertEqual(cl.beijing_day("2026-10-28T16:00:00+00:00"), "2026-10-29")
        book = repo_book()
        events = [
            ev("2026-10-28T15:59:59+00:00", "p", "qwen-flash", "chat", input_tokens=1_000_000),
            ev("2026-10-28T16:00:00+00:00", "p", "qwen-flash", "chat", input_tokens=1_000_000),
        ]
        day28 = cl.aggregate(events, book, day="2026-10-28")
        day29 = cl.aggregate(events, book, day="2026-10-29")
        self.assertAlmostEqual(day28.total_cny, 0.15, places=6)
        self.assertAlmostEqual(day29.total_cny, 0.15, places=6)
        self.assertEqual(day28.calls, 1)
        self.assertEqual(day29.calls, 1)

    def test_unknown_model_never_zero(self) -> None:
        book = repo_book()
        events = [ev("2026-10-29T02:00:00+00:00", "mystery-provider", "mystery-model", "think",
                     input_tokens=1_000_000, output_tokens=1_000_000)]
        ledger = cl.aggregate(events, book)
        # 默认 2.0 + 8.0 = 10.0，绝不能是 0
        self.assertAlmostEqual(ledger.total_cny, 10.0, places=6)
        self.assertGreater(ledger.total_cny, 0.0)
        self.assertAlmostEqual(ledger.unknown_cost_cny, 10.0, places=6)
        self.assertEqual(ledger.unknown_calls, 1)
        self.assertTrue(any("mystery-model" in m for m in ledger.unknown_models))

    def test_seconds_until_midnight(self) -> None:
        # 北京时间 23:00 -> 距 00:00 还有 3600 秒
        self.assertAlmostEqual(
            cl.seconds_until_beijing_midnight("2026-10-29T15:00:00+00:00"), 3600.0, places=3
        )


class PriceFileTests(unittest.TestCase):
    def test_repo_price_file_matches_official_values(self) -> None:
        book = cl.PriceBook.from_file(cl.default_price_path())
        self.assertAlmostEqual(book.token_price("jarvis-dashscope", "qwen-flash").input_cny_per_mtok, 0.15)
        self.assertAlmostEqual(book.token_price("jarvis-dashscope", "qwen-flash").output_cny_per_mtok, 1.5)
        self.assertAlmostEqual(book.token_price("jarvis-deepseek", "deepseek-flash").input_cny_per_mtok, 2.0)
        self.assertAlmostEqual(book.token_price("jarvis-deepseek", "deepseek-flash").output_cny_per_mtok, 8.0)
        price, unknown = book.image_price("jarvis-dashscope", "wan2.6-t2i")
        self.assertAlmostEqual(price, 0.2)
        self.assertFalse(unknown)
        self.assertAlmostEqual(book.video_price("", "wan2.6-t2v", "720P")[0], 0.6)
        self.assertAlmostEqual(book.video_price("", "wan2.6-t2v", "1080P")[0], 1.0)

    def test_missing_price_file_falls_back_conservatively(self) -> None:
        book = cl.PriceBook.from_file(Path(tempfile.gettempdir()) / "definitely-not-here.yaml")
        tp = book.token_price("x", "y")
        self.assertTrue(tp.unknown)
        self.assertGreater(tp.input_cny_per_mtok, 0)
        self.assertGreater(tp.output_cny_per_mtok, 0)


class GateTests(unittest.TestCase):
    def ledger(self, spent: float) -> Any:
        led = cl.DayLedger(day="2026-10-29")
        led.total_cny = spent
        return led

    def test_three_levels_enforced(self) -> None:
        normal = cl.decide(self.ledger(0.0), mode="on", cap_cny=30.0)
        self.assertEqual(normal.level, "normal")
        self.assertAlmostEqual(normal.cadence_factor, 1.0)
        self.assertTrue(normal.allows("think"))

        # 24 元 = 80%，throttle
        throttle = cl.decide(self.ledger(24.0), mode="on", cap_cny=30.0)
        self.assertEqual(throttle.level, "throttle")
        self.assertTrue(throttle.allow_think)          # 思考仍可，但节拍拉长
        self.assertAlmostEqual(throttle.cadence_factor, 2.0)
        self.assertFalse(throttle.allow_moa)
        self.assertTrue(throttle.allow_delegation)
        self.assertFalse(throttle.allows("delegation", "normal"))
        self.assertTrue(throttle.allows("delegation", "high"))
        self.assertTrue(throttle.allows("image"))

        # 30 元 = 100%，pause
        pause = cl.decide(self.ledger(30.0), mode="on", cap_cny=30.0)
        self.assertEqual(pause.level, "pause")
        self.assertFalse(pause.allows("think"))
        self.assertFalse(pause.allows("delegation", "high"))
        self.assertFalse(pause.allows("moa"))
        self.assertFalse(pause.allows("image"))
        self.assertFalse(pause.allows("video"))

    def test_chat_always_allowed_at_every_level_and_mode(self) -> None:
        # 负控锚点：删掉 Decision.allows 里的 chat 短路，本测试必须变红。
        for mode in ("off", "shadow", "on"):
            for spent in (0.0, 24.0, 30.0, 999.0):
                d = cl.decide(self.ledger(spent), mode=mode, cap_cny=30.0)
                self.assertTrue(d.allows("chat"), f"chat blocked mode={mode} spent={spent}")
                self.assertTrue(d.chat_always_allowed)

    def test_shadow_does_not_change_behaviour(self) -> None:
        shadow = cl.decide(self.ledger(999.0), mode="shadow", cap_cny=30.0)
        self.assertFalse(shadow.enforced)
        self.assertEqual(shadow.level, "normal")
        self.assertEqual(shadow.would_level, "pause")
        self.assertAlmostEqual(shadow.cadence_factor, 1.0)
        for purpose in ("think", "delegation", "moa", "image", "video", "memory"):
            self.assertTrue(shadow.allows(purpose), purpose)

    def test_off_does_not_change_behaviour(self) -> None:
        off = cl.decide(self.ledger(999.0), mode="off", cap_cny=30.0)
        self.assertFalse(off.enforced)
        self.assertEqual(off.level, "normal")
        for purpose in ("think", "delegation", "moa", "image", "video"):
            self.assertTrue(off.allows(purpose), purpose)

    def test_env_defaults(self) -> None:
        d = cl.decide(self.ledger(0.0), environ={})
        self.assertEqual(d.mode, "shadow")       # 缺省 shadow，不是 off 也不是 on
        self.assertAlmostEqual(d.cap_cny, 30.0)  # 缺省 30 元
        d2 = cl.decide(self.ledger(0.0), environ={"JARVIS_COST_CAP_MODE": "bogus",
                                                  "JARVIS_COST_CAP_CNY": "-3"})
        self.assertEqual(d2.mode, "shadow")
        self.assertAlmostEqual(d2.cap_cny, 30.0)


class IngestTests(unittest.TestCase):
    def setUp(self) -> None:
        freeze_ledger_day(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write_traces(self, rows: list[dict[str, Any]]) -> None:
        directory = self.root / "turn-traces"
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / "current.jsonl").open("w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")

    def test_collect_traces_delegation_and_receipts(self) -> None:
        self.write_traces([
            {"ts": "2026-10-29T01:00:00+00:00", "phase": "chat", "provider": "jarvis-dashscope",
             "model": "qwen-flash", "usage": {"prompt_tokens": 1_000_000, "completion_tokens": 0}},
            {"ts": "2026-10-29T02:00:00+00:00", "phase": "inner", "provider": "jarvis-deepseek",
             "model": "deepseek-flash", "usage": {"prompt_tokens": 0, "completion_tokens": 1_000_000}},
            # 非模型调用（无 phase 映射），必须忽略
            {"ts": "2026-10-29T03:00:00+00:00", "phase": "pre_dispatch", "provider": "x",
             "model": "y", "usage": {"prompt_tokens": 999_999}},
        ])
        job = self.root / "delegation" / "task-1" / "run-1"
        job.mkdir(parents=True)
        usage_path = job / "usage.json"
        usage_path.write_text(json.dumps({
            "model": "deepseek-flash", "provider": "jarvis-deepseek",
            "total_including_auxiliary": {"estimated_cost_usd": 0.5},
        }), encoding="utf-8")
        # Delegation usage is dated by mtime, per 5af6e886.
        stamp = cl.parse_ts("2026-10-29T03:00:00+00:00").timestamp()
        os.utime(job / "usage.json", (stamp, stamp))
        cl.record_receipt(self.root, provider="jarvis-dashscope", model="wan2.6-t2i",
                          purpose="image", units=2, ts="2026-10-29T04:00:00+00:00")
        ledger = cl.current_ledger(self.root, day="2026-10-29", book=repo_book())
        # chat 0.15 + think 8.0 + delegation 0.5*7.2=3.6 + image 2*0.2=0.4
        self.assertAlmostEqual(ledger.total_cny, 0.15 + 8.0 + 3.6 + 0.4, places=6)
        self.assertAlmostEqual(ledger.by_purpose["delegation"], 3.6, places=6)
        self.assertAlmostEqual(ledger.by_purpose["image"], 0.4, places=6)
        self.assertEqual(ledger.images, 2)

    def test_collect_splits_since_filters_by_record_timestamp(self) -> None:
        self.write_traces(
            [
                {
                    "ts": "2026-10-29T01:00:00+00:00",
                    "phase": "chat",
                    "provider": "jarvis-dashscope",
                    "model": "qwen-flash",
                    "usage": {"prompt_tokens": 1_000_000, "completion_tokens": 0},
                },
                {
                    "ts": "2026-10-29T03:00:00+00:00",
                    "phase": "inner",
                    "provider": "jarvis-deepseek",
                    "model": "deepseek-flash",
                    "usage": {"prompt_tokens": 1_000_000, "completion_tokens": 0},
                },
            ]
        )
        rows = cl.collect_splits(self.root, since="2026-10-29T02:30:00+00:00")
        self.assertEqual(len(rows), 1)
        split = next(iter(rows.values()))
        self.assertEqual(split.model, "deepseek-flash")
        self.assertEqual(split.calls, 1)
        self.assertEqual(split.input_tokens, 1_000_000)

    def test_judge_backfill_row_is_never_priced_as_a_call(self) -> None:
        self.write_traces([
            {"ts": "2026-10-29T01:00:00+00:00", "phase": "chat", "provider": "jarvis-dashscope",
             "model": "qwen-flash", "usage": {"prompt_tokens": 1_000_000, "completion_tokens": 0}},
            # judge 迟到的回填行：同一次调用的注解，不是第二次模型调用
            {"ts": "2026-10-29T01:00:02+00:00", "phase": "judge", "record_kind": "judge_backfill",
             "provider": "jarvis-dashscope", "model": "qwen-flash",
             "usage": {"prompt_tokens": 1_000_000, "completion_tokens": 0}},
        ])
        ledger = cl.current_ledger(self.root, day="2026-10-29", book=repo_book())
        self.assertAlmostEqual(ledger.total_cny, 0.15, places=6)
        self.assertNotIn("judge", ledger.by_purpose)
        self.assertEqual(sum(split.calls for split in cl.collect_splits(self.root).values()), 1)

    def test_evaluate_uses_price_unknown_for_unlisted_model(self) -> None:
        self.write_traces([
            {"ts": "2026-10-29T01:00:00+00:00", "phase": "chat", "provider": "jarvis-77api",
             "model": "deepseek-v4.1-flash", "usage": {"prompt_tokens": 1_000_000, "completion_tokens": 0}},
        ])
        with mock.patch.object(cl, "beijing_now", return_value=cl.parse_ts("2026-10-29T12:00:00+08:00")):
            ledger, _decision = cl.evaluate(self.root, book=repo_book())
        self.assertGreater(ledger.total_cny, 0.0)
        self.assertAlmostEqual(ledger.unknown_cost_cny, 2.0, places=6)


class SnapshotAndEventTests(unittest.TestCase):
    def setUp(self) -> None:
        freeze_ledger_day(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def seed(self, spent_events: int) -> None:
        directory = self.root / "turn-traces"
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / "current.jsonl").open("w", encoding="utf-8") as handle:
            for _ in range(spent_events):
                handle.write(json.dumps({
                    "ts": "2026-10-29T01:00:00+00:00", "phase": "chat",
                    "provider": "jarvis-dashscope", "model": "qwen-flash",
                    "usage": {"prompt_tokens": 5_000_000, "completion_tokens": 0},
                }) + "\n")

    def test_snapshot_has_cap_spent_and_shares(self) -> None:
        self.seed(1)  # 5M * 0.15/M = 0.75 元
        with mock.patch.object(cl, "beijing_now", return_value=cl.parse_ts("2026-10-29T12:00:00+08:00")):
            ledger, decision = cl.evaluate(self.root, environ={"JARVIS_COST_CAP_MODE": "on",
                                                              "JARVIS_COST_CAP_CNY": "30"})
        path = cl.write_snapshot(self.root, ledger, decision, force=True)
        payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(payload["cap_cny"], 30.0)
        self.assertAlmostEqual(payload["spent_cny"], 0.75, places=6)
        self.assertAlmostEqual(payload["usage"]["by_purpose_share"]["chat"], 1.0, places=6)
        self.assertTrue(payload["readonly"])
        self.assertEqual(payload["schema"], "jarvis.cost_snapshot/1")

    def test_crossing_emits_once_per_level_per_day(self) -> None:
        self.seed(2)  # 6 元
        store = FakeStore()
        led = cl.DayLedger(day="2026-10-29")
        led.total_cny = 24.0  # 80%
        decision = cl.decide(led, mode="on", cap_cny=30.0)
        first = cl.emit_crossings(store, led, decision, self.root)
        second = cl.emit_crossings(store, led, decision, self.root)
        self.assertEqual([e["level"] for e in first], ["throttle"])
        self.assertEqual(second, [])  # 同一天同一档只写一次
        self.assertEqual(len(store.items), 1)
        self.assertEqual(store.items[0][2].get("source"), "cost")

        led2 = cl.DayLedger(day="2026-10-29")
        led2.total_cny = 31.0
        pause = cl.decide(led2, mode="on", cap_cny=30.0)
        third = cl.emit_crossings(store, led2, pause, self.root)
        self.assertEqual([e["level"] for e in third], ["pause"])
        self.assertEqual(len(store.items), 2)

    def test_shadow_does_not_emit(self) -> None:
        store = FakeStore()
        led = cl.DayLedger(day="2026-10-29")
        led.total_cny = 31.0
        shadow = cl.decide(led, mode="shadow", cap_cny=30.0)
        self.assertEqual(cl.emit_crossings(store, led, shadow, self.root), [])


class ThoughtCadenceTests(unittest.TestCase):
    def setUp(self) -> None:
        freeze_ledger_day(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def seed(self, chat_calls: int) -> None:
        directory = self.root / "turn-traces"
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / "current.jsonl").open("w", encoding="utf-8") as handle:
            for _ in range(chat_calls):
                handle.write(json.dumps({
                    "ts": "2026-10-29T01:00:00+00:00", "phase": "chat",
                    "provider": "jarvis-dashscope", "model": "qwen-flash",
                    "usage": {"prompt_tokens": 5_000_000, "completion_tokens": 0},
                }) + "\n")

    def test_throttle_stretches_and_shadow_does_not(self) -> None:
        self.seed(20)  # 20*0.75 = 15 元 = 50%，normal
        env_on = {"JARVIS_COST_CAP_MODE": "on", "JARVIS_COST_CAP_CNY": "30"}
        with mock.patch.object(cl, "beijing_now", return_value=cl.parse_ts("2026-10-29T12:00:00+08:00")):
            self.assertAlmostEqual(cl.adjust_thought_delay(10.0, root=self.root, environ=env_on), 10.0)
            # 提到 24 元 = 80%
            self.seed(32)  # 32*0.75 = 24 元 = 80%
            cl._LEDGER_CACHE.clear()
            cl._FILE_CACHE.clear()
            self.assertAlmostEqual(
                cl.adjust_thought_delay(10.0, root=self.root, environ=env_on), 20.0
            )
            env_shadow = {"JARVIS_COST_CAP_MODE": "shadow", "JARVIS_COST_CAP_CNY": "30"}
            self.assertAlmostEqual(
                cl.adjust_thought_delay(10.0, root=self.root, environ=env_shadow), 10.0
            )
            env_off = {"JARVIS_COST_CAP_MODE": "off", "JARVIS_COST_CAP_CNY": "30"}
            self.assertAlmostEqual(cl.adjust_thought_delay(10.0, root=self.root, environ=env_off), 10.0)


class WorkerReceiptLedgerTests(unittest.TestCase):
    def setUp(self) -> None:
        mode = mock.patch.dict(os.environ, {"JARVIS_DELEGATION_MODE": "on"})
        mode.start()
        self.addCleanup(mode.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.book = repo_book()

    def receipt(self, name: str, cost: Any, calls: Any, **extra: Any) -> None:
        path = self.root / "tasks" / "t-1" / "attempt.receipts" / f"worker-usage-{name}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "attempt_id": "attempt", "provider": "worker-test", "model": "same-model",
            "estimated_cost_usd": cost, "api_calls": calls, **extra,
        }), encoding="utf-8")
        stamp = cl.parse_ts("2026-10-29T03:00:00+00:00").timestamp()
        os.utime(path, (stamp, stamp))

    def ledger(self) -> Any:
        return cl.current_ledger(self.root, day="2026-10-29", book=self.book, ttl=0)

    def test_unknown_receipt_counts_at_least_one_call(self) -> None:
        self.receipt("unknown", None, None, cost_unknown=True, api_calls_unknown=True)
        ledger = self.ledger()
        self.assertEqual(ledger.calls, 1)
        self.assertEqual(ledger.calls_by_purpose["delegation"], 1)
        self.assertEqual(ledger.unknown_calls, 1)

    def test_known_amount_is_not_contaminated_by_same_model_unknown(self) -> None:
        self.receipt("known", 0.5, 2, cost_unknown=False)
        self.receipt("unknown", None, 3, cost_unknown=True)
        splits = list(cl.collect_splits(self.root).values())
        self.assertEqual(len(splits), 2)
        known = next(split for split in splits if not split.cost_unknown)
        self.assertEqual(known.calls, 2)
        self.assertEqual(cl.price_split(known, self.book), (3.6, False, "usd"))
        ledger = self.ledger()
        self.assertAlmostEqual(ledger.total_cny, 3.6)
        self.assertAlmostEqual(ledger.by_model["worker-test/same-model"], 3.6)
        self.assertEqual(ledger.calls, 5)
        self.assertEqual(ledger.unknown_calls, 3)
        self.assertEqual(ledger.unknown_cost_cny, 0.0)

    def test_unknown_total_and_snapshot_are_explicit_known_subtotals(self) -> None:
        self.receipt("known", 0.5, 2, cost_unknown=False)
        self.receipt("unknown", None, None, cost_unknown=True)
        ledger = self.ledger()
        payload = ledger.to_dict()
        self.assertTrue(payload["cost_unknown"])
        self.assertTrue(payload["spent_is_lower_bound"])
        self.assertEqual(payload["known_spent_cny"], 3.6)
        self.assertEqual(payload["unknown_calls"], 1)
        self.assertEqual(payload["spent_display"], "已知 3.60 元 + 1 笔未知")
        decision = cl.decide(ledger, mode="off", cap_cny=30)
        snapshot = json.loads(cl.write_snapshot(self.root, ledger, decision, force=True).read_text())
        for key in ("cost_unknown", "spent_is_lower_bound", "known_spent_cny", "unknown_calls", "spent_display"):
            self.assertEqual(snapshot[key], payload[key])

    def test_invalid_amounts_remain_unknown_and_do_not_crash_on_bad_calls(self) -> None:
        for name, value, calls in (("null", None, None), ("negative", -1, "bad"),
                                   ("nan", "NaN", -2), ("text", "bad", 0)):
            self.receipt(name, value, calls)
        ledger = self.ledger()
        self.assertEqual(ledger.calls, 4)
        self.assertEqual(ledger.unknown_calls, 4)
        self.assertTrue(ledger.to_dict()["spent_is_lower_bound"])
        self.assertEqual(ledger.to_dict()["spent_display"], "已知 0.00 元 + 4 笔未知")

    def test_known_zero_cost_stays_known(self) -> None:
        self.receipt("zero", 0, 1, cost_unknown=False)
        ledger = self.ledger()
        self.assertEqual(ledger.calls, 1)
        self.assertEqual(ledger.unknown_calls, 0)
        self.assertFalse(ledger.to_dict()["cost_unknown"])
        self.assertFalse(ledger.to_dict()["spent_is_lower_bound"])
        self.assertEqual(ledger.to_dict()["spent_display"], "0.00 元")


class RootResolutionTests(unittest.TestCase):
    """数据根解析必须覆盖生产 systemd 的 JARVIS_HOME=/var/lib/jarvis 形态。"""

    def test_loop_data_env_wins(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"JARVIS_LOOP_DATA": "/tmp/ld", "JARVIS_HOME": "/tmp/home"},
            clear=False,
        ):
            self.assertEqual(cl.default_data_root(), Path("/tmp/ld"))

    def test_jarvis_home_used_when_loop_data_env_absent(self) -> None:
        env = {k: v for k, v in os.environ.items() if k != "JARVIS_LOOP_DATA"}
        env["JARVIS_HOME"] = "/var/lib/jarvis"
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(cl.default_data_root(), Path("/var/lib/jarvis/loop-data"))

    def test_home_fallback_last(self) -> None:
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("JARVIS_LOOP_DATA", "JARVIS_HOME")
        }
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(
                cl.default_data_root(), Path.home() / ".jarvis" / "loop-data"
            )


if __name__ == "__main__":
    unittest.main()
