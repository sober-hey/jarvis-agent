"""网页语音配置端点：只把地址与令牌交给同源页面，读不到令牌就明说。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import web_server


class VoiceGatewayConfigTests(unittest.TestCase):
    def test_reads_the_token_file_next_to_the_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "voice-gateway.token").write_text("abc123\n", encoding="utf-8")
            config = web_server.voice_gateway_config(home=base, environ={})
        self.assertEqual(config["token"], "abc123")
        self.assertTrue(config["configured"])
        self.assertEqual(config["url"], web_server.DEFAULT_VOICE_GATEWAY_URL)

    def test_missing_token_file_is_reported_as_not_configured(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = web_server.voice_gateway_config(home=Path(tmp), environ={})
        self.assertIsNone(config["token"])
        self.assertFalse(config["configured"])

    def test_empty_token_file_is_also_not_configured(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "voice-gateway.token").write_text("   \n", encoding="utf-8")
            config = web_server.voice_gateway_config(home=base, environ={})
        self.assertIsNone(config["token"])
        self.assertFalse(config["configured"])

    def test_url_can_be_overridden(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = web_server.voice_gateway_config(
                home=Path(tmp),
                environ={web_server.VOICE_GATEWAY_URL_ENV: "ws://127.0.0.1:9999"},
            )
        self.assertEqual(config["url"], "ws://127.0.0.1:9999")

    def test_token_never_leaks_into_the_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "voice-gateway.token").write_text("secret-token", encoding="utf-8")
            config = web_server.voice_gateway_config(home=base, environ={})
        self.assertNotIn("secret-token", str(config["url"]))


if __name__ == "__main__":
    unittest.main()
