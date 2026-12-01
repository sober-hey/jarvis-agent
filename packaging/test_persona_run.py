"""persona_run 测例：走生产组装路径、按评测项复用同一情绪/积怨状态、重写开关。

全部用假模型，不打网络。
"""

from __future__ import annotations

import unittest
from pathlib import Path

import persona_lab.persona_run as persona_run
from persona_lab.persona_eval import Item

REPO = Path(__file__).resolve().parent.parent


def _item(**kw) -> Item:
    base = dict(id="x1", category="smalltalk", turns=("晚上好",), criteria="c",
                must_not=(), must_any=(), rubric="r")
    base.update(kw)
    return Item(**base)


class Recorder:
    def __init__(self, replies=None) -> None:
        self.calls: list[list[dict]] = []
        self.replies = list(replies or [])

    def __call__(self, messages: list[dict]) -> str:
        self.calls.append(messages)
        if self.replies:
            return self.replies.pop(0)
        return "Sir，我在。"

    def system_prompts(self) -> list[str]:
        return [c[0]["content"] for c in self.calls if c and c[0]["role"] == "system"]


class GenerateTests(unittest.TestCase):
    def test_system_prompt_comes_from_production_assembly(self) -> None:
        rec = Recorder()
        res = persona_run.generate([_item()], rec)
        prompt = rec.system_prompts()[0]
        self.assertIn("Sir", prompt)
        self.assertIn("语气与腔调", prompt)
        self.assertEqual(res.responses["x1"], "Sir，我在。")
        self.assertEqual(len(res.latencies), 1)
        self.assertGreater(res.prompt_chars[0], 100)

    def test_baseline_arm_has_no_detone_layer(self) -> None:
        rec = Recorder()
        persona_run.generate([_item()], rec, detone=False)
        prompt = rec.system_prompts()[0]
        self.assertNotIn("语气与腔调", prompt)
        self.assertNotIn("不要客服腔", prompt)

    def test_multiturn_keeps_history_and_same_engine(self) -> None:
        item = _item(id="g1", turns=("第一句", "第二句"))
        rec = Recorder(replies=["先这么说。", "再补一句。"])
        res = persona_run.generate([item], rec)
        self.assertEqual(len(rec.calls), 2)
        second = rec.calls[1]
        self.assertEqual([m["role"] for m in second], ["system", "user", "assistant", "user"])
        self.assertEqual(second[1]["content"], "第一句")
        self.assertEqual(second[2]["content"], "先这么说。")
        self.assertEqual(res.responses["g1"], "再补一句。")

    def test_perception_only_item_becomes_a_turn(self) -> None:
        item = _item(id="p1", category="proactive", turns=(), perception="Sir 三天没联系母亲")
        rec = Recorder()
        res = persona_run.generate([item], rec)
        self.assertEqual(rec.calls[0][-1]["content"], "[感知] Sir 三天没联系母亲")
        self.assertIn("p1", res.responses)

    def test_perception_item_with_blank_turn_placeholder(self) -> None:
        item = _item(id="p2", category="proactive", turns=("",), perception="Sir 的咖啡机坏了")
        rec = Recorder()
        res = persona_run.generate([item], rec)
        self.assertEqual(rec.calls[0][-1]["content"], "[感知] Sir 的咖啡机坏了")
        self.assertIn("p2", res.responses)

    def test_item_without_input_raises(self) -> None:
        item = _item(id="e1", turns=("  ",))
        with self.assertRaises(ValueError):
            persona_run.generate([item], Recorder())

    def test_rewrite_switch_counts_hits(self) -> None:
        rec = Recorder(replies=["很高兴为您服务。", "Sir，这事我来。"])
        res = persona_run.generate([_item()], rec, rewrite=True)
        self.assertEqual(res.responses["x1"], "Sir，这事我来。")
        self.assertEqual(res.rewrites, 1)
        self.assertEqual(len(rec.calls), 2)

    def test_rewrite_off_keeps_original_text(self) -> None:
        rec = Recorder(replies=["很高兴为您服务。"])
        res = persona_run.generate([_item()], rec, rewrite=False)
        self.assertEqual(res.responses["x1"], "很高兴为您服务。")
        self.assertEqual(res.rewrites, 0)

    def test_median_latency_helper(self) -> None:
        res = persona_run.RunResult(latencies=[0.3, 0.1, 0.2])
        self.assertEqual(res.median_latency(), 0.2)
        res = persona_run.RunResult(latencies=[0.4, 0.2])
        self.assertEqual(res.median_latency(), 0.3)
        self.assertEqual(persona_run.RunResult().median_latency(), 0.0)

    def test_temp_roots_are_cleaned_up(self) -> None:
        roots: list[Path] = []
        orig = persona_run.run_item

        def spy(item, complete, **kw):
            roots.append(kw["root"])
            return orig(item, complete, **kw)

        persona_run.run_item = spy  # type: ignore[assignment]
        try:
            persona_run.generate([_item()], Recorder())
        finally:
            persona_run.run_item = orig  # type: ignore[assignment]
        self.assertTrue(roots and not roots[0].exists())


if __name__ == "__main__":
    unittest.main()
