"""P1 dialogue steering. Independent implementation of the supplied specification.

The ledger's per-path RLock serializes revision acceptance, dispatch and final
publication. No intent classifier, task pool, egress or K0 actions live here.
"""
from __future__ import annotations

import os
import threading
from contextlib import contextmanager

import chat_launcher


def steer_mode():
    value = os.environ.get("JARVIS_STEER_MODE", "cancel_before_dispatch").strip().lower()
    return value if value in {"off", "cancel_before_dispatch", "abort_inflight"} else "cancel_before_dispatch"


def build_task_prompt(revisions):
    texts = [r["delta"].strip() for r in revisions if r["delta"].strip()]
    if len(texts) < 2:
        return texts[0] if texts else ""
    earlier = "\n".join(f"{i}. {text}" for i, text in enumerate(texts[:-1], 1))
    return ("同一轮里 Sir 先后说的（按时间顺序，仅作为上下文）：\n" + earlier
            + "\n\n最新一条是主指令；发生冲突时以最后一句为准，不执行被更正的旧要求。\n"
            + "Sir 最新指令：\n" + texts[-1])


class SteerController:
    def __init__(self, ledger, mode="cancel_before_dispatch", abort=None, lock=None):
        self.ledger = ledger
        self.mode = mode
        self._lock = lock or ledger.lock
        self.abort = abort or chat_launcher.abort_attempt
        self.contexts = {}

    def on_correction(self, task_id, msg_id, text):
        with self._lock:
            task = self.ledger.get(task_id)
            if task.state in {"done", "failed", "cancelled", "superseded"}:
                child = self.ledger.create_task(msg_id, text, parent_task_id=task_id)
                self.ledger.event(child, 1, "missed_correction", {"parent_task_id": task_id})
                return "new_task"
            live = self.ledger.live_attempt(task_id)
            rev = self.ledger.bump_revision(task_id, msg_id, text)
            if live is None:
                return "queued"
            ctx = self.contexts.get(live.attempt_id)
            if ctx is not None and not ctx.dispatched:
                self.ledger.finish_attempt(live.attempt_id, "aborted", error="cancel_before_dispatch")
                return "aborted"
            if ctx is not None and ctx.fragment_emitted:
                ctx.supplement = True
                self.ledger.event(task_id, rev, "degraded_to_supplement", {"attempt_id": live.attempt_id})
                return "supplement"
            if self.mode != "abort_inflight":
                return "queued"
            self.ledger.event(task_id, rev, "abort_requested", {"attempt_id": live.attempt_id})
            outcome = self.abort(live.attempt_id)
            if outcome == "fragment_emitted":
                if ctx:
                    ctx.supplement = True
                self.ledger.event(task_id, rev, "degraded_to_supplement", {"attempt_id": live.attempt_id})
                return "supplement"
            if outcome == "not_live":
                # Natural completion owns its outcome; final revision check still applies.
                return "queued"
            self.ledger.finish_attempt(live.attempt_id, "aborted", error="aborted_by_steer")
            return "aborted"

    def begin(self, task_id, attempt_id, drain=lambda: None):
        with self._lock:
            drain()
            rev = self.ledger.start_attempt(task_id, attempt_id)
            ctx = AttemptContext(self, task_id, attempt_id, rev, drain)
            self.contexts[attempt_id] = ctx
            return ctx

    def deliver(self, ctx, send):
        with self._lock:
            ctx.drain()
            try:
                allowed, reason = self.ledger.can_deliver(ctx.task_id, ctx.attempt_id)
            except Exception as exc:
                # Fail closed: "cannot verify the revision" is not "the revision is
                # current". Publishing here could send an answer Sir already corrected.
                ctx.audit_error(exc)
                allowed, reason = False, "ledger_unavailable"
            if ctx.fragment_emitted and not allowed:
                ctx.supplement = True
            if not allowed and not ctx.supplement:
                self._audit(ctx, self.ledger.event, ctx.task_id, ctx.revision, reason,
                            {"attempt_id": ctx.attempt_id})
                return False
            ctx.commit_history()
            if not send():
                return None  # publication failure is never an excuse to regenerate
            if not ctx.supplement:
                try:
                    task = self.ledger.get(ctx.task_id)
                    if task.state == "running":
                        self.ledger.transition(ctx.task_id, "done", "delivered")
                except Exception as exc:
                    ctx.audit_error(exc)
            self._audit(ctx, self.ledger.event, ctx.task_id, ctx.revision, "delivered")
            return True

    @staticmethod
    def _audit(ctx, operation, *args):
        try:
            operation(*args)
        except Exception as exc:
            ctx.audit_error(exc)

    def recover_queued(self):
        return self.ledger.recoverable()


class AttemptContext:
    def __init__(self, controller, task_id, attempt_id, revision, drain):
        self.controller = controller
        self.task_id, self.attempt_id, self.revision = task_id, attempt_id, revision
        self.drain = drain
        self.dispatched = False
        self.supplement = False
        self.fragment_emitted = False
        self.history = None
        self.audit_error = lambda exc: None
        # Unknown is NOT current: the fail-closed default for an unverifiable revision.
        self.is_current = lambda: False

    @contextmanager
    def dispatch_guard(self):
        with self.controller._lock:
            self.drain()
            try:
                current = self.controller.ledger.get(self.task_id).revision == self.revision
            except Exception as exc:
                # Fail closed before dispatch: an unverifiable revision must not run.
                self.audit_error(exc)
                raise chat_launcher.AttemptAborted("dispatch_unverified") from None
            if not current:
                raise chat_launcher.AttemptAborted("cancel_before_dispatch")
            self.dispatched = True
            yield

    def commit_history(self):
        if self.history is not None:
            root, session = self.history
            chat_launcher.commit_steered_history(root, self.attempt_id, session)


def self_evaluate():
    return {"module": "steer_control", "owns": ["revision decision lock", "delivery fence"],
            "not_verified": ["production steering", "multi-process ownership"]}
