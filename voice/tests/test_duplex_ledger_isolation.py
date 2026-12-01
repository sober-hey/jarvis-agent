"""A ledger/hook failure must never take the realtime event pump down."""

from __future__ import annotations

import asyncio
import importlib
import tempfile
import unittest
from pathlib import Path

from duplex import Persona, ProviderConfig, TurnEnd
from duplex.call import CallHooks, DuplexCall
from duplex.providers.fake import FakeProvider


async def wait_for(predicate, timeout: float = 3.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not met")
        await asyncio.sleep(0.01)


class Speech:
    async def transcribe(self, pcm: bytes) -> str:
        return "heard"

    async def synthesize(self, text: str):
        yield b"ID3"


async def reply(text: str) -> str:
    return "ok"


class RaisingLedger:
    def record_duplex_turn(self, *args: object, **kwargs: object) -> None:
        raise ValueError("run_id must be a nonempty string")


class ObserveIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_ledger_failure_returns_none_and_is_logged(self) -> None:
        gateway = importlib.import_module("voice_gateway")
        app = gateway.VoiceGateway(Speech(), reply, ledger=RaisingLedger())
        with self.assertLogs("jarvis.voice_gateway", level="WARNING") as logs:
            result = await app.observe(
                "record_duplex_turn",
                "turn-1",
                device_id="dev",
                user_text="你好",
                assistant_text="你好呀",
                run_id="",
                first_audio_ms=0.0,
            )
        self.assertIsNone(result)
        self.assertIn("ledger_write_failed", "\n".join(logs.output))

    def test_record_duplex_turn_accepts_missing_run_id(self) -> None:
        ledger_module = importlib.import_module("voice_ledger")
        inner_loop = importlib.import_module("inner_loop")
        with tempfile.TemporaryDirectory() as tmp:
            store = inner_loop.MindStore(Path(tmp).resolve())
            ledger = ledger_module.VoiceLedger(store)
            record = ledger.record_duplex_turn(
                "turn-1",
                device_id="dev",
                user_text="你好",
                assistant_text="你好呀",
                run_id="",
                first_audio_ms=12.0,
                origin="foreground",
            )
            payload = getattr(record, "payload", None) or record["payload"]
            self.assertIsNone(payload["run_id"])
            self.assertEqual(payload["origin"], "foreground")


class PumpResilienceTests(unittest.IsolatedAsyncioTestCase):
    async def test_raising_on_turn_hook_keeps_the_pump_alive(self) -> None:
        provider = FakeProvider()
        texts: list[tuple[str, str, bool]] = []
        errors: list[str] = []
        turns: list[dict[str, object]] = []

        async def on_text(role: str, text: str, final: bool) -> None:
            texts.append((role, text, final))

        async def on_error(code: str) -> None:
            errors.append(code)

        async def on_audio(pcm: bytes, run_id: str, chunk_id: str, generation: int) -> None:
            return None

        async def on_state(state: str) -> None:
            return None

        async def on_turn(info: dict[str, object]) -> None:
            turns.append(info)
            raise ValueError("run_id must be a nonempty string")

        async def brain(prompt: str) -> str:
            return "收到"

        call = DuplexCall(
            provider,
            ProviderConfig(name="fake", model="m", key_file=None),
            Persona(name="JARVIS", prompt="你是 JARVIS。"),
            brain,
            CallHooks(
                on_audio=on_audio,
                on_state=on_state,
                on_text=on_text,
                on_error=on_error,
                on_turn=on_turn,
            ),
        )
        await call.start()
        await provider.user_says("第一句")
        await provider.emit(TurnEnd(run_id="run-1", status="completed"))
        await wait_for(lambda: len(turns) >= 1)
        await provider.user_says("第二句")
        await provider.emit(TurnEnd(run_id="run-2", status="completed"))
        await wait_for(lambda: any(item[1] == "第二句" for item in texts))
        await call.stop("test")
        self.assertEqual(len(turns), 2, "the pump must keep turning after a hook failure")
        self.assertFalse([code for code in errors if str(code).startswith("pump_failed")], errors)


if __name__ == "__main__":
    unittest.main()
