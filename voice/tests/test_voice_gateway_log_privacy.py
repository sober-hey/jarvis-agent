"""Contracts for the gateway log surface: no transcripts, no tokens, no PCM."""

from __future__ import annotations

import asyncio
import base64
import importlib
import json
import logging
import unittest

from websockets.asyncio.client import connect


def audio(data: bytes = b"\x00\x01" * 160) -> str:
    return json.dumps(
        {
            "type": "audio",
            "data": base64.b64encode(data).decode(),
            "format": "pcm_s16le",
            "sample_rate": 16000,
        }
    )


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


class LogPrivacyTests(unittest.IsolatedAsyncioTestCase):
    async def test_transcript_text_never_reaches_the_log(self) -> None:
        # docs/voice/voice_gateway.md: "Logs omit PCM, transcripts, tokens and model keys."
        gateway = importlib.import_module("voice_gateway")
        spoken = "今天下午三点提醒我去取快递"

        class Speech:
            async def transcribe(self, pcm: bytes) -> str:
                return spoken

            async def synthesize(self, text: str):
                yield b"ID3" + text.encode()

        async def reply(text: str) -> str:
            return "记下了"

        capture = _Capture()
        gateway_log = logging.getLogger("jarvis.voice_gateway")
        previous_level = gateway_log.level
        gateway_log.addHandler(capture)
        gateway_log.setLevel(logging.INFO)
        try:
            app = gateway.VoiceGateway(Speech(), reply, utterance_gap=0.02)
            async with app.serve(port=0) as server:
                port = server.sockets[0].getsockname()[1]
                async with connect(f"ws://127.0.0.1:{port}", proxy=None) as ws:
                    await ws.send(audio())
                    for _ in range(4):
                        await asyncio.wait_for(ws.recv(), 2)
            await app.close()
        finally:
            gateway_log.removeHandler(capture)
            gateway_log.setLevel(previous_level)
        joined = "\n".join(capture.lines)
        self.assertIn("asr_text", joined, "diagnosability must survive the redaction")
        self.assertNotIn(spoken, joined, "the raw transcript must never be written to logs")
        self.assertNotIn(spoken[:8], joined, "even a transcript prefix must not leak into logs")


if __name__ == "__main__":
    unittest.main()
