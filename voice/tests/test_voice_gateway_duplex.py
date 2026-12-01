"""Gateway duplex wiring: call_start/audio/ack/call_end without a real socket."""

from __future__ import annotations

import asyncio
import base64
import json
import unittest

from duplex import AudioChunk, DuplexSettings, Persona
from duplex.providers.fake import FakeProvider
from voice_gateway import ClientSession


class FakeWS:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send(self, text: str) -> None:
        self.sent.append(json.loads(text))

    async def close(self, *args) -> None:
        return None


class StubGateway:
    def __init__(self) -> None:
        self.token = None
        self.ledger = None
        self.duplex = DuplexSettings(
            active="mosslive",
            providers={"mosslive": {"model": "m", "key_file": None}},
        )
        self.persona = Persona(name="JARVIS", prompt="你是 JARVIS，称呼对方为 Sir。")
        self.duplex_provider_factory = lambda name: FakeProvider()
        self.duplex_clients = {}
        self.ledger = object()
        self.calls: list[tuple[str, tuple, dict]] = []

    async def reply(self, text: str) -> str:
        return "好"

    async def admit(self, client) -> bool:
        return True

    async def observe(self, method, *args, **kwargs):
        self.calls.append((method, args, kwargs))
        return {"id": "row-1"}

    async def coordinate(self) -> None:
        return None


async def wait_for(predicate, timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not met")
        await asyncio.sleep(0.01)


class GatewayDuplexTest(unittest.IsolatedAsyncioTestCase):
    async def test_call_start_audio_and_end(self) -> None:
        ws = FakeWS()
        gateway = StubGateway()
        session = ClientSession(gateway, ws)  # type: ignore[arg-type]
        session.device_type = "mac"
        session.device_id = "mac"

        await session.duplex_control({"type": "call_start"})
        await wait_for(lambda: any(item.get("state") == "listening" for item in ws.sent))
        self.assertTrue(
            any(
                item.get("type") == "duplex_hello" and item.get("protocol") == "duplex-v1.1"
                for item in ws.sent
            )
        )
        self.assertIsNotNone(session.duplex_call)
        provider = session.duplex_call.provider
        self.assertIsInstance(provider, FakeProvider)

        frame = {
            "type": "audio",
            "format": "pcm_s16le",
            "sample_rate": 16000,
            "data": base64.b64encode(b"\x00\x00" * 320).decode(),
        }
        await session.receive(json.dumps(frame))
        self.assertEqual(len(provider.sent_audio), 1)

        await provider.user_says("打开灯")
        await wait_for(lambda: any(item.get("type") == "user_transcript" for item in ws.sent))

        await provider.emit(AudioChunk(pcm16k=b"\x00\x00" * 320, run_id="r1", chunk_id="c1"))
        await wait_for(
            lambda: any(
                item.get("type") == "audio" and item.get("format") == "pcm_s16le"
                for item in ws.sent
            )
        )
        audio_msg = [item for item in ws.sent if item.get("type") == "audio"][0]
        self.assertEqual(audio_msg.get("chunk_id"), "c1")

        await session.duplex_control({"type": "playback_chunk_played", "chunk_id": "c1"})
        await wait_for(lambda: ("c1", None) in provider.acks)

        await session.duplex_control({"type": "call_end"})
        await wait_for(lambda: any(item.get("state") == "ended" for item in ws.sent))
        self.assertIsNone(session.duplex_call)

    async def test_start_failure_reports_error_not_degraded(self) -> None:
        from duplex import ProviderUnavailable

        ws = FakeWS()
        gateway = StubGateway()
        broken = FakeProvider()

        async def boom(*args, **kwargs) -> None:
            raise ProviderUnavailable("connect_failed:429")

        broken.open = boom  # type: ignore[method-assign]
        gateway.duplex_provider_factory = lambda name: broken
        session = ClientSession(gateway, ws)  # type: ignore[arg-type]
        session.device_type = "mac"
        session.device_id = "mac"
        await session.duplex_control({"type": "call_start"})
        await wait_for(lambda: any(item.get("type") == "error" for item in ws.sent))
        err = [item for item in ws.sent if item.get("type") == "error"][0]
        self.assertEqual(err.get("code"), "connect_failed:429")
        self.assertFalse(
            any(
                item.get("type") == "duplex_state" and item.get("state") == "degraded"
                for item in ws.sent
            )
        )

    async def test_turn_and_session_are_ledgered(self) -> None:
        ws = FakeWS()
        gateway = StubGateway()
        session = ClientSession(gateway, ws)  # type: ignore[arg-type]
        session.device_type = "mac"
        session.device_id = "mac"
        await session.duplex_control({"type": "call_start"})
        provider = session.duplex_call.provider
        await provider.user_says("打开灯")
        await provider.emit(AudioChunk(pcm16k=b"\x00\x00" * 320, run_id="r1", chunk_id="c1"))
        from duplex import AssistantTranscript, TurnEnd

        await provider.emit(AssistantTranscript(text="好的，Sir", final=True, run_id="r1"))
        await provider.emit(TurnEnd(run_id="r1", status="completed"))
        await wait_for(
            lambda: any(method == "record_duplex_turn" for method, _, _ in gateway.calls)
        )
        await session.duplex_control({"type": "call_end"})
        await wait_for(
            lambda: any(method == "record_duplex_session" for method, _, _ in gateway.calls)
        )
        self.assertTrue(
            any(
                kwargs.get("origin") == "foreground"
                for method, _, kwargs in gateway.calls
                if method == "record_duplex_turn"
            )
        )

    async def test_degraded_pending_waits_for_decision(self) -> None:
        ws = FakeWS()
        gateway = StubGateway()
        session = ClientSession(gateway, ws)  # type: ignore[arg-type]
        session.device_type = "mac"
        session.device_id = "mac"
        await session.duplex_control({"type": "call_start"})
        await session._duplex_error("connection_lost")
        pending = [item for item in ws.sent if item.get("state") == "degraded_pending"]
        self.assertEqual(pending[0]["options"], ["cascade", "end"])
        await session.duplex_control({"type": "duplex_decision", "decision": "cascade"})
        self.assertTrue(
            any(
                item.get("state") == "degraded" and item.get("mode") == "cascade"
                for item in ws.sent
            )
        )
        self.assertIsNone(session.duplex_call)

    async def test_max_sessions_rejects_second_device(self) -> None:
        gateway = StubGateway()
        first = ClientSession(gateway, FakeWS())  # type: ignore[arg-type]
        first.device_type = "mac"
        first.device_id = "mac"
        await first.duplex_control({"type": "call_start"})
        second = ClientSession(gateway, FakeWS())  # type: ignore[arg-type]
        second.device_type = "iphone"
        second.device_id = "iphone"
        await second.duplex_control({"type": "call_start"})
        self.assertTrue(any(item.get("code") == "duplex_busy" for item in second.ws.sent))
        await first.duplex_control({"type": "call_end"})

    async def test_disabled_and_persona_missing(self) -> None:
        ws = FakeWS()
        gateway = StubGateway()
        gateway.duplex = DuplexSettings(active="cascade")
        session = ClientSession(gateway, ws)  # type: ignore[arg-type]
        session.device_type = "mac"
        await session.duplex_control({"type": "call_start"})
        self.assertTrue(any(item.get("code") == "duplex_disabled" for item in ws.sent))

        gateway.duplex = DuplexSettings(active="mosslive", providers={"mosslive": {"model": "m"}})
        gateway.persona = None
        session2 = ClientSession(gateway, FakeWS())  # type: ignore[arg-type]
        session2.device_type = "mac"
        await session2.duplex_control({"type": "call_start"})
        self.assertTrue(any(item.get("code") == "persona_unavailable" for item in session2.ws.sent))


if __name__ == "__main__":
    unittest.main()
