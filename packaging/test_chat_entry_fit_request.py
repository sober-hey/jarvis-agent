"""A byte overflow must shorten the context, not fail the turn forever."""

from __future__ import annotations

import importlib
import unittest


class FitRequestBytesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.entry = importlib.import_module("chat_entry")

    def _msg(self, role: str, size: int) -> dict[str, str]:
        return {"role": role, "content": "x" * size}

    def test_oversized_session_drops_oldest_turns_and_keeps_the_question(self) -> None:
        messages = [
            self._msg("system", 200),
            self._msg("user", 4000),
            self._msg("assistant", 4000),
            self._msg("user", 400),
        ]
        trimmed, dropped = self.entry.fit_request_bytes(messages, 1200)
        self.assertGreaterEqual(dropped, 1)
        self.assertEqual(trimmed[0]["role"], "system", "the system prompt is never dropped")
        self.assertEqual(trimmed[-1]["content"], "x" * 400, "the current question is never dropped")
        self.assertLessEqual(self.entry.request_bytes(trimmed), 1200)

    def test_message_that_already_fits_is_untouched(self) -> None:
        messages = [self._msg("system", 100), self._msg("user", 100)]
        trimmed, dropped = self.entry.fit_request_bytes(messages, 10_000)
        self.assertEqual(dropped, 0)
        self.assertEqual(len(trimmed), 2)

    def test_impossible_request_is_left_for_the_caller_to_reject(self) -> None:
        messages = [self._msg("system", 5000), self._msg("user", 5000)]
        trimmed, dropped = self.entry.fit_request_bytes(messages, 1000)
        self.assertEqual(dropped, 0, "nothing may be dropped when only system+question remain")
        self.assertEqual(len(trimmed), 2)
        self.assertGreater(self.entry.request_bytes(trimmed), 1000)


if __name__ == "__main__":
    unittest.main()
