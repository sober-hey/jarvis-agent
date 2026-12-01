"""The refresh token may only travel to an approved https host."""

from __future__ import annotations

import importlib
import unittest


class _Response:
    def read(self) -> bytes:
        return b'{"data": {"access_token": "fresh-access"}}'


class RefreshTargetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = importlib.import_module("wb_refresh")

    def _refuse(self, domain: str) -> None:
        sent: list[str] = []

        def opener(request, timeout):
            sent.append(request.full_url)
            return _Response()

        with self.assertRaises(self.mod.RefreshError) as raised:
            self.mod.refresh_account({"refresh_token": "tok", "domain": domain}, opener=opener)
        self.assertEqual(str(raised.exception), "untrusted_domain", domain)
        self.assertEqual(sent, [], f"nothing may be sent to {domain}")

    def test_plain_http_attacker_domain_is_refused(self) -> None:
        self._refuse("http://attacker.test")

    def test_lookalike_suffix_is_refused(self) -> None:
        self._refuse("https://codebuddy.cn.evil.test")

    def test_default_official_domain_is_used(self) -> None:
        urls: list[str] = []

        def opener(request, timeout):
            urls.append(request.full_url)
            return _Response()

        fresh = self.mod.refresh_account({"refresh_token": "tok"}, opener=opener)
        self.assertEqual(fresh["access_token"], "fresh-access")
        self.assertTrue(urls[0].startswith("https://www.codebuddy.cn/"), urls[0])


if __name__ == "__main__":
    unittest.main()
