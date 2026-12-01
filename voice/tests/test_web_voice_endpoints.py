"""HTTP-level tests for POST /api/voice/asr and /api/voice/tts.

The voice service is a stub here: these tests cover the same-origin gate,
method/body limits, rate limiting, error-code mapping and response headers, not
the providers (packaging/test_voice_web.py covers routing).
"""

from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import voice_web
import web_server as web
from test_chat_launcher import config

WEBM_MAGIC = b"\x1aE\xdf\xa3" + b"\x00" * 8


class StubVoiceWeb:
    def __init__(self) -> None:
        self.tts_texts: list[str] = []
        self.asr_calls: list[tuple[bytes, str]] = []
        self.tts_error: Exception | None = None
        self.asr_error: Exception | None = None
        self.asr_result: dict[str, Any] = {
            "text": "你好，Sir。",
            "lang": "zh",
            "engine": "bailian",
            "duration_ms": 1200,
        }
        self.closed = False

    def synthesize(self, text: str) -> voice_web.TtsResult:
        self.tts_texts.append(text)
        if self.tts_error is not None:
            raise self.tts_error
        return voice_web.TtsResult(
            b"MP3-BYTES",
            "audio/mpeg",
            ("volcengine",),
            False,
            1,
            "zh",
            text,
            "",
        )

    def transcribe(self, payload: bytes, content_type: str) -> dict[str, Any]:
        self.asr_calls.append((payload, content_type))
        if self.asr_error is not None:
            raise self.asr_error
        return dict(self.asr_result)

    def close(self) -> None:
        self.closed = True


class WebVoiceEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = tempfile.TemporaryDirectory(dir=Path.home(), prefix=".jarvis-voice-http-")
        self.root = web.launcher.prepare_root(Path(self.folder.name) / "data")
        self.server = web.DevServer(0, config(8123), "FAKE-test", self.root, 8123)
        self.stub = StubVoiceWeb()
        self.server.voice_web = self.stub
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()

    def tearDown(self) -> None:
        self.server.stop(timeout=3)
        self.worker.join(3)
        self.folder.cleanup()

    def post_json(
        self, payload: object, *, origin: str | None = None, content_type: str = "application/json"
    ) -> tuple[int, dict[str, Any], dict[str, str]]:
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            headers = {"Content-Type": content_type}
            if origin is not None:
                headers["Origin"] = origin
            connection.request("POST", "/api/voice/tts", json.dumps(payload), headers=headers)
            response = connection.getresponse()
            body = response.read()
            try:
                parsed: Any = json.loads(body) if body else {}
            except ValueError:
                parsed = body
            return (
                response.status,
                parsed,
                {name.lower(): value for name, value in response.getheaders()},
            )
        finally:
            connection.close()

    def post_audio(
        self, payload: bytes, content_type: str = "audio/webm;codecs=opus"
    ) -> tuple[int, dict[str, Any]]:
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            connection.request(
                "POST",
                "/api/voice/asr",
                payload,
                headers={"Content-Type": content_type, "Origin": self.server.origin},
            )
            response = connection.getresponse()
            body = response.read()
            return response.status, json.loads(body) if body else {}
        finally:
            connection.close()

    def headers_only(self, path: str, content_type: str, length: int) -> tuple[int, dict[str, Any]]:
        """Send a Content-Length the handler must reject before reading a body."""
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            connection.putrequest("POST", path)
            connection.putheader("Content-Type", content_type)
            connection.putheader("Origin", self.server.origin)
            connection.putheader("Content-Length", str(length))
            connection.endheaders()
            response = connection.getresponse()
            body = response.read()
            return response.status, json.loads(body) if body else {}
        finally:
            connection.close()

    # -- auth --------------------------------------------------------------

    def test_both_endpoints_require_the_same_origin_as_chat(self) -> None:
        self.assertEqual(self.post_json({"text": "你好"})[0], 403)
        self.assertEqual(self.post_json({"text": "你好"}, origin="http://evil.invalid")[0], 403)
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            connection.request(
                "POST",
                "/api/voice/asr",
                WEBM_MAGIC,
                headers={"Content-Type": "audio/webm", "Origin": "http://evil.invalid"},
            )
            self.assertEqual(connection.getresponse().status, 403)
        finally:
            connection.close()
        self.assertEqual(self.stub.tts_texts, [])
        self.assertEqual(self.stub.asr_calls, [])

    # -- TTS ---------------------------------------------------------------

    def test_tts_returns_audio_with_engine_headers(self) -> None:
        status, body, headers = self.post_json(
            {"text": "Sir，服务器 CPU 正常。"}, origin=self.server.origin
        )
        self.assertEqual(status, 200)
        self.assertEqual(body, b"MP3-BYTES")
        self.assertEqual(headers["content-type"], "audio/mpeg")
        self.assertEqual(headers["content-length"], str(len(b"MP3-BYTES")))
        self.assertEqual(headers["x-voice-engine"], "volcengine")
        self.assertEqual(headers["x-voice-lang"], "zh")
        self.assertEqual(headers["x-voice-cache"], "miss")
        self.assertEqual(self.stub.tts_texts, ["Sir，服务器 CPU 正常。"])

    def test_tts_rejects_wrong_content_type_bad_json_and_extra_keys(self) -> None:
        self.assertEqual(
            self.post_json({"text": "x"}, origin=self.server.origin, content_type="text/plain")[0],
            415,
        )
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            connection.request(
                "POST",
                "/api/voice/tts",
                "{not json",
                headers={
                    "Content-Type": "application/json",
                    "Origin": self.server.origin,
                },
            )
            self.assertEqual(connection.getresponse().status, 400)
        finally:
            connection.close()
        self.assertEqual(
            self.post_json({"text": "x", "voice": "en"}, origin=self.server.origin)[0], 400
        )
        self.assertEqual(self.post_json({"text": "  "}, origin=self.server.origin)[0], 400)
        self.assertEqual(self.stub.tts_texts, [])

    def test_tts_rejects_oversized_text_and_oversized_body(self) -> None:
        status, body, _ = self.post_json(
            {"text": "字" * (voice_web.MAX_TTS_CHARS + 1)}, origin=self.server.origin
        )
        self.assertEqual((status, body), (400, {"error": "text_too_long"}))
        self.assertEqual(
            self.headers_only("/api/voice/tts", "application/json", web.VOICE_TTS_MAX_BODY + 1),
            (413, {"error": "body_too_large"}),
        )
        self.assertEqual(self.stub.tts_texts, [])

    def test_tts_single_request_limit_covers_what_the_web_front_end_sends(self) -> None:
        # ops/web/home/js/voice.js 把一段回复截到 MAX_TOTAL = 2000 个字符才切块，
        # 服务端单次上限比它小，就必然在最后一块 400。
        self.assertGreaterEqual(web.VOICE_TTS_MAX_CHARS, 2000)
        self.assertGreaterEqual(voice_web.MAX_TTS_CHARS, 2000)
        self.assertEqual(
            min(web.VOICE_TTS_MAX_CHARS, voice_web.MAX_TTS_CHARS),
            web.VOICE_TTS_MAX_CHARS,
            "web_server 的常量与实际生效上限脱节了",
        )
        # 正好 2000：客户端能发的最大片段，必须被接受。
        status, _, _ = self.post_json(
            {"text": "字" * web.VOICE_TTS_MAX_CHARS}, origin=self.server.origin
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(self.stub.tts_texts[-1]), web.VOICE_TTS_MAX_CHARS)
        # 多一个字就拒绝，且不落到合成服务。
        sent = len(self.stub.tts_texts)
        status, body, _ = self.post_json(
            {"text": "字" * (web.VOICE_TTS_MAX_CHARS + 1)}, origin=self.server.origin
        )
        self.assertEqual((status, body), (400, {"error": "text_too_long"}))
        self.assertEqual(len(self.stub.tts_texts), sent)

    def test_tts_maps_known_errors_and_hides_unexpected_detail(self) -> None:
        self.stub.tts_error = voice_web.VoiceWebError("tts_timeout", 504)
        self.assertEqual(
            self.post_json({"text": "你好"}, origin=self.server.origin)[:2],
            (504, {"error": "tts_timeout"}),
        )
        self.stub.tts_error = RuntimeError("provider said sk-secret-key-123")
        status, body, _ = self.post_json({"text": "你好"}, origin=self.server.origin)
        self.assertEqual((status, body), (502, {"error": "tts_failed"}))
        self.assertNotIn("sk-secret", json.dumps(body))

    def test_tts_rate_limit_returns_retry_after(self) -> None:
        self.server.voice_tts_limiter = web.SlidingWindowLimiter(1, 60)
        self.assertEqual(self.post_json({"text": "一"}, origin=self.server.origin)[0], 200)
        status, body, headers = self.post_json({"text": "二"}, origin=self.server.origin)
        self.assertEqual(status, 429)
        self.assertEqual(body["error"], "rate_limited")
        self.assertGreaterEqual(body["retry_after"], 1)
        self.assertIn("retry-after", headers)
        self.assertEqual(self.stub.tts_texts, ["一"])

    def test_default_tts_budget_covers_a_sentence_by_sentence_reply(self) -> None:
        """The web client now asks per sentence: 10/min throttled one long answer."""
        self.assertEqual(web.VOICE_TTS_RATE_LIMIT, 60)
        limiter = web.SlidingWindowLimiter(web.VOICE_TTS_RATE_LIMIT)
        for _ in range(web.VOICE_TTS_RATE_LIMIT):
            self.assertTrue(limiter.allow()[0])
        allowed, retry = limiter.allow()
        self.assertFalse(allowed)
        self.assertGreaterEqual(retry, 1)
        # The running server must use that budget, not the retired cap of 10.
        for index in range(12):
            self.assertEqual(
                self.post_json({"text": f"第{index}句"}, origin=self.server.origin)[0], 200
            )

    def test_tts_char_budget_caps_total_synthesis_per_window(self) -> None:
        """按字符计的滑动窗口：每分钟累计不超过 6000 字，超了 429 且不进合成。"""
        self.assertEqual(web.VOICE_TTS_CHAR_BUDGET, 6000)
        self.assertGreaterEqual(web.VOICE_TTS_CHAR_BUDGET, 3 * web.VOICE_TTS_MAX_CHARS)
        chunk = "字" * web.VOICE_TTS_MAX_CHARS
        for _ in range(web.VOICE_TTS_CHAR_BUDGET // web.VOICE_TTS_MAX_CHARS):
            self.assertEqual(self.post_json({"text": chunk}, origin=self.server.origin)[0], 200)
        status, body, headers = self.post_json({"text": chunk}, origin=self.server.origin)
        self.assertEqual(status, 429)
        self.assertEqual(body["error"], "rate_limited")
        self.assertGreaterEqual(body["retry_after"], 1)
        self.assertIn("retry-after", headers)
        # 超预算的那一次绝不落到合成服务。
        self.assertEqual(
            len(self.stub.tts_texts), web.VOICE_TTS_CHAR_BUDGET // web.VOICE_TTS_MAX_CHARS
        )

    def test_tts_char_budget_window_slides_and_small_requests_still_fit(self) -> None:
        now = [0.0]
        budget = web.SlidingWindowBudget(10, 60, clock=lambda: now[0])
        self.assertTrue(budget.allow(6)[0])
        now[0] = 10.0
        self.assertTrue(budget.allow(4)[0])
        now[0] = 20.0
        allowed, retry = budget.allow(3)
        self.assertFalse(allowed)
        # 需要空出 3 字：最早那笔 6 字在 t=60 过期，所以是 41 秒后，而不是
        # “最早一笔到期的 40 秒后”。
        self.assertEqual(retry, 41)
        now[0] = 61.0
        # 窗口真正滑过：t=0 的 6 字释放，t=10 的 4 字还在，3 字可以进。
        self.assertTrue(budget.allow(3)[0])
        # 单条就超预算：不是等一个窗口就能过，注释与行为都要诚实。
        allowed, retry = web.SlidingWindowBudget(5).allow(6)
        self.assertFalse(allowed)
        self.assertGreaterEqual(retry, 1)

    def test_tts_failed_synthesis_refunds_the_character_budget(self) -> None:
        self.server.voice_tts_budget = web.SlidingWindowBudget(web.VOICE_TTS_MAX_CHARS, 60)
        self.stub.tts_error = RuntimeError("provider down")
        status, body, _ = self.post_json(
            {"text": "字" * web.VOICE_TTS_MAX_CHARS}, origin=self.server.origin
        )
        self.assertEqual((status, body), (502, {"error": "tts_failed"}))
        # 失败那一次必须退还额度，否则下一次正常朗读会被 429。
        self.stub.tts_error = None
        status, _, _ = self.post_json(
            {"text": "字" * web.VOICE_TTS_MAX_CHARS}, origin=self.server.origin
        )
        self.assertEqual(status, 200)

    def test_tts_unavailable_service_does_not_spend_the_character_budget(self) -> None:
        self.server.voice_tts_budget = web.SlidingWindowBudget(web.VOICE_TTS_MAX_CHARS, 60)
        with patch.object(self.server, "get_voice_web", return_value=None):
            status, body, _ = self.post_json(
                {"text": "字" * web.VOICE_TTS_MAX_CHARS}, origin=self.server.origin
            )
        self.assertEqual((status, body), (503, {"error": "voice_web_unavailable"}))
        status, _, _ = self.post_json(
            {"text": "字" * web.VOICE_TTS_MAX_CHARS}, origin=self.server.origin
        )
        self.assertEqual(status, 200)

    def test_tts_unavailable_service_is_explicit(self) -> None:
        with patch.object(self.server, "get_voice_web", return_value=None):
            status, body, _ = self.post_json({"text": "你好"}, origin=self.server.origin)
        self.assertEqual((status, body), (503, {"error": "voice_web_unavailable"}))

    # -- ASR ---------------------------------------------------------------

    def test_asr_accepts_supported_recording_and_returns_text(self) -> None:
        status, body = self.post_audio(WEBM_MAGIC)
        self.assertEqual(status, 200)
        self.assertEqual(body["text"], "你好，Sir。")
        self.assertEqual(body["engine"], "bailian")
        self.assertEqual(self.stub.asr_calls, [(WEBM_MAGIC, "audio/webm")])

    def test_asr_rejects_unsupported_media_type(self) -> None:
        self.assertEqual(self.post_audio(WEBM_MAGIC, "text/plain")[0], 415)
        self.assertEqual(self.stub.asr_calls, [])

    def test_asr_rejects_oversize_before_reading_the_body(self) -> None:
        self.assertEqual(
            self.headers_only("/api/voice/asr", "audio/webm", voice_web.MAX_ASR_BYTES + 1),
            (413, {"error": "audio_too_large"}),
        )
        self.assertEqual(self.stub.asr_calls, [])

    def test_asr_maps_service_errors(self) -> None:
        self.stub.asr_error = voice_web.VoiceWebError("invalid_audio", 400)
        self.assertEqual(self.post_audio(WEBM_MAGIC), (400, {"error": "invalid_audio"}))
        self.stub.asr_error = RuntimeError("boom sk-secret")
        status, body = self.post_audio(WEBM_MAGIC)
        self.assertEqual((status, body), (502, {"error": "asr_failed"}))

    def test_asr_rate_limit_is_separate_from_tts(self) -> None:
        self.server.voice_asr_limiter = web.SlidingWindowLimiter(1, 60)
        self.assertEqual(self.post_audio(WEBM_MAGIC)[0], 200)
        status, body = self.post_audio(WEBM_MAGIC)
        self.assertEqual(status, 429)
        self.assertEqual(body["error"], "rate_limited")
        self.assertEqual(len(self.stub.asr_calls), 1)

    # -- optional reply fields ---------------------------------------------

    def test_reply_voice_fields_keep_both_reads_chinese_only(self) -> None:
        final = "现在是九点半，先生。\n【英文原文】\nIt is nine thirty, Sir."
        fields = web.reply_voice_fields(final)
        self.assertEqual(fields["voice"], "zh")
        self.assertEqual(fields["spoken"], "现在是九点半，先生。")
        self.assertEqual(fields["subtitle_zh"], "现在是九点半，先生。")
        self.assertNotIn("It is nine thirty", fields["spoken"])
        self.assertNotIn("It is nine thirty", fields["subtitle_zh"])

    def test_reply_voice_fields_keep_text_and_add_a_single_voice(self) -> None:
        fields = web.reply_voice_fields("Good evening, Sir.\n【中文】晚上好，先生。")
        self.assertEqual(fields["voice"], "en")
        self.assertEqual(fields["spoken"], "Good evening, Sir.")
        self.assertEqual(fields["subtitle_zh"], "晚上好，先生。")
        self.assertEqual(web.reply_voice_fields("纯中文。")["voice"], "zh")


if __name__ == "__main__":
    unittest.main()
