"""In-memory provider for contract tests, CI and UI dry-runs.

No network, no audio hardware, deterministic events. It is the reference
implementation every real provider must match.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

from ..base import (
    AssistantTranscript,
    AudioChunk,
    BargeIn,
    CapabilitySet,
    DelegationAppended,
    DelegationRequest,
    DuplexProvider,
    Persona,
    PlaybackAckNeeded,
    ProviderConfig,
    SpeechDone,
    SpeechStarted,
    SpeechStopped,
    ToolCall,
    TurnEnd,
    UserTranscript,
    VoiceEvent,
    validate_pcm16k,
)

_SENTINEL = object()


class FakeProvider(DuplexProvider):
    name = "fake"

    def __init__(self, capabilities: CapabilitySet | None = None) -> None:
        self.capabilities = capabilities or CapabilitySet(
            native_reply=True,
            verbatim_tts=True,
            delegation=True,
            tools=True,
            server_vad=True,
            video_in=False,
            interpreter=False,
        )
        self.opened = False
        self.closed = False
        self.config: ProviderConfig | None = None
        self.persona: Persona | None = None
        self.voice_id: str | None = None
        self.sent_audio: list[bytes] = []
        self.spoken: list[tuple[str, bool]] = []
        self.acks: list[tuple[str, int | None]] = []
        self.delegation_appends: list[tuple[str, str, str, str, bool]] = []
        self.delegation_cancels: list[str] = []
        self.tool_results: list[tuple[str, str]] = []
        self._queue: asyncio.Queue[VoiceEvent | object] = asyncio.Queue()
        self._speaking = False
        self._cancel = False

    # -- lifecycle ---------------------------------------------------------
    async def open(self, config: ProviderConfig, persona: Persona) -> None:
        if self.opened:
            raise RuntimeError("already open")
        self.config, self.persona = config, persona
        self.opened = True
        self.voice_id = config.voice_id

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.opened = False
        await self._queue.put(_SENTINEL)

    # -- audio in ----------------------------------------------------------
    def send_audio(self, pcm16k: bytes) -> None:
        if not self.opened:
            raise RuntimeError("not open")
        validate_pcm16k(pcm16k)
        if not pcm16k:
            raise ValueError("empty audio frame")
        self.sent_audio.append(pcm16k)

    def send_video(self, jpeg: bytes) -> None:
        raise NotImplementedError("video not supported by fake")

    # -- voice out ---------------------------------------------------------
    async def set_voice(self, voice_id: str) -> None:
        self.voice_id = voice_id

    async def speak(self, text: str, *, verbatim: bool = False) -> None:
        if not self.opened:
            raise RuntimeError("not open")
        self.spoken.append((text, verbatim))
        self._speaking = True
        self._cancel = False
        run_id = f"fake-{len(self.spoken)}"
        await self.emit(AssistantTranscript(text=text, final=True, run_id=run_id))
        for seq in range(3):
            if self._cancel:
                await self.emit(BargeIn(run_id=run_id, played_ms=seq * 20))
                await self.emit(TurnEnd(run_id=run_id, status="aborted"))
                self._speaking = False
                return
            chunk_id = f"{run_id}-{seq}"
            await self.emit(
                AudioChunk(pcm16k=b"\x00\x00" * 320, run_id=run_id, chunk_id=chunk_id, seq=seq)
            )
            await self.emit(PlaybackAckNeeded(chunk_id=chunk_id, run_id=run_id))
            await asyncio.sleep(0.005)
        await self.emit(SpeechDone(run_id=run_id))
        self._speaking = False

    async def cancel_speech(self) -> None:
        if self._speaking:
            self._cancel = True

    async def ack_playback(self, chunk_id: str, played_ms: int | None = None) -> None:
        if not chunk_id:
            raise ValueError("chunk_id required")
        self.acks.append((chunk_id, played_ms))

    async def append_delegation(
        self, event_id: str, delegation_id: str, content: str, status: str, *, spoken: bool
    ) -> None:
        self.delegation_appends.append((event_id, delegation_id, content, status, spoken))
        await self.emit(
            DelegationAppended(client_event_id=event_id, delegation_id=delegation_id, ok=True)
        )

    async def cancel_delegation(self, delegation_id: str) -> None:
        self.delegation_cancels.append(delegation_id)

    async def send_tool_result(self, call_id: str, output: str) -> None:
        self.tool_results.append((call_id, output))

    # -- events ------------------------------------------------------------
    async def emit(self, event: VoiceEvent) -> None:
        await self._queue.put(event)

    async def events(self) -> AsyncIterator[VoiceEvent]:
        while True:
            item = await self._queue.get()
            if item is _SENTINEL:
                return
            assert isinstance(item, VoiceEvent)
            yield item

    # -- helpers used by tests / dry-runs ---------------------------------
    async def user_says(self, text: str, *, final: bool = True) -> None:
        await self.emit(SpeechStarted())
        await self.emit(UserTranscript(text=text, final=final, turn_id=f"turn-{len(text)}"))
        await self.emit(SpeechStopped())

    async def request_delegation(self, objective: str, *, purpose: str = "task") -> None:
        await self.emit(
            DelegationRequest(
                delegation_id=f"deleg-{abs(hash(objective)) % 10000}",
                objective=objective,
                purpose=purpose,
                context=({"role": "user", "content": "近期对话"},),
            )
        )

    async def request_tool(self, name: str, arguments: dict[str, object] | None = None) -> None:
        await self.emit(ToolCall(call_id=f"call-{name}", name=name, arguments=arguments or {}))
