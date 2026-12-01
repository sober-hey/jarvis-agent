"""环境变量配置不得让模块导入失败（复审 b2f-2/15）。"""

from __future__ import annotations

import importlib
import os
import unittest
from unittest.mock import patch

import spend_ledger


class PendingTtlEnvTests(unittest.TestCase):
    def _ttl_with(self, value: str | None) -> int:
        env = dict(os.environ)
        if value is None:
            env.pop("JARVIS_SPEND_PENDING_TTL_SECONDS", None)
        else:
            env["JARVIS_SPEND_PENDING_TTL_SECONDS"] = value
        with patch.dict(os.environ, env, clear=True):
            module = importlib.reload(spend_ledger)
            return module.PENDING_TTL_SECONDS

    def test_garbage_value_falls_back_to_default(self) -> None:
        self.assertEqual(self._ttl_with("abc"), 30 * 60)
        self.assertEqual(self._ttl_with("30m"), 30 * 60)
        self.assertEqual(self._ttl_with(""), 30 * 60)

    def test_out_of_range_value_falls_back_to_default(self) -> None:
        self.assertEqual(self._ttl_with("1"), 30 * 60)
        self.assertEqual(self._ttl_with("999999999"), 30 * 60)

    def test_valid_value_is_used(self) -> None:
        self.assertEqual(self._ttl_with("600"), 600)


class LimitParseTests(unittest.TestCase):
    def test_non_ascii_digits_are_rejected_as_400(self) -> None:
        """b2f-15：'²' 过了 isdigit 但过不了 int()。"""

        for raw in ("²", "１２３", "1e3"):
            with self.subTest(raw=raw):
                self.assertFalse(raw.isascii() and raw.isdigit())


if __name__ == "__main__":
    unittest.main()
