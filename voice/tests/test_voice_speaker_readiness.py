"""Speaker verification must degrade observably and recover by itself."""

from __future__ import annotations

import importlib
import os
import tempfile
import unittest
from pathlib import Path

import numpy as np


class OwnerCacheTests(unittest.TestCase):
    def test_reference_reloads_when_the_file_changes(self) -> None:
        speaker = importlib.import_module("voice_speaker")
        with tempfile.TemporaryDirectory() as tmp:
            owner_path = Path(tmp) / "speaker-owner.npy"
            first = np.ones(192, dtype="float32")
            np.save(owner_path, first)
            verifier = speaker.SpeakerVerifier(
                owner_path=owner_path, model_path=Path(tmp) / "missing.onnx"
            )
            loaded = verifier._owner_embedding()
            self.assertIsNotNone(loaded)
            self.assertTrue(np.allclose(loaded, first))

            second = np.zeros(192, dtype="float32")
            second[0] = 7.0
            np.save(owner_path, second)  # a re-enrolment from another process
            os.utime(owner_path, None)
            reloaded = verifier._owner_embedding()
            self.assertIsNotNone(reloaded)
            self.assertTrue(
                np.allclose(reloaded, second), "a stale reference must not be cached forever"
            )

    def test_missing_model_is_retried_not_permanently_failed(self) -> None:
        speaker = importlib.import_module("voice_speaker")
        with tempfile.TemporaryDirectory() as tmp:
            verifier = speaker.SpeakerVerifier(
                owner_path=Path(tmp) / "owner.npy", model_path=Path(tmp) / "missing.onnx"
            )
            self.assertFalse(verifier.available)
            self.assertGreater(verifier._retry_at, 0.0, "a retry deadline must be scheduled")
            first_deadline = verifier._retry_at
            self.assertFalse(verifier.available)
            self.assertEqual(
                verifier._retry_at, first_deadline, "no retry storm before the deadline"
            )


class GatewaySpeakerStatusTests(unittest.TestCase):
    def test_status_reports_why_the_speaker_is_unavailable(self) -> None:
        gateway_module = importlib.import_module("voice_gateway")
        speaker = importlib.import_module("voice_speaker")

        class Speech:
            async def transcribe(self, pcm: bytes) -> str:
                return "heard"

            async def synthesize(self, text: str):
                yield b"ID3"

        async def reply(text: str) -> str:
            return "ok"

        with tempfile.TemporaryDirectory() as tmp:
            owner_path = Path(tmp) / "owner.npy"
            verifier = speaker.SpeakerVerifier(
                owner_path=owner_path, model_path=Path(tmp) / "missing.onnx"
            )
            app = gateway_module.VoiceGateway(Speech(), reply, speaker=verifier)
            original = speaker.REFERENCE_WAV
            speaker.REFERENCE_WAV = Path(tmp) / "speaker-reference.wav"
            try:
                self.assertFalse(app.ensure_speaker_ready())
                status = app.speaker_status()
                self.assertFalse(status["speaker_ready"])
                self.assertEqual(status["speaker_reason"], "no_reference")
            finally:
                speaker.REFERENCE_WAV = original


if __name__ == "__main__":
    unittest.main()
