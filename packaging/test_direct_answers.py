"""Tests for packaging/direct_answers.py (dlg-l0)."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path

import direct_answers as da
import local_clock

NOW = local_clock.LOCAL_TZ.localize(datetime(2026, 10, 29, 12, 0, 0)) if hasattr(local_clock.LOCAL_TZ, "localize") else datetime(2026, 10, 29, 12, 0, 0, tzinfo=local_clock.LOCAL_TZ)

POSITIVES = {
    "time": [
        "现在几点",
        "现在几点了？",
        "当前时间是多少",
        "报一下时间",
        "今天星期几",
    ],
    "address": [
        "运转台地址是什么",
        "运转台在哪",
        "各系统地址",
        "给我运转台地址",
        "管理台网址是什么",
        "服务器地址是什么",
        "我的服务器地址是多少",
    ],
    "unfinished": [
        "还有什么没做完",
        "还有什么没完成？",
        "哪些还没做",
        "没做完的有哪些",
        "开发进度怎么样",
        "我还有什么没做完",
        "我还有哪些没完成？",
    ],
    "cost": [
        "余额还剩多少",
        "模型余额是多少",
        "今天花了多少钱",
        "今日花费",
        "查一下余额",
        "我还有多少钱",
        "还剩多少钱",
    ],
    "health": [
        "今天走了多少步",
        "今天我走了几步",
        "今天的步数",
        "查一下今天身体数据",
        "今天身体怎么样",
    ],
    "location": [
        "我现在在哪",
        "今天在哪",
        "今天的位置",
        "今天去了哪里",
        "查一下我现在的位置",
    ],
}

NEGATIVES = {
    "time": [
        "帮我把时间改一下",
        "现在时间不够用",
        "几点了会议开始",
        "时间安排发给我",
        "今天星期几的课取消",
    ],
    "address": [
        "帮我把运转台地址改一下",
        "地址发我一下",
        "运转台重启",
        "把控制台地址记下来",
        "系统地址格式不对",
        "服务器地址改了",
        "服务器重启一下",
    ],
    "unfinished": [
        "这个功能没做完",
        "把没做完的标记一下",
        "待办清单发我",
        "进度太慢",
        "开发任务分配一下",
        "我没做完这个",
        "我还没做完呢",
    ],
    "cost": [
        "余额不足时提醒我",
        "把余额充一下",
        "今天花费太多",
        "成本核算表发我",
        "额度调高一点",
        "我还差多少钱",
        "这个多少钱",
    ],
    "health": [
        "今天走了太多路",
        "把今天的步数记一下",
        "今天心率有点高",
        "睡眠计划发我",
        "昨天走了多少步",
    ],
    "location": [
        "今天在哪吃饭",
        "把位置发给我",
        "现在在开会",
        "地点改到会议室",
        "今天的行程安排",
    ],
}


def make_sources(root: Path) -> da.Sources:
    return da.Sources(
        hosted_systems=root / "hosted_systems.json",
        features=root / "features.json",
        cost_snapshot=root / "cost-snapshot.json",
        cost_fallback=root / "snapshot.json",
        senses_root=root / "senses",
        state_root=root,
    )


def _system(sid: str, name: str, url: str) -> dict:
    """A manifest entry shaped like the real one (id/unit/port are required)."""
    return {"id": sid, "name": name, "url": url, "unit": f"sir-{sid}", "port": 18900}


class RecognitionTest(unittest.TestCase):
    def test_positive_samples_hit_expected_intent(self) -> None:
        for intent, samples in POSITIVES.items():
            with self.subTest(intent=intent):
                self.assertGreaterEqual(len(samples), 5)
                for sample in samples:
                    with self.subTest(sample=sample):
                        self.assertEqual(da.detect(sample), intent)

    def test_negative_samples_do_not_hit(self) -> None:
        for intent, samples in NEGATIVES.items():
            with self.subTest(intent=intent):
                self.assertGreaterEqual(len(samples), 5)
                for sample in samples:
                    with self.subTest(sample=sample):
                        self.assertIsNone(da.detect(sample))


class FetcherTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.sources = make_sources(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_time_is_beijing(self) -> None:
        fact = da.fetch_time(self.sources, NOW)
        self.assertTrue(fact.ok)
        self.assertIn(local_clock.local_stamp(NOW), fact.text)
        self.assertIn("北京时间", fact.text)

    def test_address_reads_manifest(self) -> None:
        self.sources.hosted_systems.write_text(
            json.dumps(
                {
                    "portal": {"name": "运转台", "url": "https://ops.example/"},
                    "systems": [
                        _system("ledger", "账本", "https://ledger.example/"),
                        {"id": "nourl", "name": "缺地址", "unit": "sir-nourl", "port": 18902},
                    ],
                }
            ),
            encoding="utf-8",
        )
        fact = da.fetch_addresses(self.sources)
        self.assertTrue(fact.ok)
        self.assertIn("运转台：https://ops.example/", fact.text)
        self.assertIn("账本：https://ledger.example/", fact.text)
        self.assertNotIn("缺地址", fact.text)

    def test_address_dedupes_portal_listed_again_in_systems(self) -> None:
        # hosted_systems.json 里 portal 与 systems[0] 是同一条，不能答两遍。
        self.sources.hosted_systems.write_text(
            json.dumps(
                {
                    "portal": {"name": "个人运转台", "url": "https://ops.example/"},
                    "systems": [
                        _system("ops", "个人运转台", "https://ops.example/"),
                        _system("ledger", "账本", "https://ledger.example/"),
                    ],
                }
            ),
            encoding="utf-8",
        )
        fact = da.fetch_addresses(self.sources)
        self.assertTrue(fact.ok)
        self.assertEqual(fact.text.count("个人运转台：https://ops.example/"), 1)
        self.assertIn("账本：https://ledger.example/", fact.text)

    def test_address_uses_launcher_probe_snapshot(self) -> None:
        # 探活状态复用 hosted_systems.read_snapshot，不能自己再解析一份。
        self.sources.hosted_systems.write_text(
            json.dumps(
                {
                    "portal": {"name": "运转台", "url": "https://ops.example/"},
                    "systems": [_system("ledger", "账本", "https://ledger.example/")],
                }
            ),
            encoding="utf-8",
        )
        (self.root / "hosted-systems-state.json").write_text(
            json.dumps(
                {
                    "measured_at": "2026-10-29 11:58",
                    "epoch": time.time(),
                    "states": {"ledger": "未运行", "ops": "运行中"},
                }
            ),
            encoding="utf-8",
        )
        fact = da.fetch_addresses(self.sources)
        self.assertTrue(fact.ok)
        self.assertIn("账本：https://ledger.example/（未运行，2026-10-29 11:58）", fact.text)

    def test_address_stale_probe_snapshot_is_not_quoted(self) -> None:
        self.sources.hosted_systems.write_text(
            json.dumps(
                {
                    "portal": {"name": "运转台", "url": "https://ops.example/"},
                    "systems": [_system("ledger", "账本", "https://ledger.example/")],
                }
            ),
            encoding="utf-8",
        )
        (self.root / "hosted-systems-state.json").write_text(
            json.dumps(
                {
                    "measured_at": "2026-10-29 11:58",
                    "epoch": time.time() - 86400,
                    "states": {"ledger": "运行中"},
                }
            ),
            encoding="utf-8",
        )
        fact = da.fetch_addresses(self.sources)
        self.assertTrue(fact.ok)
        self.assertNotIn("运行中", fact.text)

    def test_address_unreadable_manifest_says_unknown(self) -> None:
        self.sources.hosted_systems.write_text("{not json", encoding="utf-8")
        fact = da.fetch_addresses(self.sources)
        self.assertFalse(fact.ok)
        self.assertIn("不知道", fact.text)

    def test_unfinished_uses_plain_names_and_skips_done(self) -> None:
        self.sources.features.write_text(
            json.dumps(
                {
                    "nodes": [
                        {"id": "root", "name": "全图", "status": "doing", "parent": None},
                        {"id": "a", "name": "查表直答", "status": "doing", "parent": "root"},
                        {"id": "b", "name": "定时提醒", "status": "todo", "parent": "root"},
                        {"id": "c", "name": "已完成项", "status": "done", "parent": "root"},
                        {"id": "d", "name": "语音入口", "status": "blocked", "parent": "root"},
                    ]
                }
            ),
            encoding="utf-8",
        )
        fact = da.fetch_unfinished(self.sources)
        self.assertTrue(fact.ok)
        self.assertIn("查表直答", fact.text)
        self.assertIn("定时提醒", fact.text)
        self.assertIn("语音入口", fact.text)
        self.assertNotIn("已完成项", fact.text)
        self.assertNotIn("全图", fact.text)
        self.assertIn("3 项", fact.text)

    def _write_costcap(self, *, spent: float = 1.23, cap: float = 5.0, remaining: float = 3.77,
                       day: str = "2026-10-29", generated: str = "2026-10-29T11:50:00+08:00",
                       schema: str = da.COSTCAP_SCHEMA) -> None:
        self.sources.cost_snapshot.write_text(
            json.dumps(
                {
                    "schema": schema,
                    "beijing_day": day,
                    "spent_cny": spent,
                    "cap_cny": cap,
                    "remaining_cny": remaining,
                    "generated_at": generated,
                }
            ),
            encoding="utf-8",
        )

    def test_cost_reads_costcap_snapshot(self) -> None:
        self._write_costcap()
        fact = da.fetch_cost(self.sources, NOW)
        self.assertTrue(fact.ok)
        self.assertIn("今日花费 1.23 元", fact.text)
        self.assertIn("每日上限 5 元", fact.text)
        self.assertIn("额度还剩 3.77 元", fact.text)
        self.assertIn("快照时间 2026-10-29 11:50", fact.text)

    def test_cost_stale_snapshot_says_may_be_stale_with_time(self) -> None:
        self._write_costcap(generated="2026-10-29T09:00:00+08:00")  # 3 小时前
        fact = da.fetch_cost(self.sources, NOW)
        self.assertFalse(fact.ok)
        self.assertIn("可能过期", fact.text)
        self.assertIn("快照时间 2026-10-29 09:00", fact.text)
        self.assertIn("3.0 小时前", fact.text)
        self.assertIn("不知道", fact.text)

    def test_cost_snapshot_from_another_day_is_stale(self) -> None:
        # generated_at 看着新，但 beijing_day 是昨天：不能当今天的花费说。
        self._write_costcap(day="2026-10-28", generated="2026-10-29T11:50:00+08:00")
        fact = da.fetch_cost(self.sources, NOW)
        self.assertFalse(fact.ok)
        self.assertIn("可能过期", fact.text)
        self.assertIn("2026-10-28", fact.text)

    def test_cost_snapshot_without_generated_at_is_not_fresh(self) -> None:
        self._write_costcap(generated="")
        fact = da.fetch_cost(self.sources, NOW)
        self.assertFalse(fact.ok)
        self.assertIn("没写生成时间", fact.text)

    def test_cost_falls_back_to_ops_snapshot_as_second_source(self) -> None:
        # costcap 快照 schema 不对 -> 用运转台快照，并标明是第二来源。
        self._write_costcap(schema="something-else/9")
        self.sources.cost_fallback.write_text(
            json.dumps(
                {
                    "agents": [
                        {"id": "other"},
                        {
                            "id": "cost",
                            "as_of": "2026-10-29T11:50:00+08:00",
                            "leaves": [
                                {"id": "balance", "metric": 12.34, "unit": "元"},
                                {"id": "today_cost", "metric": 0.56, "unit": "元"},
                            ],
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        fact = da.fetch_cost(self.sources, NOW)
        self.assertTrue(fact.ok)
        self.assertIn("模型余额 12.34 元", fact.text)
        self.assertIn("今日花费 0.56 元", fact.text)
        self.assertIn("第二来源", fact.text)

    def test_cost_second_source_stale_is_reported_as_stale(self) -> None:
        self.sources.cost_fallback.write_text(
            json.dumps(
                {
                    "agents": [
                        {
                            "id": "cost",
                            "as_of": "2026-10-29T05:00:00+08:00",
                            "leaves": [{"id": "balance", "metric": 3.0, "unit": "元"}],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        fact = da.fetch_cost(self.sources, NOW)
        self.assertFalse(fact.ok)
        self.assertIn("可能过期", fact.text)
        self.assertIn("快照时间 2026-10-29 05:00", fact.text)

    def test_cost_without_spend_leaf_says_unknown_for_spend(self) -> None:
        self.sources.cost_fallback.write_text(
            json.dumps({"agents": [{"id": "cost", "leaves": [{"id": "balance", "metric": 3.0, "unit": "元"}],
                                    "as_of": "2026-10-29T11:50:00+08:00"}]}),
            encoding="utf-8",
        )
        fact = da.fetch_cost(self.sources, NOW)
        self.assertTrue(fact.ok)
        self.assertIn("模型余额 3.0 元", fact.text)
        self.assertIn("今日花费：快照里没有这一项，不知道", fact.text)

    def test_cost_default_snapshot_path_follows_cost_ledger_data_root(self) -> None:
        # 默认路径必须由 cost_ledger 的规则决定，不能另写一套。
        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get(da.COSTCAP_DATA_ROOT_ENV)
            os.environ[da.COSTCAP_DATA_ROOT_ENV] = tmp
            try:
                sources = da.Sources(senses_root=Path(tmp) / "senses")
                self.assertEqual(da.cost_snapshot_path(sources), Path(tmp) / "cost-snapshot.json")
                self.assertEqual(da.state_root_path(sources), Path(tmp))
            finally:
                if old is None:
                    os.environ.pop(da.COSTCAP_DATA_ROOT_ENV, None)
                else:
                    os.environ[da.COSTCAP_DATA_ROOT_ENV] = old

    def _write_health(self) -> None:
        db_dir = self.sources.senses_root / "health"
        db_dir.mkdir(parents=True)
        db = sqlite3.connect(db_dir / "health.db")
        try:
            db.execute("CREATE TABLE points (metric TEXT, ts TEXT, qty REAL)")
            db.execute("CREATE TABLE sleep (day TEXT, sleep_start TEXT, sleep_end TEXT)")
            db.executemany(
                "INSERT INTO points VALUES (?,?,?)",
                [
                    ("step_count", "2026-10-29T08:00:00+08:00", 1000),
                    ("step_count", "2026-10-29T10:00:00+08:00", 234),
                    ("step_count", "2026-10-28T10:00:00+08:00", 9999),
                    ("resting_heart_rate", "2026-10-29T07:00:00+08:00", 58),
                ],
            )
            db.execute(
                "INSERT INTO sleep VALUES (?,?,?)",
                ("2026-10-29", "2026-10-29T00:00:00+08:00", "2026-10-29T07:00:00+08:00"),
            )
            db.commit()
        finally:
            db.close()
        self._db_dir = db_dir

    def test_health_reads_today_digest(self) -> None:
        self._write_health()
        fact = da.fetch_health(self.sources, NOW)
        self.assertTrue(fact.ok)
        self.assertIn("步数 1234 步", fact.text)
        self.assertIn("静息心率 58 次/分", fact.text)
        self.assertIn("合计 7.0 小时", fact.text)
        self.assertNotIn("9999", fact.text)

    def _write_tracks(self) -> None:
        tracks = self.sources.senses_root / "tracks"
        tracks.mkdir(parents=True)

        def props(ts: str, lon: float, lat: float) -> dict:
            return {"type": "Feature", "properties": {"timestamp": ts}, "geometry": {"coordinates": [lon, lat]}}

        batch1 = {
            "locations": [
                props("2026-10-29T09:00:00+08:00", 120.0, 30.0),
                props("2026-10-29T09:03:00+08:00", 120.0001, 30.0),
                props("2026-10-29T09:06:00+08:00", 120.0, 30.0001),
            ]
        }
        batch2 = {
            "locations": [
                props("2026-10-29T20:00:00+08:00", 121.0, 31.0),
                props("2026-10-29T20:03:00+08:00", 121.0001, 31.0),
                props("2026-10-29T20:06:00+08:00", 121.0, 31.0001),
            ]
        }
        (tracks / "2026-10-29.jsonl").write_text(
            json.dumps(batch1) + "\n" + json.dumps(batch2) + "\n", encoding="utf-8"
        )

    def test_location_reads_today_stays(self) -> None:
        self._write_tracks()
        fact = da.fetch_location(self.sources, NOW)
        self.assertTrue(fact.ok)
        self.assertIn("最后停留点", fact.text)
        self.assertIn("20:", fact.text)
        self.assertIn("今天共 2 个停留点", fact.text)


class UnknownTest(unittest.TestCase):
    def test_every_source_missing_returns_unknown_not_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sources = make_sources(Path(tmp))
            for name, fetcher in (
                ("address", da.fetch_addresses),
                ("unfinished", da.fetch_unfinished),
                ("cost", da.fetch_cost),
                ("health", da.fetch_health),
                ("location", da.fetch_location),
            ):
                with self.subTest(intent=name):
                    fact = fetcher(sources, NOW)
                    self.assertFalse(fact.ok)
                    self.assertTrue(fact.text.startswith("不知道："))
                    self.assertNotEqual(fact.text, "")

    def test_malformed_json_returns_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sources = make_sources(Path(tmp))
            sources.cost_snapshot.write_text("{not json", encoding="utf-8")
            fact = da.fetch_cost(sources)
            self.assertFalse(fact.ok)
            self.assertTrue(fact.text.startswith("不知道："))


class PromptTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.sources = make_sources(Path(self._tmp.name))
        self.sources.hosted_systems.write_text(
            json.dumps(
                {
                    "portal": {"name": "运转台", "url": "https://ops.example/"},
                    "systems": [_system("ops", "运转台", "https://ops.example/")],
                }
            ),
            encoding="utf-8",
        )
        self.prompt = "你是 JARVIS。\n用户：运转台地址是什么"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_shadow_prompt_is_byte_identical_and_records(self) -> None:
        prompt, record = da.apply_to_prompt(
            self.prompt, "运转台地址是什么", mode="shadow", sources=self.sources
        )
        self.assertEqual(prompt, self.prompt)
        self.assertEqual(prompt.encode(), self.prompt.encode())
        self.assertIsNotNone(record)
        self.assertEqual(record["mode"], "shadow")
        self.assertEqual(record["hits"][0]["intent"], "address")
        self.assertIn("https://ops.example/", record["hits"][0]["text"])

    def test_off_changes_nothing_and_records_nothing(self) -> None:
        prompt, record = da.apply_to_prompt(
            self.prompt, "运转台地址是什么", mode="off", sources=self.sources
        )
        self.assertEqual(prompt, self.prompt)
        self.assertIsNone(record)

    def test_on_injects_verified_block_with_matching_numbers(self) -> None:
        fact = da.fetch_addresses(self.sources)
        prompt, record = da.apply_to_prompt(
            self.prompt, "运转台地址是什么", mode="on", sources=self.sources
        )
        self.assertTrue(prompt.startswith(self.prompt))
        self.assertIn("已核实事实", prompt)
        self.assertIn("以下数字以此为准，不许改动", prompt)
        self.assertIn(fact.text, prompt)
        self.assertEqual(record["mode"], "on")

    def test_unrecognised_question_is_left_to_model(self) -> None:
        prompt, record = da.apply_to_prompt(self.prompt, "帮我把运转台地址改一下", mode="on", sources=self.sources)
        self.assertEqual(prompt, self.prompt)
        self.assertIsNone(record)

    def test_mode_defaults_to_shadow(self) -> None:
        old = da.os.environ.pop(da.MODE_ENV, None)
        try:
            self.assertEqual(da.mode_from_env(), "shadow")
            record_mode = da.apply_to_prompt(self.prompt, "运转台地址是什么", sources=self.sources)[1]["mode"]
            self.assertEqual(record_mode, "shadow")
        finally:
            if old is not None:
                da.os.environ[da.MODE_ENV] = old

    def test_invalid_mode_falls_back_to_shadow(self) -> None:
        da.os.environ[da.MODE_ENV] = "banana"
        try:
            self.assertEqual(da.mode_from_env(), "shadow")
        finally:
            da.os.environ.pop(da.MODE_ENV, None)


class NegativeControlTest(unittest.TestCase):
    def test_removing_conservative_threshold_makes_negatives_misfire(self) -> None:
        """Negative control: with the gate removed, weak phrases hit."""

        weak_phrases = [
            "帮我把运转台地址改一下",
            "余额不足时提醒我",
            "今天走了太多路",
            "今天在哪吃饭",
            "这个功能没做完",
        ]
        for phrase in weak_phrases:
            self.assertIsNone(da.detect(phrase), phrase)
        old = da.CONFIDENCE_THRESHOLD
        da.CONFIDENCE_THRESHOLD = 0.0
        try:
            hit = [phrase for phrase in weak_phrases if da.detect(phrase) is not None]
            self.assertGreater(len(hit), 0, "negative control did not misfire; the test has lost its teeth")
        finally:
            da.CONFIDENCE_THRESHOLD = old


if __name__ == "__main__":
    unittest.main()
