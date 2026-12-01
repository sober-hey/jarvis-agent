"""Vendor-neutral contract for full-duplex voice providers.

Everything above this layer (gateway, ledger, avatar) only speaks 16 kHz mono
PCM16 and the normalized events defined here. Resampling, codecs, vendor event
names and vendor limits stay inside a provider.

Capability-first on purpose: a provider declares what it can do, and
``duplex.router`` decides which interaction mode is possible. Adding a vendor
must not add a branch in the gateway.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

FRAME_BYTES_10MS = 320  # 16 kHz * 10 ms * 2 bytes
MAX_AUDIO_FRAME_BYTES = FRAME_BYTES_10MS * 6  # 60 ms ceiling for one send


class Severity(StrEnum):
    SESSION = "session"  # reconnect; audio pipeline stays alive
    REQUEST = "request"  # this request failed; next turn is fine
    FATAL = "fatal"  # provider unusable; route decides


class ProviderError(RuntimeError):
    """Normalized provider failure. ``code`` is stable and log-safe."""

    def __init__(self, code: str, *, severity: Severity = Severity.REQUEST) -> None:
        super().__init__(code)
        self.code = code
        self.severity = severity


class ProviderUnavailable(ProviderError):
    def __init__(self, code: str = "provider_unavailable") -> None:
        super().__init__(code, severity=Severity.FATAL)


class ConfigRejected(ProviderError):
    def __init__(self, code: str = "config_rejected") -> None:
        super().__init__(code, severity=Severity.SESSION)


class Unsupported(ProviderError):
    def __init__(self, code: str = "unsupported") -> None:
        super().__init__(code, severity=Severity.REQUEST)


@dataclass(frozen=True)
class CapabilitySet:
    """What a provider can do. No vendor names above this layer."""

    native_reply: bool = False  # answers by itself (foreground model)
    verbatim_tts: bool = False  # speaks exactly the text it is given
    delegation: bool = False  # hands long tasks to the host harness
    tools: bool = False  # host tools callable by the model
    server_vad: bool = False  # provider decides turn ends
    video_in: bool = False  # camera / screen frames accepted
    interpreter: bool = False  # live translation mode

    def supports(self, name: str) -> bool:
        if not hasattr(self, name):
            raise KeyError(name)
        return bool(getattr(self, name))


@dataclass(frozen=True)
class ProviderConfig:
    name: str
    model: str
    key_file: Path | None = None
    voice_id: str | None = None
    options: dict[str, Any] = field(default_factory=dict)

    def option(self, key: str, default: Any = None) -> Any:
        return self.options.get(key, default)


@dataclass(frozen=True)
class Persona:
    """Generated at runtime by JARVIS; never a static script."""

    name: str
    prompt: str
    instructions: str = ""
    aliases: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.prompt.strip():
            raise ValueError("persona.prompt must be non-empty")
        if len(self.prompt) > 8000:
            raise ValueError("persona.prompt exceeds 8000 characters")
        if len(self.instructions) > 16000:
            raise ValueError("persona.instructions exceeds 16000 characters")


# ---------------------------------------------------------------------------
# Normalized events
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VoiceEvent:
    at: float = field(default_factory=time.monotonic)


@dataclass(frozen=True)
class SpeechStarted(VoiceEvent):
    pass


@dataclass(frozen=True)
class SpeechStopped(VoiceEvent):
    pass


@dataclass(frozen=True)
class UserTranscript(VoiceEvent):
    text: str = ""
    final: bool = False
    turn_id: str = ""


@dataclass(frozen=True)
class AssistantTranscript(VoiceEvent):
    text: str = ""
    final: bool = False
    run_id: str = ""


@dataclass(frozen=True)
class AudioChunk(VoiceEvent):
    pcm16k: bytes = b""
    run_id: str = ""
    chunk_id: str = ""
    seq: int = 0
    rate: int = 16000


@dataclass(frozen=True)
class SpeechDone(VoiceEvent):
    run_id: str = ""
    reason: str = "reply_done"


@dataclass(frozen=True)
class BargeIn(VoiceEvent):
    run_id: str = ""
    played_ms: int = 0


@dataclass(frozen=True)
class TurnEnd(VoiceEvent):
    run_id: str = ""
    status: str = "completed"  # completed | aborted | failed


@dataclass(frozen=True)
class ToolCall(VoiceEvent):
    call_id: str = ""
    name: str = ""
    arguments: dict[str, Any] = field(default_factory=dict)
    mode: str = "sync"  # sync | async_query | async_effect


@dataclass(frozen=True)
class DelegationRequest(VoiceEvent):
    delegation_id: str = ""
    objective: str = ""
    purpose: str = "task"  # task | reasoning
    context: tuple[dict[str, str], ...] = ()
    deadline_ms: int | None = None


@dataclass(frozen=True)
class DelegationCancelled(VoiceEvent):
    delegation_id: str = ""
    reason: str = ""


@dataclass(frozen=True)
class DelegationAppended(VoiceEvent):
    client_event_id: str = ""
    delegation_id: str = ""
    ok: bool = True
    error: str = ""


@dataclass(frozen=True)
class PlaybackAckNeeded(VoiceEvent):
    chunk_id: str = ""
    run_id: str = ""


@dataclass(frozen=True)
class ProviderFailed(VoiceEvent):
    code: str = ""
    severity: Severity = Severity.REQUEST


# ---------------------------------------------------------------------------
# Provider protocol
# ---------------------------------------------------------------------------


@runtime_checkable
class DuplexProvider(Protocol):
    name: str
    capabilities: CapabilitySet

    async def open(self, config: ProviderConfig, persona: Persona) -> None: ...

    async def close(self) -> None: ...

    def send_audio(self, pcm16k: bytes) -> None: ...

    def send_video(self, jpeg: bytes) -> None: ...

    async def set_voice(self, voice_id: str) -> None: ...

    async def speak(self, text: str, *, verbatim: bool = False) -> None: ...

    async def cancel_speech(self) -> None: ...

    async def ack_playback(self, chunk_id: str, played_ms: int | None = None) -> None: ...

    # Turn-level playback receipts (MOSS-Live playback.completed / stopped).
    # Providers without native turn receipts keep the chunk-ack-only behaviour:
    # these defaults stay Unsupported so callers can skip them gracefully.
    async def complete_playback(self, run_id: str = "") -> None:
        raise Unsupported("playback_complete_unsupported")

    async def interrupt_playback(self, chunk_id: str = "", played_ms: int = 0) -> None:
        raise Unsupported("playback_interrupt_unsupported")

    def events(self) -> AsyncIterator[VoiceEvent]: ...


def validate_pcm16k(pcm: bytes) -> None:
    """Reject anything that is not 16 kHz mono PCM16 on a 10 ms boundary."""
    if not isinstance(pcm, bytes):
        raise TypeError("pcm must be bytes")
    if not pcm:
        return
    if len(pcm) % 2:
        raise ValueError("pcm16k length must be even (16-bit samples)")
    if len(pcm) % FRAME_BYTES_10MS:
        raise ValueError("pcm16k length must be a multiple of 10 ms (320 bytes)")
    if len(pcm) > MAX_AUDIO_FRAME_BYTES:
        raise ValueError(f"pcm16k frame exceeds {MAX_AUDIO_FRAME_BYTES} bytes")


def frames(pcm: bytes) -> list[bytes]:
    """Split validated PCM into 10 ms frames."""
    validate_pcm16k(pcm)
    return [pcm[i : i + FRAME_BYTES_10MS] for i in range(0, len(pcm), FRAME_BYTES_10MS)]
