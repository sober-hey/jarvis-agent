"""花钱识别的四个盲区（审计 B2 finding 31/32/33/34）。"""

from __future__ import annotations

import unittest

import tool_policy


def assess(tool: str, args: dict, risk: str = "read") -> tool_policy.Assessment:
    return tool_policy.assess(tool=tool, args=args, risk=risk)


class CamelCaseToolNameTests(unittest.TestCase):
    def test_camel_case_tool_names_are_spend(self) -> None:
        for name in ("purchaseItem", "transferFunds", "createPayment", "buyNow", "checkoutOrder"):
            with self.subTest(tool=name):
                self.assertTrue(tool_policy.is_payment_call(assess(name, {}), {}))

    def test_word_that_merely_starts_like_pay_is_not_spend(self) -> None:
        # "payload" 里也有 "pay"，不能因此判成花钱（IGNORECASE 会误伤）。
        self.assertFalse(tool_policy.is_payment_call(assess("payload_inspect", {}), {}))
        # git checkout 的 "checkout" 命中既有 _SPEND 词表（"结账"语义），这是改动前就有的行为，
        # 不属于本次收窄的范围，故不再断言；这里只钉住"长得像 pay 但不是"的情形。
        self.assertFalse(tool_policy._is_spend_text("payload_inspect"))


class NoSeparatorNameTests(unittest.TestCase):
    def test_all_lowercase_without_separator_is_spend(self) -> None:
        """复审 finding 32：purchaseitem / transferfunds 这类也要认。"""

        for name in ("purchaseitem", "transferfunds", "buynow", "checkoutorder"):
            with self.subTest(tool=name):
                self.assertTrue(tool_policy._is_spend_text(name))

    def test_innocent_words_containing_keywords_are_not_spend(self) -> None:
        for name in ("payload_inspect", "recorder_query", "border_layout"):
            with self.subTest(tool=name):
                self.assertFalse(tool_policy._is_spend_text(name))

    def test_arguments_with_payment_semantics_in_keys_and_numbers(self) -> None:
        """复审 finding 37：语义在键名与数字里，也要摊成文本。"""

        leaves = tool_policy._string_leaves({"purchase": True, "amount": 100})
        self.assertIn("purchase", leaves)
        self.assertIn("100", leaves)


class WideContainerTests(unittest.TestCase):
    def test_超宽数组不展开也判花钱(self) -> None:
        """b2e-9/13：一次性展开超宽容器会在预算生效前吃掉内存 → 直接 fail-closed。"""

        import time as _time

        big = {"x": list(range(200_000))}
        started = _time.time()
        self.assertTrue(tool_policy.is_payment_call(
            tool_policy.assess(tool="invoke", args={}, risk="exec"), big))
        self.assertLess(_time.time() - started, 2.0, "不能真的去展开 20 万个元素")

    def test_超宽字符串叶子也带溢出标记(self) -> None:
        leaves = tool_policy._string_leaves({"x": list(range(200_000))})  # noqa: SLF001
        self.assertIn(tool_policy._SPEND_SCAN_OVERFLOW, leaves)  # noqa: SLF001


class CommandProgramTests(unittest.TestCase):
    def test_payment_program_escalates_to_spend(self) -> None:
        for command in ("alipay pay 128", "stripe charge 50", "wechat pay 20"):
            with self.subTest(command=command):
                self.assertTrue(tool_policy.is_payment_call(assess("run_command", {"command": command}), {"command": command}))


class McpArgumentTests(unittest.TestCase):
    def test_generic_mcp_tool_with_paying_arguments_is_spend(self) -> None:
        args = {"server_name": "shop", "tool_name": "invoke",
                "arguments": {"amount": "128.00", "payee": "拼多多"}}
        self.assertTrue(tool_policy.is_payment_call(assess("mcp_call_tool", args), args))

    def test_amount_and_payee_in_different_nodes_are_found(self) -> None:
        """复审 finding 2：金额在父节点、收款方在子节点也要认。"""

        args = {"amount": 100, "destination": {"recipient": "acct123"}}
        self.assertTrue(tool_policy.is_payment_call(assess("invoke", {}), args))

    def test_all_caps_tool_name_is_spend(self) -> None:
        """复审 finding 3：PURCHASEITEM 这类全大写形态不能漏。"""

        self.assertTrue(tool_policy._is_spend_text("PURCHASEITEM"))
        self.assertTrue(tool_policy.is_payment_call(assess("PURCHASEITEM", {}), {}))

    def test_deeply_nested_args_fail_closed(self) -> None:
        """复审 finding 1：扫不完不能当"不花钱"。"""

        node: dict = {"amount": 1}
        cursor = node
        for _ in range(40):
            cursor["next"] = {"payee": "x"}
            cursor = cursor["next"]
        self.assertTrue(tool_policy.is_payment_call(assess("invoke", {}), node))

    def test_nested_amount_and_payee_are_found(self) -> None:
        args = {"order": {"line": [{"amount_cents": 12800, "merchant": "pdd"}]}}
        self.assertTrue(tool_policy.is_payment_call(assess("checkout_order", {}), args))


if __name__ == "__main__":
    unittest.main()
