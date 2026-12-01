"""Cost accounting must be visible and must actually gate new duplex sessions."""

from __future__ import annotations

import asyncio
import json
import unittest

from duplex import DuplexCost, DuplexSettings, Persona
from duplex.providers.fake import FakeProvider
from voice_gateway import ClientSession


class FakeWS:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send(self, text: str) -> None:
        self.sent.append(json.loads(text))

    async def close(self, *args) -> None:
        return None


class Ledger:
    def __init__(self, amount: float | None, currency: str = "CNY", fail: bool = False) -> None:
        self.amount = amount
        self.currency = currency
        self.fail = fail

    def duplex_month_spend(self) -> dict:
        if self.fail:
            raise RuntimeError("mind.db is locked")
        return {"month": "2026-11", "amount": self.amount, "currency": self.currency}


class StubGateway:
    def __init__(
        self,
        amount: float | None = 0.0,
        fail: bool = False,
        limit: float = 500.0,
        price: float = 0.0,
    ) -> None:
        self.token = None
        self.ledger = Ledger(amount, fail=fail)
        self.duplex = DuplexSettings(
            active="mosslive",
            providers={"mosslive": {"model": "m", "key_file": None}},
            cost=DuplexCost(monthly_limit=limit, price_per_minute=price),
        )
        self.persona = Persona(name="JARVIS", prompt="你是 JARVIS。")
        self.duplex_provider_factory = lambda name: FakeProvider()
        self.duplex_clients = {}
        self.status_root = None

    async def reply(self, text: str) -> str:
        return "好"

    async def admit(self, client) -> bool:
        return True

    async def observe(self, method, *args, **kwargs):
        return {"id": "row-1"}

    async def coordinate(self) -> None:
        return None

    def _duplex_spend(self):
        import voice_gateway

        return voice_gateway.VoiceGateway._duplex_spend(self)  # type: ignore[arg-type]


async def wait_for(predicate, timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not met")
        await asyncio.sleep(0.01)


class CostGatingTests(unittest.IsolatedAsyncioTestCase):
    async def test_over_budget_start_is_refused(self) -> None:
        gateway = StubGateway(amount=600.0, price=0.5)
        ws = FakeWS()
        session = ClientSession(gateway, ws)  # type: ignore[arg-type]
        session.device_id = "mac"
        session.device_type = "mac"
        await session.duplex_control({"type": "call_start"})
        codes = [item.get("code") for item in ws.sent if item.get("type") == "error"]
        self.assertIn("duplex_cost_exceeded", codes, ws.sent)
        self.assertIsNone(session.duplex_call)

    async def test_unknown_spend_does_not_block_and_is_reported(self) -> None:
        gateway = StubGateway(amount=None, fail=True)
        spend = gateway._duplex_spend()
        self.assertFalse(spend["available"])
        self.assertIsNone(spend["amount"], "an unreadable cost must never look like zero")
        ws = FakeWS()
        session = ClientSession(gateway, ws)  # type: ignore[arg-type]
        session.device_id = "mac"
        session.device_type = "mac"
        await session.duplex_control({"type": "call_start"})
        await wait_for(lambda: any(item.get("state") == "listening" for item in ws.sent))
        self.assertIsNotNone(session.duplex_call, "an unknown spend must not block the call")
        await session.stop_duplex("test")


if __name__ == "__main__":
    unittest.main()
