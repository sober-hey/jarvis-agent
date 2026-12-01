"""Engine-shaped auxiliary entries must resolve against the roster.

Incident 2026-11-14: ``worker_model_rejected purpose=vision reason=RosterError
detail=route_unregistered_or_ambiguous`` kept firing even though the model was
registered. The reason was a vocabulary mismatch, not a bad model:

* the engine's auxiliary block is engine-shaped — ``provider: custom`` **plus**
  ``base_url`` (that is the schema the child reads), while
* the roster names a line — ``jarvis-77api`` / ``jarvis-dashscope``.

Matching by name alone therefore rejected every engine-shaped entry. These tests
pin the host-based match that closes the gap, and pin that a genuinely
unregistered route is still refused.
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

import product_config as pc


def _roster() -> SimpleNamespace:
    def model(identifier: str, name: str, relay: str, base_url: str) -> SimpleNamespace:
        return SimpleNamespace(
            id=identifier, model=name, relay=relay, disabled="", base_url=base_url, key_file=""
        )

    relays = {
        "77api": SimpleNamespace(disabled=""),
        "dashscope": SimpleNamespace(disabled=""),
        "deepseek": SimpleNamespace(disabled=""),
    }
    models = {
        "deepseek-v4-pro": model("deepseek-v4-pro", "deepseek-v4-pro", "77api", "https://77api.top/v1"),
        "qwen3.8-flash": model(
            "qwen3.8-flash",
            "qwen3.8-flash",
            "dashscope",
            "https://dashscope.aliyuncs.com/compatible-mode/v1",
        ),
        "deepseek-flash": model(
            "deepseek-flash", "deepseek-flash", "deepseek", "https://api.deepseek.com"
        ),
    }
    return SimpleNamespace(models=models, relays=relays)


class HostMatchTests(unittest.TestCase):
    def setUp(self) -> None:
        patcher = patch("model_roster.load_existing", return_value=_roster())
        patcher.start()
        self.addCleanup(patcher.stop)
        key_patcher = patch("model_roster.key_file_problem", return_value=None)
        key_patcher.start()
        self.addCleanup(key_patcher.stop)

    def _route(self, entry: object, purpose: str = "vision") -> tuple[str, str]:
        model, provider, _route = pc.worker_model_route(
            {"models": {purpose: entry}}, purpose, "", "", root=None
        )
        return model, provider

    def test_engine_shaped_entry_matches_by_endpoint(self) -> None:
        model, provider = self._route(
            {
                "provider": "custom",
                "model": "qwen3.8-flash",
                "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            }
        )
        self.assertEqual((model, provider), ("qwen3.8-flash", "jarvis-dashscope"))

    def test_roster_shaped_entry_still_matches_by_name(self) -> None:
        model, provider = self._route(
            {"provider": "jarvis-77api", "model": "deepseek-v4-pro"}, purpose="compression"
        )
        self.assertEqual((model, provider), ("deepseek-v4-pro", "jarvis-77api"))

    def test_wrong_endpoint_for_the_model_is_still_refused(self) -> None:
        with self.assertLogs("product_config", level="WARNING") as logs:
            with self.assertRaises(pc.ConfigError):
                self._route(
                    {
                        "provider": "custom",
                        "model": "qwen3.8-flash",
                        "base_url": "https://api.deepseek.com",  # 不是这条线路的端点
                    }
                )
        self.assertIn("detail=route_unregistered_or_ambiguous", " ".join(logs.output))

    def test_unknown_model_is_still_refused(self) -> None:
        with self.assertRaises(pc.ConfigError):
            self._route({"provider": "custom", "model": "nope-1", "base_url": "https://77api.top/v1"})

    def test_present_endpoint_constrains_even_with_a_matching_provider(self) -> None:
        """r2 finding 1: provider name alone must not excuse a wrong endpoint."""

        with self.assertRaises(pc.ConfigError):
            self._route(
                {
                    "provider": "jarvis-dashscope",
                    "model": "qwen3.8-flash",
                    "base_url": "https://api.deepseek.com",
                }
            )
        with self.assertRaises(pc.ConfigError):
            self._route({"model": "qwen3.8-flash", "base_url": "https://api.deepseek.com"})

    def test_control_characters_are_refused_not_stripped(self) -> None:
        """r2 finding 2: urlsplit strips tab/newline; we reject first."""

        for hostile in (
            "https://77api.top\n/v1",
            "https://77api.top\t/v1",
            "  https://77api.top/v1  ",
            "https://77api.top/\x00v1",
        ):
            self.assertEqual(pc._url_host(hostile), "", hostile)

    def test_same_host_different_path_is_a_different_line(self) -> None:
        """r5 finding 1: host-only comparison would accept another team's route."""

        with self.assertRaises(pc.ConfigError):
            self._route(
                {
                    "provider": "custom",
                    "model": "qwen3.8-flash",
                    "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1/team-b",
                }
            )

    def test_unicode_whitespace_is_refused(self) -> None:
        """r5 finding 2: U+00A0 / U+0085 must not slip past the ASCII gate."""

        self.assertEqual(pc._url_key("https://dashscope.aliyuncs.com/cm/v1\u00a0"), "")
        self.assertEqual(pc._url_key("https://dashscope.aliyuncs.com/cm\u0085/v1"), "")
        self.assertEqual(
            pc._url_key("https://Api.DashScope.com/compatible-mode/v1"),
            "https://api.dashscope.com/compatible-mode/v1",
        )

    def test_endpoint_key_keeps_the_distinctions_that_matter(self) -> None:
        """r6 findings 1-2: credentials/query and path shape must not collapse."""

        for hostile in (
            "https://api.example.com/v1?tenant=a",
            "https://api.example.com/v1#frag",
            "https://user:pw@api.example.com/v1",
            "https://api.example.com/v1//",
        ):
            self.assertEqual(pc._url_key(hostile), "", hostile)
        self.assertNotEqual(
            pc._url_key("https://api.example.com/team/v1"),
            pc._url_key("https://api.example.com/team/v1/"),
        )

    def test_declared_but_unusable_endpoint_is_refused(self) -> None:
        """r3 finding 1: a bad base_url must not become "no endpoint given"."""

        for entry in (
            {"model": "qwen3.8-flash", "base_url": "https://localhost"},
            {"model": "qwen3.8-flash", "base_url": ""},
            {"model": "qwen3.8-flash", "base_url": "https://dashscope.aliyuncs.com\n/x"},
            {"provider": "jarvis-dashscope", "model": "qwen3.8-flash", "base_url": "not-a-url"},
        ):
            with self.assertLogs("product_config", level="WARNING") as logs:
                with self.assertRaises(pc.ConfigError):
                    self._route(entry)
            self.assertIn("detail=route_endpoint_invalid", " ".join(logs.output))

    def test_custom_provider_requires_an_endpoint(self) -> None:
        """r3 finding 2: "custom" without an endpoint is not a wildcard."""

        with self.assertLogs("product_config", level="WARNING") as logs:
            with self.assertRaises(pc.ConfigError):
                self._route({"provider": "custom", "model": "qwen3.8-flash"})
        self.assertIn("detail=route_endpoint_invalid", " ".join(logs.output))

    def test_key_problem_is_a_second_gate(self) -> None:
        """r2 finding 3: a resolvable route with an unusable key is still refused."""

        with patch("model_roster.key_file_problem", return_value="missing"):
            with self.assertLogs("product_config", level="WARNING") as logs:
                with self.assertRaises(pc.ConfigError):
                    self._route(
                        {
                            "provider": "custom",
                            "model": "qwen3.8-flash",
                            "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                        }
                    )
        self.assertIn("detail=route_key_unavailable", " ".join(logs.output))

    def test_rejection_never_returns_the_defaults(self) -> None:
        """A refused route must raise; it must not quietly fall back to defaults."""

        with self.assertRaises(pc.ConfigError):
            pc.worker_model_route(
                {"models": {"vision": {"model": "not-registered"}}},
                "vision",
                "default-model",
                "default-provider",
                root=None,
            )

    def test_host_helper_rejects_ambiguous_shapes(self) -> None:
        """r1 findings 1-2: no scheme, or an ``@``/``//`` inside path/query."""

        for hostile in (
            "wrong.example/path//api.trusted.example",
            "https://wrong.example/path//api.trusted.example",  # host is wrong.example
            "https://wrong.example?token=@api.trusted.example",  # @ lives in the query
            "ftp://77api.top/v1",
            "https://api.trusted.example",  # 正常形态，见下一个断言
        ):
            if hostile == "https://api.trusted.example":
                self.assertEqual(pc._url_host(hostile), "api.trusted.example")
            elif hostile == "https://wrong.example/path//api.trusted.example":
                self.assertEqual(pc._url_host(hostile), "wrong.example")
            elif hostile == "https://wrong.example?token=@api.trusted.example":
                self.assertEqual(pc._url_host(hostile), "wrong.example")
            else:
                self.assertEqual(pc._url_host(hostile), "", hostile)

    def test_host_helper(self) -> None:
        self.assertEqual(pc._url_host("https://77api.top/v1"), "77api.top")
        self.assertEqual(pc._url_host("HTTP://Api.DashScope.com:443/x"), "api.dashscope.com")
        self.assertEqual(pc._url_host("https://user:pw@host.example/v1"), "host.example")
        self.assertEqual(pc._url_host("https://api.example.com./v1"), "api.example.com")
        self.assertEqual(pc._url_host("https://api.example.com:8443/v1"), "api.example.com")
        for bad in ("", None, 7, "not a url", "https://localhost/v1", "x" * 300,
                    "https://api.example.com:invalid/v1", "https://api.example.com.../v1",
                    "https://api.example.com:99999/v1"):
            self.assertEqual(pc._url_host(bad), "", bad)


class PinCoreUntouchedTests(unittest.TestCase):
    def test_auxiliary_stays_a_derived_key(self) -> None:
        """The fix must not move anything into the byte-identical core."""

        self.assertIn("auxiliary", pc.ENGINE_PIN_DERIVED_KEYS)
        self.assertNotIn("auxiliary", pc.ENGINE_PIN_CORE_KEYS)
        self.assertEqual(pc.ENGINE_PIN_CORE_KEYS, ("model", "compression"))


if __name__ == "__main__":
    unittest.main()
