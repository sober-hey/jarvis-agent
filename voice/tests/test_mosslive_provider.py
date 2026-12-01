"""MossLiveProvider against a local fake MOSS server (no network, no key)."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path

import websockets
from duplex import AudioChunk, DelegationRequest, Persona, ProviderConfig, TurnEnd, UserTranscript
from duplex.providers.mosslive import MossLiveProvider
from duplex.router import mode_for
from voice_port import VoiceMode


class MossLiveProviderTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.key = Path(self.dir.name) / "moss.key"
        self.key.write_text("test-key-123\n", encoding="ascii")
        os.chmod(self.key, 0o600)
        self.received: list[str] = []
        self.audio_bytes = 0
        self.sent_script = False

        async def handler(socket) -> None:
            async for raw in socket:
                if isinstance(raw, bytes):
                    self.audio_bytes += len(raw)
                    continue
                message = json.loads(raw)
                action = message.get("action")
                self.received.append(str(action))
                if action == "attach_session":
                    await socket.send(
                        json.dumps(
                            {
                                "action": "session_attached",
                                "data": {
                                    "session_id": "s1",
                                    "delegation": "client",
                                    "memory_scope": "session",
                                },
                            }
                        )
                    )
                elif action == "session.update":
                    await socket.send(
                        json.dumps(
                            {"action": "session.updated", "data": {"error": "", "tools": []}}
                        )
                    )
                elif action == "change_voice":
                    await socket.send(
                        json.dumps({"action": "voice_changed", "data": {"name": "v1"}})
                    )
                    if not self.sent_script:
                        self.sent_script = True
                        await self._script(socket)

        self.server = await websockets.serve(handler, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def asyncTearDown(self) -> None:
        self.server.close()
        await self.server.wait_closed()
        self.dir.cleanup()

    async def _script(self, socket) -> None:
        await socket.send(
            json.dumps(
                {"action": "input.transcript.done", "data": {"text": "打开灯", "turn": "t1"}}
            )
        )
        await socket.send(
            json.dumps(
                {
                    "action": "output.transcript.updated",
                    "data": {"text": "好的，Sir", "run_id": "r1", "turn_id": "t1"},
                }
            )
        )
        await socket.send(
            json.dumps(
                {
                    "action": "response.audio.context",
                    "data": {"chunk_id": "c1", "run_id": "r1", "turn_id": "t1"},
                }
            )
        )
        await socket.send(b"\x00\x00" * 4800)  # 100 ms @ 48 kHz
        await socket.send(json.dumps({"action": "response.audio.done", "data": {"run_id": "r1"}}))
        await socket.send(
            json.dumps(
                {"action": "response.ended", "data": {"status": "completed", "run_id": "r1"}}
            )
        )
        await socket.send(
            json.dumps(
                {
                    "action": "session.delegation.created",
                    "data": {
                        "delegation": {"id": "d1"},
                        "objective": "查天气",
                        "purpose": "task",
                        "context": [{"role": "user", "content": "明天"}],
                        "timeout_ms": 600000,
                    },
                }
            )
        )

    def config(self) -> ProviderConfig:
        return ProviderConfig(
            name="mosslive",
            model="moss-live-1.0",
            key_file=self.key,
            voice_id="v1",
            options={"url": f"ws://127.0.0.1:{self.port}/v1/realtime"},
        )

    async def test_open_translates_events_and_audio(self) -> None:
        provider = MossLiveProvider()
        await provider.open(
            self.config(), Persona(name="JARVIS", prompt="你是 JARVIS，称呼对方为 Sir。")
        )
        self.assertIs(mode_for(provider.capabilities), VoiceMode.DELEGATED)
        self.assertEqual(provider.session_id, "s1")
        self.assertIn("attach_session", self.received)
        self.assertIn("session.update", self.received)
        self.assertIn("change_voice", self.received)
        await asyncio.sleep(0.05)
        self.assertIn("mic_state", self.received)

        provider.send_audio(b"\x00\x00" * 320)
        await asyncio.sleep(0.05)
        self.assertEqual(self.audio_bytes, 640)

        events = []
        iterator = provider.events().__aiter__()
        while True:
            event = await asyncio.wait_for(anext(iterator), timeout=3)
            events.append(event)
            if isinstance(event, DelegationRequest):
                break
        self.assertTrue(
            any(isinstance(e, UserTranscript) and e.final and e.text == "打开灯" for e in events)
        )
        chunks = [e for e in events if isinstance(e, AudioChunk)]
        self.assertEqual(len(chunks), 1)
        self.assertEqual(len(chunks[0].pcm16k), 3200)  # 100 ms @ 16 kHz
        self.assertEqual(chunks[0].chunk_id, "c1")
        self.assertTrue(any(isinstance(e, TurnEnd) and e.status == "completed" for e in events))
        delegation = next(e for e in events if isinstance(e, DelegationRequest))
        self.assertEqual(delegation.delegation_id, "d1")
        self.assertEqual(delegation.objective, "查天气")
        self.assertEqual(delegation.context[0]["content"], "明天")
        await provider.close()
        await provider.close()

    async def test_missing_key_is_config_rejected(self) -> None:
        provider = MossLiveProvider()
        config = self.config()
        config = ProviderConfig(
            name=config.name,
            model=config.model,
            key_file=Path(self.dir.name) / "missing.key",
            options=config.options,
        )
        with self.assertRaises(Exception) as caught:
            await provider.open(config, Persona(name="JARVIS", prompt="你是 JARVIS。"))
        self.assertIn("key_", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
