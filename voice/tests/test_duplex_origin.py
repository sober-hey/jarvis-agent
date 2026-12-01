"""Ledger origin must follow what actually happened in the turn."""

from __future__ import annotations

import asyncio
import json
import unittest

from duplex import DuplexSettings, Persona, ProviderConfig, TurnEnd
from duplex.call import CallHooks, DuplexCall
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
        self.ledger = object()
        self.duplex = DuplexSettings(
            active="mosslive", providers={"mosslive": {"model": "m", "key_file": None}}
        )
        self.persona = Persona(name="JARVIS", prompt="你是 JARVIS。")
        self.duplex_provider_factory = lambda name: FakeProvider()
        self.duplex_clients = {}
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


class DuplexOriginTests(unittest.IsolatedAsyncioTestCase):
    async def test_plain_chatter_is_foreground_and_delegated_turn_is_jarvis(self) -> None:
        gateway = StubGateway()
        session = ClientSession(gateway, FakeWS())  # type: ignore[arg-type]
        session.device_id = "mac"
        base = {
            "user_text": "今天天气",
            "assistant_text": "多云",
            "run_id": "r1",
            "first_audio_ms": 10.0,
        }

        await session._duplex_turn(dict(base))
        await session._duplex_turn({**base, "delegated": True})

        origins = [
            kwargs.get("origin")
            for method, _args, kwargs in gateway.calls
            if method == "record_duplex_turn"
        ]
        self.assertEqual(origins, ["foreground", "jarvis"])

    async def test_call_reports_delegation_on_the_turn(self) -> None:
        provider = FakeProvider()
        turns: list[dict] = []

        async def on_turn(info: dict) -> None:
            turns.append(dict(info))

        async def on_audio(pcm: bytes, run_id: str, chunk_id: str, generation: int) -> None:
            return None

        async def on_state(state: str) -> None:
            return None

        async def on_text(role: str, text: str, final: bool) -> None:
            return None

        async def brain(prompt: str) -> str:
            return "已经查好。"

        call = DuplexCall(
            provider,
            ProviderConfig(name="fake", model="m", key_file=None),
            Persona(name="JARVIS", prompt="你是 JARVIS。"),
            brain,
            CallHooks(
                on_audio=on_audio,
                on_state=on_state,
                on_text=on_text,
                on_turn=on_turn,
            ),
        )
        await call.start()
        await provider.user_says("帮我查天气")
        await provider.request_delegation("查天气")
        await provider.emit(TurnEnd(run_id="r1", status="completed"))
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 3
        while not turns and loop.time() < deadline:
            await asyncio.sleep(0.01)
        await call.stop("test")
        self.assertTrue(turns, "the delegation turn must still reach the ledger hook")
        self.assertTrue(turns[0]["delegated"], "a delegated turn must be marked as JARVIS content")


if __name__ == "__main__":
    unittest.main()
