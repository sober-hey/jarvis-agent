"""DuplexCall assembly test (fake provider, no network)."""

from __future__ import annotations

import asyncio
import unittest

from duplex import AudioChunk, Persona, ProviderConfig, TurnEnd
from duplex.call import CallHooks, DuplexCall
from duplex.providers.fake import FakeProvider


async def wait_for(predicate, timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not met")
        await asyncio.sleep(0.01)


class DuplexCallTest(unittest.IsolatedAsyncioTestCase):
    async def test_call_lifecycle_and_delegation(self) -> None:
        provider = FakeProvider()
        states: list[str] = []
        audio: list[tuple[int, str, int]] = []
        texts: list[tuple[str, str, bool]] = []

        async def on_audio(pcm: bytes, run_id: str, chunk_id: str, generation: int) -> None:
            audio.append((len(pcm), run_id, generation))

        async def on_state(state: str) -> None:
            states.append(state)

        async def on_text(role: str, text: str, final: bool) -> None:
            texts.append((role, text, final))

        async def brain(prompt: str) -> str:
            return "上海明天多云。"

        call = DuplexCall(
            provider,
            ProviderConfig(name="fake", model="m", key_file=None),
            Persona(name="JARVIS", prompt="你是 JARVIS。"),
            brain,
            CallHooks(on_audio=on_audio, on_state=on_state, on_text=on_text),
        )
        await call.start()
        self.assertEqual(states, ["connecting", "listening"])

        await call.feed(b"\x00\x00" * 320)
        self.assertEqual(len(provider.sent_audio), 1)

        await provider.user_says("查天气")
        await wait_for(lambda: ("user", "查天气", True) in texts)
        self.assertIn("thinking", states)

        await provider.request_delegation("查天气")
        await wait_for(lambda: any(item[3] == "completed" for item in provider.delegation_appends))
        completed = [item for item in provider.delegation_appends if item[3] == "completed"][0]
        self.assertEqual(completed[2], "上海明天多云。")

        await provider.emit(AudioChunk(pcm16k=b"\x00\x00" * 320, run_id="r1", chunk_id="c1"))
        await wait_for(lambda: audio)
        self.assertEqual(audio[0][1], "r1")
        self.assertEqual(audio[0][2], 1)
        await provider.emit(TurnEnd(run_id="r1", status="completed"))
        await wait_for(lambda: states[-1] == "listening")

        await call.stop("hangup")
        self.assertIn("ended", states)
        await call.stop("again")

    async def test_tool_call_is_dispatched(self) -> None:
        provider = FakeProvider()

        class Tools:
            async def dispatch(self, call, context):
                class Result:
                    output = "灯已打开"

                return Result()

        async def brain(prompt: str) -> str:
            return "好"

        call = DuplexCall(
            provider,
            ProviderConfig(name="fake", model="m"),
            Persona(name="JARVIS", prompt="你是 JARVIS。"),
            brain,
            CallHooks(on_audio=lambda *_: None, on_state=lambda *_: None),
            tools=Tools(),  # type: ignore[arg-type]
        )
        await call.start()
        await provider.request_tool("turn_on_light", {"room": "客厅"})
        await asyncio.sleep(0.05)
        self.assertEqual(provider.tool_results, [("call-turn_on_light", "灯已打开")])
        await call.stop()


if __name__ == "__main__":
    unittest.main()
