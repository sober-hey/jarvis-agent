"""MOSS-Live provider: the first concrete full-duplex adapter.

Everything vendor-specific lives here: WebSocket auth, attach_session,
session.update, change_voice, 48 kHz downlink conversion, playback receipts and
error mapping. The gateway above only sees 16 kHz PCM16 and normalized events.
"""

from __future__ import annotations

import asyncio
import audioop
import json
import logging
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import quote

from ..base import (
    AssistantTranscript,
    AudioChunk,
    BargeIn,
    CapabilitySet,
    ConfigRejected,
    DelegationAppended,
    DelegationCancelled,
    DelegationRequest,
    DuplexProvider,
    Persona,
    ProviderConfig,
    ProviderError,
    ProviderFailed,
    ProviderUnavailable,
    Severity,
    SpeechDone,
    SpeechStarted,
    SpeechStopped,
    ToolCall,
    TurnEnd,
    Unsupported,
    UserTranscript,
    VoiceEvent,
    validate_pcm16k,
)

try:  # pragma: no cover - import guard keeps dry-runs working without ws
    import websockets
except ImportError:  # pragma: no cover
    websockets = None  # type: ignore[assignment]

LOG = logging.getLogger(__name__)

DEFAULT_URL = "wss://api.mosi.cn/v1/realtime"
DOWNLINK_RATE = 48000
SENTINEL = object()

# Hard bounds on the playback receipt bookkeeping: tracked chunks across all
# runs, tracked runs, and chunks within a single run. No upstream protocol
# depends on these numbers - they only cap memory for the receipt cache.
MAX_TRACKED_CHUNKS = 1024
MAX_TRACKED_RUNS = 256
MAX_RUN_CHUNKS = 1024


def _severity_for(code: str) -> Severity:
    low = code.lower()
    if any(token in low for token in ("auth", "unauthorized", "forbidden", "key")):
        return Severity.FATAL
    if any(token in low for token in ("capacity", "overload", "unavailable", "session")):
        return Severity.SESSION
    if any(token in low for token in ("rate", "limit", "busy")):
        return Severity.REQUEST
    if any(token in low for token in ("invalid", "unsupported", "bad_request")):
        return Severity.REQUEST
    return Severity.SESSION  # unknown codes default to "reconnect", never "ignore"


class MossLiveProvider(DuplexProvider):
    name = "mosslive"
    capabilities = CapabilitySet(
        native_reply=True,
        verbatim_tts=False,
        delegation=True,
        tools=True,
        server_vad=True,
        video_in=False,
        interpreter=False,
    )

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ws = None
        self._reader_task: asyncio.Task[None] | None = None
        self._writer_task: asyncio.Task[None] | None = None
        self._sendq: asyncio.Queue[object] = asyncio.Queue(maxsize=256)
        self._events: asyncio.Queue[VoiceEvent | object] = asyncio.Queue()
        self._contexts: deque[dict[str, object]] = deque(maxlen=512)
        # playback receipts: chunk_id -> {run_id, turn_id, acked}, recorded from
        # response.audio.context BEFORE the audio is emitted, so every later
        # receipt carries the real IDs of its own chunk - never a global guess.
        self._playback: dict[str, dict[str, object]] = {}
        self._playback_runs: dict[str, dict[str, object]] = {}
        self._resample_state: tuple[bytes, bytes] | None = None
        self._resample_run: str | None = None
        self._seq = 0
        self._closed = False
        self.session_id: str | None = None
        self.model: str | None = None
        self.voice_id: str | None = None
        self._opened = False
        self._last_actions: deque[str] = deque(maxlen=24)

    # -- lifecycle ---------------------------------------------------------
    async def open(self, config: ProviderConfig, persona: Persona) -> None:
        if websockets is None:
            raise ProviderUnavailable("websockets_not_installed")
        if self._opened:
            raise RuntimeError("already open")
        self._loop = asyncio.get_running_loop()
        self._closed = False
        self.model = config.model

        key_path = Path(config.key_file or (Path.home() / ".jarvis" / "moss.key")).expanduser()
        try:
            from voice_credentials import CredentialFileError, read_owner_only_file

            key = read_owner_only_file(key_path, encoding="ascii", max_bytes=4096).strip()
        except CredentialFileError as exc:
            raise ConfigRejected(f"key_{exc.reason}") from None
        except Exception:  # noqa: BLE001 - never leak path/content
            raise ConfigRejected("key_unreadable") from None

        base = str(config.option("url", DEFAULT_URL)).rstrip("/")
        url = f"{base}?model={quote(config.model)}"
        headers = {"Authorization": f"Bearer {key}"}
        last_detail = "unknown"
        for attempt in range(1, 4):
            try:
                # 显式 proxy=None：进程环境里若有 HTTPS_PROXY，websockets 16
                # 会去 import python_socks，没装就直接 ImportError，表现成
                # “连接语音服务失败（HTTP ImportError）”。
                self._ws = await websockets.connect(
                    url,
                    additional_headers=headers,
                    open_timeout=10,
                    max_size=8 * 1024 * 1024,
                    proxy=None,
                )
                break
            except Exception as exc:  # noqa: BLE001 - never leak key/url
                response = getattr(exc, "response", None)
                status = getattr(response, "status_code", None)
                last_detail = f"{status}" if status else type(exc).__name__
                LOG.warning("moss_connect_failed attempt=%s detail=%s", attempt, last_detail)
                if attempt == 3:
                    raise ProviderUnavailable(f"connect_failed:{last_detail}") from None
                await asyncio.sleep(float(attempt))

        try:
            await self._send_json(
                {
                    "action": "attach_session",
                    "memory_scope": config.option("memory_scope", "session"),
                    "delegation": {"type": "client"},
                }
            )
            attached = await self._wait_json("session_attached", timeout=10)
            if (attached.get("data") or {}).get("delegation") != "client":
                raise ConfigRejected("delegation_not_client")
            self.session_id = (attached.get("data") or {}).get("session_id")

            await self._send_json(
                {
                    "action": "session.update",
                    "session": {
                        "persona": {
                            "name": persona.name,
                            "aliases": list(persona.aliases),
                            "prompt": persona.prompt,
                        },
                        "instructions": persona.instructions,
                        "tools": config.option("tools", []),
                    },
                }
            )
            updated = await self._wait_json("session.updated", timeout=10)
            if (updated.get("data") or {}).get("error"):
                raise ConfigRejected(str((updated.get("data") or {}).get("error")))

            voice = config.voice_id or config.option("voice_id")
            if voice:
                await self._send_json({"action": "change_voice", "voice_name": voice})
                await self._wait_json("voice_changed", timeout=10)
                self.voice_id = voice

            if config.option("send_timezone", False):
                await self._send_json(
                    {
                        "action": "client_context.update",
                        "timezone": config.option("timezone", "Asia/Shanghai"),
                    }
                )

            # Without this the upstream accepts binary frames but does not feed
            # them to the model: the official flow requires mic_state=true
            # after session.updated before streaming PCM.
            await self._send_json({"action": "mic_state", "enabled": True})
        except ProviderError:
            await self.close()
            raise
        except Exception as exc:  # noqa: BLE001
            await self.close()
            raise ConfigRejected(f"open_failed:{type(exc).__name__}") from None

        self._opened = True
        self._reader_task = asyncio.create_task(self._reader())
        self._writer_task = asyncio.create_task(self._writer())

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._opened = False
        for task in (self._reader_task, self._writer_task):
            if task is not None:
                task.cancel()
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:  # noqa: BLE001
                pass
        await self._events.put(SENTINEL)

    # -- audio in ----------------------------------------------------------
    def send_audio(self, pcm16k: bytes) -> None:
        if not self._opened or self._loop is None:
            raise RuntimeError("not open")
        validate_pcm16k(pcm16k)
        if not pcm16k:
            return
        try:
            self._loop.call_soon_threadsafe(self._sendq.put_nowait, pcm16k)
        except RuntimeError:  # loop closed
            pass

    def send_video(self, jpeg: bytes) -> None:
        raise Unsupported("video_not_enabled")

    # -- voice out ---------------------------------------------------------
    async def set_voice(self, voice_id: str) -> None:
        if not voice_id:
            raise ValueError("voice_id required")
        await self._send_json({"action": "change_voice", "voice_name": voice_id})
        self.voice_id = voice_id

    async def speak(self, text: str, *, verbatim: bool = False) -> None:
        raise Unsupported("model_speaks_itself")

    async def cancel_speech(self) -> None:
        # Barge-in is detected by the model from the uplink; the gateway flushes
        # local playback. Nothing to send until playback.stopped is reported.
        return None

    async def ack_playback(self, chunk_id: str, played_ms: int | None = None) -> None:
        # One chunk actually finished playing: playback.chunk.completed with the
        # chunk's REAL cached context (chunk_id, run_id, turn_id). A receipt
        # without run/turn is a confirmed protocol defect (the vendor answers
        # invalid_public_request); its historical live cause is unproven.
        # played_ms on a normal completion is NOT an interrupt - interrupts go
        # through interrupt_playback below.
        if not chunk_id:
            raise ValueError("chunk_id required")
        info = self._playback.get(chunk_id)
        if info is None:
            # unknown chunk: never fabricate IDs, never send a receipt
            LOG.warning("playback_unknown_chunk chunk_id=%s", chunk_id)
            return
        if info["acked"]:
            return  # idempotent: one receipt per chunk
        info["acked"] = True
        await self._send_json(
            {
                "action": "playback.chunk.completed",
                "chunk_id": info.get("vendor_chunk_id", chunk_id),
                "run_id": info["run_id"],
                "turn_id": info["turn_id"],
            }
        )

    async def complete_playback(self, run_id: str = "") -> None:
        # response.audio.done arrived AND the client's player really drained:
        # the whole turn's playback is confirmed at once (playback.completed).
        run = self._playback_runs.get(run_id)
        if run is None:
            LOG.warning("playback_unknown_run run_id=%s", run_id)
            return
        if run["completed"]:
            return  # idempotent: one turn receipt per run
        if run.get("receipt_history_truncated"):
            # some chunk of this run was evicted before it was confirmed
            # played: confirming the whole run now would assert audio that
            # never played. Refuse the receipt - no fabricated confirmation.
            LOG.warning("playback_run_refused_truncated run_id=%s", run_id)
            run["completed"] = True
            return
        run["completed"] = True
        for chunk_id in run["chunks"]:
            info = self._playback.get(chunk_id)
            if info is not None:
                info["acked"] = True
        await self._send_json(
            {
                "action": "playback.completed",
                "run_id": run_id,
                "turn_id": run["turn_id"],
            }
        )
        LOG.info("moss_playback_completed tracked_chunks=%d", len(run["chunks"]))

    async def interrupt_playback(self, chunk_id: str = "", played_ms: int = 0) -> None:
        # response.audio.stop: only the current unacknowledged chunk reports
        # playback.stopped, with the partial duration actually played. Without
        # real cached context there is nothing to report - no fabricated IDs.
        if not chunk_id:
            LOG.warning("playback_stop_without_chunk")
            return
        info = self._playback.get(chunk_id)
        if info is None:
            LOG.warning("playback_stop_unknown_chunk chunk_id=%s", chunk_id)
            return
        if info["acked"]:
            return  # already fully played/confirmed: nothing was interrupted
        info["acked"] = True
        await self._send_json(
            {
                "action": "playback.stopped",
                "run_id": info["run_id"],
                "turn_id": info["turn_id"],
                "played_audio_ms": max(0, int(played_ms)),
            }
        )
        LOG.info("moss_playback_stopped partial_ms=%d", max(0, int(played_ms)))

    async def append_delegation(
        self, event_id: str, delegation_id: str, content: str, status: str, *, spoken: bool
    ) -> None:
        action = "session.commentary.append" if spoken else "session.thinking.append"
        await self._send_json(
            {
                "action": action,
                "event_id": event_id,
                "delegation_id": delegation_id,
                "content": content,
                "status": status,
            }
        )

    async def set_mic(self, enabled: bool) -> None:
        await self._send_json({"action": "mic_state", "enabled": bool(enabled)})

    async def send_tool_result(self, call_id: str, output: str) -> None:
        await self._send_json(
            {
                "action": "conversation.item.create",
                "item": {"type": "function_call_output", "call_id": call_id, "output": output},
            }
        )
        await self._send_json({"action": "response.create", "response": {"call_ids": [call_id]}})

    async def cancel_delegation(self, delegation_id: str) -> None:
        await self._send_json(
            {"action": "session.delegation.cancel", "delegation_id": delegation_id}
        )

    # -- events ------------------------------------------------------------
    async def events(self) -> AsyncIterator[VoiceEvent]:
        while True:
            item = await self._events.get()
            if item is SENTINEL:
                return
            assert isinstance(item, VoiceEvent)
            yield item

    # -- internals ---------------------------------------------------------
    async def _send_json(self, payload: dict[str, object]) -> None:
        if self._ws is None:
            raise ProviderUnavailable("not_connected")
        self._last_actions.append(str(payload.get("action") or ""))
        await self._ws.send(json.dumps(payload))

    async def _wait_json(self, action: str, *, timeout: float) -> dict[str, object]:
        assert self._ws is not None
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(action)
            raw = await asyncio.wait_for(self._ws.recv(), timeout=remaining)
            if not isinstance(raw, str):
                continue
            message = json.loads(raw)
            if message.get("action") == action:
                return message
            if message.get("action") == "error":
                raise ProviderError(
                    str((message.get("data") or {}).get("error") or "error"),
                    severity=Severity.SESSION,
                )

    async def _writer(self) -> None:
        assert self._ws is not None
        while True:
            item = await self._sendq.get()
            if item is None:
                return
            try:
                if isinstance(item, bytes):
                    await self._ws.send(item)
                else:
                    await self._ws.send(str(item))
            except Exception as exc:  # noqa: BLE001
                await self._emit(
                    ProviderFailed(
                        code=f"send_failed:{type(exc).__name__}", severity=Severity.SESSION
                    )
                )
                return

    async def _reader(self) -> None:
        assert self._ws is not None
        try:
            async for raw in self._ws:
                if isinstance(raw, (bytes, bytearray, memoryview)):
                    await self._on_audio(bytes(raw))
                    continue
                await self._on_message(json.loads(raw))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            await self._emit(
                ProviderFailed(
                    code=f"connection_lost:{type(exc).__name__}", severity=Severity.SESSION
                )
            )
        finally:
            if not self._closed:
                await self._emit(
                    ProviderFailed(code="connection_closed", severity=Severity.SESSION)
                )

    async def _emit(self, event: VoiceEvent) -> None:
        await self._events.put(event)

    async def _on_audio(self, pcm48k: bytes) -> None:
        if not self._contexts:
            return
        context = self._contexts.popleft()
        run_id = str(context.get("run_id") or "")
        chunk_id = str(context.get("chunk_id") or "")
        turn_id = str(context.get("turn_id") or "")
        if run_id != self._resample_run:
            # a new run starts the downlink conversion clean, and the filter
            # state is carried across chunks within the run so chunk
            # boundaries do not distort the resampled audio
            self._resample_run = run_id or None
            self._resample_state = None
        try:
            pcm16k, self._resample_state = audioop.ratecv(
                pcm48k, 2, 1, DOWNLINK_RATE, 16000, self._resample_state
            )
        except audioop.error:
            return
        self._seq += 1
        if run_id and chunk_id and turn_id:
            # record the real context BEFORE the audio leaves: receipts for this
            # chunk can only ever carry these IDs
            chunk_id = self._record_chunk(chunk_id, run_id, turn_id)
        else:
            # audio without run/turn context still plays, but it is explicitly
            # NOT ackable - no fabricated IDs may reach the vendor
            LOG.warning(
                "moss_audio_missing_context has_chunk_id=%s has_run_id=%s has_turn_id=%s",
                bool(chunk_id),
                bool(run_id),
                bool(turn_id),
            )
        await self._emit(
            AudioChunk(
                pcm16k=pcm16k,
                run_id=run_id,
                chunk_id=chunk_id,
                seq=self._seq,
            )
        )

    def _record_chunk(self, chunk_id: str, run_id: str, turn_id: str) -> str:
        # MOSS restarts numeric chunk IDs at 1 for every response. The client
        # must echo an unambiguous handle; vendor receipts still carry the
        # original three IDs. UUID handles use a disjoint provider namespace.
        vendor_chunk_id = chunk_id
        existing = self._playback.get(chunk_id)
        if chunk_id.isdecimal() or (
            existing is not None and (existing["run_id"], existing["turn_id"]) != (run_id, turn_id)
        ):
            chunk_id = "moss-local:" + uuid.uuid4().hex
        self._playback[chunk_id] = {
            "run_id": run_id,
            "turn_id": turn_id,
            "vendor_chunk_id": vendor_chunk_id,
            "acked": False,
        }
        run = self._playback_runs.get(run_id)
        if run is None:
            run = {
                "turn_id": turn_id,
                "chunks": [],
                "completed": False,
                "receipt_history_truncated": False,
            }
            self._playback_runs[run_id] = run
        # runs (and their turns) update independently - no global last-chunk
        run["turn_id"] = turn_id
        run["chunks"].append(chunk_id)
        self._bound_run(run_id, run)
        self._prune_playback()
        return chunk_id

    def _bound_run(self, run_id: str, run: dict) -> None:
        # hard bound on a single run's chunk list: dropping the OLDEST
        # tracked chunk keeps receipt validation working for the newest
        # audio (dicts keep insertion order - FIFO via next(iter(...)))
        while len(run["chunks"]) > MAX_RUN_CHUNKS:
            dropped = run["chunks"].pop(0)
            info = self._playback.get(dropped)
            if info is not None and not info["acked"]:
                # unplayed audio left the bookkeeping: a later whole-run
                # completion may never confirm it - fail closed
                run["receipt_history_truncated"] = True
            self._playback.pop(dropped, None)

    def _prune_playback(self) -> None:
        # hard bounds by insertion order (dicts are FIFO), for chunks and
        # runs alike: receipts may never arrive, so acked/completed status
        # is no longer a precondition for eviction. Every eviction is O(1)
        # amortized and every run's chunk refs are dropped in sync.
        while len(self._playback) > MAX_TRACKED_CHUNKS:
            old_id, old_info = next(iter(self._playback.items()))
            del self._playback[old_id]
            run = self._playback_runs.get(old_info["run_id"])
            if run is not None:
                if not old_info["acked"]:
                    # fail closed: the chunk never played but its record is
                    # gone, so the run's completion must be refused
                    run["receipt_history_truncated"] = True
                run["chunks"] = [c for c in run["chunks"] if c != old_id]
        while len(self._playback_runs) > MAX_TRACKED_RUNS:
            old_id, old_run = next(iter(self._playback_runs.items()))
            del self._playback_runs[old_id]
            for chunk_id in old_run["chunks"]:
                self._playback.pop(chunk_id, None)

    async def _on_message(self, message: dict[str, object]) -> None:
        action = str(message.get("action") or "")
        data = message.get("data") or {}
        if not isinstance(data, dict):
            data = {}
        if action == "input.speech.started":
            await self._emit(SpeechStarted())
        elif action == "input.speech.stopped":
            await self._emit(SpeechStopped())
        elif action in (
            "input.transcript.updated",
            "input.transcript.done",
            "input.transcript.revised",
        ):
            text = str(data.get("text") or "")
            if text:
                await self._emit(
                    UserTranscript(
                        text=text,
                        final=action != "input.transcript.updated",
                        turn_id=str(data.get("turn") or ""),
                    )
                )
        elif action in ("output.transcript.updated", "output.transcript.done"):
            text = str(data.get("text") or "")
            if text:
                await self._emit(
                    AssistantTranscript(
                        text=text,
                        final=action.endswith("done"),
                        run_id=str(data.get("run_id") or ""),
                    )
                )
        elif action == "response.audio.context":
            self._contexts.append(data)
        elif action == "response.audio.done":
            await self._emit(SpeechDone(run_id=str(data.get("run_id") or "")))
        elif action == "response.audio.stop":
            await self._emit(BargeIn(run_id=str(data.get("run_id") or ""), played_ms=0))
        elif action == "response.interrupted":
            await self._emit(BargeIn(run_id=str(data.get("run_id") or ""), played_ms=0))
            await self._emit(TurnEnd(run_id=str(data.get("run_id") or ""), status="aborted"))
        elif action == "response.ended":
            await self._emit(
                TurnEnd(
                    run_id=str(data.get("run_id") or ""),
                    status=str(data.get("status") or "completed"),
                )
            )
        elif action == "response.function_call_arguments.done":
            try:
                arguments = json.loads(str(data.get("arguments") or "{}"))
            except json.JSONDecodeError:
                arguments = {}
            await self._emit(
                ToolCall(
                    call_id=str(data.get("call_id") or ""),
                    name=str(data.get("name") or ""),
                    arguments=arguments,
                    mode="sync",
                )
            )
        elif action == "session.delegation.created":
            delegation = data.get("delegation") or {}
            if not isinstance(delegation, dict):
                delegation = {}
            context = data.get("context") or ()
            context_items: list[dict[str, str]] = []
            if isinstance(context, list):
                for item in context:
                    if isinstance(item, dict) and "role" in item and "content" in item:
                        context_items.append(
                            {"role": str(item["role"]), "content": str(item["content"])}
                        )
            await self._emit(
                DelegationRequest(
                    delegation_id=str(delegation.get("id") or data.get("delegation_id") or ""),
                    objective=str(data.get("objective") or ""),
                    purpose=str(data.get("purpose") or "task"),
                    context=tuple(context_items),
                    deadline_ms=int(data["timeout_ms"])
                    if isinstance(data.get("timeout_ms"), int)
                    else None,
                )
            )
        elif action == "session.delegation.cancelled":
            await self._emit(
                DelegationCancelled(
                    delegation_id=str(data.get("delegation_id") or ""),
                    reason=str(data.get("reason") or ""),
                )
            )
        elif action in ("session.thinking.appended", "session.commentary.appended"):
            await self._emit(
                DelegationAppended(
                    client_event_id=str(data.get("client_event_id") or ""),
                    delegation_id=str(data.get("delegation_id") or ""),
                    ok=True,
                )
            )
        elif action == "session.closing":
            await self._emit(ProviderFailed(code="session_closing", severity=Severity.SESSION))
        elif action == "error":
            error = data.get("error")
            if isinstance(error, dict):
                client_event_id = str(error.get("client_event_id") or "")
                if client_event_id:
                    await self._emit(
                        DelegationAppended(
                            client_event_id=client_event_id,
                            ok=False,
                            error=str(error.get("code") or "rejected"),
                        )
                    )
                    return
                code = str(error.get("code") or "provider_error")
            else:
                code = str(error or data.get("code") or "provider_error")
            # frame-level summary only: the offending action enum and the id
            # fields - never the request body, never key material
            error_data = error if isinstance(error, dict) else {}
            frame = {**data, **error_data}
            ids = {
                key: str(value)[:48]
                for key, value in frame.items()
                if isinstance(key, str) and (key == "action" or key.endswith("_id"))
            }
            LOG.warning(
                "moss_error code=%s reply_action=%s ids=%s data_keys=%s last_actions=%s",
                code,
                str(frame.get("action") or ""),
                sorted(ids.items()),
                sorted(data)[:12],
                list(self._last_actions)[-8:],
            )
            if code in {"invalid_public_request", "invalid_request"}:
                # Request-level error: one malformed request must not tear down
                # the call. Keep the session alive and let the next turn proceed.
                return
            await self._emit(ProviderFailed(code=code, severity=_severity_for(code)))
