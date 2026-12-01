"""去腔调层与命中重写的测例。

正控：默认提示词里确实出现去腔调约束；命中 hard 禁用表达时只调用一次改写。
负控：detone=False 时约束整段消失（分数回落的语言层证据）；无命中/soft 命中/模型故障都不改写。
"""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import affect_engine
import dialogue_affect


class DetoneLayerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="jarvis-detone-")).resolve()
        self.root.chmod(0o700)
        self.engine = affect_engine.AffectEngine(self.root, clock=lambda: 1000.0)

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def _prompt(self, detone: bool = True) -> str:
        decision = self.engine.handle("晚上好", is_task=False)
        return dialogue_affect.build_system_prompt(decision, detone=detone)

    def test_layer_present_when_enabled(self) -> None:
        prompt = self._prompt()
        self.assertIn("语气与腔调", prompt)
        self.assertIn("不要客服腔", prompt)
        self.assertIn("不要汇报腔", prompt)
        self.assertIn("不要 AI 腔", prompt)
        # 裁决 1：去腔调不能把该问的追问、该给的下一步一起压掉。
        self.assertIn("该问的追问全", prompt)
        self.assertIn("下一步给全", prompt)
        self.assertIn("不要为了简短而漏掉", prompt)

    def test_layer_is_off_by_default(self) -> None:
        # 第 6 轮实测无净收益：缺省不注入，只有 JARVIS_DETONE 显式打开才生效。
        clean = {k: v for k, v in os.environ.items() if k != dialogue_affect.DETONE_ENV_SWITCH}
        with mock.patch.dict(os.environ, clean, clear=True):
            self.assertFalse(dialogue_affect.detone_enabled())
            decision = self.engine.handle("晚上好", is_task=False)
            prompt = dialogue_affect.build_system_prompt(decision)
            self.assertNotIn("语气与腔调", prompt)
            self.assertNotIn("该问的追问全", prompt)

    def test_env_switch_enables_layer(self) -> None:
        with mock.patch.dict(
            os.environ, {dialogue_affect.DETONE_ENV_SWITCH: "1"}, clear=False
        ):
            self.assertTrue(dialogue_affect.detone_enabled())
            decision = self.engine.handle("晚上好", is_task=False)
            prompt = dialogue_affect.build_system_prompt(decision)
            self.assertIn("语气与腔调", prompt)

    def test_prepare_turn_follows_switch(self) -> None:
        clean = {k: v for k, v in os.environ.items() if k != dialogue_affect.DETONE_ENV_SWITCH}
        with mock.patch.dict(os.environ, clean, clear=True):
            off = dialogue_affect.prepare_turn(self.root, "晚上好").system_prompt
        self.assertNotIn("语气与腔调", off)
        with mock.patch.dict(
            os.environ, {dialogue_affect.DETONE_ENV_SWITCH: "真"}, clear=False
        ):
            on = dialogue_affect.prepare_turn(self.root, "晚上好").system_prompt
        self.assertIn("语气与腔调", on)

    def test_layer_keeps_completeness_instead_of_pushing_terseness(self) -> None:
        block = "\n".join(dialogue_affect.DETONE_LINES)
        self.assertNotIn("两三句", block)
        self.assertIn("问清楚", block)

    def test_layer_absent_when_disabled_for_negative_control(self) -> None:
        prompt = self._prompt(detone=False)
        self.assertNotIn("语气与腔调", prompt)
        self.assertNotIn("不要客服腔", prompt)
        self.assertNotIn("少用分点和加粗", prompt)
        self.assertNotIn("该问的追问全", prompt)

    def test_layer_text_has_no_digits_quotes_or_examples(self) -> None:
        block = "\n".join(dialogue_affect.DETONE_LINES)
        self.assertNotRegex(block, r"[0-9]")
        self.assertNotRegex(block, r'[“”「」『』"]')
        for bad in ("例句", "示例", "例如", "固定台词"):
            self.assertNotIn(bad, block)

    def test_prompt_still_free_of_telemetry_with_layer(self) -> None:
        prompt = self._prompt()
        self.assertNotRegex(prompt, r"irritation|grudge|valence|arousal|defer|chill_formal")

    def test_oversized_prompt_drops_style_layer_instead_of_provenance(self) -> None:
        # 档案引用很多时，提示会顶到字节上限；腔调层是可选层，必须先让位，
        # 事实与既有上下文边界不能被新层撑破。
        import json

        from affect_rules import KnownFact

        source = {
            "archive_entry_id": 1,
            "source_kind": "secondhand",
            "claimed_time": "2025-01-01",
            "sources": [
                {
                    "source_path": "synthetic.md",
                    "source_ref": f"line {index}",
                    "evidence": "虚构证据" * 400,
                    "sha256": "a" * 64,
                    "source_kind": "secondhand",
                    "claimed_time": "2025-01-01",
                }
                for index in range(100)
            ],
        }
        fact = KnownFact("fixture-id", "Sir 喜好：茶", json.dumps(source))
        prompt = dialogue_affect.prepare_turn(
            self.root, "喜好？", facts=(fact,), detone=True
        ).system_prompt
        # 托管清单是既有的、自身有上限的实况块，不计入样式预算；其余部分
        # （档案材料 + 腔调层）仍必须守住字节上限。
        hosted = dialogue_affect._hosted_block("喜好？", root=self.root)
        self.assertLessEqual(
            len(prompt.encode("utf-8")) - len(hosted.encode("utf-8")),
            dialogue_affect.SYSTEM_PROMPT_BYTE_BUDGET,
        )
        self.assertIn("synthetic.md", prompt)
        self.assertIn("secondhand", prompt)
        self.assertNotIn("语气与腔调", prompt)


class MaybeRewriteTests(unittest.TestCase):
    def test_no_hit_does_not_call_model(self) -> None:
        calls: list[str] = []

        def complete(prompt: str) -> str:
            calls.append(prompt)
            return "不该被调用"

        text = "我不太同意这个判断，理由在下面。"
        out, rewritten = dialogue_affect.maybe_rewrite(text, complete)
        self.assertEqual(out, text)
        self.assertFalse(rewritten)
        self.assertEqual(calls, [])

    def test_hard_hit_triggers_exactly_one_rewrite(self) -> None:
        calls: list[str] = []

        def complete(prompt: str) -> str:
            calls.append(prompt)
            return "这次确实是我判断偏了，说清楚点。"

        out, rewritten = dialogue_affect.maybe_rewrite("很高兴为您服务，已为您处理。", complete)
        self.assertTrue(rewritten)
        self.assertEqual(out, "这次确实是我判断偏了，说清楚点。")
        self.assertEqual(len(calls), 1)
        self.assertIn("很高兴为您服务", calls[0])

    def test_soft_hit_does_not_trigger(self) -> None:
        calls: list[str] = []

        def complete(prompt: str) -> str:
            calls.append(prompt)
            return "不该被调用"

        out, rewritten = dialogue_affect.maybe_rewrite("首先，这事有点麻烦。", complete)
        self.assertEqual(out, "首先，这事有点麻烦。")
        self.assertFalse(rewritten)
        self.assertEqual(calls, [])

    def test_model_failure_falls_back_to_original(self) -> None:
        def complete(prompt: str) -> str:
            raise RuntimeError("boom")

        text = "收到，这条线是通的。"
        out, rewritten = dialogue_affect.maybe_rewrite(text, complete)
        self.assertEqual(out, text)
        self.assertFalse(rewritten)

    def test_empty_rewrite_falls_back_to_original(self) -> None:
        text = "值得注意的是，这里有个坑。"
        out, rewritten = dialogue_affect.maybe_rewrite(text, lambda prompt: "   ")
        self.assertEqual(out, text)
        self.assertFalse(rewritten)

    def test_max_retries_zero_disables_rewrite(self) -> None:
        calls: list[str] = []

        def complete(prompt: str) -> str:
            calls.append(prompt)
            return "改写"

        out, rewritten = dialogue_affect.maybe_rewrite(
            "很高兴为您服务。", complete, max_retries=0
        )
        self.assertEqual(out, "很高兴为您服务。")
        self.assertFalse(rewritten)
        self.assertEqual(calls, [])

    def test_contains_banned_returns_hard_only(self) -> None:
        self.assertIn("很高兴为您服务", dialogue_affect.contains_banned("很高兴为您服务"))
        self.assertEqual(dialogue_affect.contains_banned("首先，我想说两句"), [])

    def test_table_carries_replacements_for_scrub(self) -> None:
        rows = dialogue_affect._banned_phrases()
        self.assertTrue(rows)
        for row in rows:
            self.assertEqual(len(row), 4, row)
        replacements = {phrase: repl for _, sev, phrase, repl in rows if sev == "hard"}
        self.assertEqual(replacements["收到"], "知道了")
        self.assertEqual(replacements["很高兴为您"], "")
        self.assertIsNone(replacements["抱歉给您带来不便"] if "抱歉给您带来不便" in replacements else None)

    def test_scrub_replaces_hard_phrases_without_model(self) -> None:
        text = "收到，这条线是通的，已为您处理。"
        out, changed = dialogue_affect.scrub_banned(text)
        self.assertTrue(changed)
        self.assertEqual(out, "知道了，这条线通着，已经处理好了")
        for phrase in dialogue_affect.contains_banned(text):
            self.assertNotIn(phrase, out)

    def test_scrub_longer_phrase_wins_over_its_substring(self) -> None:
        out, changed = dialogue_affect.scrub_banned("已为您处理好了")
        self.assertTrue(changed)
        self.assertNotIn("已为您", out)

    def test_scrub_leaves_clean_text_untouched(self) -> None:
        self.assertEqual(dialogue_affect.scrub_banned("Sir，晚上好。"), ("Sir，晚上好。", False))

    def test_negated_ack_is_not_flagged(self) -> None:
        # "没收到"是正常叙述，不是"收到"式应答套话，不应触发改写。
        self.assertEqual(dialogue_affect.contains_banned("报表我还没收到——"), [])

    def test_negated_ack_is_not_scrubbed(self) -> None:
        text = "报表我还没收到——"
        self.assertEqual(dialogue_affect.scrub_banned(text), (text, False))

    def test_scrub_gives_up_when_nothing_but_boilerplate(self) -> None:
        text = "值得注意的是，综上所述，作为一个 AI，我随时为您服务。"
        self.assertEqual(dialogue_affect.scrub_banned(text), (text, False))

    def test_local_mode_never_calls_the_model(self) -> None:
        calls: list[str] = []

        def complete(prompt: str) -> str:
            calls.append(prompt)
            return "不该被调用"

        out, changed = dialogue_affect.maybe_rewrite(
            "收到，这条线是通的。", complete, mode=dialogue_affect.LOCAL_REWRITE_MODE
        )
        self.assertTrue(changed)
        self.assertEqual(out, "知道了，这条线通着")
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
