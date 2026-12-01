"""Owner audio must not be persisted by default (duplex contract D11)."""

from __future__ import annotations

import importlib
import os
import stat
import tempfile
import unittest
from pathlib import Path


class Speech:
    async def transcribe(self, pcm: bytes) -> str:
        return "heard"

    async def synthesize(self, text: str):
        yield b"ID3"


async def reply(text: str) -> str:
    return "ok"


class UtteranceStorageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.gateway = importlib.import_module("voice_gateway")
        self.temp = tempfile.TemporaryDirectory()
        self.original = self.gateway.UTTERANCE_DIR
        self.gateway.UTTERANCE_DIR = Path(self.temp.name) / "utterances"
        self.original_env = os.environ.pop("JARVIS_VOICE_KEEP_UTTERANCES", None)

    def tearDown(self) -> None:
        self.gateway.UTTERANCE_DIR = self.original
        if self.original_env is not None:
            os.environ["JARVIS_VOICE_KEEP_UTTERANCES"] = self.original_env
        else:
            os.environ.pop("JARVIS_VOICE_KEEP_UTTERANCES", None)
        self.temp.cleanup()

    def _app(self):
        return self.gateway.VoiceGateway(Speech(), reply)

    def test_no_audio_is_written_by_default(self) -> None:
        app = self._app()
        app.save_utterance("mac", b"\x00\x01" * 1600)
        self.assertFalse(
            self.gateway.UTTERANCE_DIR.exists(), "call audio must not be persisted by default"
        )

    def test_opt_in_writes_owner_only_files(self) -> None:
        os.environ["JARVIS_VOICE_KEEP_UTTERANCES"] = "1"
        app = self._app()
        app.save_utterance("mac", b"\x00\x01" * 1600)
        files = sorted(self.gateway.UTTERANCE_DIR.glob("*.wav"))
        self.assertEqual(len(files), 1)
        mode = stat.S_IMODE(files[0].stat().st_mode)
        self.assertEqual(mode, 0o600, f"expected 0600, got {oct(mode)}")
        dir_mode = stat.S_IMODE(self.gateway.UTTERANCE_DIR.stat().st_mode)
        self.assertEqual(dir_mode, 0o700, f"expected 0700, got {oct(dir_mode)}")


if __name__ == "__main__":
    unittest.main()
