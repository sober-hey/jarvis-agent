"""状态文件与审批记录的加固（审计 b2e-15/16/17/19/20）。"""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import tool_policy


class BoundedOutcomeTests(unittest.TestCase):
    def test_credential_in_a_dict_key_is_redacted(self) -> None:
        """b2e-17：凭据藏在键里也要脱敏。"""

        secret = "sk-" + "a1b2c3d4" * 4
        import subprocess_env
        subprocess_env.register_secret(secret)  # 让红action 有"已知凭据"可匹配
        out = tool_policy._bounded_outcome({secret: "v"})  # noqa: SLF001
        # 键必须被处理过（脱敏或截断），不能原样保留完整凭据
        self.assertNotEqual(next(iter(out)), secret)

    def test_overlong_key_is_truncated(self) -> None:
        out = tool_policy._bounded_outcome({"k" * 5000: "v"}, limit=10)  # noqa: SLF001
        key = next(iter(out))
        self.assertLessEqual(len(key), 40)

    def test_nested_strings_are_still_truncated(self) -> None:
        out = tool_policy._bounded_outcome({"a": ["x" * 100]}, limit=10)  # noqa: SLF001
        self.assertLessEqual(len(out["a"][0]), 40)


    def test_many_short_strings_are_capped_by_total_budget(self) -> None:
        """b2e-15：单串限长挡不住"一万个短字符串"撑爆状态文件。"""

        payload = {f"k{index}": "x" * 100 for index in range(2000)}
        out = tool_policy._bounded_outcome(payload)  # noqa: SLF001
        size = len(json.dumps(out, ensure_ascii=False))
        self.assertLess(size, tool_policy.MAX_OUTCOME_TOTAL * 2, "总量预算必须生效")

    def test_list_element_count_is_capped(self) -> None:
        out = tool_policy._bounded_outcome([f"s{index}" for index in range(5000)])  # noqa: SLF001
        self.assertLessEqual(len(out), tool_policy.MAX_OUTCOME_ITEMS + 1)


class LoadJsonTests(unittest.TestCase):
    def test_deeply_nested_json_raises_policy_error_not_recursion_error(self) -> None:
        """b2e-16：过深 JSON 必须走 policy_state_corrupt 路径。"""

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "deep.json"
            path.write_text("[" * 100000 + "]" * 100000, encoding="utf-8")
            path.chmod(0o600)
            with self.assertRaises(tool_policy.PolicyError):
                tool_policy._load_json(path, None)  # noqa: SLF001


class RecordFieldTests(unittest.TestCase):
    def test_unusable_fields_are_rejected(self) -> None:
        """b2e-19：缺字段/类型不对的记录不能进入后续流程。"""

        good = {"approval_id": "apr-0123456789abcdef", "state": "pending",
                "tool": "run_command", "created_at": 1.0, "expires_at": 2.0}
        self.assertTrue(tool_policy._record_fields_usable(good))  # noqa: SLF001
        for bad in (
            {**good, "expires_at": "not-a-number"},
            {**good, "created_at": float("nan")},
            {**good, "tool": 123},
            {**good, "tool": "t" * 500},
        ):
            with self.subTest(record=bad):
                self.assertFalse(tool_policy._record_fields_usable(bad))  # noqa: SLF001


if __name__ == "__main__":
    unittest.main()
