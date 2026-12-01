"""Delegation bridge: the exact semantics of the official MOSS client SDK.

MOSS hands long tasks to the host through ``session.delegation.created`` and
expects progress/result frames back. Getting this wrong is silent: a missing
ack means the task ran twice, a late result means the model already answered.
So the rules are copied from @mossai/mosslive@0.1.0 rather than improvised.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

from .base import (
    DelegationAppended,
    DelegationCancelled,
    DelegationRequest,
    VoiceEvent,
)

FAILURE_TEXT = "这件事我没办成，原因我记下来了。"


@dataclass(frozen=True)
class DelegationTask:
    id: str
    objective: str
    purpose: str = "task"
    context: tuple[dict[str, str], ...] = ()
    deadline_ms: int | None = None


class Progress(Protocol):
    async def __call__(self, text: str, *, spoken: bool = False) -> bool: ...


Runner = Callable[[DelegationTask, Progress], Awaitable[str]]


class DelegationTransport(Protocol):
    async def append_delegation(
        self,
        event_id: str,
        delegation_id: str,
        content: str,
        status: str,
        *,
        spoken: bool,
    ) -> None: ...

    async def cancel_delegation(self, delegation_id: str) -> None: ...


class DelegationBridge:
    def __init__(
        self,
        transport: DelegationTransport,
        runner: Runner,
        *,
        max_queue: int = 8,
        execution_timeout: float = 600.0,
        ack_timeout: float = 15.0,
        cancel_grace: float = 5.0,
        max_progress_bytes: int = 600,
        max_result_chars: int = 2000,
    ) -> None:
        self.transport = transport
        self.runner = runner
        self.max_queue = max_queue
        self.execution_timeout = execution_timeout
        self.ack_timeout = ack_timeout
        self.cancel_grace = cancel_grace
        self.max_progress_bytes = max_progress_bytes
        self.max_result_chars = max_result_chars

        self.fatal: str | None = None
        self.conflict: str | None = None
        self.stats = {"submitted": 0, "completed": 0, "failed": 0, "cancelled": 0, "progress": 0}

        self._queue: asyncio.Queue[DelegationTask] = asyncio.Queue(maxsize=max_queue)
        self._worker: asyncio.Task[None] | None = None
        self._current: asyncio.Task[None] | None = None
        self._current_id: str | None = None
        self._signatures: dict[str, str] = {}
        self._ack: dict[str, asyncio.Future[bool]] = {}
        self._write_lock = asyncio.Lock()
        self._closed = False

    # -- public ------------------------------------------------------------
    async def handle(self, event: VoiceEvent) -> VoiceEvent | None:
        """Consume delegation control events; pass everything else through."""
        if isinstance(event, DelegationRequest):
            await self._submit(event)
            return None
        if isinstance(event, DelegationCancelled):
            await self._cancel(event.delegation_id)
            return None
        if isinstance(event, DelegationAppended):
            waiter = self._ack.pop(event.client_event_id, None)
            if waiter is not None and not waiter.done():
                waiter.set_result(event.ok)
            if not event.ok:
                self.fatal = event.error or "delegation_ack_rejected"
            return None
        return event

    async def close(self) -> None:
        self._closed = True
        for task in (self._current, self._worker):
            if task is not None:
                task.cancel()
        for waiter in self._ack.values():
            if not waiter.done():
                waiter.set_result(False)
        self._ack.clear()

    # -- submission --------------------------------------------------------
    async def _submit(self, event: DelegationRequest) -> None:
        if self._closed:
            return
        if not event.delegation_id or not event.objective.strip():
            return
        signature = self._signature(event)
        previous = self._signatures.get(event.delegation_id)
        if previous is not None:
            if previous != signature:
                self.conflict = event.delegation_id
            return
        self._signatures[event.delegation_id] = signature
        task = DelegationTask(
            id=event.delegation_id,
            objective=event.objective[:2000],
            purpose=event.purpose,
            context=event.context[:6],
            deadline_ms=event.deadline_ms,
        )
        try:
            self._queue.put_nowait(task)
        except asyncio.QueueFull:
            self.stats["failed"] += 1
            return
        self.stats["submitted"] += 1
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._work())

    def _signature(self, event: DelegationRequest) -> str:
        payload = json.dumps(
            {
                "objective": event.objective,
                "purpose": event.purpose,
                "context": list(event.context),
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    # -- execution ---------------------------------------------------------
    async def _work(self) -> None:
        while not self._closed:
            task = await self._queue.get()
            self._current_id = task.id
            self._current = asyncio.create_task(self._execute(task))
            try:
                await self._current
            except asyncio.CancelledError:
                pass
            finally:
                self._current = None
                self._current_id = None

    async def _execute(self, task: DelegationTask) -> None:
        progress = self._progress_for(task.id)

        async def run() -> str:
            return await self.runner(task, progress)

        try:
            result = await asyncio.wait_for(
                run(), timeout=self.execution_timeout if self.execution_timeout > 0 else None
            )
        except asyncio.CancelledError:
            self.stats["cancelled"] += 1
            raise
        except Exception:  # noqa: BLE001 - never leak internals to speech
            self.stats["failed"] += 1
            await self._append(task.id, FAILURE_TEXT, "failed", spoken=True)
            return
        text = (result or "").strip()
        if not text:
            self.stats["failed"] += 1
            await self._append(task.id, FAILURE_TEXT, "failed", spoken=True)
            return
        if len(text) > self.max_result_chars:
            text = text[: self.max_result_chars - 1] + "…"
        ok = await self._append(task.id, text, "completed", spoken=True)
        self.stats["completed" if ok else "failed"] += 1

    def _progress_for(self, delegation_id: str):
        seen: set[str] = set()

        async def progress(text: str, *, spoken: bool = False) -> bool:
            clean = self._trim_bytes((text or "").strip(), self.max_progress_bytes)
            if not clean or clean in seen or self.fatal:
                return False
            seen.add(clean)
            ok = await self._append(delegation_id, clean, "in_progress", spoken=spoken)
            if ok:
                self.stats["progress"] += 1
            return ok

        return progress

    # -- frames ------------------------------------------------------------
    async def _append(self, delegation_id: str, content: str, status: str, *, spoken: bool) -> bool:
        if self.fatal:
            return False
        event_id = uuid.uuid4().hex
        waiter: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._ack[event_id] = waiter
        async with self._write_lock:
            try:
                await self.transport.append_delegation(
                    event_id, delegation_id, content, status, spoken=spoken
                )
            except Exception:  # noqa: BLE001
                self._ack.pop(event_id, None)
                self.fatal = "delegation_send_failed"
                return False
        try:
            return await asyncio.wait_for(waiter, timeout=self.ack_timeout)
        except TimeoutError:
            self.fatal = "delegation_ack_timeout"
            return False
        finally:
            self._ack.pop(event_id, None)

    async def _cancel(self, delegation_id: str) -> None:
        if delegation_id != self._current_id or self._current is None:
            return
        self._current.cancel()
        try:
            await asyncio.wait_for(self._current, timeout=self.cancel_grace)
        except (TimeoutError, asyncio.CancelledError):
            pass

    @staticmethod
    def _trim_bytes(text: str, limit: int) -> str:
        raw = text.encode("utf-8")
        if len(raw) <= limit:
            return text
        return raw[:limit].decode("utf-8", errors="ignore")
