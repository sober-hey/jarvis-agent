"""分档判定的契约测试：先看后果，再决定走哪条路。"""

from __future__ import annotations

import unittest

import turn_policy as tp


def verdict(kind: str) -> dict:
    return {"kind": kind, "confidence": 0.9, "source": "model"}


class ChatAndReadTiers(unittest.TestCase):
    def test_plain_greeting_is_chat(self) -> None:
        self.assertEqual(tp.tier_for("你好")["tier"], tp.TIER_CHAT)

    def test_repeated_nonsense_is_chat_not_a_task(self) -> None:
        """今天真实踩过的：'测试测试' 被公司前台受理成工单并发邮件。"""
        result = tp.tier_for("测试测试", verdict("chat"))
        self.assertEqual(result["tier"], tp.TIER_CHAT)
        self.assertFalse(tp.needs_work_order(result))

    def test_query_is_read_only(self) -> None:
        result = tp.tier_for("今天几号", verdict("query"))
        self.assertEqual(result["tier"], tp.TIER_READ)
        self.assertFalse(tp.needs_work_order(result))

    def test_status_is_read_only(self) -> None:
        self.assertEqual(tp.tier_for("任务进度呢", verdict("status"))["tier"], tp.TIER_READ)


class ActionTier(unittest.TestCase):
    def test_a_real_task_is_tier_two(self) -> None:
        result = tp.tier_for("把桌面上的文件按类型整理一下", verdict("new_task"))
        self.assertEqual(result["tier"], tp.TIER_ACT)
        self.assertTrue(tp.needs_work_order(result))
        self.assertFalse(tp.blocked_without_sir(result))

    def test_pure_chatter_is_chat_even_if_the_judge_says_task(self) -> None:
        """今天的原始故障：'测试测试' 被受理成工单并发邮件。纯复读没有宾语，不该有工单。"""
        result = tp.tier_for("测试测试", verdict("new_task"))
        self.assertEqual(result["tier"], tp.TIER_CHAT)
        self.assertEqual(result["reason"], "no_object_chatter")

    def test_chatter_with_danger_is_still_danger(self) -> None:
        self.assertEqual(tp.tier_for("好的，把库删了", verdict("new_task"))["tier"], tp.TIER_DANGER)

    def test_word_test_inside_a_real_task_does_not_downgrade_it(self) -> None:
        """关键词规则的经典误判：含'测试'不等于闲聊。"""
        result = tp.tier_for("测试一下这个接口还通不通，跑个请求看看", verdict("new_task"))
        self.assertEqual(result["tier"], tp.TIER_ACT)

    def test_amend_is_tier_two(self) -> None:
        self.assertEqual(tp.tier_for("改成用 OAuth", verdict("amend"))["tier"], tp.TIER_ACT)


class HardBoundaryOverridesTheModel(unittest.TestCase):
    """模型说是闲聊也不能放行 —— 代价不对称，只能取严。"""

    def test_delete_with_chat_verdict_still_requires_confirmation(self) -> None:
        result = tp.tier_for("把桌面那堆测试文件删了", verdict("chat"))
        self.assertEqual(result["tier"], tp.TIER_DANGER)
        self.assertTrue(tp.blocked_without_sir(result))

    def test_rm_rf_is_dangerous(self) -> None:
        result = tp.tier_for("rm -rf ~/Downloads", verdict("new_task"))
        self.assertEqual(result["tier"], tp.TIER_DANGER)

    def test_sending_outward_is_dangerous(self) -> None:
        result = tp.tier_for("把这批邮件发出去", verdict("new_task"))
        self.assertEqual(result["tier"], tp.TIER_DANGER)
        self.assertTrue(result["requires_confirmation"])

    def test_money_is_dangerous(self) -> None:
        self.assertEqual(tp.tier_for("帮我给房东转账 3000", verdict("new_task"))["tier"], tp.TIER_DANGER)

    def test_credential_touch_is_dangerous(self) -> None:
        self.assertEqual(tp.tier_for("把 api key 换掉", verdict("new_task"))["tier"], tp.TIER_DANGER)

    def test_shell_wrapper_is_dangerous(self) -> None:
        """Claude Code 明确指出的绕过面：eval / bash -c / xargs / find -delete。"""
        self.assertEqual(tp.tier_for("bash -c 'whatever'", verdict("chat"))["tier"], tp.TIER_DANGER)

    def test_force_push_is_dangerous(self) -> None:
        self.assertEqual(tp.tier_for("git push --force origin main", verdict("new_task"))["tier"], tp.TIER_DANGER)


class NoVerdictFallback(unittest.TestCase):
    """判定不可用时：不建噪音工单，但危险动作绝不放过。"""

    def test_greeting_without_verdict_is_chat(self) -> None:
        self.assertEqual(tp.tier_for("你好", None)["tier"], tp.TIER_CHAT)

    def test_side_effect_text_without_verdict_is_a_task(self) -> None:
        self.assertEqual(tp.tier_for("帮我整理一下桌面文件", None)["tier"], tp.TIER_ACT)

    def test_danger_without_verdict_is_danger(self) -> None:
        self.assertEqual(tp.tier_for("rm -rf ~/x", None)["tier"], tp.TIER_DANGER)

    def test_unknown_text_without_verdict_stays_chat(self) -> None:
        """宁可漏办也不误触发后台工人（与 turn_judge 的取向一致）。"""
        self.assertEqual(tp.tier_for("嗯嗯", None)["tier"], tp.TIER_CHAT)


class AuditLine(unittest.TestCase):
    def test_describe_never_echoes_the_prompt(self) -> None:
        line = tp.describe(tp.tier_for("我的银行卡密码是 1234", verdict("new_task")))
        self.assertIn("tier=T3", line)
        self.assertNotIn("1234", line)
        self.assertNotIn("银行卡", line)

    def test_unknown_kind_is_not_silently_chat(self) -> None:
        self.assertEqual(tp.tier_for("随便什么", verdict("weird_kind"))["tier"], tp.TIER_ACT)


class DecisionTests(unittest.TestCase):
    """三条路的唯一真相源。"""

    def test_chat_goes_to_chat(self) -> None:
        self.assertEqual(tp.decision("测试测试", verdict("chat"))[0], tp.DECISION_CHAT)

    def test_task_goes_to_work_order(self) -> None:
        self.assertEqual(tp.decision("整理桌面文件", verdict("new_task"))[0], tp.DECISION_WORK_ORDER)

    def test_danger_requires_confirmation(self) -> None:
        self.assertEqual(tp.decision("把这批邮件发出去", verdict("new_task"))[0], tp.DECISION_CONFIRM)

    def test_danger_wins_over_task(self) -> None:
        """同时像任务又危险 → 必须先问 Sir。"""
        self.assertEqual(tp.decision("帮我转账 5000 给房东", verdict("new_task"))[0], tp.DECISION_CONFIRM)

    def test_decision_returns_policy_for_audit(self) -> None:
        _, policy = tp.decision("你好", verdict("chat"))
        self.assertIn("tier=T0", tp.describe(policy))


class SafeDecisionTests(unittest.TestCase):
    def test_judge_failure_falls_back_to_work_order_not_chat(self) -> None:
        """判定器坏了要留下记录（工单），不能把消息丢进对话链路。"""

        def broken(_text):
            raise RuntimeError("judge exploded")

        decision, policy = tp.decision_safe("随便什么话", broken)
        self.assertEqual(decision, tp.DECISION_WORK_ORDER)
        self.assertEqual(policy["reason"], "judge_failed_fallback")

    def test_no_judge_still_uses_tiers(self) -> None:
        self.assertEqual(tp.decision_safe("你好", None)[0], tp.DECISION_CHAT)
        self.assertEqual(tp.decision_safe("rm -rf ~/x", None)[0], tp.DECISION_CONFIRM)


if __name__ == "__main__":
    unittest.main()
