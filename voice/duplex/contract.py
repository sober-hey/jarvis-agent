"""Vendor-neutral contract every full-duplex provider must pass.

A new provider is "integrated" only when: this suite is green, a difference
mapping table exists, and one real session was recorded. Same idea as the
official MOSS adapter contract, but independent of any vendor SDK.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable

from .base import (
    AudioChunk,
    BargeIn,
    DuplexProvider,
    Persona,
    ProviderConfig,
    SpeechDone,
    TurnEnd,
    VoiceEvent,
)

ProviderFactory = Callable[[], DuplexProvider]


async def _next(iterator: AsyncIterator[VoiceEvent], timeout: float) -> VoiceEvent:
    return await asyncio.wait_for(anext(iterator), timeout)


async def _drain_until(
    iterator: AsyncIterator[VoiceEvent], kinds: tuple[type, ...], timeout: float
) -> list[VoiceEvent]:
    seen: list[VoiceEvent] = []
    while True:
        event = await _next(iterator, timeout)
        seen.append(event)
        if isinstance(event, kinds):
            return seen


async def run(factory: ProviderFactory, *, timeout: float = 2.0) -> list[str]:
    """Return a list of human-readable failures; empty means the contract holds."""
    failures: list[str] = []
    provider = factory()
    config = ProviderConfig(name=provider.name, model="contract-model", voice_id="contract-voice")
    persona = Persona(name="JARVIS", prompt="你是 JARVIS，称呼对方为 Sir。")

    if not (provider.capabilities.native_reply or provider.capabilities.verbatim_tts):
        failures.append("capabilities: provider can neither answer nor speak given text")

    try:
        await provider.open(config, persona)
    except Exception as exc:  # noqa: BLE001 - contract reports, never raises
        return [f"open: {type(exc).__name__}: {exc}"]

    # 1. 10 ms PCM16 acceptance and rejection.
    try:
        provider.send_audio(b"\x00\x00" * 320)
    except Exception as exc:  # noqa: BLE001
        failures.append(f"send_audio(valid): {type(exc).__name__}: {exc}")
    for bad in (b"\x00", b"\x00\x00" * 7):
        try:
            provider.send_audio(bad)
        except ValueError:
            pass
        except Exception as exc:  # noqa: BLE001
            failures.append(f"send_audio(invalid) raised {type(exc).__name__}, expected ValueError")
        else:
            failures.append("send_audio(invalid): accepted a non-10ms/odd-length frame")

    if provider.capabilities.verbatim_tts:
        # 2. Speak produces monotonic chunks and a final transcript.
        iterator = provider.events().__aiter__()
        try:
            await provider.speak("契约测试。")
            events = await _drain_until(iterator, (SpeechDone,), timeout)
        except Exception as exc:  # noqa: BLE001
            failures.append(f"speak: {type(exc).__name__}: {exc}")
            events = []
        chunks = [event for event in events if isinstance(event, AudioChunk)]
        if not chunks:
            failures.append("speak: produced no AudioChunk")
        else:
            if [chunk.seq for chunk in chunks] != sorted({chunk.seq for chunk in chunks}):
                failures.append("speak: AudioChunk.seq is not strictly increasing")
            if any(len(chunk.pcm16k) % 320 for chunk in chunks):
                failures.append("speak: AudioChunk.pcm16k is not 10 ms aligned")
            if any(chunk.rate != 16000 for chunk in chunks):
                failures.append("speak: AudioChunk.rate must be 16000")
            try:
                await provider.ack_playback(chunks[0].chunk_id, played_ms=20)
            except Exception as exc:  # noqa: BLE001
                failures.append(f"ack_playback: {type(exc).__name__}: {exc}")

        # 3. Cancel stops the run and reports a barge-in.
        try:
            speak_task = asyncio.create_task(
                provider.speak("这是一段会被打断的长回答，用来验证取消语义。")
            )
            iterator = provider.events().__aiter__()
            first = await _next(iterator, timeout)
            while not isinstance(first, AudioChunk):
                first = await _next(iterator, timeout)
            await provider.cancel_speech()
            tail = await _drain_until(iterator, (TurnEnd,), timeout)
            if not any(isinstance(event, BargeIn) for event in tail):
                failures.append("cancel: no BargeIn event")
            after_barge = False
            for event in tail:
                if isinstance(event, BargeIn):
                    after_barge = True
                elif isinstance(event, AudioChunk) and after_barge:
                    failures.append("cancel: AudioChunk emitted after BargeIn")
            await asyncio.wait_for(speak_task, timeout)
        except Exception as exc:  # noqa: BLE001
            failures.append(f"cancel: {type(exc).__name__}: {exc}")

    # 4. Close is idempotent.
    try:
        await provider.close()
        await provider.close()
    except Exception as exc:  # noqa: BLE001
        failures.append(f"close(idempotent): {type(exc).__name__}: {exc}")

    return failures


async def assert_contract(factory: ProviderFactory, *, timeout: float = 2.0) -> None:
    failures = await run(factory, timeout=timeout)
    if failures:
        raise AssertionError("provider contract failed:\n- " + "\n- ".join(failures))


__all__ = ["ProviderFactory", "run", "assert_contract"]
