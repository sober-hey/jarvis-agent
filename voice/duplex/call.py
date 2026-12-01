"""One full-duplex call: provider + delegation bridge + tools + gateway hooks.

This is the assembly the gateway talks to. It owns no policy: state names are
exactly the client contract's `duplex_state` values, and every callback is
injected so the gateway stays the only place that touches devices.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from .base import (
    AssistantTranscript,
    AudioChunk,
    BargeIn,
    DelegationAppended,
    DelegationCancelled,
    DelegationRequest,
    DuplexProvider,
    Persona,
    ProviderConfig,
    ProviderFailed,
    SpeechDone,
    SpeechStarted,
    SpeechStopped,
    ToolCall,
    TurnEnd,
    Unsupported,
    UserTranscript,
    VoiceEvent,
)
from .delegation import DelegationBridge
from .tools import ToolContext, ToolRegistry

LOG = logging.getLogger(__name__)

# Hard bounds on the playback receipt bookkeeping. The most recent
# MAX_PLAYBACK_GENERATIONS generations are kept, finished or not; a run that
# never ends cannot track more than MAX_RUN_CHUNKS chunks.
MAX_PLAYBACK_GENERATIONS = 64
MAX_RUN_CHUNKS = 1024


@dataclass
class CallHooks:
    on_audio: Callable[[bytes, str, str, int], Awaitable[None] | None]
    on_state: Callable[[str], Awaitable[None] | None]
    on_text: Callable[[str, str, bool], Awaitable[None] | None] = lambda role, text, final: None
    on_error: Callable[[str], Awaitable[None] | None] = lambda code: None
    on_turn: Callable[[dict], Awaitable[None] | None] = lambda info: None
    # duplex-v1.1 playback drain/stop: SpeechDone asks the client to drain and
    # reply playback_completed{generation}; BargeIn asks it to stop that
    # generation and reply playback_interrupted{generation, played_ms}.
    on_playback_drain: Callable[[int], Awaitable[None] | None] = lambda generation: None
    on_playback_stop: Callable[[int], Awaitable[None] | None] = lambda generation: None


class DuplexCall:
    def __init__(
        self,
        provider: DuplexProvider,
        config: ProviderConfig,
        persona: Persona,
        brain: Callable[[str], Awaitable[str]],
        hooks: CallHooks,
        *,
        tools: ToolRegistry | None = None,
    ) -> None:
        self.provider = provider
        self.config = config
        self.persona = persona
        self.brain = brain
        self.hooks = hooks
        self.tools = tools
        self.state = "idle"
        self.generation = 0
        self._runs: dict[str, int] = {}
        self._last_chunk: str | None = None
        # generation -> {run_id, chunks: {chunk_id: real ms}, acked: set,
        # completed: bool}: the binding used to validate playback receipts
        # (wrong generations and duplicates never reach the provider)
        self._playback: dict[int, dict] = {}
        self._turn_delegated = False
        self._turn_user = ""
        self._turn_assistant = ""
        self._turn_started: float | None = None
        self._first_audio_ms: float | None = None
        self._interrupted = False
        self._played_ms = 0
        self._pump: asyncio.Task[None] | None = None
        self._bridge: DelegationBridge | None = None
        self._closed = False

    async def start(self) -> None:
        await self._state("connecting")
        await self.provider.open(self.config, self.persona)
        self._bridge = DelegationBridge(self.provider, self._run_task)
        self._pump = asyncio.create_task(self._pump_events())
        await self._state("listening")

    async def feed(self, pcm16k: bytes) -> None:
        if self._closed:
            return
        self.provider.send_audio(pcm16k)

    async def ack(
        self, chunk_id: str, played_ms: int | None = None, generation: int | None = None
    ) -> None:
        """Chunk receipt: only a chunk this call really sent is forwarded.

        A wrong generation (or a boolean pretending to be one), an unknown
        chunk and every receipt for a stopped or completed generation is
        refused here - nothing may be fabricated or revived upstream.
        """
        if self._closed:
            return
        if generation is not None and (
            isinstance(generation, bool) or not isinstance(generation, int)
        ):
            return  # bool is an int subclass: a fabricated True is not a generation
        if generation is not None:
            owner = generation
            state = self._playback.get(owner)
            if state is None or chunk_id not in state["chunks"]:
                return
        else:
            owners = [gen for gen, state in self._playback.items() if chunk_id in state["chunks"]]
            if len(owners) != 1:
                return  # legacy receipt with ambiguous per-run ID: never guess
            owner = owners[0]
            state = self._playback[owner]
        if state["completed"] or state["stopped"]:
            return  # the generation is closed: its queue was discarded
        state["acked"].add(chunk_id)
        await self.provider.ack_playback(chunk_id, played_ms)

    async def complete(self, generation: int) -> None:
        """The client's player drained a generation: send the turn receipt.

        Allowed only when SpeechDone marked the generation ``drain_requested``
        AND every chunk this call sent for it was acknowledged - a single
        playback_completed may never acknowledge a whole run upstream. Wrong
        generations, duplicates, booleans and stopped generations are
        dropped here, before the provider.
        """
        if isinstance(generation, bool) or not isinstance(generation, int):
            return
        state = self._playback.get(generation)
        if state is None or state["completed"] or state["stopped"]:
            return
        if not state["drain_requested"]:
            return  # SpeechDone was never seen: nothing was asked to drain
        if state.get("receipt_history_truncated"):
            # a sent chunk was evicted by the hard bound before it was
            # acknowledged: its audio never played, so one whole-run
            # receipt may not confirm the generation - refuse, no
            # fabricated confirmation may reach the provider
            return
        if any(chunk_id not in state["acked"] for chunk_id in state["chunks"]):
            return  # not every sent chunk was confirmed played
        state["completed"] = True
        finish = getattr(self.provider, "complete_playback", None)
        if finish is None:
            return
        try:
            await finish(state["run_id"])
        except Unsupported:
            pass  # providers without native turn receipts keep working

    async def interrupt(self, generation: int | None, played_ms: int) -> None:
        """Barge-in receipt: only the current unacknowledged chunk is stopped.

        The FIRST unacknowledged chunk in sent order is the one actually
        playing - later chunks were queued and are discarded with the whole
        generation. A receipt for an explicit generation is honoured only
        for the latest still-active generation the call asked the client to
        stop (stop_requested after BargeIn); a future or old generation may
        never impersonate the current one. A legacy receipt without a
        generation keeps the old "stop what is playing" policy. played_ms is
        clamped to the chunk's real duration, and the partially played chunk
        is never marked fully acknowledged.
        """
        if isinstance(generation, bool):
            return
        if generation is None:
            # legacy client (no generation in the receipt): the explicit old
            # policy - stop what the latest active generation is playing
            latest = self._latest_active_generation()
            state = self._playback.get(latest) if latest is not None else None
        else:
            state = self._playback.get(generation)
            if state is not None and generation != self._latest_active_generation():
                return  # old generation impersonating the current one
            if state is not None and not state["stop_requested"]:
                return  # this call never asked the client to stop it
        if state is None or state["completed"] or state["stopped"]:
            return
        pending = [chunk_id for chunk_id in state["chunks"] if chunk_id not in state["acked"]]
        if not pending:
            return  # everything already confirmed: nothing was interrupted
        chunk_id = pending[0]  # sent order: the first unacked chunk is playing
        try:
            clamped = max(0, min(int(played_ms), state["chunks"][chunk_id]))
        except (TypeError, ValueError):
            clamped = 0
        # the whole generation stops: the unplayed queue is discarded, later
        # acks and completions are refused, and repeated interrupts no-op
        state["stopped"] = True
        stop = getattr(self.provider, "interrupt_playback", None)
        if stop is None:
            return
        try:
            await stop(chunk_id, clamped)
        except Unsupported:
            pass

    def _latest_active_generation(self) -> int | None:
        latest = None
        for gen, state in self._playback.items():
            if not state["completed"] and not state["stopped"]:
                if latest is None or gen > latest:
                    latest = gen
        return latest

    async def stop(self, reason: str = "hangup") -> None:
        if self._closed:
            return
        self._closed = True
        if self._bridge is not None:
            await self._bridge.close()
        if self._pump is not None:
            self._pump.cancel()
        await self.provider.close()
        await self._state("ended")

    async def _run_task(self, task, progress) -> str:
        prompt = task.objective
        if task.context:
            lines = "\n".join(
                f"{item.get('role', 'user')}: {item.get('content', '')}" for item in task.context
            )
            prompt = f"近期对话：\n{lines}\n\n现在：{task.objective}"
        text = await self.brain(prompt)
        if task.purpose == "reasoning":
            await progress(text, spoken=False)
        return text

    async def _pump_events(self) -> None:
        assert self._bridge is not None
        try:
            async for event in self.provider.events():
                if self._closed:
                    return
                if isinstance(event, (DelegationRequest, DelegationCancelled, DelegationAppended)):
                    if isinstance(event, (DelegationRequest, DelegationAppended)):
                        # A turn that involved a real JARVIS run is JARVIS content,
                        # not foreground chatter: the ledger origin depends on this.
                        self._turn_delegated = True
                    await self._bridge.handle(event)
                    continue
                if isinstance(event, ToolCall) and self.tools is not None:
                    await self._handle_tool(event)
                    continue
                await self._translate(event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            await self._error(f"pump_failed:{type(exc).__name__}")

    async def _handle_tool(self, call: ToolCall) -> None:
        assert self.tools is not None
        try:
            result = await self.tools.dispatch(call, ToolContext(turn_id=call.call_id))
            send = getattr(self.provider, "send_tool_result", None)
            if send is not None:
                await send(call.call_id, result.output or "已完成。")
        except Exception as exc:  # noqa: BLE001
            await self._error(f"tool_failed:{type(exc).__name__}")

    async def _translate(self, event: VoiceEvent) -> None:
        if isinstance(event, SpeechStarted):
            await self._state("listening")
        elif isinstance(event, SpeechStopped):
            await self._state("thinking")
        elif isinstance(event, UserTranscript) and event.final:
            self._turn_user = event.text
            self._turn_started = self._turn_started or time.monotonic()
            await self._notify(self.hooks.on_text, "user", event.text, True)
        elif isinstance(event, AssistantTranscript) and event.final:
            self._turn_assistant = event.text
            await self._notify(self.hooks.on_text, "assistant", event.text, True)
        elif isinstance(event, AudioChunk):
            generation = self._runs.get(event.run_id)
            if generation is None:
                self.generation += 1
                generation = self.generation
                self._runs[event.run_id] = generation
            self._last_chunk = event.chunk_id
            state = self._playback.get(generation)
            if state is None:
                state = {
                    "run_id": event.run_id,
                    "chunks": {},
                    "acked": set(),
                    "completed": False,
                    "stopped": False,
                    "stop_requested": False,
                    "drain_requested": False,
                    "receipt_history_truncated": False,
                }
                self._playback[generation] = state
                self._prune_playback()
            if event.chunk_id:
                # 16 kHz PCM16: 32 bytes per millisecond - the real chunk
                # duration used to clamp interrupt receipts
                state["chunks"][event.chunk_id] = len(event.pcm16k) // 32
                if len(state["chunks"]) > MAX_RUN_CHUNKS:
                    # hard bound: a run that never ends may not grow the
                    # bookkeeping without limit; the oldest chunk is dropped
                    # together with its ack marker (evicted unacked audio
                    # is never counted as played) and the run is marked so
                    # a whole-run completion cannot confirm unplayed audio
                    dropped = next(iter(state["chunks"]))
                    del state["chunks"][dropped]
                    if dropped not in state["acked"]:
                        state["receipt_history_truncated"] = True
                    state["acked"].discard(dropped)
                    LOG.warning(
                        "playback_run_chunks_bounded generation=%s bound=%d dropped_oldest=true",
                        generation,
                        MAX_RUN_CHUNKS,
                    )
            if self._first_audio_ms is None and self._turn_started is not None:
                self._first_audio_ms = (time.monotonic() - self._turn_started) * 1000
            await self._notify(
                self.hooks.on_audio, event.pcm16k, event.run_id, event.chunk_id, generation
            )
            await self._state("speaking")
        elif isinstance(event, BargeIn):
            self._interrupted = True
            self._played_ms = event.played_ms
            generation = self._runs.get(event.run_id)
            state = self._playback.get(generation) if generation is not None else None
            if (
                state is not None
                and not state["completed"]
                and not state["stopped"]
                and any(chunk_id not in state["acked"] for chunk_id in state["chunks"])
            ):
                # the client must stop this generation; it replies with
                # playback_interrupted{generation, played_ms}. Only a
                # generation asked to stop here may later be interrupted.
                state["stop_requested"] = True
                await self._notify(self.hooks.on_playback_stop, generation)
        elif isinstance(event, SpeechDone):
            generation = self._runs.get(event.run_id)
            state = self._playback.get(generation) if generation is not None else None
            if (
                state is not None
                and state["chunks"]
                and not state["completed"]
                and not state["stopped"]
            ):
                # every chunk of the run was sent: the client may drain and
                # reply playback_completed{generation} - but only after this
                # marker, and only once every chunk was acknowledged
                state["drain_requested"] = True
                await self._notify(self.hooks.on_playback_drain, generation)
        elif isinstance(event, TurnEnd):
            await self._finish_turn(event.run_id)
            await self._state("listening")
        elif isinstance(event, ProviderFailed):
            await self._error(event.code)

    def _prune_playback(self) -> None:
        # Hard bound: keep only the most recent MAX_PLAYBACK_GENERATIONS
        # generations, finished or not - unfinished states used to pile up
        # without limit. The run map is pruned in sync, so no late chunk can
        # revive an evicted generation. Evicting an ACTIVE state leaves a
        # summary line in the log (counts only, never credentials).
        if len(self._playback) <= MAX_PLAYBACK_GENERATIONS:
            return
        for gen in sorted(self._playback):
            if len(self._playback) <= MAX_PLAYBACK_GENERATIONS:
                return
            state = self._playback.pop(gen)
            if not state["completed"]:
                unacked = sum(1 for chunk in state["chunks"] if chunk not in state["acked"])
                LOG.warning(
                    "playback_state_evicted_active generation=%s run_chunks=%d unacked=%d "
                    "stopped=%s stop_requested=%s drain_requested=%s",
                    gen,
                    len(state["chunks"]),
                    unacked,
                    state["stopped"],
                    state["stop_requested"],
                    state["drain_requested"],
                )
            for run_id, mapped in list(self._runs.items()):
                if mapped == gen:
                    del self._runs[run_id]

    async def _finish_turn(self, run_id: str) -> None:
        if not self._turn_user and not self._turn_assistant:
            return
        info = {
            "run_id": run_id,
            "user_text": self._turn_user,
            "assistant_text": self._turn_assistant,
            "first_audio_ms": self._first_audio_ms or 0.0,
            "interrupted": self._interrupted,
            "played_audio_ms": float(self._played_ms),
            "delegated": self._turn_delegated,
        }
        self._turn_user = ""
        self._turn_assistant = ""
        self._turn_started = None
        self._first_audio_ms = None
        self._interrupted = False
        self._played_ms = 0
        self._turn_delegated = False
        try:
            await self._notify(self.hooks.on_turn, info)
        except Exception as exc:  # noqa: BLE001 - an on_turn bug must not end the event pump
            LOG.warning("on_turn_hook_failed error_type=%s", type(exc).__name__)

    async def _state(self, state: str) -> None:
        self.state = state
        await self._notify(self.hooks.on_state, state)

    async def _error(self, code: str) -> None:
        await self._notify(self.hooks.on_error, code)

    @staticmethod
    async def _notify(callback, *args) -> None:
        result = callback(*args)
        if asyncio.iscoroutine(result):
            await result
