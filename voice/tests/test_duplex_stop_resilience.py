"""Stopping a duplex call must always reach "ended", even when teardown fails."""

from __future__ import annotations

import asyncio
import json
import unittest

from duplex import DuplexSettings, Persona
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
            active="mosslive",
            providers={"mosslive": {"model": "m", "key_file": None}},
        )
        self.persona = Persona(name="JARVIS", prompt="你是 JARVIS。")
        self.duplex_provider_factory = lambda name: FakeProvider()
        self.duplex_clients = {}

    async def reply(self, text: str) -> str:
        return "好"

    async def admit(self, client) -> bool:
        return True

    async def observe(self, method, *args, **kwargs):
        if method in {"record_duplex_session", "record_duplex_cost"}:
            raise RuntimeError("mind.db is locked")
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


class StopDuplexResilienceTests(unittest.IsolatedAsyncioTestCase):
    async def _start(self):
        ws = FakeWS()
        gateway = StubGateway()
        session = ClientSession(gateway, ws)  # type: ignore[arg-type]
        session.device_type = "mac"
        session.device_id = "mac"
        await session.duplex_control({"type": "call_start"})
        await wait_for(lambda: any(item.get("state") == "listening" for item in ws.sent))
        return session, ws

    async def test_ledger_failure_still_sends_ended(self) -> None:
        session, ws = await self._start()
        await session.duplex_control({"type": "call_end"})
        await wait_for(
            lambda: any(
                item.get("type") == "duplex_state" and item.get("state") == "ended"
                for item in ws.sent
            )
        )
        self.assertIsNone(session.duplex_call)
        self.assertIsNone(session.duplex_started_at)

    async def test_provider_close_failure_still_sends_ended(self) -> None:
        session, ws = await self._start()
        call = session.duplex_call
        self.assertIsNotNone(call)

        async def boom(reason: str) -> None:
            raise RuntimeError("provider close failed")

        call.stop = boom  # type: ignore[method-assign]
        await session.stop_duplex("disconnect")
        self.assertTrue(
            any(
                item.get("type") == "duplex_state" and item.get("state") == "ended"
                for item in ws.sent
            )
        )
        self.assertIsNone(session.duplex_started_at)
        self.assertIsNone(session.duplex_started_mono)


if __name__ == "__main__":
    unittest.main()
