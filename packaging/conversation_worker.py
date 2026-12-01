"""Dialogue lane: Sir's message must not queue behind the inner monologue.

Approved design (selfdev/chat-concurrency). Before this module every plain socket
chat row was answered by ``Wiring.tasks()`` -> ``process_pending()`` on the
daemon's single scheduler thread, i.e. only AFTER the current think round's model
call returned (measured 60-90s). The two model calls never actually contend for a
lock -- ``chat_launcher.launch()`` takes only a SHARED root lock, and the chat
session lane is a different file from anything an inner call touches -- so the
whole latency was thread scheduling, and a dedicated consumer is the fix.

What this worker owns:
  * claim: ``JarvisSocketServer.claim_dialogue_batch()`` claims a BURST of plain
    chat rows in one ``BEGIN IMMEDIATE``, marking each row dispatched BEFORE any
    model work (same guarantee as ``process_pending``: never executed twice).
  * merge: a burst from one source is joined in arrival order into ONE turn and
    ONE model call; every request id of the burst gets that single reply.
  * long tasks: a task the router classifies as long runs on its own bounded
    lane, so the dialogue lane still answers immediately with an acknowledgement
    and the result is reported through ``task_report`` (existing outreach).
  * caps: ``max_inflight`` dialogue model calls (default 1) and ``task_workers``
    (default 1) are independent of the think lane, which stays single-threaded.

Concurrency / locking contract (why this cannot duplicate or deadlock):
  * This module never opens ``mind.store``. It writes ONLY the socket inbox /
    socket_replies pair, through the server's own helpers, which use the same
    BEGIN IMMEDIATE + ``delivered`` flags as ``process_pending()``.
  * Claim is atomic, so two dialogue threads can never claim the same row; the
    ``_dialogue_claim_lock`` in the server only stops them from duplicating a
    scan, and it is NOT ``_processing`` (a long streaming turn holding that must
    never delay a dialogue claim).
  * The claim lock is released before the model call, so a slow model call does
    not block the next claim; ``max_inflight`` bounds how many run at once.
  * Streaming turns stay on ``process_pending()``: this worker filters them out,
    so the two consumers never take the same row.
"""

from __future__ import annotations

import json
import uuid
import sqlite3
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

# Defaults from the approved design. The 4s window is a MAXIMUM coalescing
# window; a quiet gap ends it early so a lone message is answered in ~0.5s
# instead of always waiting the full 4s.
DEFAULT_MERGE_SECONDS = 4.0
DEFAULT_QUIET_SECONDS = 0.5
DEFAULT_MAX_INFLIGHT = 1
DEFAULT_TASK_WORKERS = 1
# A turn refused BEFORE dispatch (chat_launcher.NotDispatched: the session lane
# was busy) has run no model call, so re-running it cannot duplicate anything.
# Retrying in-lane turns "someone else's 31 s chat turn" from "Sir's mail is
# lost" into "the answer arrived 20 s later" (2026-10-28 mail outage).
DEFAULT_RETRY_ATTEMPTS = 3
DEFAULT_RETRY_BACKOFF_SECONDS = 1.0
MAX_ITEMS_PER_TURN = 8
_POLL_SECONDS = 0.05
# Lock contention must back off, not spin: daemon.db is written by the think
# loop, the socket inbox by this lane, and a 1 s sqlite timeout is easy to hit
# on a loaded box (measured load average 15-33 on 4 cores).
_LOCK_BACKOFF_START = 0.5
_LOCK_BACKOFF_MAX = 5.0
_ERROR_BACKOFF = 0.2


def is_lock_error(exc: BaseException) -> bool:
    """True for SQLite busy/locked, the errors that must never kill a lane."""
    if isinstance(exc, sqlite3.OperationalError):
        text = str(exc).lower()
        return "locked" in text or "busy" in text
    return False


def is_pre_dispatch(exc: BaseException) -> bool:
    """True when a turn provably never reached the model, so a retry is safe.

    ``chat_launcher.NotDispatched`` is raised under the launcher's own lock
    before any model call; it also documents itself as safe to retry. Matching
    by name keeps this module free of an import cycle with chat_launcher.
    """
    if getattr(exc, "retryable", False) is True:
        return True
    return type(exc).__name__ == "NotDispatched"



class DialogueStopped(Exception):
    """Raised inside a dialogue worker thread when stop() is requested."""


class ConversationWorker:
    """Bounded consumer of the durable chat inbox (see module docstring)."""

    def __init__(
        self,
        server: Any,
        *,
        handler: Callable[[str, str], str] | None = None,
        merge_seconds: float = DEFAULT_MERGE_SECONDS,
        quiet_seconds: float = DEFAULT_QUIET_SECONDS,
        max_inflight: int = DEFAULT_MAX_INFLIGHT,
        task_workers: int = DEFAULT_TASK_WORKERS,
        is_long_task: Callable[[str], bool] | None = None,
        long_task: Callable[[str], str] | None = None,
        task_report: Callable[[str, bool, str], None] | None = None,
        log: Callable[..., None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        poll_seconds: float = _POLL_SECONDS,
        retry_attempts: int = DEFAULT_RETRY_ATTEMPTS,
        retry_backoff_seconds: float = DEFAULT_RETRY_BACKOFF_SECONDS,
        is_retryable: Callable[[BaseException], bool] | None = None,
        background_pool=None,
        task_judge=None,
        task_route=None,
    ) -> None:
        if not 0.0 <= merge_seconds <= 30.0:
            raise ValueError("merge_seconds must be within 0..30")
        if not 0.0 <= quiet_seconds <= merge_seconds:
            raise ValueError("quiet_seconds must be within 0..merge_seconds")
        if max_inflight < 1 or task_workers < 1:
            raise ValueError("max_inflight and task_workers must be positive")
        if not 1 <= retry_attempts <= 10:
            raise ValueError("retry_attempts must be within 1..10")
        if not 0.0 <= retry_backoff_seconds <= 60.0:
            raise ValueError("retry_backoff_seconds must be within 0..60")
        self.background_pool = background_pool
        # internal-split P2：同一进程里的第二个池，只跑内部账本里的内部单
        # （公司步骤、内部修复单）。split_mode()!="on" 时恒为 None。
        self.internal_pool = None
        self.task_judge = task_judge
        self.task_route = task_route
        self.server = server
        self.handler = handler or getattr(server, "chat_handler", None)
        self.merge_seconds = merge_seconds
        self.quiet_seconds = quiet_seconds
        self.max_inflight = max_inflight
        self.task_workers = task_workers
        self.is_long_task = is_long_task
        self.long_task = long_task
        self.task_report = task_report
        self.log: Callable[..., None] = log if log is not None else (lambda *a, **k: None)
        self.clock = clock
        self.poll_seconds = poll_seconds
        self.retry_attempts = retry_attempts
        self.retry_backoff_seconds = retry_backoff_seconds
        self.is_retryable: Callable[[BaseException], bool] = is_retryable or is_pre_dispatch

        self._stop = threading.Event()
        self._lifecycle = threading.Lock()
        self._dialogue_threads: list[threading.Thread] = []
        self._task_threads: list[threading.Thread] = []
        self._task_slots = threading.BoundedSemaphore(task_workers)
        self._active_lock = threading.Lock()
        self._active = 0
        self._beats: dict[int, float] = {}
        self._restarts = 0
        self._turn_lock = threading.Lock()
        self._ledger = None
        self._ledger_disabled = False
        self._recovery_scanned = False

    # -- lifecycle -----------------------------------------------------
    def _spawn_locked(self, index: int) -> threading.Thread:
        """Start one dialogue thread; caller holds ``_lifecycle``."""
        thread = threading.Thread(
            target=self._dialogue_loop, args=(index,), name=f"dialogue-{index}", daemon=True
        )
        thread.start()
        self._beats[index] = self.clock()
        return thread

    def start(self) -> None:
        with self._lifecycle:
            if self._dialogue_threads:
                return
            self._stop.clear()
            from task_workers import enabled, TaskPool
            if enabled():
                if self.background_pool is None:
                    self.background_pool = TaskPool(server=self.server)
                try:
                    self.background_pool.start()
                except Exception as exc:  # noqa: BLE001 - an optional lane must never stop dialogue
                    # A second pool on the same root (rolling restart) raises; that
                    # must not prevent the dialogue lane from starting at all.
                    self._safe_log(
                        "background_pool_start_failed", error=type(exc).__name__, detail=str(exc)[:120]
                    )
                # internal-split P2：公司步骤 / 内部修复单落在 internal-ledger.db，
                # 必须有同进程的 internal 池去认领；只起 Sir 池时（本次审计前）这些
                # 单永远 queued，步骤 170s 后 step_task_timeout，带副作用的键还会被
                # 当成"没执行"释放（可能重发）。起不来只记日志，绝不影响 Sir 池。
                if self.internal_pool is None:
                    try:
                        from task_workers import split_mode
                        if split_mode() == "on":
                            self.internal_pool = TaskPool(server=None, audience="internal")
                    except Exception as exc:  # noqa: BLE001 - 内部池起不来只记日志
                        self._safe_log("internal_pool_init_failed", error=type(exc).__name__)
                if self.internal_pool is not None:
                    try:
                        self.internal_pool.start()
                    except Exception as exc:  # noqa: BLE001 - 锁被抢/库坏都不外抛
                        self._safe_log("internal_pool_start_failed",
                                       error=type(exc).__name__, detail=str(exc)[:120])
                        self.internal_pool = None
            for index in range(self.max_inflight):
                self._dialogue_threads.append(self._spawn_locked(index))

    def ensure_alive(self) -> list[str]:
        """Restart every dialogue thread that died; return the names restarted.

        The lane had no restart path at all: ``_dialogue_loop`` caught
        BaseException, then ``self.log`` wrote the same SQLite that had just
        raised "database is locked", so the log call raised out of the loop and
        the thread ended for good (2026-10-28 10:19 and 12:08 deaths). The
        supervisor calls this every few seconds; never resurrects a worker
        after an explicit ``stop()``.
        """
        if self._stop.is_set():
            return []
        restarted: list[str] = []
        with self._lifecycle:
            for index in range(self.max_inflight):
                current = (
                    self._dialogue_threads[index]
                    if index < len(self._dialogue_threads)
                    else None
                )
                if current is not None and current.is_alive():
                    continue
                thread = self._spawn_locked(index)
                if index < len(self._dialogue_threads):
                    self._dialogue_threads[index] = thread
                else:
                    self._dialogue_threads.append(thread)
                self._restarts += 1
                restarted.append(thread.name)
        if restarted:
            self._safe_log("lane_restarted", lanes=restarted, total_restarts=self._restarts)
        return restarted

    def lane_health(self) -> dict[str, Any]:
        """In-memory liveness of the dialogue lane (read by the daemon heartbeat)."""
        with self._lifecycle:
            threads = list(self._dialogue_threads)
        stopped = self._stop.is_set()
        alive = [thread.name for thread in threads if thread.is_alive()]
        expected = 0 if stopped else self.max_inflight
        now = self.clock()
        ages = [
            round(now - self._beats.get(index, now), 1) for index in range(len(threads))
        ]
        return {
            "expected": expected,
            "alive": len(alive),
            "names": alive,
            "healthy": len(alive) == expected and (expected > 0 or stopped),
            "restarts": self._restarts,
            "oldest_beat_seconds": max(ages) if ages else None,
        }

    def _safe_log(self, event: str, **fields: Any) -> None:
        """Log without ever raising: the ledger is the thing that just failed.

        ``self.log`` writes daemon.db; a lock error there must degrade to
        stderr, not unwind the dialogue loop (the original crash path).
        """
        try:
            self.log(event, **fields)
        except BaseException as exc:  # noqa: BLE001 - a log failure is never fatal
            try:
                print(
                    json.dumps(
                        {"event": event, "log_failed": type(exc).__name__, **fields},
                        ensure_ascii=False,
                        default=str,
                    ),
                    file=sys.stderr,
                    flush=True,
                )
            except BaseException:  # noqa: BLE001 - stderr closed too: drop the line
                pass

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self.background_pool is not None:
            self.background_pool.stop(timeout)
        # internal-split P2：内部池后起先停；停止失败不许挡 Sir 池与对话线程收尾。
        if self.internal_pool is not None:
            try:
                self.internal_pool.stop(timeout)
            except Exception as exc:  # noqa: BLE001
                self._safe_log("internal_pool_stop_failed", error=type(exc).__name__)
        with self._lifecycle:
            threads = list(self._dialogue_threads) + list(self._task_threads)
            self._dialogue_threads.clear()
        deadline = time.monotonic() + timeout
        for thread in threads:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            thread.join(remaining)

    # -- think() gate --------------------------------------------------
    def in_flight(self) -> int:
        with self._active_lock:
            return self._active

    def busy(self) -> bool:
        """True while a dialogue turn is claimed or running (think must yield)."""
        return self.in_flight() > 0

    # -- dialogue lane -------------------------------------------------
    def _dialogue_loop(self, index: int = 0) -> None:
        """Never returns except on stop; a lane death is a self-heal failure."""
        lock_backoff = 0.0
        while not self._stop.is_set():
            self._beats[index] = self.clock()
            try:
                if self._pump_once():
                    lock_backoff = 0.0
                else:
                    self._stop.wait(self.poll_seconds)
            except DialogueStopped:
                return
            except BaseException as exc:  # noqa: BLE001 - a lane crash must not kill the daemon
                if type(exc).__name__ == "StopRequested":
                    return
                locked = is_lock_error(exc)
                if locked:
                    lock_backoff = min(
                        _LOCK_BACKOFF_MAX,
                        max(_LOCK_BACKOFF_START, lock_backoff * 2),
                    )
                    delay = lock_backoff
                else:
                    lock_backoff = 0.0
                    delay = _ERROR_BACKOFF
                # _safe_log, never self.log: the ledger is what just failed.
                self._safe_log(
                    "dialogue_loop_error",
                    error_type=type(exc).__name__,
                    locked=locked,
                    retry_in=delay,
                    lane=index,
                )
                self._stop.wait(delay)

    def _pump_once(self) -> bool:
        from task_ledger import ledger_mode
        from steer_control import steer_mode
        if ledger_mode() == "on" and steer_mode() != "off":
            # One conversational turn owns pending corrections, even if the
            # legacy lane was configured with more than one dialogue thread.
            with self._turn_lock:
                return self._pump_claimed()
        return self._pump_claimed()

    def _book(self, operation, *args, **kwargs):
        try:
            return operation(*args, **kwargs)
        except Exception as exc:
            self._ledger_failure(exc)
            return None

    def _ledger_failure(self, exc):
        self._ledger_disabled = True
        self._safe_log("task_ledger_error", error_type=type(exc).__name__)

    def _get_ledger(self):
        from task_ledger import TaskLedger, ledger_mode
        if ledger_mode() == "off" or self._ledger_disabled:
            return None
        if self._ledger is None:
            self._ledger = self._book(TaskLedger)
        return self._ledger

    def _record_inbound(self, batch):
        ledger = self._get_ledger()
        if ledger is not None:
            for identity, request in batch:
                self._book(ledger.record_inbound, identity, request)
        return ledger if not self._ledger_disabled else None

    def _recover_turn(self, ledger):
        if self._recovery_scanned:
            return None
        self._recovery_scanned = True
        queued = self._book(ledger.recoverable) or []
        if not queued:
            return None
        # Recovery contains only known idle revisions; no unknown is replayed.
        task_id = queued[0]
        self._recovery_scanned = len(queued) == 1
        rows = ledger.revisions(task_id)
        batch = [(r["source_msg_id"], {"text": r["delta"]}) for r in rows]
        return task_id, batch

    def _pump_claimed(self) -> bool:
        """Claim + answer one merged turn. Returns True if work was attempted."""
        if self._stop.is_set() or self.handler is None:
            return False
        from task_ledger import ledger_mode
        from steer_control import steer_mode
        ledger = self._get_ledger()
        steering = ledger is not None and ledger_mode() == "on" and steer_mode() != "off"
        if steering:
            recovered = self._book(self._recover_turn, ledger)
            if recovered:
                task_id, recovered_batch = recovered
                return self._steer_turn(recovered_batch, ledger, task_id=task_id)
        if self.server.dialogue_pending_count() == 0:
            return False
        # Coalesce: wait out the burst, but end the window on a quiet gap so a
        # single message is not held for the full merge_seconds.
        self._await_burst()
        if self._stop.is_set():
            raise DialogueStopped()
        batch = self.server.claim_dialogue_batch(merge_seconds=self.merge_seconds)
        if not batch:
            return False
        from task_workers import enabled, route_message, open_ledger, acknowledge
        if enabled():
            task_ledger = self.background_pool.ledger if self.background_pool else open_ledger()
            remaining = []
            for identity, request in batch:
                try:
                    handled = route_message(task_ledger, identity, request,
                                            route=self.task_route() if callable(self.task_route) else self.task_route,
                                            judge=self.task_judge)
                except Exception as exc:
                    self._safe_log("task_route_error", error_type=type(exc).__name__)
                    handled = None
                if handled is not None:
                    if self._complete([identity], handled["text"]):
                        acknowledge(task_ledger, handled)
                else:
                    remaining.append((identity, request))
            batch = remaining
            if not batch:
                return True
        ledger = self._record_inbound(batch)
        if steering and ledger is not None:
            return self._steer_turn(batch, ledger)
        identities = [identity for identity, _ in batch]
        texts = [str(request.get("text") or "").strip() for _, request in batch]
        merged = "\n\n".join(text for text in texts if text)
        if not merged:
            self.server.fail_dialogue(identities, "empty_text")
            return True
        with self._active_lock:
            self._active += 1
        try:
            attempt = 1
            while True:
                try:
                    reply = self._answer(merged, identities[0])
                except BaseException as exc:  # noqa: BLE001 - classified below
                    if type(exc).__name__ == "StopRequested":
                        # Neutral: StopRequested is "process is exiting", not a model
                        # failure. Leave the claim dispatched_unknown (honest unknown)
                        # and keep the lane alive unless we ourselves are stopping.
                        self._safe_log("dialogue_stop_requested", requests=len(identities))
                        if self._stop.is_set():
                            raise DialogueStopped() from None
                        return True
                    retryable = self._retryable(exc)
                    if not retryable or attempt >= self.retry_attempts or self._stop.is_set():
                        # Truthful code: a pre-dispatch refusal ran nothing, so the
                        # client may safely resend; "outcome unknown" made every
                        # 20 s session-lane collision look like a lost answer.
                        code = "chat_not_dispatched" if retryable else "chat_outcome_unknown"
                        self.server.fail_dialogue(identities, code)
                        self._safe_log(
                            "dialogue_failed",
                            error_type=type(exc).__name__,
                            requests=len(identities),
                            error=code,
                            attempts=attempt,
                        )
                        return True
                    self._safe_log(
                        "dialogue_retry",
                        error_type=type(exc).__name__,
                        attempt=attempt,
                        requests=len(identities),
                    )
                    self._stop.wait(self.retry_backoff_seconds * attempt)
                    attempt += 1
                    continue
                if self._complete(identities, reply):
                    self._safe_log(
                        "dialogue_completed",
                        requests=len(identities),
                        merged_chars=len(merged),
                        attempts=attempt,
                    )
                return True
        finally:
            with self._active_lock:
                self._active -= 1

    def _steer_turn(self, batch, ledger, task_id=None):
        import chat_launcher
        from steer_control import SteerController, build_task_prompt, steer_mode

        controller = SteerController(ledger, steer_mode(), lock=getattr(self.server, "dialogue_revision_lock", None))
        batch = list(batch)
        if task_id is None:
            first_id, first = batch[0]
            task_id = self._book(ledger.create_task, first_id, str(first.get("text") or ""))
            if task_id is not None:
                for identity, request in batch[1:]:
                    self._book(controller.on_correction, task_id, identity, str(request.get("text") or ""))
        with self._active_lock:
            self._active += 1
        try:
            def drain():
                if self._stop.is_set():
                    return
                while self.server.dialogue_pending_count():
                    extra = self.server.claim_dialogue_batch(merge_seconds=0)
                    if not extra:
                        break
                    from task_workers import enabled, route_message, open_ledger, acknowledge
                    if enabled():
                        task_ledger = self.background_pool.ledger if self.background_pool else open_ledger()
                        residual = []
                        for identity, request in extra:
                            handled = route_message(task_ledger, identity, request,
                                route=self.task_route() if callable(self.task_route) else self.task_route,
                                judge=self.task_judge)
                            if handled is not None:
                                if self._complete([identity], handled["text"]):
                                    acknowledge(task_ledger, handled)
                            else:
                                residual.append((identity, request))
                        extra = residual
                    batch.extend(extra)
                    self._record_inbound(extra)
                    if not self._ledger_disabled:
                        for identity, request in extra:
                            self._book(controller.on_correction, task_id, identity, str(request.get("text") or ""))

            retry = 0
            while True:
                with controller._lock:
                    drain()
                    ctx = None
                    if not self._ledger_disabled:
                        ctx = self._book(controller.begin, task_id, uuid.uuid4().hex, drain)
                    # Keep the in-memory messages on bookkeeping failure; never
                    # lose an accepted correction because its audit store broke.
                    merged = build_task_prompt([{"delta": str(r.get("text") or "")} for _, r in batch])
                    answer_ids = [identity for identity, _ in batch]
                    if ctx:
                        ctx.audit_error = self._ledger_failure
                        ctx.is_current = lambda: answer_ids == [i for i, _ in batch]
                if not merged:
                    self.server.fail_dialogue(answer_ids, "empty_text")
                    return True
                result, errors = [], []
                finished = threading.Event()

                def answer():
                    try:
                        with chat_launcher.steering_attempt(ctx):
                            result.append(self._answer(merged, ctx.attempt_id if ctx else answer_ids[-1]))
                    except BaseException as exc:
                        errors.append(exc)
                    finally:
                        finished.set()

                thread = threading.Thread(target=answer, name="dialogue-attempt", daemon=True)
                thread.start()
                while not finished.wait(self.poll_seconds):
                    # Failure to inspect the inbox never unwinds a live handler.
                    try:
                        with controller._lock:
                            drain()
                    except Exception as exc:
                        self._safe_log("steer_poll_error", error_type=type(exc).__name__)
                thread.join()
                if errors:
                    exc = errors[0]
                    if isinstance(exc, chat_launcher.AttemptAborted):
                        if ctx:
                            self._book(ledger.finish_attempt, ctx.attempt_id, "aborted", error="aborted_by_steer")
                        continue
                    if type(exc).__name__ == "StopRequested":
                        self._safe_log("dialogue_stop_requested", requests=len(batch))
                        return True
                    retryable = self._retryable(exc)
                    if ctx:
                        self._book(ledger.finish_attempt, ctx.attempt_id, "failed" if retryable else "unknown", error=type(exc).__name__)
                    retry += 1
                    if retryable and retry < self.retry_attempts and not self._stop.is_set():
                        if ctx and not self._ledger_disabled and ledger.get(task_id).state == "running":
                            self._book(ledger.transition, task_id, "queued", "not_dispatched")
                        self._stop.wait(self.retry_backoff_seconds * retry)
                        continue
                    if ctx and not self._ledger_disabled and ledger.get(task_id).state == "running":
                        self._book(ledger.transition, task_id, "failed", "attempt_failed")
                    self.server.fail_dialogue([i for i, _ in batch], "chat_not_dispatched" if retryable else "chat_outcome_unknown")
                    return True
                reply = result[0]
                if ctx:
                    self._book(ledger.finish_attempt, ctx.attempt_id, "completed", text=reply)
                if self._ledger_disabled or ctx is None:
                    # Audit failure must not fail the dialogue. An already-known
                    # correction is still honored without regenerating unknowns.
                    if answer_ids != [i for i, _ in batch]:
                        continue
                    if ctx:
                        try:
                            ctx.commit_history()
                        except Exception as exc:
                            self._safe_log("steer_history_error", error_type=type(exc).__name__)
                    self._complete([i for i, _ in batch], reply)
                    return True

                def send():
                    # Only the newest request receives the answer; older request
                    # handles receive a superseded receipt, never a duplicate answer.
                    identities = answer_ids if ctx.supplement else [i for i, _ in batch]
                    supersede = getattr(self.server, "supersede_dialogue", None)
                    if supersede is not None and len(identities) > 1:
                        supersede(identities[:-1], identities[-1])
                        identities = identities[-1:]
                    return self._complete(identities, reply)

                try:
                    delivered = controller.deliver(ctx, send)
                except Exception as exc:
                    self._safe_log("task_ledger_error", error_type=type(exc).__name__)
                    self._ledger_disabled = True
                    # No generation replay on a possibly committed delivery.
                    return True
                finally:
                    controller.contexts.pop(ctx.attempt_id, None)
                if delivered is False or ctx.supplement:
                    continue
                return True
        finally:
            with self._active_lock:
                self._active -= 1

    def _retryable(self, exc: BaseException) -> bool:
        try:
            return bool(self.is_retryable(exc))
        except Exception:  # noqa: BLE001 - a bad predicate must not re-raise the turn
            return False

    def _complete(self, identities: list[str], reply: str) -> bool:
        """Deliver the reply; a locked inbox is retried, never turned into a loss."""
        delay = 0.2
        for attempt in range(5):
            try:
                self.server.complete_dialogue(identities, reply)
                return True
            except BaseException as exc:  # noqa: BLE001
                if not is_lock_error(exc) or attempt == 4:
                    # The claim stays dispatched_unknown: an honest "we don't
                    # know", never a silent success.
                    self._safe_log(
                        "dialogue_delivery_failed",
                        error_type=type(exc).__name__,
                        requests=len(identities),
                    )
                    return False
                self._stop.wait(delay)
                delay = min(2.0, delay * 2)
        return False

    def _answer(self, merged: str, identity: str) -> str:
        if self.is_long_task is not None and self.long_task is not None:
            try:
                long = bool(self.is_long_task(merged))
            except Exception:  # noqa: BLE001 - a router bug must not change the answer path
                long = False
            if long and self.submit_task(merged, label=identity):
                return "收到，已经在后台开始做了，做完我把结果发给你。"
        handler = self.handler
        if handler is None:
            raise ValueError("no_handler")
        reply = handler(merged, identity)
        if not isinstance(reply, str) or not reply.strip():
            raise ValueError("empty_reply")
        return reply

    def _await_burst(self) -> None:
        """Block until the burst is quiet (or merge_seconds elapsed from first sight)."""
        started = self.clock()
        last_seen = self.clock()
        count = self.server.dialogue_pending_count()
        while not self._stop.is_set():
            now = self.clock()
            current = self.server.dialogue_pending_count()
            if current != count:
                count = current
                last_seen = now
            if now - last_seen >= self.quiet_seconds:
                break
            if now - started >= self.merge_seconds:
                break
            self._stop.wait(self.poll_seconds)

    # -- long-task lane ------------------------------------------------
    def submit_task(self, text: str, *, label: str) -> bool:
        """Start a long task on its own bounded lane; False when the lane is full."""
        if self.long_task is None or not self._task_slots.acquire(blocking=False):
            return False
        thread = threading.Thread(
            target=self._run_task, args=(text, label), name=f"dialogue-task-{label}", daemon=True
        )
        thread.start()
        with self._lifecycle:
            self._task_threads = [t for t in self._task_threads if t.is_alive()]
            self._task_threads.append(thread)
        return True

    def _run_task(self, text: str, label: str) -> None:
        try:
            result = self.long_task(text)  # type: ignore[misc] - guarded by submit_task
            ok = True
        except BaseException as exc:  # noqa: BLE001 - report, never re-raise into the pool
            if type(exc).__name__ == "StopRequested":
                return
            result = f"任务执行失败：{type(exc).__name__}"
            ok = False
        finally:
            self._task_slots.release()
        if self.task_report is not None:
            try:
                self.task_report(label, ok, result)
            except Exception as exc:  # noqa: BLE001
                self._safe_log("dialogue_task_report_error", error_type=type(exc).__name__)


def worker_from_env(server: Any, **kwargs: Any) -> ConversationWorker:
    """Build the worker with config caps: dialogue/think concurrency stays bounded."""
    import os

    def _number(name: str, default: float, low: float, high: float) -> float:
        raw = os.environ.get(name, "").strip()
        if not raw:
            return default
        try:
            value = float(raw)
        except ValueError:
            return default
        return value if low <= value <= high else default

    return ConversationWorker(
        server,
        merge_seconds=_number("JARVIS_DIALOGUE_MERGE_SECONDS", DEFAULT_MERGE_SECONDS, 0.0, 30.0),
        quiet_seconds=min(
            _number("JARVIS_DIALOGUE_QUIET_SECONDS", DEFAULT_QUIET_SECONDS, 0.0, 30.0),
            _number("JARVIS_DIALOGUE_MERGE_SECONDS", DEFAULT_MERGE_SECONDS, 0.0, 30.0),
        ),
        max_inflight=int(_number("JARVIS_DIALOGUE_MAX_INFLIGHT", DEFAULT_MAX_INFLIGHT, 1, 4)),
        task_workers=int(_number("JARVIS_DIALOGUE_TASK_WORKERS", DEFAULT_TASK_WORKERS, 1, 4)),
        retry_attempts=int(
            _number("JARVIS_DIALOGUE_RETRY_ATTEMPTS", DEFAULT_RETRY_ATTEMPTS, 1, 10)
        ),
        retry_backoff_seconds=_number(
            "JARVIS_DIALOGUE_RETRY_BACKOFF_SECONDS",
            DEFAULT_RETRY_BACKOFF_SECONDS,
            0.0,
            60.0,
        ),
        **kwargs,
    )


def self_evaluate() -> dict[str, object]:
    """Static description of the dialogue lane; reads no socket, clock or model."""
    return {
        "module": "conversation_worker",
        "owns": [
            "claim a burst of plain chat rows before any model work",
            "merge one source's burst into a single model turn",
            "bounded long-task lane plus task_report reply",
        ],
        "imports": ["stdlib only"],
        "not_verified": [
            "live lane under JARVIS_DIALOGUE_LANE",
            "real model latency",
            "duplicate-delivery behaviour under process failure",
        ],
    }
