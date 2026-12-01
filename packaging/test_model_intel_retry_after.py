"""A 429 must carry the provider's Retry-After, not be mistaken for "no data"."""

from __future__ import annotations

import importlib
import unittest


class RetryAfterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sources = importlib.import_module("model_intel_sources")

    def test_seconds_form(self) -> None:
        self.assertEqual(self.sources._retry_after_seconds({"retry-after": "7"}), 7.0)

    def test_http_date_form_is_understood(self) -> None:
        self.assertIsNotNone(
            self.sources._retry_after_seconds({"retry-after": "Wed, 21 Oct 2099 07:28:00 GMT"})
        )

    def test_missing_or_garbage_header_is_none(self) -> None:
        self.assertIsNone(self.sources._retry_after_seconds({}))
        self.assertIsNone(self.sources._retry_after_seconds({"retry-after": "soon"}))

    def test_fetch_error_carries_retry_hints(self) -> None:
        exc = self.sources.FetchError("http 429", url="https://x/y", retry_after=7.0, retryable=True)
        self.assertEqual(exc.retry_after, 7.0)
        self.assertTrue(exc.retryable)


if __name__ == "__main__":
    unittest.main()
