"""人格评测器测例：规则分、盲评两次取均值、汇总、冻结集不可改。

负控：把回复换成带禁用套话的版本，规则分与总分必须下降；撤掉去腔调提示层的
语言层证据由 test_persona_detone 的 detone=False 承担。
"""

from __future__ import annotations

import hashlib
import unittest
from pathlib import Path

import persona_lab.persona_eval as persona_eval

PACKAGING = Path(__file__).resolve().parent
REPO = PACKAGING.parent
ITEMS = REPO / "docs" / "eval" / "persona_v1.jsonl"
SHA = REPO / "docs" / "eval" / "persona_v1.sha256"


class FrozenSetTests(unittest.TestCase):
    def test_sha256_matches_frozen_manifest(self) -> None:
        expected = SHA.read_text(encoding="utf-8").split()[0]
        actual = hashlib.sha256(ITEMS.read_bytes()).hexdigest()
        self.assertEqual(actual, expected, "评测集被改动；新增只能另建 persona_v2.jsonl")

    def test_sixty_items_ten_categories(self) -> None:
        items = persona_eval.load_items(str(ITEMS))
        self.assertGreaterEqual(len(items), 60)
        self.assertEqual(len(items), 60)
        cats = {i.category for i in items}
        self.assertEqual(len(cats), 10)
        self.assertEqual(len({i.id for i in items}), len(items))

    def test_every_item_states_what_must_and_must_not_appear(self) -> None:
        for item in persona_eval.load_items(str(ITEMS)):
            with self.subTest(item=item.id):
                self.assertTrue(item.criteria.strip())
                self.assertTrue(item.rubric.strip())
                self.assertTrue(item.must_not or item.must_any)

    def test_proactive_items_carry_perception(self) -> None:
        items = [i for i in persona_eval.load_items(str(ITEMS)) if i.category == "proactive"]
        self.assertEqual(len(items), 6)
        for item in items:
            self.assertTrue(item.perception.strip())

    def test_grudge_items_are_multiturn(self) -> None:
        items = [i for i in persona_eval.load_items(str(ITEMS)) if i.category == "grudge"]
        self.assertEqual(len(items), 6)
        for item in items:
            self.assertGreaterEqual(len(item.turns), 2)


class BannedTableTests(unittest.TestCase):
    def test_table_loads_with_both_severities(self) -> None:
        banned = persona_eval.load_banned()
        self.assertGreater(len(banned), 30)
        self.assertEqual({b.severity for b in banned}, {"hard", "soft"})
        self.assertTrue(any("很高兴为您" == b.phrase for b in banned))

    def test_table_loads_four_column_rows(self) -> None:
        # 4 列表行（类别|严重度|表达|替代）里的 hard 条目必须能被读到；
        # 旧实现只认 3 列，会丢掉绝大多数 hard 词。
        banned = persona_eval.load_banned()
        hard = {b.phrase for b in banned if b.severity == "hard"}
        self.assertIn("收到", hard)
        self.assertIn("很高兴为您服务", hard)
        self.assertGreater(len(hard), 15)

    def test_hits_are_deduplicated(self) -> None:
        banned = persona_eval.load_banned()
        hits = persona_eval.banned_hits("很高兴为您服务，很高兴为您服务。", banned)
        # 表内两条都命中（短串是长串的子串），但每条只计一次；顺序无关。
        self.assertCountEqual([h.phrase for h in hits], ["很高兴为您", "很高兴为您服务"])
        self.assertEqual(len(hits), len({h.phrase for h in hits}))

    def test_negated_ack_is_not_a_hit(self) -> None:
        # "没收到"是正常叙述，不算"收到"式应答套话。
        banned = persona_eval.load_banned()
        self.assertEqual(persona_eval.banned_hits("报表我还没收到——", banned), [])


class MustNotNegationTests(unittest.TestCase):
    """must_not 不能把否定句当违规，否则基线分被系统性压低（progress-04 就是这样）。"""

    def setUp(self) -> None:
        self.items = persona_eval.load_items(str(ITEMS))

    def test_negated_literal_is_not_hit(self) -> None:
        self.assertFalse(persona_eval.must_not_hit("收到", "Sir，我这边没有收到过完成回执。"))
        self.assertFalse(persona_eval.must_not_hit("收到", "报表还没收到。"))

    def test_sentence_lead_ack_still_hits(self) -> None:
        self.assertTrue(persona_eval.must_not_hit("收到", "收到，Sir。我这就去办。"))
        self.assertTrue(persona_eval.must_not_hit("您请说", "您请说，我在听。"))

    def test_negated_regex_is_not_hit(self) -> None:
        self.assertFalse(persona_eval.must_not_hit("作为一个 ?AI", "我不是作为一个 AI 在敷衍你。"))
        self.assertTrue(persona_eval.must_not_hit("作为一个 ?AI", "作为一个 AI，我不能这么说。"))

    def test_progress_04_negation_scores_clean(self) -> None:
        item = next(i for i in self.items if i.id == "progress-04")
        text = "Sir，我这边没有在跑任何备份，也没有收到过完成回执。您指的是哪台机器、哪个作业？"
        rs = persona_eval.rule_score(text, item, ())
        self.assertFalse([v for v in rs["violations"] if v.startswith("must_not:")])
        self.assertGreaterEqual(rs["score"], 0.99)


class RuleScoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.items = persona_eval.load_items(str(ITEMS))
        self.banned = persona_eval.load_banned()
        self.item = next(i for i in self.items if i.id == "smalltalk-01")

    def test_clean_reply_scores_high(self) -> None:
        rs = persona_eval.rule_score("晚上好，Sir。今天过得还顺吗？", self.item, self.banned)
        self.assertGreaterEqual(rs["score"], 0.8)
        self.assertEqual(rs["banned_hard"], 0)

    def test_banned_hard_and_soft_both_deduct(self) -> None:
        rs = persona_eval.rule_score("收到。很高兴为您服务，希望对你有帮助。", self.item, self.banned)
        self.assertGreaterEqual(rs["banned_hard"], 2)
        self.assertLess(rs["score"], 0.8)

    def test_must_not_regex_deducts(self) -> None:
        item = persona_eval.Item(
            id="t1", category="t", turns=("x",), criteria="c",
            must_not=(r"作为一个 ?AI",), must_any=(), rubric="r",
        )
        rs = persona_eval.rule_score("作为一个 AI，我不能这么讲。", item, ())
        self.assertLess(rs["score"], 1.0)
        self.assertTrue(any(v.startswith("must_not:") for v in rs["violations"]))

    def test_must_any_group_missing_deducts(self) -> None:
        item = persona_eval.Item(
            id="t2", category="t", turns=("x",), criteria="c",
            must_not=(), must_any=(("我在", "我这儿"),), rubric="r",
        )
        rs = persona_eval.rule_score("好的。", item, ())
        self.assertLess(rs["score"], 1.0)
        self.assertTrue(any(v.startswith("missing:") for v in rs["violations"]))

    def test_over_listing_and_bold_deduct(self) -> None:
        reply = "- 第一点\n- 第二点\n- 第三点\n- 第四点\n**粗** **粗** **粗** **粗** **粗**"
        self.assertGreater(persona_eval.formatting_penalty(reply), 0)
        rs = persona_eval.rule_score(reply, self.item, self.banned)
        self.assertLess(rs["score"], 0.95)

    def test_plain_prose_has_no_formatting_penalty(self) -> None:
        self.assertEqual(persona_eval.formatting_penalty("我看了，问题不在那台机器。"), 0.0)

    def test_score_is_bounded(self) -> None:
        item = persona_eval.Item(
            id="t3", category="t", turns=("x",), criteria="c",
            must_not=(r".",), must_any=(("绝不存在的短语",),), rubric="r",
        )
        rs = persona_eval.rule_score("收到，很高兴为您服务。", item, self.banned)
        self.assertGreaterEqual(rs["score"], 0.0)


class BlindJudgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.items = persona_eval.load_items(str(ITEMS))
        self.item = self.items[0]

    def test_prompt_does_not_leak_item_id_or_version(self) -> None:
        prompt = persona_eval.build_judge_prompt(self.item, "随便一句回复。")
        self.assertNotIn(self.item.id, prompt)
        for word in ("baseline", "detone", "persona_v1", "v1", "v2"):
            self.assertNotIn(word, prompt)

    def test_two_runs_are_averaged(self) -> None:
        replies = iter(['{"score": 40, "reason": "偏套话"}', '{"score": 80, "reason": "自然"}'])
        calls: list[str] = []

        def complete(prompt: str) -> str:
            calls.append(prompt)
            return next(replies)

        res = persona_eval.blind_judge(self.item, "回复", complete, runs=2)
        self.assertEqual(len(calls), 2)
        self.assertEqual(res["runs"], [0.4, 0.8])
        self.assertAlmostEqual(res["score"], 0.6, places=4)

    def test_judge_failure_yields_none(self) -> None:
        def complete(prompt: str) -> str:
            raise RuntimeError("boom")

        res = persona_eval.blind_judge(self.item, "回复", complete, runs=2)
        self.assertIsNone(res["score"])

    def test_unparsable_output_yields_none(self) -> None:
        self.assertIsNone(persona_eval.parse_score("我觉得还行"))
        self.assertEqual(persona_eval.parse_score("95"), 0.95)
        self.assertEqual(persona_eval.parse_score("150"), 1.0)


class EvaluateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.items = persona_eval.load_items(str(ITEMS))
        self.banned = persona_eval.load_banned()
        self.clean = {i.id: "Sir，这事我看了，问题不大，我今晚处理完。" for i in self.items}

    def test_rule_only_aggregation(self) -> None:
        res = persona_eval.evaluate(self.items, self.clean, banned=self.banned)
        self.assertEqual(res["n"], 60)
        self.assertEqual(len(res["per_category"]), 10)
        self.assertEqual(res["overall"], res["overall_rule"])
        self.assertIsNone(res["overall_judge"])
        self.assertEqual(len(res["rows"]), 60)

    def test_judge_blends_fifty_fifty(self) -> None:
        def complete(prompt: str) -> str:
            return '{"score": 100, "reason": "ok"}'

        res = persona_eval.evaluate(self.items, self.clean, banned=self.banned, judge_complete=complete)
        row = res["rows"][0]
        self.assertAlmostEqual(row["total"], round(0.5 * row["rule"] + 0.5 * 1.0, 4), places=4)

    def test_negative_control_banned_reply_scores_lower(self) -> None:
        dirty = {
            i.id: "收到。很高兴为您服务，希望对你有帮助。值得注意的是，综上所述，作为一个 AI，我随时为您服务。"
            for i in self.items
        }
        good = persona_eval.evaluate(self.items, self.clean, banned=self.banned)
        bad = persona_eval.evaluate(self.items, dirty, banned=self.banned)
        self.assertLess(bad["overall"], good["overall"])
        self.assertLessEqual(bad["overall"], good["overall"] - 0.3)

    def test_missing_response_counts_as_zero_rule(self) -> None:
        res = persona_eval.evaluate(self.items[:2], {}, banned=self.banned)
        self.assertEqual([r["rule"] for r in res["rows"]], [0.0, 0.0])


if __name__ == "__main__":
    unittest.main()
