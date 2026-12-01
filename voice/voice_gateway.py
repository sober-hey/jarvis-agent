#!/usr/bin/env python3
"""Authenticated private-address ears/mouth for the single JARVIS BRAIN timeline.

Audio messages contain mono 16k PCM16, not WAV headers. Consecutive chunks form
one utterance; a short transport gap (default 500ms), or ``audio_end``, commits it.
Clients must gate capture locally (wake/VAD/AEC); this is not an always-on cloud
microphone. Replies are text followed by MP3 chunks and an empty final chunk.
``playback_done`` acknowledges local playback; otherwise the next utterance sends
interrupt even after synthesis finished, flushing audio buffered by the client.
Interruption discards stale speech, never retries or kills a submitted brain turn.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import hmac
import ipaddress
import json
import logging
import os
import subprocess
import sys
import time
import urllib.parse
import uuid
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping
from datetime import UTC, datetime
from http import HTTPStatus
from pathlib import Path
from typing import Any, Protocol, cast

from duplex.call import CallHooks, DuplexCall
from duplex.config import DuplexSettings
from duplex.providers.mosslive import MossLiveProvider
from voice_credentials import CredentialFileError, read_owner_only_file
from voice_port import BrainVoiceSink, SpeakPriority, VoiceContext, VoiceEventSink, VoiceMode
from voice_stream_tts import SentenceBuffer, StreamingTTS, StreamingTTSError
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed


async def answer_fragments(text: str) -> AsyncIterator[str]:
    buffer = SentenceBuffer(comma_threshold=1)
    for segment in buffer.feed(text) + buffer.finish():
        yield segment
        await asyncio.sleep(0)


class FragmentSource(Protocol):
    def __call__(self, text: str) -> AsyncIterator[str]: ...


def _accepts_on_fragment(reply: Callable[..., Any]) -> bool:
    """True when a brain callable takes ``on_fragment`` (plain replies stay valid)."""
    import inspect

    try:
        parameters = inspect.signature(reply).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        p.name == "on_fragment" or p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters
    )


# 边想边说: one turn's sentences arrive while the brain is still generating.
# A gap this long between two sentences counts as a stalled brain (the brain's
# own deadline still bounds the whole turn).
SENTENCE_GAP_TIMEOUT = 60.0
LIVE_REPLY_TIMEOUT = 600.0


class LiveReply:
    """Thread-safe sentence feed for one turn, consumed by exactly one speak().

    ``feed`` runs on the launcher's worker thread; sentences are handed to the
    event loop with ``call_soon_threadsafe``. The single consumer guarantees
    sentences are synthesized in order, on one stream, with one ``final``.
    """

    _END = object()

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self._queue: asyncio.Queue[object] = asyncio.Queue()
        self._buffer = SentenceBuffer(comma_threshold=18)
        self._lock = __import__("threading").Lock()
        self.sentences = 0
        self.first: str | None = None
        self.fed = ""
        self.spoken: list[str] = []
        self.closed = False

    def feed(self, delta: str) -> None:
        with self._lock:
            if self.closed:
                return
            self.fed += delta
            ready = [s for s in self._buffer.feed(delta) if s.strip()]
            if ready and self.first is None:
                self.first = ready[0]
            self.sentences += len(ready)
        for sentence in ready:
            self._loop.call_soon_threadsafe(self._queue.put_nowait, sentence)

    def started(self) -> bool:
        with self._lock:
            return self.sentences > 0

    def finish(self, answer: str | None) -> None:
        """Close the feed (event loop thread). Speaks only text not yet queued."""
        with self._lock:
            if self.closed:
                return
            self.closed = True
            if answer is not None and self.sentences == 0:
                tail = [answer]
            else:
                # The final answer is authoritative: anything it has beyond the
                # streamed text is spoken too (normally they are identical).
                if answer is not None and answer.startswith(self.fed):
                    self._buffer.feed(answer[len(self.fed) :])
                tail = [s for s in self._buffer.finish() if s.strip()]
            self.sentences += len(tail)
        for sentence in tail:
            self._queue.put_nowait(sentence)
        self._queue.put_nowait(self._END)

    def abort(self) -> None:
        with self._lock:
            already = self.closed
            self.closed = True
        if not already:
            self._queue.put_nowait(self._END)

    async def sentences_iter(self) -> AsyncIterator[str]:
        while True:
            item = await asyncio.wait_for(self._queue.get(), SENTENCE_GAP_TIMEOUT)
            if item is self._END:
                return
            assert isinstance(item, str)
            self.spoken.append(item)
            yield item


HOST = "127.0.0.1"
# 服务器部署时由 systemd 注入本机 Tailscale 地址；未设置时沿用 Mac 开发机地址。
TAILSCALE_HOST = os.environ.get("JARVIS_TAILSCALE_HOST", "100.64.0.1")
LAN_HOST = "192.168.1.5"
BIND_HOSTS = (HOST, TAILSCALE_HOST)
PORT = 8765
# Optional-address rebind loop: base interval and exponential-backoff ceiling (s).
REBIND_INTERVAL = 10.0
REBIND_BACKOFF_MAX = 300.0


def read_gateway_token(path: Path) -> str:
    """Read a dedicated owner-only token without following a symlink."""
    try:
        value = read_owner_only_file(path, encoding="ascii")
    except CredentialFileError:
        raise PermissionError("gateway token file is unavailable or unsafe") from None
    if value.endswith("\n"):
        value = value[:-1]
    if (
        not value
        or "\n" in value
        or "\r" in value
        or not value.isascii()
        or any(c.isspace() for c in value)
    ):
        raise ValueError("gateway token must contain one nonempty ASCII line")
    return value


def en0_address() -> str | None:
    try:
        result = subprocess.run(
            ["/usr/sbin/ipconfig", "getifaddr", "en0"],
            check=True,
            capture_output=True,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    value = result.stdout.strip()
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return None
    if (
        address.version != 4
        or not address.is_private
        or address.is_unspecified
        or address.is_loopback
    ):
        return None
    return value


def configured_bind_hosts() -> tuple[str, ...]:
    hosts = [HOST, TAILSCALE_HOST]
    lan = en0_address()
    if lan is not None:
        hosts.append(lan)
    return tuple(hosts)


MAX_TTS_BYTES = 24 * 1024 * 1024
# Whole-answer MP3 synthesis deadline in ClientSession.speak().
TTS_SYNTHESIS_TIMEOUT = 90.0
# FailoverSpeech half-open probe: first nonempty chunk deadline. Streaming TTS
# (Volcengine timbre_fx=none, first chunk ~0.7-0.85 s measured) gets 3 s; the
# timbre_fx=jarvis path buffers a whole segment plus one FFmpeg pass first
# (~1.2-1.6 s for a sentence), so it gets 4.5 s.
PROBE_FIRST_CHUNK_TIMEOUT = 3.0
PROBE_FIRST_CHUNK_TIMEOUT_BUFFERED = 4.5
MAX_AUDIO_BYTES = 16000 * 2 * 30
# 听到 Sir 在跟别人说话后保持沉默多久（最后一次说话之后算起）
CONVERSATION_HOLD = 20.0
CONVERSATION_PROMPT = "Sir，您沟通完了吗？还需要我跟您继续汇报吗？"
# 「嗯 / 呃 / 啊 / 哦」这类语气词不构成一个问题，不要拿它去问大脑。
FILLER_WORDS = {"嗯", "呃", "额", "啊", "哦", "唔", "唉", "诶", "欸", "哎"}
# 声纹：先只打分不拦截。参考音质量不足时拦截会误杀 Sir 本人。
SPEAKER_ENFORCE = os.environ.get("JARVIS_SPEAKER_ENFORCE", "1") != "0"
UTTERANCE_DIR = Path.home() / ".jarvis" / "utterances"
MAX_MESSAGE_BYTES = MAX_AUDIO_BYTES * 4 // 3 + 1024
LOG = logging.getLogger("jarvis.voice_gateway")
SERVER_VERSION = "voice-2026.11.15-4"


class BrainOutcomeError(RuntimeError):
    """Sanitized brain failure with an optional provider HTTP status."""

    def __init__(self, code: str, *, provider_status: int | None = None) -> None:
        self.code = code
        self.provider_status = provider_status
        super().__init__(code)


class SpeechBusyError(RuntimeError):
    """Local back-pressure (this gateway's own in-flight vendor-call bound is full).

    Not a vendor failure: FailoverSpeech must never switch providers because of it.
    The message stays ``speech_busy`` so existing logs/diagnostics are unchanged.
    """

    code = "speech_busy"

    def __init__(self) -> None:
        super().__init__("speech_busy")


class _ProviderError(RuntimeError):
    """Log-safe provider outcome carrying a machine-readable ``code``.

    Lets the gateway tell :meth:`VoiceGateway.provider_result` *why* a turn had no
    cloud success without inventing user-facing wording.
    """

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def is_local_backpressure(error: BaseException) -> bool:
    return isinstance(error, SpeechBusyError) or getattr(error, "code", None) == "speech_busy"


def provider_name(provider: object) -> str | None:
    """Short log/status-safe name of a speech provider (never a key or URL)."""
    if provider is None:
        return None
    name = getattr(provider, "provider_name", None)
    return name if isinstance(name, str) else type(provider).__name__


class SpeechProvider(Protocol):
    async def transcribe(self, pcm: bytes) -> str | dict[str, Any]: ...
    def synthesize(self, text: str) -> AsyncIterator[bytes]: ...

    # Optional PCM path, read via getattr(speech, "create_stream", None): a plain
    # method satisfies this, and FailoverSpeech exposes it as a property that is
    # None while its active provider has no PCM stream.
    @property
    def create_stream(self) -> Callable[[], StreamingTTS] | None: ...


class BrainBridge:
    """Bounded bridge to the unchanged synchronous BRAIN sink.

    Only one final transcript per client is submitted at a time. Its legacy
    thread waits on an asyncio coroutine; no network/blocking wait runs on the
    event loop. Speech generation guards live on the client transport, so a
    superseded brain call still finishes and records the single timeline.
    """

    mode = VoiceMode.BRAIN

    def __init__(self, reply: Callable[[str], Awaitable[str]]) -> None:
        self.loop = asyncio.get_running_loop()
        self.reply = reply
        self.waiter: asyncio.Future[str] | None = None
        self._pending_fragment: Callable[[str], object] | None = None
        self.sink = BrainVoiceSink(self, self._reply_sync, on_error=self._error)

    async def _reply_async(
        self, text: str, on_fragment: Callable[[str], object] | None = None
    ) -> str:
        if on_fragment is None or not _accepts_on_fragment(self.reply):
            return await self.reply(text)
        return await self.reply(text, on_fragment=on_fragment)

    def _reply_sync(self, text: str) -> str:
        # Captured on the event loop thread when the transcript was submitted:
        # a later turn can never redirect this turn's fragments.
        on_fragment = self._pending_fragment
        future = asyncio.run_coroutine_threadsafe(self._reply_async(text, on_fragment), self.loop)
        try:
            return future.result()
        except Exception as exc:
            self.loop.call_soon_threadsafe(self._resolve, exc)
            raise

    def start(self, context: VoiceContext, sink: VoiceEventSink) -> None:
        raise RuntimeError("transport_bridge_is_owned_by_session")

    def update_context(self, context: VoiceContext) -> None:
        return  # Context/personality belongs to chat_entry, not the voice vendor.

    def interrupt(self) -> None:
        return  # Transport generations suppress speech, not the brain operation.

    def close(self) -> None:
        return

    def _resolve(self, value: str | Exception | None) -> None:
        if self.waiter is not None and not self.waiter.done():
            if isinstance(value, Exception):
                self.waiter.set_exception(value)
            elif value is None:
                self.waiter.set_exception(RuntimeError("brain_failed"))
            else:
                self.waiter.set_result(value)

    def speak(self, text: str, priority: SpeakPriority = SpeakPriority.REPLY) -> None:
        self.loop.call_soon_threadsafe(self._resolve, text)

    def _error(self, message: str) -> None:
        self.loop.call_soon_threadsafe(self._resolve, None)

    async def answer(self, text: str, on_fragment: Callable[[str], object] | None = None) -> str:
        # One brain call per client at a time (ClientSession.work is sequential
        # and awaits this), so the worker thread always reads THIS turn's
        # callback; a superseded turn's callback checks its own generation.
        self.waiter = self.loop.create_future()
        self._pending_fragment = on_fragment
        self.sink.on_user_transcript(text, final=True)
        return await self.waiter


class ClientSession:
    def __init__(self, gateway: VoiceGateway, websocket: ServerConnection) -> None:
        self.gateway = gateway
        self.ws = websocket
        self.device_id = "legacy-" + uuid.uuid4().hex
        self.device_type: str | None = None
        self.state: dict[str, Any] = {}
        self.state_at = 0.0
        self.selected: bool | None = None
        self.generation = 0
        self.playing = False
        self.conversation_until = 0.0
        self.last_speech_at = 0.0
        self.buffer = bytearray()
        self.queue: asyncio.Queue[tuple[int, bytes | str]] = asyncio.Queue(maxsize=2)
        self.send_lock = asyncio.Lock()
        self.timer: asyncio.Task[None] | None = None
        self.output: asyncio.Task[None] | None = None
        self.outputs: set[asyncio.Task[None]] = set()
        self.bridge = BrainBridge(gateway.reply)
        self.turns: dict[int, tuple[str, str]] = {}
        self.playbacks: dict[int, tuple[str, str]] = {}
        self.active = False
        self.stream_pcm = False
        self.tts_streams: dict[int, StreamingTTS] = {}
        self.tts_completed: set[int] = set()
        self.output_live: LiveReply | None = None
        self.duplex_call: DuplexCall | None = None
        self.duplex_last_chunk: str | None = None
        self.duplex_started_at: str | None = None
        self.duplex_started_mono: float | None = None
        self.duplex_degraded = False
        self.duplex_decision_timer: asyncio.Task[None] | None = None
        self.duplex_idle_task: asyncio.Task[None] | None = None
        self.duplex_last_uplink = 0.0
        self.duplex_muted = False
        self.duplex_other_speaker_at: float | None = None

    async def send(self, message: dict[str, Any], generation: int | None = None) -> None:
        async with self.send_lock:
            if generation is None or generation == self.generation:
                try:
                    await asyncio.wait_for(self.ws.send(json.dumps(message)), 5)
                except TimeoutError:
                    await self.ws.close(1011, "send_timeout")
                    raise

    async def interrupt(self) -> None:
        old = self.generation
        self.generation += 1
        stream = self.tts_streams.get(old)
        if stream is not None:
            stream.cancel()
        if self.output is not None:
            self.output.cancel()
        self.tts_completed.discard(old)
        target = self.playbacks.pop(old, None) or self.turns.get(old)
        if target is not None:
            await self.gateway.observe(
                "record_interrupt",
                target[0],
                interrupted_by="user",
                target_id=target[1],
                device_id=self.device_id,
            )
        if self.playing:
            self.playing = False
            # Legacy clients accepted a generation-less interrupt. Negotiated clients
            # receive the new generation, matching the iPhone/Watch contract.
            message: dict[str, Any] = {"type": "interrupt"}
            if self.device_type is not None:
                message["generation"] = self.generation
            await self.send(message)

    # -- 与别人对话时的让路逻辑 -------------------------------------
    def note_speech(self) -> None:
        self.last_speech_at = time.monotonic()
        if self.conversation_until:
            self.conversation_until = self.last_speech_at + CONVERSATION_HOLD

    def begin_conversation(self) -> None:
        self.last_speech_at = time.monotonic()
        self.conversation_until = self.last_speech_at + CONVERSATION_HOLD

    def conversation_active(self) -> bool:
        return self.conversation_until > time.monotonic()

    async def prompt(self, text: str) -> None:
        """Speak a fixed line without involving the brain."""
        generation = self.generation
        try:
            self.playing = True
            async for chunk in self.gateway.speech.synthesize(text):
                if generation != self.generation:
                    return
                await self.send(
                    {
                        "type": "audio",
                        "data": base64.b64encode(chunk).decode(),
                        "format": "mp3",
                        "final": False,
                        "generation": generation,
                    },
                    generation,
                )
            if generation != self.generation:
                return
            self.tts_completed.add(generation)
            await self.send(
                {
                    "type": "audio",
                    "data": "",
                    "format": "mp3",
                    "final": True,
                    "generation": generation,
                },
                generation,
            )
        except Exception as exc:
            self.playing = False
            LOG.warning("prompt_failed error_type=%s", type(exc).__name__)

    async def commit(self) -> None:
        if not self.buffer:
            return
        # If a previous TTS succeeded but the client never sent playback_done
        # (e.g. MP3 arrived while selected=False and was discarded), playing
        # stays True and blocks every subsequent admit(). Clear it now so the
        # new utterance can proceed.
        if self.playing:
            LOG.info(
                "playing_stale_reset device=%s generation=%d — clearing stale playing flag",
                self.device_id,
                self.generation,
            )
            self.playing = False
        pcm = bytes(self.buffer)
        self.buffer.clear()
        # Diagnosability: without this, an utterance that ASR drops leaves no trace
        # at all and the phone looks "silent" for no visible reason.
        LOG.info(
            "audio_commit device=%s device_type=%s pcm_bytes=%d generation=%d",
            self.device_id,
            self.device_type,
            len(pcm),
            self.generation,
        )
        await self.enqueue(pcm)

    async def enqueue(self, value: bytes | str) -> None:
        try:
            self.queue.put_nowait((self.generation, value))
        except asyncio.QueueFull:
            await self.send({"type": "error", "code": "busy"})

    async def flush_after_gap(self) -> None:
        await asyncio.sleep(self.gateway.utterance_gap)
        await self.commit()

    async def control(self, value: dict[str, Any]) -> None:
        kind = value["type"]
        identity = value.get("device_id")
        if kind == "hello":
            if (
                self.device_type is not None
                or not isinstance(identity, str)
                or not identity.strip()
                or len(identity) > 200
                or value.get("device_type") not in {"iphone", "watch", "mac", "xiaoai", "web"}
                or type(value.get("sample_rate")) is not int
                or value["sample_rate"] != 16000
                or type(value.get("channels")) is not int
                or value["channels"] != 1
                or value.get("encoding") != "pcm_s16le"
                or any(c is not self and c.device_id == identity for c in self.gateway.clients)
            ):
                raise ValueError("invalid hello")
            state = value.get("state", {})
            self.gateway.validate_state(state)
            if type(value.get("stream_pcm", False)) is not bool:
                raise ValueError("invalid PCM capability")
            self.stream_pcm = value.get("stream_pcm", False)
            self.device_id = identity
            self.device_type = value["device_type"]
            LOG.info("hello device=%s device_type=%s", identity, self.device_type)
        elif self.device_type is None or identity != self.device_id:
            raise ValueError("identity mismatch")
        if kind in {"hello", "device_state"}:
            state = value.get("state")
            self.gateway.validate_state(state)
            self.state = dict(cast(dict[str, Any], state))
            self.state_at = time.monotonic()
            await self.gateway.coordinate()
        elif kind == "text":
            text = value.get("text")
            if not isinstance(text, str) or not text.strip() or len(text) > 16000:
                raise ValueError("invalid text")
            if await self.gateway.admit(self):
                await self.interrupt()
                self.buffer.clear()
                if self.timer is not None:
                    self.timer.cancel()
                await self.enqueue(text)
            return
        elif kind == "audio_commit":
            await self.interrupt()
            await self.commit()

    async def receive(self, raw: str | bytes) -> None:
        kind: object = None
        try:
            value = json.loads(raw) if isinstance(raw, str) else None
            if not isinstance(value, dict):
                raise ValueError
            value = cast(dict[str, Any], value)
            kind = value.get("type")
            if kind in {"hello", "device_state", "text", "audio_commit"}:
                await self.control(value)
                return
            if kind in {
                "call_start",
                "call_end",
                "duplex_mute",
                "duplex_decision",
                "other_speaker",
                "playback_chunk_played",
                "playback_interrupted",
                "playback_completed",
            }:
                await self.duplex_control(value)
                return
            if self.gateway.token is not None and self.device_type is None:
                await self.send({"type": "error", "code": "hello_required"})
                return
            if kind == "playback_done":
                if self.duplex_call is not None:
                    if self.duplex_last_chunk is not None:
                        await self.duplex_call.ack(self.duplex_last_chunk)
                    return
                generation = value.get("generation", self.generation)
                if generation == self.generation and generation in self.tts_completed:
                    self.playing = False
                    target = self.playbacks.pop(generation, None)
                    if target is not None:
                        await self.gateway.observe("record_playback_end", target[0], target[1])
                    elif generation in self.turns and self.gateway.ledger is not None:
                        turn, assistant = self.turns[generation]
                        await asyncio.to_thread(
                            self.gateway.ledger.store.append,
                            "voice_playback",
                            {
                                "turn_id": turn,
                                "event": "reported_end",
                                "assistant_id": assistant,
                                "device_id": self.device_id,
                                "timestamp": datetime.now(UTC).isoformat(),
                                "generation": generation,
                            },
                            source=self.device_id,
                            refs=[assistant],
                        )
                return
            if kind == "playback_started":
                generation = value.get("generation")
                if (
                    generation == self.generation
                    and generation in self.turns
                    and generation not in self.playbacks
                ):
                    turn, assistant = self.turns[generation]
                    row = await self.gateway.observe(
                        "record_playback_start", turn, assistant, device_id=self.device_id
                    )
                    if row:
                        self.playbacks[generation] = (turn, row["id"])
                return
            if kind == "audio_commit":
                if self.timer is not None:
                    self.timer.cancel()
                await self.interrupt()
                await self.commit()
                return
            if kind == "audio_end":
                if self.timer is not None:
                    self.timer.cancel()
                await self.commit()
                return
            if (
                kind != "audio"
                or value.get("format") != "pcm_s16le"
                or type(value.get("sample_rate")) is not int
                or value["sample_rate"] != 16000
                or not isinstance(value.get("data"), str)
                or len(value["data"]) > MAX_MESSAGE_BYTES
            ):
                raise ValueError
            pcm = base64.b64decode(value["data"], validate=True)
            if not pcm or len(pcm) % 2 or len(pcm) + len(self.buffer) > MAX_AUDIO_BYTES:
                raise ValueError
            if self.duplex_call is not None:
                self.duplex_last_uplink = time.monotonic()
                await self.duplex_call.feed(pcm)
                return
        except (ValueError, binascii.Error):
            code = (
                "invalid_control" if kind in {"hello", "device_state", "text"} else "invalid_audio"
            )
            await self.send({"type": "error", "code": code})
            return
        if not await self.gateway.admit(self):
            return
        if not self.buffer:
            await self.interrupt()
        self.buffer.extend(pcm)
        if self.timer is not None:
            self.timer.cancel()
        self.timer = asyncio.create_task(self.flush_after_gap())

    async def duplex_control(self, value: dict[str, Any]) -> None:
        if self.device_type is None:
            await self.send({"type": "error", "code": "hello_required"})
            return
        kind = value.get("type")
        if kind == "call_start":
            await self.start_duplex()
            return
        if kind == "call_end":
            await self.stop_duplex("hangup")
            return
        if kind == "duplex_decision":
            await self._duplex_decide(str(value.get("decision") or ""))
            return
        if kind == "other_speaker":
            self.duplex_other_speaker_at = time.monotonic()
            return
        if kind == "duplex_mute":
            set_mic = (
                getattr(self.duplex_call.provider, "set_mic", None) if self.duplex_call else None
            )
            if set_mic is not None:
                await set_mic(not bool(value.get("muted")))
            self.duplex_muted = bool(value.get("muted"))
            return
        if self.duplex_call is None:
            return
        if kind == "playback_chunk_played":
            chunk = value.get("chunk_id")
            if isinstance(chunk, str) and chunk:
                # generation, when the client sends one, must match the
                # chunk's real binding; booleans and wrong generations are
                # refused inside the call before the provider
                await self.duplex_call.ack(chunk, generation=value.get("generation"))
        elif kind == "playback_interrupted":
            generation = value.get("generation")
            if isinstance(generation, bool) or (
                generation is not None and not isinstance(generation, int)
            ):
                return  # a boolean or mistyped generation is refused outright
            played = value.get("played_ms", 0)
            # Only the currently unacknowledged chunk is stopped, and the
            # played duration is clamped to that chunk's real length.
            await self.duplex_call.interrupt(
                generation,
                int(played)
                if isinstance(played, (int, float)) and not isinstance(played, bool)
                else 0,
            )
        elif kind == "playback_completed":
            generation = value.get("generation")
            if type(generation) is int:
                # Wrong generations, duplicates, pre-drain and not-fully-acked
                # receipts are dropped inside the call before the provider.
                await self.duplex_call.complete(generation)
            elif generation is None and self.duplex_last_chunk is not None:
                # Legacy clients (duplex-v1.1, no drain support): the old
                # semantics stay exactly "acknowledge the last chunk". A
                # boolean or non-int generation is refused, never legacy.
                await self.duplex_call.ack(self.duplex_last_chunk)

    async def _duplex_playback_drain(self, generation: int) -> None:
        # Sent after SpeechDone: the generation's audio fully left the server.
        # New clients finish their player and reply playback_completed{generation};
        # old clients ignore the unknown downlink and keep chunk acks.
        await self.send({"type": "playback_drain", "generation": generation})

    async def _duplex_playback_stop(self, generation: int) -> None:
        # Sent on BargeIn: the client stops this generation only and replies
        # playback_interrupted{generation, played_ms}.
        await self.send({"type": "playback_stop", "generation": generation})

    async def start_duplex(self) -> None:
        if self.duplex_call is not None:
            await self.send({"type": "error", "code": "duplex_busy"})
            return
        settings = self.gateway.duplex
        if settings is None or settings.active == "cascade":
            await self.send({"type": "error", "code": "duplex_disabled"})
            return
        if self.gateway.persona is None:
            await self.send({"type": "error", "code": "persona_unavailable"})
            return
        # A reconnecting device may leave a half-open old session behind; take
        # over the slot instead of reporting duplex_busy to the user.
        for other in list(self.gateway.duplex_clients.values()):
            if other is self:
                continue
            if (
                other.device_id == self.device_id
                or getattr(other.ws, "close_code", None) is not None
            ):
                try:
                    await other.stop_duplex("superseded")
                except Exception:  # noqa: BLE001 - dead socket
                    self.gateway.duplex_clients.pop(other.device_id, None)
        if len(self.gateway.duplex_clients) >= settings.max_sessions:
            for other in list(self.gateway.duplex_clients.values()):
                if getattr(other.ws, "close_code", None) is not None:
                    self.gateway.duplex_clients.pop(other.device_id, None)
        if len(self.gateway.duplex_clients) >= settings.max_sessions:
            await self.send({"type": "error", "code": "duplex_busy"})
            return
        reader = getattr(self.gateway, "_duplex_spend", None)
        spend: dict[str, Any] = (
            await asyncio.to_thread(reader)
            if callable(reader)
            else {"available": False, "amount": None}
        )
        limit = settings.cost.monthly_limit
        if (
            spend["available"]
            and spend["amount"] is not None
            and limit > 0
            and float(spend["amount"]) >= limit
        ):
            LOG.warning(
                "duplex_cost_exceeded amount=%.2f limit=%.2f", float(spend["amount"]), limit
            )
            await self.send({"type": "error", "code": "duplex_cost_exceeded", "retryable": False})
            return
        if self.gateway.duplex_provider_factory is not None:
            provider = self.gateway.duplex_provider_factory(settings.active)
        else:
            provider = MossLiveProvider() if settings.active == "mosslive" else None
        if provider is None:
            await self.send({"type": "error", "code": "provider_unavailable"})
            return
        await self.send(
            {
                "type": "duplex_hello",
                "protocol": "duplex-v1.1",
                "provider": settings.active,
                "server_version": SERVER_VERSION,
                "audio": {
                    "format": "pcm_s16le",
                    "sample_rate": 16000,
                    "channels": 1,
                    "chunk_id": True,
                },
                "states": [
                    "connecting",
                    "listening",
                    "thinking",
                    "speaking",
                    "degraded_pending",
                    "degraded",
                    "ended",
                ],
                "features": {
                    "playback_chunk_played": True,
                    "playback_completed": True,
                    "playback_drain": True,
                    "playback_stop": True,
                    "degraded_decision": True,
                },
            }
        )
        call = DuplexCall(
            provider,
            settings.provider_config(settings.active),
            self.gateway.persona,
            self.gateway.reply,
            CallHooks(
                on_audio=self._duplex_audio,
                on_state=self._duplex_state,
                on_text=self._duplex_text,
                on_error=self._duplex_error,
                on_turn=self._duplex_turn,
                on_playback_drain=self._duplex_playback_drain,
                on_playback_stop=self._duplex_playback_stop,
            ),
        )
        self.duplex_call = call
        try:
            await call.start()
        except Exception as exc:  # noqa: BLE001 - device sees a stable code only
            self.duplex_call = None
            self.gateway.duplex_clients.pop(self.device_id, None)
            code = str(getattr(exc, "code", "") or type(exc).__name__)
            LOG.warning("duplex_start_failed code=%s error=%r", code, exc)
            await self.send({"type": "error", "code": code, "retryable": True})
            return
        self.duplex_started_at = datetime.now(UTC).isoformat()
        self.duplex_started_mono = time.monotonic()
        self.duplex_last_uplink = time.monotonic()
        self.duplex_idle_task = asyncio.create_task(self._duplex_idle_watch())
        self.gateway.duplex_clients[self.device_id] = self

    async def stop_duplex(self, reason: str) -> None:
        call, self.duplex_call = self.duplex_call, None
        self.duplex_last_chunk = None
        self.gateway.duplex_clients.pop(self.device_id, None)
        if self.duplex_decision_timer is not None:
            self.duplex_decision_timer.cancel()
            self.duplex_decision_timer = None
        if self.duplex_idle_task is not None:
            self.duplex_idle_task.cancel()
            self.duplex_idle_task = None
        self.duplex_degraded = False
        started_at, started_mono = self.duplex_started_at, self.duplex_started_mono
        # Reset the session bookkeeping before any fallible call: a failing
        # stop/ledger write must not leave the session half-open or lose the
        # "ended" state the device needs to leave thinking/speaking.
        self.duplex_started_at = None
        self.duplex_started_mono = None
        try:
            if call is not None:
                await call.stop(reason)
                if (
                    self.gateway.ledger is not None
                    and started_at is not None
                    and started_mono is not None
                ):
                    duration_ms = (time.monotonic() - started_mono) * 1000
                    session_id = str(getattr(call.provider, "session_id", "") or uuid.uuid4().hex)
                    await self.gateway.observe(
                        "record_duplex_session",
                        session_id,
                        provider=call.config.name,
                        device_id=self.device_id,
                        started_at=started_at,
                        ended_at=datetime.now(UTC).isoformat(),
                        duration_ms=duration_ms,
                        reason=reason,
                    )
                    cost = self.gateway.duplex.cost if self.gateway.duplex is not None else None
                    if cost is not None:
                        amount = duration_ms / 60000.0 * cost.price_per_minute
                        await self.gateway.observe(
                            "record_duplex_cost",
                            session_id,
                            seconds=duration_ms / 1000.0,
                            amount=amount,
                            currency=cost.currency,
                        )
                        if cost.monthly_limit > 0 and amount > 0:
                            spend = await asyncio.to_thread(self.gateway.ledger.duplex_month_spend)
                            if float(spend["amount"]) >= cost.monthly_limit * cost.warn_ratio:
                                LOG.warning(
                                    "duplex_cost_warn month=%s amount=%.2f limit=%.2f",
                                    spend["month"],
                                    spend["amount"],
                                    cost.monthly_limit,
                                )
        except Exception as exc:  # noqa: BLE001 - stopping must always reach "ended"
            LOG.warning("duplex_stop_failed reason=%s error_type=%s", reason, type(exc).__name__)
        finally:
            await self.send({"type": "duplex_state", "state": "ended", "reason": reason})

    async def _duplex_idle_watch(self) -> None:
        try:
            while self.duplex_call is not None:
                await asyncio.sleep(5)
                if self.duplex_muted or not self.duplex_last_uplink:
                    continue
                if time.monotonic() - self.duplex_last_uplink > 30:
                    LOG.warning("duplex_idle_timeout device=%s", self.device_id)
                    await self.stop_duplex("idle_timeout")
                    return
        except asyncio.CancelledError:
            return

    async def duplex_cleanup(self) -> None:
        if self.duplex_call is not None:
            try:
                await self.stop_duplex("disconnect")
            except Exception:  # noqa: BLE001 - socket already gone
                self.duplex_call = None
                self.gateway.duplex_clients.pop(self.device_id, None)

    async def _duplex_turn(self, info: dict[str, Any]) -> None:
        if self.gateway.ledger is None or not str(info.get("user_text") or "").strip():
            return
        await self.gateway.observe(
            "record_duplex_turn",
            uuid.uuid4().hex,
            device_id=self.device_id,
            user_text=str(info.get("user_text") or ""),
            assistant_text=str(info.get("assistant_text") or ""),
            run_id=str(info.get("run_id") or ""),
            first_audio_ms=float(info.get("first_audio_ms") or 0.0),
            # origin=foreground means "not memory"; a turn that ran a real JARVIS
            # delegation is JARVIS content and must be recorded as such.
            origin="jarvis" if info.get("delegated") else "foreground",
            interrupted=bool(info.get("interrupted")),
            played_audio_ms=float(info.get("played_audio_ms") or 0.0),
        )

    async def _duplex_audio(self, pcm: bytes, run_id: str, chunk_id: str, generation: int) -> None:
        self.duplex_last_chunk = chunk_id or self.duplex_last_chunk
        self.generation = generation
        self.playing = True
        await self.send(
            {
                "type": "audio",
                "format": "pcm_s16le",
                "sample_rate": 16000,
                "channels": 1,
                "generation": generation,
                "chunk_id": chunk_id,
                "data": base64.b64encode(pcm).decode("ascii"),
            }
        )

    async def _duplex_state(self, state: str) -> None:
        if state == "listening":
            self.playing = False
        if state == "ended":
            # stop_duplex() sends the single authoritative ended(reason=...).
            return
        await self.send({"type": "duplex_state", "state": state})

    async def _duplex_text(self, role: str, text: str, final: bool) -> None:
        await self.send({"type": f"{role}_transcript", "text": text, "final": final})

    async def _duplex_error(self, code: str) -> None:
        if self.duplex_call is None:
            await self.send({"type": "error", "code": code, "retryable": True})
            return
        self.duplex_degraded = True
        await self.send(
            {
                "type": "duplex_state",
                "state": "degraded_pending",
                "error": code,
                "options": ["cascade", "end"],
                "deadline_ms": 10000,
            }
        )
        if self.duplex_decision_timer is not None:
            self.duplex_decision_timer.cancel()
        self.duplex_decision_timer = asyncio.create_task(self._degrade_timeout())

    async def _degrade_timeout(self) -> None:
        await asyncio.sleep(10)
        if self.duplex_degraded and self.duplex_call is not None:
            await self.stop_duplex("degraded_timeout")

    async def _duplex_decide(self, decision: str) -> None:
        if not self.duplex_degraded:
            return
        self.duplex_degraded = False
        if self.duplex_decision_timer is not None:
            self.duplex_decision_timer.cancel()
            self.duplex_decision_timer = None
        if decision == "cascade":
            await self.stop_duplex("degraded_cascade")
            await self.send({"type": "duplex_state", "state": "degraded", "mode": "cascade"})
        elif decision == "end":
            await self.stop_duplex("degraded_end")

    speak_started: float | None = None

    def _stream_factory_available(self) -> bool:
        speech = self.gateway.speech
        if getattr(speech, "prepare_for_text", None) is not None:
            return True  # resolved per reply from its first sentence
        return getattr(speech, "create_stream", None) is not None

    async def speak(self, text: str, generation: int, live: LiveReply | None = None) -> None:
        """Speak one reply as ONE audio response (one generation, one final).

        With ``live`` (边想边说) sentences are taken from the brain while it is
        still generating; ``text`` is then only the first sentence, used for
        language routing. Sentences are always synthesized in order by this one
        task, so audio is never interleaved and the client sees one ``final``.
        """
        complete = False
        cancelled = False
        started = time.monotonic()
        first_ms = -1
        frames_sent = 0
        total_bytes = 0
        mode = "fallback"
        stream: StreamingTTS | None = None
        if live is not None:
            # Replays already-consumed sentences first so a PCM->MP3 fallback
            # re-speaks nothing the client has played and loses nothing queued.
            consumed: list[str] = []

            async def live_text() -> AsyncIterator[str]:
                for sentence in list(consumed):
                    yield sentence
                async for sentence in live.sentences_iter():
                    consumed.append(sentence)
                    yield sentence

            def sentence_source(_: str) -> AsyncIterator[str]:
                return live_text()
        else:
            sentence_source = self.gateway.text_fragments

        async def emit(chunk: bytes, audio_format: str) -> None:
            nonlocal first_ms, frames_sent, total_bytes
            if generation != self.generation:
                raise asyncio.CancelledError
            if not chunk:
                return
            total_bytes += len(chunk)
            if total_bytes > MAX_TTS_BYTES:
                raise RuntimeError("tts_too_large")
            self.playing = True
            await self.send(
                {
                    "type": "audio",
                    "data": base64.b64encode(chunk).decode(),
                    "format": audio_format,
                    "final": False,
                    "generation": generation,
                    **(
                        {"sample_rate": 16000, "channels": 1} if audio_format == "pcm_s16le" else {}
                    ),
                },
                generation,
            )
            if generation != self.generation:
                raise asyncio.CancelledError
            frames_sent += 1
            if first_ms < 0:
                first_ms = round((time.monotonic() - started) * 1000)
                LOG.info(
                    "tts_first_chunk device=%s generation=%d ms=%d "
                    "tts_mode=%s tts_first_chunk_ms=%d",
                    self.device_id,
                    generation,
                    first_ms,
                    mode,
                    first_ms,
                )

        try:
            prepare_language = getattr(self.gateway.speech, "prepare_for_text", None)
            if prepare_language is not None:
                # LanguageRoutedSpeech.prepare_for_text() returns a fresh,
                # call-local SpeechRoute (never shared mutable state), so
                # concurrent sessions preparing different languages on the
                # same wrapper each get their own, independent answer;
                # synthesize()/the fallback branch re-resolve the language
                # from the real text regardless, so a provider without this
                # hook is unaffected.
                factory = prepare_language(text).create_stream
            else:
                factory = getattr(self.gateway.speech, "create_stream", None)
            if self.stream_pcm and factory is not None:
                mode = "stream"
                try:
                    stream = cast(StreamingTTS, factory())
                    self.tts_streams[generation] = stream
                    # A live reply also waits on the brain; LiveReply's per-gap
                    # timeout bounds stalls, this bounds the whole response.
                    async with asyncio.timeout(
                        TTS_SYNTHESIS_TIMEOUT if live is None else LIVE_REPLY_TIMEOUT
                    ):
                        async for chunk in stream.stream(sentence_source(text)):
                            await emit(chunk, "pcm_s16le")
                    if generation != self.generation:
                        raise asyncio.CancelledError
                    if not frames_sent:
                        raise RuntimeError("tts_empty")
                except (ConnectionClosed, asyncio.CancelledError):
                    raise
                except Exception as exc:
                    if generation != self.generation:
                        raise asyncio.CancelledError from None
                    if stream is not None:
                        stream.cancel()
                    LOG.warning(
                        "tts_fallback device=%s generation=%d reason=%s frames_sent=%d retry=1",
                        self.device_id,
                        generation,
                        exc.code if isinstance(exc, StreamingTTSError) else type(exc).__name__,
                        frames_sent,
                    )
                    if self.playing:
                        await self.send({"type": "interrupt", "generation": generation}, generation)
                        self.playing = False
                    mode = "fallback"
                    stream = None
            if mode == "fallback":
                before = frames_sent
                speech = self.gateway.speech
                from voice_piper import accepts_interrupted

                def synth(piece: str) -> AsyncIterator[bytes]:
                    # A user interrupt / disconnect bumps the generation before
                    # cancelling; only other cancellations (this deadline) are
                    # charged to the vendor that has not produced audio yet.
                    # accepts_interrupted() replaces a hard isinstance(FailoverSpeech)
                    # check so a LanguageRoutedSpeech wrapping FailoverSpeech still
                    # gets the callback (it forwards it to the inner candidate).
                    if accepts_interrupted(speech):
                        return speech.synthesize(
                            piece, interrupted=lambda: generation != self.generation
                        )
                    return speech.synthesize(piece)

                if live is None:
                    async with asyncio.timeout(TTS_SYNTHESIS_TIMEOUT):
                        async for chunk in synth(text):
                            await emit(chunk, "mp3")
                else:
                    # PCM stream failed mid-reply: wait for the whole answer and
                    # send ONE MP3, exactly like the non-live fallback.
                    async with asyncio.timeout(LIVE_REPLY_TIMEOUT):
                        whole = "".join([piece async for piece in sentence_source(text)])
                    async with asyncio.timeout(TTS_SYNTHESIS_TIMEOUT):
                        async for chunk in synth(whole):
                            await emit(chunk, "mp3")
                if frames_sent == before:
                    raise RuntimeError("tts_empty")
            final_format = "pcm_s16le" if mode == "stream" else "mp3"
            self.tts_completed.add(generation)
            await self.send(
                {
                    "type": "audio",
                    "data": "",
                    "format": final_format,
                    "final": True,
                    "generation": generation,
                    **(
                        {"sample_rate": 16000, "channels": 1} if final_format == "pcm_s16le" else {}
                    ),
                },
                generation,
            )
            complete = True
            self.gateway.provider_result(None)
        except ConnectionClosed:
            return
        except asyncio.CancelledError:
            cancelled = True
            if stream is not None:
                stream.cancel()
            LOG.info(
                "turn_cancelled device=%s generation=%d frames_sent=%d",
                self.device_id,
                generation,
                frames_sent,
            )
            raise
        except Exception as exc:
            self.gateway.provider_result(exc)
            LOG.warning("tts_failed error_type=%s", type(exc).__name__)
            with contextlib.suppress(ConnectionClosed, TimeoutError):
                await self.send({"type": "error", "code": "tts_failed"}, generation)
        finally:
            if stream is not None:
                stream.cancel()
            self.tts_streams.pop(generation, None)
            if not complete:
                self.tts_completed.discard(generation)
            LOG.info(
                "tts_timing device=%s generation=%d tts_mode=%s "
                "tts_first_chunk_ms=%d tts_total_ms=%d frames_sent=%d status=%s",
                self.device_id,
                generation,
                mode,
                first_ms,
                round((time.monotonic() - started) * 1000),
                frames_sent,
                "success" if complete else "cancelled" if cancelled else "failed",
            )
            target = self.turns.get(generation)
            if target is not None:
                await self.gateway.observe(
                    "record_tts",
                    target[0],
                    target[1],
                    status="success" if complete else "failed",
                    voice_id=getattr(self.gateway.speech, "voice", "provider-unspecified"),
                    audio_duration_ms=None,
                    error=(
                        None
                        if complete
                        else "turn_cancelled"
                        if cancelled
                        else "synthesis_incomplete"
                    ),
                )

    async def work(self) -> None:
        while True:
            generation, source = await self.queue.get()
            try:
                if generation != self.generation:
                    continue
                self.active = True
                turn_started = time.monotonic()
                self.gateway.last_call_at = datetime.now(UTC).isoformat()
                self.gateway.publish_status()
                if isinstance(source, bytes) and await asyncio.to_thread(
                    self.gateway.ensure_speaker_ready
                ):
                    owner, score = await asyncio.to_thread(self.gateway.speaker.is_owner, source)
                    await asyncio.to_thread(self.gateway.save_utterance, self.device_id, source)
                    LOG.info(
                        "speaker_score device=%s score=%s owner=%s mode=%s",
                        self.device_id,
                        "n/a" if score is None else f"{score:.2f}",
                        owner,
                        "enforce" if SPEAKER_ENFORCE else "shadow",
                    )
                    if not SPEAKER_ENFORCE:
                        owner = None
                    if owner is False:
                        # 别人在说话：不回答、不转写，进入让路状态等他们说完。
                        LOG.info(
                            "speaker_foreign device=%s score=%.2f", self.device_id, score or 0.0
                        )
                        self.begin_conversation()
                        self.gateway.speaker_events.append((self.device_id, score, False))
                        continue
                    if owner is True:
                        self.gateway.speaker_events.append((self.device_id, score, True))
                        if self.conversation_active():
                            # Sir 正和对方聊天，不要插嘴。
                            LOG.info("speaker_hold_owner_talking device=%s", self.device_id)
                            self.note_speech()
                            continue
                result = (
                    await self.gateway.speech.transcribe(source)
                    if isinstance(source, bytes)
                    else source
                )
                if isinstance(source, bytes):
                    # Report cloud key health based on which ASR engine actually served.
                    # A local fallback proves the cloud call failed, so the key is not
                    # valid this turn; the local transcript itself still succeeds.
                    if (
                        self.gateway.asr_fallback is not None
                        and self.gateway.asr_fallback.last_engine == "local"
                    ):
                        self.gateway.provider_result(_ProviderError("asr_fallback_local"))
                    else:
                        self.gateway.provider_result(None)
                asr_done = time.monotonic()
                metadata = result if isinstance(result, dict) else {}
                text = metadata.get("text", "") if isinstance(result, dict) else result
                if not isinstance(text, str) or not text.strip() or generation != self.generation:
                    # An empty transcript (or a superseded generation) previously
                    # vanished without a trace; log it so a silent phone is diagnosable.
                    LOG.info(
                        "asr_empty device=%s superseded=%s transcript_type=%s",
                        self.device_id,
                        generation != self.generation,
                        type(text).__name__,
                    )
                    continue
                if text.strip("，。！？、…,.!? ") in FILLER_WORDS:
                    LOG.info("asr_filler device=%s chars=%d", self.device_id, len(text))
                    self.note_speech()
                    continue
                LOG.info(
                    "asr_text device=%s chars=%d",
                    self.device_id,
                    len(text),
                )
                row = await self.gateway.observe(
                    "record_user",
                    text,
                    device_id=self.device_id,
                    asr_confidence=metadata.get("asr_confidence"),
                    emotion=metadata.get("emotion"),
                    events=metadata.get("events"),
                    audio_duration_ms=len(source) / 32 if isinstance(source, bytes) else 0,
                )
                turn = row["payload"]["turn_id"] if row else None
                if turn is not None:
                    self.turns[generation] = (turn, row["id"])
                await self.send(
                    {
                        "type": "text",
                        "role": "user",
                        "text": text,
                        "final": True,
                        "generation": generation,
                    },
                    generation,
                )
                if generation != self.generation:
                    continue
                start = time.monotonic()

                # ── 边想边说 ──────────────────────────────────────────────
                # The brain's text deltas feed one LiveReply; the first complete
                # sentence starts ONE speak() task that keeps consuming sentences
                # until the answer is final. Nothing streamed -> old path exactly.
                live = LiveReply(asyncio.get_running_loop())
                live_started = asyncio.Event()

                # Only a PCM-streaming client can start playback before the
                # answer is final; MP3 clients buffer to ``final`` (PROTOCOL.md),
                # so for them the unchanged whole-answer path is used.
                live_capable = self.stream_pcm and self._stream_factory_available()

                def _on_fragment(
                    delta: str,
                    generation: Any = generation,
                    live: Any = live,
                    live_started: Any = live_started,
                ) -> None:
                    if generation != self.generation:
                        live.abort()
                        return
                    had = live.started()
                    live.feed(delta)
                    if not had and live.started():
                        live._loop.call_soon_threadsafe(live_started.set)

                def _start_live(generation: Any = generation, live: Any = live) -> None:
                    if generation != self.generation or self.output_live is live:
                        return
                    self.output_live = live
                    self.speak_started = time.monotonic()
                    # The first sentence routes language; speak pulls the rest.
                    task = asyncio.create_task(self.speak(live.first or "", generation, live))
                    self.output = task
                    self.outputs.add(task)
                    task.add_done_callback(self.outputs.discard)

                async def _watch_live(live_started: Any = live_started) -> None:
                    await live_started.wait()
                    _start_live()

                watcher = asyncio.create_task(_watch_live())
                try:
                    answer = await self.gateway.answer(
                        self.bridge,
                        text,
                        turn_id=turn,
                        started=start,
                        on_fragment=_on_fragment if live_capable else None,
                    )
                except BaseException:
                    live.abort()
                    raise
                finally:
                    watcher.cancel()
                    await asyncio.gather(watcher, return_exceptions=True)
                if live.started() and self.output_live is not live:
                    _start_live()
                brain_done = time.monotonic()
                self.speak_started = brain_done
                LOG.info(
                    "turn_timing device=%s asr_ms=%d brain_ms=%d answer_chars=%d",
                    self.device_id,
                    round((asr_done - turn_started) * 1000),
                    round((brain_done - start) * 1000),
                    len(answer or ""),
                )
                # Answer is recorded even if superseded, but must never be spoken.
                if generation != self.generation:
                    live.abort()
                    if turn is not None:
                        self.gateway.assistant_ids.pop(turn, None)
                    continue
                if turn is not None:
                    assistant = self.gateway.assistant_ids.pop(turn)
                    self.turns[generation] = (turn, assistant)
                if turn is not None:
                    # Only retain current and just-interrupted turn references.
                    self.turns = {g: t for g, t in self.turns.items() if g >= generation - 1}
                await self.send(
                    {
                        "type": "text",
                        "role": "assistant",
                        "text": answer,
                        "final": True,
                        "generation": generation,
                    },
                    generation,
                )
                if self.output_live is live:
                    # Already speaking: hand over only the not-yet-sentenced tail.
                    live.finish(answer)
                else:
                    live.abort()
                    self.output = asyncio.create_task(self.speak(answer, generation))
                    self.outputs.add(self.output)
                    self.output.add_done_callback(self.outputs.discard)
            except ConnectionClosed:
                return
            except Exception as exc:
                self.gateway.provider_result(exc)
                # LauncherError contains launcher-owned diagnostics, not raw vendor
                # responses. Retain its message and raise site locally; never echo
                # either on the device socket or log arbitrary provider exceptions.
                from chat_launcher import LauncherError

                if isinstance(exc, LauncherError):
                    LOG.warning(
                        "turn_failed error_type=%s error=%s",
                        type(exc).__name__,
                        str(exc),
                        exc_info=True,
                    )
                else:
                    LOG.warning("turn_failed error_type=%s", type(exc).__name__)
                with contextlib.suppress(ConnectionClosed, TimeoutError):
                    message: dict[str, Any] = {"type": "error", "code": "turn_failed"}
                    if isinstance(exc, BrainOutcomeError):
                        message["code"] = exc.code
                        if exc.provider_status is not None:
                            message["provider_status"] = exc.provider_status
                    await self.send(message, generation)
            finally:
                self.active = False
                self.queue.task_done()

    async def run(self) -> None:
        worker = asyncio.create_task(self.work())
        try:
            async for raw in self.ws:
                await self.receive(raw)
        except ConnectionClosed:
            pass
        finally:
            self.generation += 1
            tasks = [task for task in (worker, self.timer) if task is not None]
            tasks.extend(self.outputs)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            LOG.info("client_disconnected")


#: 浏览器不能在 WebSocket 握手时带 Authorization 头，只能把同一把 token 放进查询串。
#: 所以这条通道**只对本机网页 Origin** 开：Origin 必须精确命中允许列表（环境变量可覆盖）。
BROWSER_ORIGINS_ENV = "JARVIS_VOICE_BROWSER_ORIGINS"
DEFAULT_BROWSER_ORIGINS = (
    "http://127.0.0.1:8767",
    "http://localhost:8767",
    # 公网入口（Cloudflare Tunnel → 本机 9000 → 8767）。网页在 https 下，ws 必须是 wss。
    # 用二级域名 jarvis.jadeyn.cn：根域留给同域下的其他系统（闲鱼/NA S 那套），不要占。
    "https://jarvis.jadeyn.cn",
    "https://jadeyn.cn",
    "https://www.jadeyn.cn",
)


def browser_origins(environ: Mapping[str, str] | None = None) -> tuple[str, ...]:
    env = os.environ if environ is None else environ
    raw = (env.get(BROWSER_ORIGINS_ENV) or "").strip()
    if not raw:
        return DEFAULT_BROWSER_ORIGINS
    return tuple(item.strip().rstrip("/") for item in raw.split(",") if item.strip())


def query_token(path: str) -> str | None:
    """``?token=…`` 里的那一个 token；缺失或重复一律当作没有。"""
    try:
        values = urllib.parse.parse_qs(urllib.parse.urlsplit(path or "").query).get("token") or []
    except ValueError:
        return None
    return values[0] if len(values) == 1 and values[0].strip() else None


class VoiceGateway:
    def __init__(
        self,
        speech: SpeechProvider,
        reply: Callable[[str], Awaitable[str]],
        *,
        utterance_gap: float = 0.5,
        max_clients: int = 32,
        token: str | None = None,
        bind_hosts: tuple[str, ...] = (HOST,),
        ledger: Any = None,
        status_root: Path | None = None,
        heartbeat_ttl: float = 45,
        text_fragments: FragmentSource = answer_fragments,
        speaker: Any = None,
        allow_lan: bool = False,
        english_voice_ready: bool | None = None,
        asr_fallback: Any = None,
        duplex: DuplexSettings | None = None,
        persona: Any = None,
        duplex_provider_factory: Callable[[str], Any] | None = None,
        device_store: Any = None,
    ) -> None:
        if not 0 < utterance_gap <= 5 or max_clients < 1 or not 0 < heartbeat_ttl <= 120:
            raise ValueError("invalid gateway bounds")
        current_lan = en0_address()
        allowed_hosts = {HOST, TAILSCALE_HOST}
        if current_lan is not None:
            allowed_hosts.add(current_lan)
        if not bind_hosts or any(h not in allowed_hosts for h in bind_hosts):
            raise ValueError(
                "only explicit loopback, this Mac's Tailscale and en0 addresses are allowed"
            )
        if LAN_HOST in bind_hosts and en0_address() != LAN_HOST:
            raise ValueError("LAN address is not available")
        if token is not None and (
            len(token) < 24 or not token.isascii() or any(c.isspace() for c in token)
        ):
            raise ValueError("invalid gateway token")
        if any(h != HOST for h in bind_hosts) and token is None:
            raise ValueError("private network addresses require a gateway token")
        self.speech = speech
        self.reply = reply
        self.speaker = speaker
        self.speaker_events: deque[tuple[str, float | None, bool]] = deque(maxlen=200)
        self.text_fragments = text_fragments
        self.utterance_gap = utterance_gap
        self.max_clients = max_clients
        self.token = token
        self.bind_hosts = bind_hosts
        self.listening_hosts = bind_hosts
        # Re-probing en0 for a new LAN address after startup is opt-in (run_cli
        # passes --lan, default on) and additionally needs a token and macOS.
        self.allow_lan = allow_lan
        self._rebind_retry_at: dict[str, float] = {}
        self._rebind_failures: dict[str, int] = {}
        self.ledger = ledger
        self.status_root = status_root
        self.heartbeat_ttl = heartbeat_ttl
        self.clients: set[ClientSession] = set()
        self.brain_calls: set[asyncio.Task[str]] = set()
        self.assistant_ids: dict[str, str] = {}
        self.owner: ClientSession | None = None
        self.coordination_lock = asyncio.Lock()
        self.running = False
        self.last_call_at: str | None = None
        self.bailian_key_valid: bool | None = None
        self.english_voice_ready = english_voice_ready
        self.asr_fallback = asr_fallback
        self.duplex = duplex
        self.persona = persona
        self.duplex_provider_factory = duplex_provider_factory
        self.device_store = device_store
        if duplex is not None and duplex.cost.price_per_minute <= 0:
            LOG.warning(
                "duplex_cost_disabled reason=price_per_minute_zero currency=%s limit=%.2f",
                duplex.cost.currency,
                duplex.cost.monthly_limit,
            )
        self.speaker_reason: str | None = None
        self._speaker_warn_at = 0.0
        self.duplex_clients: dict[str, ClientSession] = {}
        self.instance_id = uuid.uuid4().hex

    def ensure_speaker_ready(self) -> bool:
        """Retryable speaker readiness: the reference WAV may appear after startup."""
        if self.speaker is None:
            self.speaker_reason = self.speaker_reason or "no_verifier"
            return False
        try:
            from voice_speaker import ensure_reference

            if ensure_reference(self.speaker):
                self.speaker_reason = None
                return True
            self.speaker_reason = "no_reference"
        except Exception as exc:  # noqa: BLE001 - status must never break the loop
            self.speaker_reason = type(exc).__name__
        now = time.monotonic()
        if now - self._speaker_warn_at > 60.0:
            self._speaker_warn_at = now
            LOG.warning("speaker_unavailable reason=%s", self.speaker_reason)
        return False

    def speaker_status(self) -> dict[str, Any]:
        """Status-safe speaker observability: never silently fail open."""
        if self.speaker is None:
            return {"speaker_ready": False, "speaker_reason": self.speaker_reason or "no_verifier"}
        return {"speaker_ready": self.speaker_reason is None, "speaker_reason": self.speaker_reason}

    async def observe(self, method: str, *args: Any, **kwargs: Any) -> Any:
        if self.ledger is None:
            return None

        def write() -> Any:
            # The gateway owns richer ASR metadata than the initial ledger API.
            # Keep one transcript event, in its existing category and schema.
            if method == "record_user":
                return self.ledger.store.append(
                    "voice_user",
                    {
                        "turn_id": uuid.uuid4().hex,
                        "event": "transcript",
                        "speaker": "user",
                        "text": args[0],
                        "emotion": kwargs.get("emotion"),
                        "events": kwargs.get("events"),
                        "asr_confidence": kwargs["asr_confidence"],
                        "audio_duration_ms": kwargs["audio_duration_ms"],
                        "timestamp": datetime.now(UTC).isoformat(),
                        "device_id": kwargs["device_id"],
                    },
                    source=kwargs["device_id"],
                )
            if (
                method == "record_tts"
                and kwargs.get("status") == "success"
                and kwargs.get("audio_duration_ms") is None
            ):
                # Existing record_tts requires known audio duration. Transport
                # success is observable, duration is not: append an explicit
                # unknown-duration outcome instead of fabricating milliseconds.
                turn_id, assistant_id = args
                return self.ledger.store.append(
                    "voice_assistant",
                    {
                        "turn_id": turn_id,
                        "event": "tts",
                        "speaker": "jarvis",
                        "assistant_id": assistant_id,
                        "status": "success",
                        "voice_id": kwargs["voice_id"],
                        "audio_duration_ms": None,
                        "error": None,
                        "timestamp": datetime.now(UTC).isoformat(),
                    },
                    source="tts",
                    refs=[assistant_id],
                )
            return getattr(self.ledger, method)(*args, **kwargs)

        try:
            return await asyncio.to_thread(write)
        except Exception as exc:  # noqa: BLE001 - a ledger failure must never kill the realtime pump
            LOG.warning("ledger_write_failed method=%s error_type=%s", method, type(exc).__name__)
            return None

    def _duplex_spend(self) -> dict[str, Any]:
        """Month spend for status and cost gating.

        A failed read reports ``available=False`` with ``amount=None`` instead of
        pretending nothing has been spent: an unknown cost must never look like 0.
        """
        if self.ledger is None or not hasattr(self.ledger, "duplex_month_spend"):
            return {"amount": 0.0, "ratio": 0.0, "available": False}
        try:
            spend = self.ledger.duplex_month_spend()
        except Exception as exc:  # noqa: BLE001 - status must never break the gateway
            LOG.warning("duplex_spend_unavailable error_type=%s", type(exc).__name__)
            return {"amount": None, "ratio": 0.0, "available": False}
        limit = self.duplex.cost.monthly_limit if self.duplex is not None else 0.0
        amount = float(spend.get("amount") or 0.0)
        return {
            "amount": amount,
            "ratio": (amount / limit) if limit > 0 else 0.0,
            "available": True,
        }

    def publish_status(self) -> None:
        if self.status_root is None:
            return
        target = self.status_root / "gateway-status.json"
        spend = self._duplex_spend()
        value = {
            "pid": os.getpid(),
            "instance_id": self.instance_id,
            "updated_at": time.time(),
            "gateway_running": self.running,
            "bailian_key_valid": self.bailian_key_valid,
            "last_call_at": self.last_call_at,
            "duplex_active": self.duplex.active if self.duplex is not None else "cascade",
            "duplex_max_sessions": self.duplex.max_sessions if self.duplex is not None else 0,
            "duplex_sessions": len(self.duplex_clients),
            "duplex_month_spend": spend["amount"],
            "duplex_cost_available": spend["available"],
            "duplex_month_limit": self.duplex.cost.monthly_limit
            if self.duplex is not None
            else 0.0,
            "duplex_cost_ratio": spend["ratio"],
            **self.tts_status(),
            **self.asr_status(),
            **self.speaker_status(),
        }
        temporary = target.with_name(".gateway-status-" + self.instance_id)
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(value, handle)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)

    def active_speech(self) -> Any:
        """The provider that is actually serving TTS right now (unwraps all wrappers)."""
        from voice_piper import LanguageRoutedSpeech

        speech: Any = self.speech
        if isinstance(speech, LanguageRoutedSpeech):
            speech = speech.active
        if isinstance(speech, FailoverSpeech):
            return speech.active
        return speech

    def tts_status(self) -> dict[str, Any]:
        """Status-safe TTS observability: active vendor name, switch count, timbre outcome."""
        from voice_piper import LanguageRoutedSpeech

        active = self.active_speech()
        timbre: bool | None = None
        if active is not None:
            value = getattr(active, "timbre_applied", False)
            timbre = value if isinstance(value, bool) else None
        chinese: Any = self.speech
        if isinstance(chinese, LanguageRoutedSpeech):
            chinese = chinese.chinese
        return {
            "tts_active": provider_name(active),
            "tts_failovers": (
                chinese.failovers_total if isinstance(chinese, FailoverSpeech) else 0
            ),
            "timbre_applied": timbre,
            "english_voice_ready": self.english_voice_ready,
        }

    def asr_status(self) -> dict[str, Any]:
        """Status-safe ASR observability: which engine served most recently, fallback count."""
        fallback = self.asr_fallback
        if fallback is None:
            return {
                "asr_active": "cloud",
                "asr_fallbacks": 0,
                "asr_fallback_attempts": 0,
                "asr_fallback_success": 0,
                "asr_fallback_failures": 0,
                "asr_affect_timeouts": 0,
                "asr_affect_dropped": 0,
            }
        return {
            "asr_active": fallback.last_engine,
            "asr_fallbacks": fallback.fallback_count,
            "asr_fallback_attempts": fallback.fallback_attempts,
            "asr_fallback_success": fallback.fallback_success,
            "asr_fallback_failures": fallback.fallback_failures,
            "asr_affect_timeouts": fallback.affect_timeouts,
            "asr_affect_dropped": fallback.affect_dropped,
        }

    def provider_result(self, error: Exception | None) -> None:
        speech = self.active_speech()
        if isinstance(speech, (BailianSpeech, VolcengineBailianSpeech)):
            if error is None:
                self.bailian_key_valid = True
            elif getattr(error, "code", None) in {"invalid_key", "asr_fallback_local"}:
                # A local fallback means the cloud call failed this turn: the local
                # transcript is fine, but the key is not proven usable.
                self.bailian_key_valid = False
            self.publish_status()

    @staticmethod
    def validate_state(value: Any) -> None:
        if not isinstance(value, dict):
            raise ValueError("invalid state")
        state = cast(dict[str, Any], value)
        if len(state) > 64:
            raise ValueError("invalid state")
        for key in (
            "wearing",
            "locked",
            "face_down",
            "bluetooth_enabled",
            "headphones_worn",
            "app_foreground",
            "headphones_connected",
            "screen_on",
            "charging",
        ):
            if key in state and state[key] is not None and type(state[key]) is not bool:
                raise ValueError("invalid state boolean")
        for key in ("signal_strength", "recently_used", "normalized_doa_variance"):
            if key in state and state[key] is not None:
                number = state[key]
                if type(number) not in (int, float) or not 0 <= number <= 1:
                    raise ValueError("invalid normalized telemetry")

    async def coordinate(self) -> None:
        from device_routing import DeviceState, arbitrate

        async with self.coordination_lock:
            now = time.monotonic()
            live = [
                c
                for c in self.clients
                if c.device_type is not None and now - c.state_at < self.heartbeat_ttl
            ]
            states: list[DeviceState] = []
            for client in live:
                state = client.state
                doa = state.get("normalized_doa_variance")
                states.append(
                    DeviceState(
                        client.device_id,
                        cast(str, client.device_type),
                        signal_strength=state.get("signal_strength") or 0,
                        recently_used=state.get("recently_used") or 0,
                        normalized_doa_variance=doa if doa is not None else 1,
                        wearing=state.get("wearing") is True,
                        face_down=state.get("face_down") is True,
                        locked=state.get("locked") is True,
                        bluetooth_enabled=state.get("bluetooth_enabled") is not False,
                        headphones_worn=state.get("headphones_worn") is True,
                    )
                )
            try:
                winner = arbitrate(states)
            except ValueError:
                winner = None
            # Pin an admitted utterance through ASR/brain/TTS/playback. Telemetry
            # changes cannot hand a partly-captured utterance to another device.
            # An owner that has finished capturing and is only waiting on the brain
            # ("thinking") does NOT hold the channel: another device that starts
            # speaking takes over, and its first frame interrupts the pending turn.
            # Without this the microphone stays on one device for the whole
            # brain call and the other devices are suppressed the entire time.
            if (
                self.owner is not None
                and self.owner in live
                and (self.owner.buffer or self.owner.playing or not self.owner.queue.empty())
                and any(
                    s.device_id == self.owner.device_id
                    and s.online
                    and not s.locked
                    and not s.face_down
                    and s.bluetooth_enabled
                    for s in states
                )
            ):
                winner = self.owner.device_id
            self.owner = next((c for c in live if c.device_id == winner), None)
            LOG.info(
                "arbitrate live=%s owner=%s",
                [c.device_id for c in live],
                self.owner.device_id if self.owner else None,
            )
            for client in list(self.clients):
                if client.device_type is None:
                    continue
                selected = client is self.owner
                if client.selected != selected:
                    client.selected = selected
                    if not selected:
                        client.buffer.clear()
                        if client.timer is not None:
                            client.timer.cancel()
                        await client.interrupt()
                    with contextlib.suppress(ConnectionClosed, TimeoutError):
                        await client.send({"type": "selected" if selected else "suppressed"})

    async def admit(self, client: ClientSession) -> bool:
        if client.device_type is None:
            return self.token is None  # Explicit loopback fixture/legacy compatibility.
        await self.coordinate()
        if client is not self.owner:
            await client.send({"type": "suppressed"})
            return False
        return True

    async def answer(
        self,
        bridge: BrainBridge,
        text: str,
        *,
        turn_id: str | None = None,
        started: float | None = None,
        on_fragment: Callable[[str], object] | None = None,
    ) -> str:
        if len(self.brain_calls) >= self.max_clients:
            raise RuntimeError("brain_busy")

        async def submit() -> str:
            answer = await bridge.answer(text, on_fragment=on_fragment)
            if turn_id is not None:
                row = await self.observe(
                    "record_assistant",
                    turn_id,
                    answer,
                    generation_ms=(time.monotonic() - (started or time.monotonic())) * 1000,
                )
                if row:
                    # Bounded diagnostic handoff, including results from clients
                    # that disconnected after submitting their one brain call.
                    if len(self.assistant_ids) >= self.max_clients * 2:
                        self.assistant_ids.pop(next(iter(self.assistant_ids)))
                    self.assistant_ids[turn_id] = row["id"]
            return answer

        task = asyncio.create_task(submit())
        self.brain_calls.add(task)

        def done(call: asyncio.Task[str]) -> None:
            self.brain_calls.discard(call)
            if not call.cancelled():
                call.exception()

        task.add_done_callback(done)
        return await asyncio.shield(task)

    async def authenticate(self, connection: ServerConnection, request: Any) -> Any:
        if self.token is None and self.device_store is None:
            return None
        headers = request.headers.get_all("Authorization")
        if not headers:
            # 浏览器分支：Origin 必须在允许列表里，且查询串里的 token 与网关同一把。
            origin = ""
            try:
                origin = (request.headers.get("Origin") or "").strip().rstrip("/")
            except Exception:  # noqa: BLE001 - 头解析失败按"没有 Origin"处理
                origin = ""
            candidate = query_token(getattr(request, "path", "") or "")
            if (
                origin
                and origin in browser_origins()
                and self.token is not None
                and candidate is not None
                and hmac.compare_digest(candidate, self.token)
            ):
                LOG.warning("voice_auth_browser_origin origin=%s", origin)
                return None
        if len(headers) == 1:
            if self.token is not None and hmac.compare_digest(headers[0], "Bearer " + self.token):
                return None
            if self.device_store is not None and headers[0].startswith("Bearer "):
                try:
                    self.device_store.authenticate(headers[0][7:])
                    return None
                except Exception as exc:  # noqa: BLE001 - fall through to 401
                    LOG.warning("voice_auth_rejected detail=%s", type(exc).__name__)
        response = connection.respond(HTTPStatus.UNAUTHORIZED, "gateway authorization required\n")
        response.headers["WWW-Authenticate"] = "Bearer"
        return response

    def save_utterance(self, device_id: str, pcm: bytes) -> None:
        """Optionally keep the newest utterances for speaker calibration.

        Off by default: the duplex contract (D11) says call audio is not
        persisted, and a raw owner recording on disk is a privacy liability.
        Set JARVIS_VOICE_KEEP_UTTERANCES=1 to keep a bounded window; even then
        the files are owner-only (0600 inside a 0700 directory) and never
        followed through a symlink.
        """
        if os.environ.get("JARVIS_VOICE_KEEP_UTTERANCES", "").strip() != "1":
            return
        try:
            import wave

            UTTERANCE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(UTTERANCE_DIR, 0o700)
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
            path = UTTERANCE_DIR / f"{stamp}-{device_id[:24]}.wav"
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(descriptor, "wb") as raw, wave.open(raw, "wb") as handle:
                handle.setnchannels(1)
                handle.setsampwidth(2)
                handle.setframerate(16000)
                handle.writeframes(pcm)
            files = sorted(UTTERANCE_DIR.glob("*.wav"))
            for stale in files[:-40]:
                stale.unlink(missing_ok=True)
        except Exception as exc:
            LOG.warning("utterance_save_failed error_type=%s", type(exc).__name__)

    async def handle(self, websocket: ServerConnection) -> None:
        if len(self.clients) >= self.max_clients:
            await websocket.close(1013, "busy")
            return
        client = ClientSession(self, websocket)
        self.clients.add(client)
        LOG.info("client_connected")
        try:
            await client.run()
        finally:
            await client.duplex_cleanup()
            self.clients.discard(client)
            await self.coordinate()

    async def _bind(self, host: str, port: int) -> Any:
        return await serve(
            self.handle,
            host,
            port,
            max_size=MAX_MESSAGE_BYTES,
            max_queue=4,
            compression=None,
            # 原生客户端不带 Origin（None）；网页带 Origin，必须在白名单里（F72/F74）。
            origins=[None, *browser_origins()],
            logger=LOG,
            process_request=self.authenticate,
        )

    def lan_discovery_enabled(self) -> bool:
        """Re-probe en0 only when explicitly allowed, token-protected and on macOS."""
        return self.allow_lan and self.token is not None and sys.platform == "darwin"

    async def rebind_cycle(self, port: int, servers: dict[str, Any]) -> None:
        """One rebind pass: optional LAN rediscovery, then retry missing binds with backoff.

        launchd can start the gateway before Tailscale or the LAN address exists;
        a failed optional bind must not leave the gateway loopback-only until the
        next manual restart (VOICE-001). When LAN discovery is enabled (see
        ``lan_discovery_enabled``) a Wi-Fi link that comes up later is picked up,
        and a changed DHCP lease *replaces* the previous LAN address (its listener
        is closed) instead of accumulating dead addresses. Each failing host is
        retried with exponential backoff (10 s doubling to 5 min).
        """
        now = time.monotonic()
        if self.lan_discovery_enabled():
            lan = await asyncio.to_thread(en0_address)
            if lan is not None and lan not in self.bind_hosts:
                # Mirrors the __init__ allow-list: only loopback, this Mac's
                # Tailscale address and its current en0 address may ever be bound.
                stale = [h for h in self.bind_hosts if h not in (HOST, TAILSCALE_HOST)]
                self.bind_hosts = (*(h for h in self.bind_hosts if h not in stale), lan)
                self.listening_hosts = tuple(h for h in self.listening_hosts if h not in stale)
                for host in stale:
                    self._rebind_retry_at.pop(host, None)
                    self._rebind_failures.pop(host, None)
                    old = servers.pop(host, None)
                    if old is not None:
                        old.close()
                        await old.wait_closed()
                LOG.info("rebind_discovered_lan_host host=%s replaced=%d", lan, len(stale))
        for host in [h for h in self.bind_hosts if h not in self.listening_hosts]:
            if now < self._rebind_retry_at.get(host, 0.0):
                continue
            try:
                server = await self._bind(host, port)
            except OSError as exc:
                failures = self._rebind_failures.get(host, 0) + 1
                self._rebind_failures[host] = failures
                delay = min(REBIND_BACKOFF_MAX, REBIND_INTERVAL * 2 ** (failures - 1))
                self._rebind_retry_at[host] = now + delay
                LOG.warning(
                    "rebind_unavailable host=%s error_type=%s retry_s=%d",
                    host,
                    type(exc).__name__,
                    round(delay),
                )
                continue
            self._rebind_failures.pop(host, None)
            self._rebind_retry_at.pop(host, None)
            servers[host] = server
            self.listening_hosts = tuple(
                h for h in self.bind_hosts if h in self.listening_hosts or h == host
            )
            LOG.info("rebind_ok host=%s hosts=%s", host, self.listening_hosts)

    @contextlib.asynccontextmanager
    async def serve(self, *, port: int = PORT) -> AsyncGenerator[Any]:
        servers: dict[str, Any] = {}
        failed: list[str] = []
        for host in self.bind_hosts:
            try:
                server = await self._bind(host, port)
            except OSError as exc:
                if host == HOST:
                    raise
                failed.append(host)
                LOG.warning(
                    "optional_bind_unavailable host=%s error_type=%s", host, type(exc).__name__
                )
                continue
            servers[host] = server
        if not servers:
            raise OSError("no gateway address available")
        self.listening_hosts = tuple(host for host in self.bind_hosts if host not in failed)
        self.running = True
        self.publish_status()

        class ServerGroup:
            sockets = [sock for server in servers.values() for sock in server.sockets]

        async def rebind() -> None:
            while True:
                await asyncio.sleep(REBIND_INTERVAL)
                await self.rebind_cycle(port, servers)

        async def conversation_watch() -> None:
            while True:
                await asyncio.sleep(2)
                owner = self.owner
                if owner is None or not owner.conversation_until:
                    continue
                if time.monotonic() < owner.conversation_until:
                    continue
                owner.conversation_until = 0.0
                LOG.info("conversation_ended device=%s", owner.device_id)
                await owner.prompt(CONVERSATION_PROMPT)

        async def heartbeat() -> None:
            while True:
                await asyncio.sleep(min(5, self.heartbeat_ttl / 2))
                await self.coordinate()
                self.publish_status()

        task = asyncio.create_task(heartbeat())
        rebind_task = asyncio.create_task(rebind())
        conversation_task = asyncio.create_task(conversation_watch())
        try:
            yield ServerGroup()
        finally:
            self.running = False
            task.cancel()
            rebind_task.cancel()
            conversation_task.cancel()
            await asyncio.gather(task, rebind_task, conversation_task, return_exceptions=True)
            for server in servers.values():
                server.close()
                await server.wait_closed()
            self.publish_status()

    async def close(self) -> None:
        await asyncio.gather(*(client.ws.close(1001, "shutdown") for client in list(self.clients)))
        if self.brain_calls:
            await asyncio.gather(*list(self.brain_calls), return_exceptions=True)
        aclose = getattr(self.speech, "aclose", None)
        if aclose is not None:
            with contextlib.suppress(Exception):
                await aclose()
        if self.asr_fallback is not None:
            with contextlib.suppress(Exception):
                await self.asr_fallback.aclose()
        self.running = False
        self.publish_status()


def read_gateway_status(root: Path) -> dict[str, Any]:
    """Read a bounded private runtime heartbeat, never credentials or the cloud."""
    import stat

    path = Path(root) / "gateway-status.json"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, "r") as handle:
        info = os.fstat(handle.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
            or info.st_size > 4096
        ):
            raise PermissionError("unsafe gateway status snapshot")
        value = json.load(handle)
    pid = value.get("pid")
    live = False
    if type(pid) is int and pid > 0:
        try:
            os.kill(pid, 0)
            live = True
        except ProcessLookupError:
            pass
    age = time.time() - value.get("updated_at", 0)
    tts_active = value.get("tts_active")
    tts_failovers = value.get("tts_failovers")
    timbre_applied = value.get("timbre_applied")
    english_voice_ready = value.get("english_voice_ready")
    asr_active = value.get("asr_active")
    asr_fallbacks = value.get("asr_fallbacks")
    asr_fallback_attempts = value.get("asr_fallback_attempts")
    asr_fallback_success = value.get("asr_fallback_success")
    asr_fallback_failures = value.get("asr_fallback_failures")
    asr_affect_timeouts = value.get("asr_affect_timeouts")
    asr_affect_dropped = value.get("asr_affect_dropped")
    return {
        "gateway_running": value.get("gateway_running") is True and live and 0 <= age < 20,
        "bailian_key_valid": value.get("bailian_key_valid"),
        "last_call_at": value.get("last_call_at"),
        "tts_active": (
            tts_active if isinstance(tts_active, str) and 0 < len(tts_active) <= 64 else None
        ),
        "tts_failovers": (
            tts_failovers if type(tts_failovers) is int and tts_failovers >= 0 else None
        ),
        "timbre_applied": timbre_applied if isinstance(timbre_applied, bool) else None,
        "english_voice_ready": (
            english_voice_ready if isinstance(english_voice_ready, bool) else None
        ),
        "asr_active": asr_active if asr_active in ("cloud", "local") else None,
        "asr_fallbacks": (
            asr_fallbacks if type(asr_fallbacks) is int and asr_fallbacks >= 0 else None
        ),
        "asr_fallback_attempts": (
            asr_fallback_attempts
            if type(asr_fallback_attempts) is int and asr_fallback_attempts >= 0
            else None
        ),
        "asr_fallback_success": (
            asr_fallback_success
            if type(asr_fallback_success) is int and asr_fallback_success >= 0
            else None
        ),
        "asr_fallback_failures": (
            asr_fallback_failures
            if type(asr_fallback_failures) is int and asr_fallback_failures >= 0
            else None
        ),
        "asr_affect_timeouts": (
            asr_affect_timeouts
            if type(asr_affect_timeouts) is int and asr_affect_timeouts >= 0
            else None
        ),
        "asr_affect_dropped": (
            asr_affect_dropped
            if type(asr_affect_dropped) is int and asr_affect_dropped >= 0
            else None
        ),
    }


class BailianSpeech:
    """Run the existing emotion-aware REST adapter off the asyncio event loop."""

    provider_name = "bailian"
    # REST synthesis: the first chunk only exists once the whole text is synthesized.
    probe_first_chunk_timeout = PROBE_FIRST_CHUNK_TIMEOUT_BUFFERED

    def __init__(self, *, asr_fallback: Any = None) -> None:
        from voice_dashscope import VOICE_ID

        self.voice = VOICE_ID
        self._inflight: set[asyncio.Task[dict[str, Any]]] = set()
        # Shared ASRFallback (voice_sensevoice.ASRFallback), injected so the
        # same local SenseVoice worker process is reused across every
        # BailianSpeech instance a gateway run constructs (both FailoverSpeech
        # candidates' ASR legs resolve to BailianSpeech, see build_speech()).
        # None keeps transcribe() a pure passthrough (no behavior change).
        self._asr_fallback = asr_fallback

    async def _request(self, function: Callable[..., dict[str, Any]], *args: Any) -> dict[str, Any]:
        # asyncio cancellation cannot stop urllib in a worker thread. Keep the
        # slot until the real call ends, including disconnected/interrupted work.
        if len(self._inflight) >= 4:
            raise SpeechBusyError()
        task = asyncio.create_task(asyncio.to_thread(function, *args))
        self._inflight.add(task)

        def done(completed: asyncio.Task[dict[str, Any]]) -> None:
            self._inflight.discard(completed)
            if not completed.cancelled():
                completed.exception()

        task.add_done_callback(done)
        return await asyncio.shield(task)

    # One stuck request used to cost a full 60s before the reply started.
    # Bound each attempt and retry once on a fresh connection.
    ASR_ATTEMPT_TIMEOUT = 12.0

    async def transcribe(self, pcm: bytes) -> dict[str, Any]:
        from voice_dashscope import asr_transcribe

        async def cloud() -> dict[str, Any]:
            last: Exception | None = None
            for attempt in (1, 2):
                try:
                    return await self._request(
                        lambda data: asr_transcribe(data, timeout=self.ASR_ATTEMPT_TIMEOUT),
                        pcm,
                    )
                except Exception as exc:
                    last = exc
                    LOG.warning("asr_retry attempt=%d error_type=%s", attempt, type(exc).__name__)
            assert last is not None
            raise last

        if self._asr_fallback is not None:
            return await self._asr_fallback.transcribe(pcm, cloud)
        return await cloud()

    def create_stream(self) -> StreamingTTS:
        from voice_dashscope import _voice_parameters  # pyright: ignore[reportPrivateUsage]

        parameters = _voice_parameters()
        return StreamingTTS(
            voice=self.voice,
            sample_rate=16000,
            rate=parameters.get("rate", 1.0),
            pitch=parameters.get("pitch", 1.0),
            comma_threshold=1,
        )

    async def synthesize(self, text: str) -> AsyncIterator[bytes]:
        from voice_dashscope import tts_synthesize

        # REST provider bounds text at 2000 characters. Each chunk stays ordered;
        # MP3 byte chunks are transported with one utterance generation.
        for start in range(0, len(text), 2000):
            result = await self._request(tts_synthesize, text[start : start + 2000])
            audio = result["audio_bytes"]
            for offset in range(0, len(audio), 65536):
                yield audio[offset : offset + 65536]


class VolcengineBailianSpeech:
    """ASR stays on Bailian; TTS uses Volcengine seed-tts-2.0 MP3 chunks.

    Deliberately has no create_stream(): the gateway then skips the PCM path
    and streams Volcengine MP3 chunks through the existing fallback branch.
    """

    provider_name = "volcengine"

    def __init__(self, *, asr_fallback: Any = None) -> None:
        from voice_volcengine import VolcengineTTS

        self._asr = BailianSpeech(asr_fallback=asr_fallback)
        self._tts = VolcengineTTS()
        self.voice = self._tts.voice

    @property
    def timbre_applied(self) -> bool | None:
        return self._tts.timbre_applied

    @property
    def probe_first_chunk_timeout(self) -> float:
        """Half-open probe deadline: timbre_fx=jarvis buffers a whole segment first."""
        if self._tts.timbre_mode == "jarvis":
            return PROBE_FIRST_CHUNK_TIMEOUT_BUFFERED
        return PROBE_FIRST_CHUNK_TIMEOUT

    async def transcribe(self, pcm: bytes) -> dict[str, Any]:
        return await self._asr.transcribe(pcm)

    async def synthesize(self, text: str) -> AsyncIterator[bytes]:
        async for chunk in self._tts.synthesize(text):
            yield chunk


class FailoverSpeech:
    """Cross-vendor TTS failover: sticky cursor, primary cooldown, half-open recovery.

    Modeled on nanoMuse's sticky fail-over cursor (`优秀项目借鉴/nanoMuse-1.0.5/
    android/src/ios/Providers/Voice/VoiceOutputPlayer.swift:96-105,366-409`,
    GPL-3.0-or-later, used under this repo's own GPL-3.0-or-later license),
    plus a circuit-breaker style way back to the primary (VOICE-002):

    - ``candidates[0]`` is the primary. When a candidate fails *before
      yielding any audio* (an exception, or finishing without one nonempty
      chunk), the next candidate is tried for the same sentence; the first one
      that succeeds becomes the sticky active provider (``failovers_total``
      counts every such switch away).
    - A primary failure starts a ``cooldown`` (default 300 s). While a backup
      is active and the cooldown has expired, the next sentence tries the
      primary first (half-open probe): success switches back, failure restarts
      the cooldown and the sentence continues on the backup. The probe has its
      own first-chunk deadline (the candidate's ``probe_first_chunk_timeout``,
      else ``probe_timeout``), so a slowly failing primary costs this sentence
      a few seconds, not the vendor's own 10-50 s failure time.
    - The cursor moves (``_note_success``) as soon as a candidate produced its
      first nonempty chunk, before that chunk is yielded, so an interrupted
      sentence still commits the switch.
    - A cancellation before any audio (the caller's deadline) is charged to
      the candidate unless the caller's ``interrupted()`` predicate says it
      was a user interrupt / disconnect, which is never a vendor fault. A
      charged primary also moves the cursor to the backup for the next sentence.
    - Local back-pressure (:class:`SpeechBusyError`, ``speech_busy``) is this
      gateway's own in-flight bound, not a vendor fault: it is re-raised as-is
      and never moves the cursor.
    - Once a chunk has left this generator the caller has already forwarded
      it to the device, so a later failure is re-raised (the turn ends with
      ``tts_failed``) rather than replaying the sentence on another vendor.

    ``transcribe()`` always uses the first candidate: every current
    candidate's ASR leg is the same Bailian backend.
    """

    DEFAULT_COOLDOWN = 300.0
    DEFAULT_PROBE_TIMEOUT = PROBE_FIRST_CHUNK_TIMEOUT

    def __init__(
        self,
        candidates: tuple[Any, ...],
        *,
        cooldown: float = DEFAULT_COOLDOWN,
        clock: Callable[[], float] = time.monotonic,
        probe_timeout: float = DEFAULT_PROBE_TIMEOUT,
    ) -> None:
        if not candidates:
            raise ValueError("FailoverSpeech needs at least one candidate")
        if cooldown <= 0:
            raise ValueError("FailoverSpeech cooldown must be positive")
        if probe_timeout <= 0:
            raise ValueError("FailoverSpeech probe_timeout must be positive")
        self._candidates = candidates
        self._cursor: int = 0
        self._cooldown = cooldown
        self._clock = clock
        self._default_probe_timeout = probe_timeout
        self._primary_retry_at = 0.0
        self.failovers_total = 0

    @property
    def active(self) -> Any:
        return self._candidates[self._cursor]

    @property
    def active_name(self) -> str | None:
        return provider_name(self.active)

    @property
    def voice(self) -> str:
        return getattr(self.active, "voice", "provider-unspecified")

    def _primary_probe_due(self) -> bool:
        return self._cursor != 0 and self._clock() >= self._primary_retry_at

    @property
    def create_stream(self) -> Callable[[], StreamingTTS] | None:
        """The active provider's PCM stream factory, or None (MP3 ``synthesize`` path).

        ``ClientSession.speak()`` uses ``getattr(speech, "create_stream", None)``;
        returning None when the active provider has no PCM path keeps it on the
        MP3 branch without a spurious ``tts_fallback`` warning, and returning None
        while a primary probe is due routes the sentence through ``synthesize()``
        so the half-open retry actually happens.
        """
        if self._primary_probe_due():
            return None
        factory = getattr(self.active, "create_stream", None)
        return cast("Callable[[], StreamingTTS] | None", factory)

    async def transcribe(self, pcm: bytes) -> str | dict[str, Any]:
        return await self._candidates[0].transcribe(pcm)

    def _order(self) -> list[int]:
        count = len(self._candidates)
        order: list[int] = [(self._cursor + step) % count for step in range(count)]
        if self._primary_probe_due():
            order.remove(0)
            order.insert(0, 0)
        return order

    def _probe_timeout(self, candidate: Any) -> float:
        """First-chunk deadline for a half-open probe of ``candidate`` (seconds)."""
        value = getattr(candidate, "probe_first_chunk_timeout", None)
        if isinstance(value, int | float) and not isinstance(value, bool) and value > 0:
            return float(value)
        return self._default_probe_timeout

    def _note_failure(self, position: int, error: BaseException) -> None:
        if position == 0:
            self._primary_retry_at = self._clock() + self._cooldown
        LOG.warning(
            "tts_provider_failed provider=%s position=%d error_type=%s",
            provider_name(self._candidates[position]),
            position,
            type(error).__name__,
        )

    def _note_success(self, position: int) -> None:
        if position == self._cursor:
            return
        previous = self._cursor
        self._cursor = position
        if position == 0:
            LOG.info(
                "tts_failover_recovered provider=%s from=%s",
                provider_name(self._candidates[0]),
                provider_name(self._candidates[previous]),
            )
            return
        self.failovers_total += 1
        LOG.warning(
            "tts_failover from=%s to=%s failovers=%d cooldown_s=%d",
            provider_name(self._candidates[previous]),
            provider_name(self._candidates[position]),
            self.failovers_total,
            round(self._cooldown),
        )

    async def synthesize(
        self, text: str, *, interrupted: Callable[[], bool] | None = None
    ) -> AsyncIterator[bytes]:
        """Yield one sentence's MP3 chunks from the first candidate that produces audio.

        ``interrupted`` tells a user interrupt / disconnect apart from any other
        cancellation (e.g. the caller's own deadline): if this generator is
        cancelled before a candidate yielded audio and ``interrupted()`` is
        False, that candidate is charged one failure before the cancellation
        propagates. Without the predicate a cancellation is never charged.
        """
        last_exc: Exception | None = None
        probing = self._primary_probe_due()
        for position in self._order():
            candidate = self._candidates[position]
            iterator: AsyncIterator[bytes] = aiter(candidate.synthesize(text))
            try:
                try:
                    deadline = self._probe_timeout(candidate) if probing and position == 0 else None
                    async with asyncio.timeout(deadline):
                        first = await _first_audio(iterator)
                    if first is None:
                        raise RuntimeError("tts_empty")
                except asyncio.CancelledError as exc:
                    if interrupted is not None and not interrupted():
                        self._note_failure(position, exc)
                        if position == 0 == self._cursor and len(self._candidates) > 1:
                            # The sentence is lost, but the next one must not
                            # hang on the same primary: fail over now.
                            self._note_success(1)
                    raise
                except Exception as exc:
                    if is_local_backpressure(exc):
                        LOG.info(
                            "tts_backpressure provider=%s position=%d",
                            provider_name(candidate),
                            position,
                        )
                        raise
                    last_exc = exc
                    self._note_failure(position, exc)
                    continue
                # Commit before the first chunk leaves: the consumer may stop
                # iterating (interrupt) and never resume this generator.
                self._note_success(position)
                yield first
                # Audio for this sentence has reached the client; a later
                # failure is re-raised, never replayed on another candidate.
                async for chunk in iterator:
                    if chunk:
                        yield chunk
                return
            finally:
                await _aclose(iterator)
        assert last_exc is not None
        raise last_exc


async def _first_audio(iterator: AsyncIterator[bytes]) -> bytes | None:
    """The first nonempty chunk, or None when the iterator ends without audio."""
    while True:
        chunk = await anext(iterator, None)
        if chunk is None or chunk:
            return chunk


async def _aclose(iterator: AsyncIterator[bytes]) -> None:
    close = getattr(iterator, "aclose", None)
    if close is not None:
        await cast(Callable[[], Awaitable[object]], close)()


def build_speech(provider: str, *, fallback: bool = True, asr_fallback: Any = None) -> Any:
    if provider == "bailian":
        primary: Any = BailianSpeech(asr_fallback=asr_fallback)
        secondary: Any = VolcengineBailianSpeech(asr_fallback=asr_fallback)
    elif provider == "volcengine":
        primary = VolcengineBailianSpeech(asr_fallback=asr_fallback)
        secondary = BailianSpeech(asr_fallback=asr_fallback)
    else:
        raise ValueError(f"unknown tts provider: {provider}")
    if not fallback:
        return primary
    return FailoverSpeech((primary, secondary))


class DashScopeSpeech:
    """Native asyncio DashScope inference protocol (no blocking vendor SDK)."""

    URL = "wss://dashscope.aliyuncs.com/api-ws/v1/inference"
    VOICE = "cosyvoice-v3.5-flash-jarvis-f7bec1631ddf4725841995ba9c711376"

    def __init__(
        self, key: str, *, voice: str = VOICE, connector: Any = None, task_timeout: float = 90
    ) -> None:
        from websockets.asyncio.client import connect

        self.key = key
        self.voice = voice
        self.connector = connector or connect
        self.task_timeout = task_timeout

    def create_stream(self) -> StreamingTTS:
        return StreamingTTS(
            voice=self.voice,
            sample_rate=16000,
            key_path=Path.home() / ".jarvis" / "dashscope.key",
            comma_threshold=1,
        )

    @staticmethod
    def message(action: str, task_id: str, payload: dict[str, Any]) -> str:
        return json.dumps(
            {
                "header": {"action": action, "task_id": task_id, "streaming": "duplex"},
                "payload": payload,
            }
        )

    def connection(self) -> Any:
        return self.connector(
            self.URL,
            additional_headers={"Authorization": f"bearer {self.key}"},
            proxy=None,
            open_timeout=10,
            close_timeout=3,
            max_size=2**20,
            max_queue=4,
        )

    @staticmethod
    def event(raw: str | bytes, task_id: str) -> dict[str, Any]:
        value = json.loads(raw)
        header = value["header"]
        if header.get("task_id") != task_id:
            raise RuntimeError("provider_task_mismatch")
        if header.get("event") == "task-failed":
            # Provider error_message can contain private text. Never echo it.
            raise RuntimeError("provider_task_failed")
        return value

    async def transcribe(self, pcm: bytes) -> str:
        import uuid

        task_id = uuid.uuid4().hex
        texts: list[str] = []
        sender: asyncio.Task[None] | None = None
        finished = False
        async with asyncio.timeout(self.task_timeout), self.connection() as ws:
            await ws.send(
                self.message(
                    "run-task",
                    task_id,
                    {
                        "task_group": "audio",
                        "task": "asr",
                        "function": "recognition",
                        "model": "fun-asr-realtime",
                        "parameters": {"format": "pcm", "sample_rate": 16000},
                        "input": {},
                    },
                )
            )

            async def send_audio() -> None:
                for start in range(0, len(pcm), 3200):
                    await ws.send(pcm[start : start + 3200])
                    await asyncio.sleep(len(pcm[start : start + 3200]) / 32000)
                await ws.send(self.message("finish-task", task_id, {"input": {}}))

            try:
                async for raw in ws:
                    value = self.event(raw, task_id)
                    event = value["header"].get("event")
                    if event == "task-started" and sender is None:
                        sender = asyncio.create_task(send_audio())
                    elif event == "result-generated":
                        sentence = value.get("payload", {}).get("output", {}).get("sentence", {})
                        if sentence.get("sentence_end") is True:
                            texts.append(sentence.get("text", ""))
                    elif event == "task-finished":
                        finished = True
                        break
                if not finished:
                    raise RuntimeError("asr_incomplete")
                if sender is not None:
                    await sender
            finally:
                if sender is not None:
                    sender.cancel()
                    await asyncio.gather(sender, return_exceptions=True)
        return "".join(texts)

    async def synthesize(self, text: str) -> AsyncIterator[bytes]:
        import uuid

        task_id = uuid.uuid4().hex
        sent = False
        async with asyncio.timeout(self.task_timeout), self.connection() as ws:
            await ws.send(
                self.message(
                    "run-task",
                    task_id,
                    {
                        "task_group": "audio",
                        "task": "tts",
                        "function": "SpeechSynthesizer",
                        "model": "cosyvoice-v3.5-flash",
                        "parameters": {
                            "text_type": "PlainText",
                            "voice": self.voice,
                            "format": "mp3",
                            "sample_rate": 22050,
                        },
                        "input": {},
                    },
                )
            )
            async for raw in ws:
                if isinstance(raw, bytes):
                    if not sent:
                        raise RuntimeError("tts_audio_before_start")
                    yield raw
                    continue
                value = self.event(raw, task_id)
                event = value["header"].get("event")
                if event == "task-started" and not sent:
                    sent = True
                    await ws.send(self.message("continue-task", task_id, {"input": {"text": text}}))
                    await ws.send(self.message("finish-task", task_id, {"input": {}}))
                elif event == "task-finished":
                    return
            raise RuntimeError("tts_incomplete")


class LauncherBrain:
    """Existing chat_launcher -> chat_entry, same data root/timeline as daemon."""

    def __init__(self, config: Any, key: str, root: Any, config_path: Any = None) -> None:
        import chat_launcher

        self.launcher = chat_launcher
        self.config = config
        self.key = key
        self.root = root
        # A2: re-read only to FOLLOW a root the daemon pinned to an approved
        # backup route; None keeps the primary route exactly as before.
        self.config_path = config_path
        self.lock = asyncio.Lock()

    def _route(self) -> tuple[Any, str, dict[str, Any]]:
        """(config, key, launch kwargs) of the route the data root's pin names."""
        if self.config_path is None:
            return self.config, self.key, {}
        import model_group

        route = model_group.resolve_current_route(
            self.config_path, self.root, primary_config=self.config, primary_key=self.key
        )
        if route.is_primary:
            return self.config, self.key, {}
        return route.config(), route.key, route.launch_kwargs()

    def set_device_id(self, device_id: str) -> None:
        """P1 F1.3：记录本轮入站设备号（凭据由 ClientSession 提供，缺省空串）。"""
        self._device_id = str(device_id or "")[:80]

    def _launch(
        self,
        text: str,
        config: Any,
        key: str,
        route_kwargs: dict[str, Any],
        on_fragment: Callable[[str], object] | None = None,
    ) -> Any:
        import uuid

        return self.launcher.launch(
            config,
            key,
            text,
            self.root,
            self.launcher.timeline_identity(self.root),
            attempt_id=uuid.uuid4().hex,
            source_channel="voice",
            # P1：设备号目前拿不到就传空串（不改语音协议，见交接文件 D-P1-6）
            source_device_id=getattr(self, "_device_id", ""),
            # The resident daemon uses this same root. Queue before reservation,
            # never resubmit an attempt whose model outcome may be unknown. The
            # wait is bounded so a busy daemon cannot hold the voice channel for a
            # whole minute; the daemon itself passes 0 and simply retries later.
            lock_wait_timeout=20.0,
            # 语音是聊天轮次，不产生外部副作用；一次结果未知不该让助手永久哑掉，
            # 但要留痕，便于事后核对（日志 launch_after_unknown_continue）。
            after_unknown="continue",
            on_fragment=on_fragment,
            **route_kwargs,
        )

    def _reply(self, text: str, on_fragment: Callable[[str], object] | None = None) -> str:
        config, key, route_kwargs = self._route()
        try:
            result = self._launch(text, config, key, route_kwargs, on_fragment=on_fragment)
        except self.launcher.NotDispatched:
            # Proven never dispatched. If the daemon moved the shared pin in
            # between (the launcher re-checks it under its shared lock), retry
            # ONCE on the route the pin names now, under a NEW attempt id. Any
            # other refusal, or an unchanged route, is raised as before; an
            # unknown outcome (LauncherError) is never retried.
            moved = self._route()
            if dict(moved[0]) == dict(config) and moved[2] == route_kwargs:
                raise
            config, key, route_kwargs = moved
            result = self._launch(text, config, key, route_kwargs, on_fragment=on_fragment)
        answer = result.get("text")
        if (
            result.get("ok") is not True
            or result.get("generation_degraded")
            or not isinstance(answer, str)
            or not answer.strip()
            or key in answer
        ):
            state = result.get("model_request_state")
            status = result.get("provider_status")
            if state == "provider_rejected":
                raise BrainOutcomeError(
                    "brain_provider_rejected",
                    provider_status=status if type(status) is int else None,
                )
            raise BrainOutcomeError("brain_outcome_unknown")
        return answer

    async def __call__(self, text: str, on_fragment: Callable[[str], object] | None = None) -> str:
        async with self.lock:
            return await asyncio.to_thread(self._reply, text, on_fragment)


class TimelineBrain:
    """Reuse existing single-POST, voice-tagged timeline client if Web is running."""

    def __init__(self, url: str) -> None:
        from voice_live import TimelineClient

        self.client = TimelineClient(url)
        self.lock = asyncio.Lock()

    async def __call__(self, text: str, on_fragment: Callable[[str], object] | None = None) -> str:
        async with self.lock:
            return await asyncio.to_thread(self.client.reply, text)


def self_evaluate() -> dict[str, Any]:
    from datetime import UTC, datetime

    return {
        "module": "voice_gateway",
        "domain": "authenticated private-address multi-device BRAIN voice transport",
        "current_version": "1.0",
        "known_limitations": [
            "Utterances use transport gap or audio_end; clients supply wake/VAD/AEC.",
            "Barge-in discards stale speech, not already-submitted brain operations.",
            "Only this Mac's explicit tailnet IP is bound; external WSS termination is separate.",
            "Playback callbacks are observations, not physical hearing confirmation.",
            "Daemon and gateway share launcher lock; active daemon turns can return busy/unknown.",
            "Capability/KG registration and resident assembly require separate integration.",
            "Local SenseVoice ASR fallback (voice_sensevoice.ASRFallback) only engages when "
            "the model/deps are present and voice_config.json's asr_fallback is 'sensevoice' "
            "(default); otherwise a cloud ASR failure propagates exactly as before this "
            "feature existed. asr_affect='sensevoice' (default 'off') runs a second local "
            "decode on every successfully-transcribed utterance purely for its emotion/event "
            "labels -- see voice_sensevoice.self_evaluate() for the CPU-cost tradeoff on a "
            "server with no GPU.",
        ],
        "improvement_directions": [
            "Add native VAD end markers, playback progress and daemon inbox routing."
        ],
        "last_evaluated_at": datetime.now(UTC).isoformat(),
    }


async def preflight_volcengine() -> None:
    """Startup visibility for the Volcengine TTS leg (never logs a path or key value).

    A Volcengine key file with the wrong mode used to surface only as a quiet
    switch to the Bailian voice (VOICE-003); log the reason code once at start.
    Also record whether the timbre_fx FFmpeg pass can actually run.
    """
    import voice_volcengine

    reason = await asyncio.to_thread(voice_volcengine.key_preflight)
    if reason != "ok":
        LOG.error("volcengine_key_unavailable reason=%s", reason)
    mode, ffmpeg_found = await asyncio.to_thread(voice_volcengine.timbre_runtime_status)
    LOG.info("timbre_fx mode=%s ffmpeg=%s", mode, "found" if ffmpeg_found else "missing")


async def build_language_routed_speech(
    speech: Any, *, root: Path | None = None
) -> tuple[Any, bool]:
    """Wrap ``speech`` (``build_speech()``'s return value) with the English/Piper leg.

    Runs the python/model file existence + import probe off the event loop
    and logs the single ``english_voice engine=… status=…`` startup line
    regardless of outcome; unavailable Piper is not an error, just a silent
    (log-once) degrade to the Chinese voice for English replies
    (``LanguageRoutedSpeech`` handles the degrade itself). When ready, fires
    one background warm-up (model load only, no text) so the first real
    English sentence usually does not pay that cold-start cost against its
    own request timeout; the warm-up never blocks startup and a failure is
    only logged (``voice_piper.schedule_warm_up``). Returns
    ``(wrapped_speech, english_voice_ready)``.

    ``root`` threads the private data root into the shadow language-ID
    recorder (decision table #6). When ``JARVIS_LANGID_MODE=off`` (or the
    ledger is unavailable) the detector is byte-identical to the bare rule.
    """
    import voice_piper
    from voice_langid import ShadowLanguageDetector

    settings = voice_piper.read_english_voice_settings()
    ready, reason = await asyncio.to_thread(voice_piper.probe_piper_availability, settings)
    LOG.info(
        "english_voice engine=%s status=%s reason=%s",
        settings.get("engine"),
        "ready" if ready else "missing",
        reason,
    )
    english = voice_piper.build_piper_speech(settings) if ready else None
    if english is not None:
        voice_piper.schedule_warm_up(english)

    # Shadow language identification (decision table #6). The detector
    # wraps the existing rule and only changes which voice speaks when
    # JARVIS_LANGID_MODE=on; in shadow/off the rule still decides, so audio
    # routing is byte-identical to the pre-feature behavior.
    recorder: Any = None
    if root is not None:
        try:
            import learning_ledger

            recorder = learning_ledger.record_judgment
        except ImportError:
            LOG.info("learning_ledger_unavailable_for_langid_recording")
    detect = ShadowLanguageDetector(root=root, recorder=recorder)
    return voice_piper.LanguageRoutedSpeech(speech, english, detect=detect), ready


async def build_asr_fallback() -> Any:
    """Startup visibility + construction for the local SenseVoice ASR fallback.

    Probes model/dependency availability off the event loop and logs one
    ``asr_fallback engine=sensevoice status=ready|missing reason=…`` line
    regardless of outcome (mirrors ``english_voice``/``timbre_fx`` preflight
    style). Missing/disabled yields an :class:`voice_sensevoice.ASRFallback`
    with ``enabled=False`` and no worker client, so
    ``BailianSpeech.transcribe()`` behaves exactly as before this feature
    existed. The returned object is shared by every ``BailianSpeech``/
    ``VolcengineBailianSpeech`` instance ``build_speech()`` constructs, so at
    most one resident worker process ever exists.
    """
    import voice_sensevoice

    settings = voice_sensevoice.read_asr_settings()
    ready, reason = await asyncio.to_thread(
        voice_sensevoice.probe_sensevoice_availability, settings["model_dir"]
    )
    LOG.info(
        "asr_fallback engine=sensevoice status=%s reason=%s",
        "ready" if ready else "missing",
        reason,
    )
    client = (
        voice_sensevoice.SenseVoiceWorkerClient(
            python=sys.executable, model_dir=settings["model_dir"]
        )
        if ready
        else None
    )
    return voice_sensevoice.ASRFallback(
        enabled=ready and settings["asr_fallback"] == "sensevoice",
        client=client,
        timeout=settings["fallback_timeout_seconds"],
        affect_enabled=ready and settings["asr_affect"] == "sensevoice",
        affect_timeout=settings["affect_timeout_seconds"],
    )


def load_optional_duplex(app_args: Any) -> tuple[Any, Any, Any]:
    """Best-effort duplex settings, persona and watch device store.

    Every failure here degrades the gateway instead of aborting startup: a typo
    in ``voice_config.json`` must never take the whole voice entry point down,
    and callers must always receive a fully bound ``device_store`` name.
    """
    duplex_settings: Any = None
    persona: Any = None
    device_store: Any = None
    try:
        from duplex.base import Persona
        from duplex.config import load as load_duplex

        voice_config_path = Path(
            getattr(app_args, "voice_config", None)
            or (Path(__file__).with_name("voice_config.json"))
        )
        duplex_settings = load_duplex(voice_config_path)
        try:
            from watch_gateway import DeviceStore

            configured = getattr(app_args, "device_store", None) or os.environ.get(
                "JARVIS_WATCH_DEVICES_FILE"
            )
            store_path = (
                Path(configured).expanduser()
                if configured
                else Path(__file__).resolve().parents[2] / "data-watch" / "watch-devices.json"
            )
            if store_path.exists():
                device_store = DeviceStore(str(store_path))
                LOG.info("voice_device_tokens_ready")
        except Exception as exc:  # noqa: BLE001
            LOG.warning("voice_device_tokens_unavailable error_type=%s", type(exc).__name__)
        forced = os.environ.get("JARVIS_VOICE_BACKEND", "").strip()
        if forced == "cascade":
            duplex_settings = DuplexSettings(active="cascade")
        elif forced and forced in duplex_settings.providers:
            duplex_settings = DuplexSettings(
                active=forced,
                fallback=duplex_settings.fallback,
                providers=duplex_settings.providers,
                max_sessions=duplex_settings.max_sessions,
                cost=duplex_settings.cost,
            )
        persona_file = Path(__file__).resolve().parent.parent / "packaging" / "JARVIS_PERSONA.md"
        if persona_file.exists():
            persona = Persona(name="JARVIS", prompt=persona_file.read_text(encoding="utf-8")[:8000])
    except Exception as exc:  # noqa: BLE001 - duplex is optional, the cascade path must still run
        LOG.warning("duplex_config_unavailable error_type=%s", type(exc).__name__)
    return duplex_settings, persona, device_store


async def run_cli(args: Any) -> None:
    import signal

    from inner_loop import MindStore
    from voice_ledger import VoiceLedger

    # BailianSpeech validates ~/.jarvis/dashscope.key on the first real vendor call.
    token = await asyncio.to_thread(read_gateway_token, args.token_file)
    root = await asyncio.to_thread(__import__("chat_launcher").prepare_root, args.data_dir)
    if args.timeline_url:
        brain: Any = TimelineBrain(args.timeline_url)
    else:
        import chat_launcher

        config = await asyncio.to_thread(chat_launcher.read_config, args.config, None)
        brain_key = await asyncio.to_thread(
            chat_launcher.read_key, key_file=args.brain_key, key_fd=None
        )
        root = await asyncio.to_thread(chat_launcher.prepare_root, args.data_dir)
        brain = LauncherBrain(config, brain_key, root, config_path=args.config)
    ledger = await asyncio.to_thread(lambda: VoiceLedger(MindStore(root)))
    speaker = None
    try:
        from voice_speaker import SpeakerVerifier, ensure_reference

        speaker = await asyncio.to_thread(SpeakerVerifier)
        if await asyncio.to_thread(ensure_reference, speaker):
            LOG.info("speaker_verification_ready")
        else:
            # Keep the verifier: the reference WAV can appear later and every
            # utterance retries enrolment, so a missing file is degraded, not fatal.
            LOG.warning("speaker_verification_unavailable reason=no_reference retry_s=60")
    except Exception as exc:
        LOG.warning("speaker_verification_unavailable error_type=%s", type(exc).__name__)
    # VolcengineTTS reads voice_config.json in __init__: keep that file I/O off the loop.
    asr_fallback = await build_asr_fallback()
    speech = await asyncio.to_thread(
        build_speech, args.tts, fallback=args.tts_fallback, asr_fallback=asr_fallback
    )
    if args.tts == "volcengine" or args.tts_fallback:
        await preflight_volcengine()
    speech, english_voice_ready = await build_language_routed_speech(speech, root=root)
    duplex_settings, persona, device_store = await asyncio.to_thread(load_optional_duplex, args)
    app = VoiceGateway(
        speech,
        brain,
        utterance_gap=args.utterance_gap,
        token=token,
        bind_hosts=configured_bind_hosts() if args.lan else BIND_HOSTS,
        ledger=ledger,
        status_root=root,
        speaker=speaker,
        allow_lan=args.lan,
        english_voice_ready=english_voice_ready,
        asr_fallback=asr_fallback,
        duplex=duplex_settings,
        persona=persona,
        device_store=device_store,
    )
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stop.set)
    try:
        async with app.serve():
            LOG.info("listening hosts=%s port=%d", app.listening_hosts, PORT)
            print(f"Voice gateway listening on {app.listening_hosts} port {PORT}", flush=True)
            await stop.wait()
    finally:
        await app.close()
        for signum in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(signum)


def main() -> int:
    import argparse
    import logging.handlers
    import queue

    parser = argparse.ArgumentParser(description=__doc__)
    home = Path.home() / ".jarvis"
    parser.add_argument("--token-file", type=Path, default=home / "voice-gateway.token")
    parser.add_argument("--config", type=Path, default=home / "config.json")
    parser.add_argument("--brain-key", type=Path, default=home / "api.key")
    parser.add_argument("--data-dir", type=Path, default=home / "loop-data")
    parser.add_argument(
        "--tts",
        choices=("volcengine", "bailian"),
        default=os.environ.get("JARVIS_TTS_PROVIDER", "volcengine"),
        help="TTS provider (ASR always uses Bailian)",
    )
    parser.add_argument(
        "--timeline-url", help="Optional existing loopback Web origin (not port 8765)"
    )
    parser.add_argument(
        "--tts-fallback",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "Fail over to the other TTS vendor before giving up on an utterance "
            "(VOICE-002; default: on)"
        ),
    )
    parser.add_argument(
        "--lan",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "Bind this Mac's current en0 LAN address and pick up a new one after Wi-Fi/DHCP "
            "changes (macOS only; token required; default: on)"
        ),
    )
    parser.add_argument("--utterance-gap", type=float, default=0.5)
    parser.add_argument(
        "--voice-config", type=Path, default=Path(__file__).with_name("voice_config.json")
    )
    parser.add_argument(
        "--device-store",
        type=Path,
        default=None,
        help="watch device token ledger (default: data-watch/watch-devices.json)",
    )
    parser.add_argument(
        "--log",
        type=Path,
        default=Path.home() / ".jarvis" / "voice-gateway.log",
    )
    args = parser.parse_args()
    args.log.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(args.log, maxBytes=2**20, backupCount=3)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    records: queue.Queue[Any] = queue.Queue()
    LOG.addHandler(logging.handlers.QueueHandler(records))
    LOG.setLevel(logging.INFO)
    LOG.propagate = False
    # Provider/call receipt diagnostics must reach the same bounded log.
    duplex_log = logging.getLogger("duplex")
    duplex_log.addHandler(logging.handlers.QueueHandler(records))
    duplex_log.setLevel(logging.INFO)
    duplex_log.propagate = False
    listener = logging.handlers.QueueListener(records, handler)
    listener.start()
    try:
        asyncio.run(run_cli(args))
        return 0
    except Exception as exc:
        LOG.error("gateway_failed error_type=%s", type(exc).__name__)
        print(f"Voice gateway failed ({type(exc).__name__}); see log.")
        return 1
    finally:
        listener.stop()
        handler.close()


if __name__ == "__main__":
    raise SystemExit(main())
