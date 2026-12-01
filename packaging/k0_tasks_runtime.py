"""Thinking-loop side of self-initiated K0 tasks.

``jarvis.k0.tasks.self_dispatch`` knows how to queue, run and read back a job
that JARVIS started itself; this module is the seam that connects it to the
mind. It exists in ``packaging/`` because the thinking loop lives here and must
keep working when the K0 core is absent (``JARVIS_K0_MODE=off``).

Two directions:

* ``thought_request`` -- called from a thinking round with a ``k0_requests``
  entry. It refuses entries without provenance (the ledger keeps the refusal),
  queues the rest, and returns a small dict the loop can echo back into its own
  event log.
* ``harvest`` -- called once per round before the context is built: it runs at
  most ``max_jobs`` queued jobs and writes every unseen finished result into the
  mind's event log, so the next context window contains it.

Nothing here decides policy: isolation, limits, cancellation and shadow
placement all live in the K0 runner and its handlers.
"""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Mapping
from typing import Any

from jarvis.k0.tasks.contract import receipt as contract_receipt
from jarvis.k0.tasks.errors import TaskRejected

REQUEST_CATEGORY = "k0_request"
RESULT_EVENT = "k0_result"
REFUSED_EVENT = "k0_refused"


def _platform_sandbox() -> Any:
    """Pick the OS backend without teaching the core kernel product paths."""

    if sys.platform != "darwin":
        return None
    from seatbelt_sandbox import SeatbeltBackend

    backend = SeatbeltBackend()
    return backend if backend.available() else None


class K0TaskService:
    """Queue, run and report self-initiated K0 jobs for one thinking loop."""

    def __init__(self, runner: Any, *, session_id: str, dispatch: Any = None) -> None:
        from jarvis.k0.tasks.self_dispatch import SelfDispatch

        self.runner = runner
        self.session_id = str(session_id)
        self.dispatch = dispatch if dispatch is not None else SelfDispatch(runner)
        self._reported_reviews: dict[str, Any] | None = None

    # -- construction ---------------------------------------------------
    @classmethod
    def from_env(cls, *, session_id: str, runner: Any = None) -> K0TaskService | None:
        """Build from the environment; ``None`` when K0 is off or unwired.

        The thinking loop must never fail to start because K0 is unavailable:
        an absent mode flag, an absent root or an import error all mean "no
        self-initiated tasks this run".
        """

        if runner is None:
            try:
                from jarvis.k0.tasks.runner import TaskRunner

                runner = TaskRunner.from_env(sandbox=_platform_sandbox())
            except Exception:  # noqa: BLE001 - optional subsystem
                return None
        if runner is None:
            return None
        try:
            return cls(runner, session_id=session_id)
        except Exception:  # noqa: BLE001 - optional subsystem
            return None

    # -- thinking loop -> K0 -------------------------------------------
    def thought_request(
        self,
        *,
        kind: str,
        params: Mapping[str, Any] | None = None,
        trace: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Queue one intent produced by a thinking round.

        The return value is deliberately small and JSON-safe: the loop stores it
        as an event so its own next context says what happened to the intent.
        Refusals are recorded in ``k0_self_inits`` by ``SelfDispatch.propose``
        before the exception reaches this method.
        """

        try:
            view = self.dispatch.propose(kind=kind, params=params, trace=trace)
        except TaskRejected as exc:
            return {
                "type": REFUSED_EVENT,
                "kind": "internal_task" if kind == "root.exec" else str(kind),
                "state": "refused",
                "error_code": exc.code,
                # Long enough for the contract clause appended by the handlers;
                # the structured fields below are the authoritative copy anyway.
                "detail": (exc.detail or "")[:400],
                **({} if kind == "root.exec" else contract_receipt(kind)),
                "turn_id": str(trace.get("turn_id", "")),
                "round_index": trace.get("round_index"),
                "intent_seq": trace.get("intent_seq"),
            }
        has_job_id = isinstance(view.get("job_id"), str) and bool(view["job_id"].strip())
        if view.get("state") == "awaiting_approval" and not has_job_id:
            return {
                **dict(view),
                "type": "k0_awaiting_approval",
                "decision": "awaiting_approval",
                "kind": str(kind),
                "detail": "等待审批，不要重发；可凭审批编号跟踪。",
                "turn_id": str(trace.get("turn_id", "")),
                "round_index": trace.get("round_index"),
                "intent_seq": trace.get("intent_seq"),
            }
        if view.get("state") == "held" and not has_job_id:
            return {
                "type": REFUSED_EVENT,
                "kind": "internal_task" if kind == "root.exec" else str(kind),
                "state": "held",
                "decision": "held",
                "error_code": str(view.get("error_code") or "submission_held"),
                "detail": str(view.get("reason") or "任务被自审拦截；重发无效")[:400],
                "retryable": False,
                "approval_id": view.get("approval_id"),
                "review_id": view.get("review_id"),
                **({} if kind == "root.exec" else contract_receipt(kind)),
                "turn_id": str(trace.get("turn_id", "")),
                "round_index": trace.get("round_index"),
                "intent_seq": trace.get("intent_seq"),
            }
        if not view.get("job_id"):
            return {
                "type": REFUSED_EVENT,
                "kind": "internal_task" if kind == "root.exec" else str(kind),
                "state": "deferred",
                "decision": "deferred",
                "error_code": str(view.get("error_code") or "task_not_created"),
                "detail": str(view.get("detail") or view.get("reason") or "任务未创建；缺少真实 job_id")[:400],
                "job_id": None,
                "approval_id": view.get("approval_id"),
                "review_id": view.get("review_id"),
                **({} if kind == "root.exec" else contract_receipt(kind)),
                "turn_id": str(trace.get("turn_id", "")),
                "round_index": trace.get("round_index"),
                "intent_seq": trace.get("intent_seq"),
            }
        return {
            "type": "k0_submitted",
            "kind": str(kind),
            "job_id": view.get("job_id"),
            "state": view.get("state"),
            "approval_id": view.get("approval_id"),
            "review_id": view.get("review_id"),
            "decision": view.get("decision"),
            "risk": view.get("risk"),
            "release": view.get("release"),
            "turn_id": str(trace.get("turn_id", "")),
            "round_index": trace.get("round_index"),
            "intent_seq": trace.get("intent_seq"),
        }

    # -- K0 -> thinking loop -------------------------------------------
    def harvest(self, store: Any, *, max_jobs: int = 1, max_results: int = 20) -> dict[str, int]:
        """Run queued jobs and write unseen results into the mind's log.

        ``max_jobs`` defaults to 1 so a slow command delays one round rather
        than a whole stretch of thinking. Failures are the caller's to log: the
        loop wraps this so a broken K0 never stops cognition.
        """

        self._inspect_reviews("harvest_reviews")
        ran: list[Mapping[str, Any]] = []
        if max_jobs > 0:
            ran = self.dispatch.run(limit=int(max_jobs))

        self._inspect_reviews("harvest_outcomes")

        def sink(note: Mapping[str, Any]) -> None:
            store.append(RESULT_EVENT, dict(note), source="k0")

        self._inspect_reviews("report_reviewing", store)
        delivered = self.dispatch.deliver(sink, limit=int(max_results))
        return {"ran": len(ran), "delivered": int(delivered)}

    def deliver_only(self, store: Any, *, max_results: int = 20) -> int:
        """Write back finished jobs without running new ones."""

        self._inspect_reviews("harvest_reviews")

        self._inspect_reviews("harvest_outcomes")

        def sink(note: Mapping[str, Any]) -> None:
            store.append(RESULT_EVENT, dict(note), source="k0")

        self._inspect_reviews("report_reviewing", store)
        return int(self.dispatch.deliver(sink, limit=int(max_results)))

    def _inspect_reviews(self, stage: str, store: Any = None) -> None:
        """Best-effort inspection must not starve unrelated completed results."""
        try:
            if stage in {"harvest_reviews", "harvest_outcomes"}:
                harvest = getattr(self.runner, stage, None)
                if callable(harvest):
                    harvest()
            else:
                self._report_reviewing(store)
        except Exception:
            # Keep the traceback outside the result/status sink: that sink may
            # itself be the failing dependency. Never suppress delivery failures.
            logging.getLogger(__name__).warning(
                "K0 review inspection failed: %s; continuing result delivery", stage,
                exc_info=True,
            )

    def _report_reviewing(self, store: Any) -> None:
        """Status only, never deliver unreviewed output or move the result cursor."""
        journal = getattr(self.runner, "journal", None)
        if journal is None or not callable(getattr(journal, "jobs", None)):
            return
        from jarvis.k0.tasks.journal import review_unresolved

        if callable(getattr(journal, "review_snapshot", None)):
            rows, overflow = journal.review_snapshot(limit=50)
        else:
            # Legacy lightweight journal adapters expose REVIEWING only. UNKNOWN
            # needs the real journal's clock and trusted resolution-event filter.
            rows = journal.jobs(state="REVIEWING", limit=51)
            overflow = max(0, len(rows) - 50)
            rows = rows[:50]
        snapshot: dict[str, Any] = {"jobs": [{
            "job_id": row["job_id"], "kind": row["kind"], "state": row["state"],
            "execution_completed": True, "review_pending": row["state"] == "REVIEWING",
            "review_unresolved": review_unresolved(row), "do_not_replay": True, "approved": False,
            "summary": ("已执行、审查未决，需要 Sir 确认" if review_unresolved(row) else
                        "已执行，审查中；不要重发，审查通过前不采纳结果。"),
        } for row in rows]}
        if overflow:
            snapshot.update(overflow_count=overflow,
                            overflow_summary=f"另有{overflow}条已执行审查中或未决任务；不要重复执行。")
        if self._reported_reviews is None:
            previous = store.entries("k0_review_pending", 1) if callable(getattr(store, "entries", None)) else []
            self._reported_reviews = previous[-1].get("payload", {}) if previous else {"jobs": []}
        if snapshot != self._reported_reviews:
            # One current snapshot also clears a finished review from the mind context.
            store.append("k0_review_pending", snapshot, source="k0")
            self._reported_reviews = snapshot


def service_session_id(store: Any) -> str:
    """Stable label for one process's thinking session.

    K0 provenance needs a session id and the mind store has no notion of one, so
    it is derived from the data root plus the pid: traces stay attributable to a
    single run without inventing an identifier that outlives it.
    """

    root = getattr(store, "root", None)
    label = os.path.basename(str(root)) if root is not None else "unknown"
    return f"mind:{label}:{os.getpid()}"


def self_evaluate() -> dict[str, object]:
    """Report the seam's static wiring; never runs a K0 task or touches policy.

    This is an integration-registry admission/self-audit hook, not runtime
    acceptance and not proof that results were delivered.
    """

    return {
        "module": "k0_tasks_runtime",
        "domain": "thinking-loop <-> self-initiated K0 task seam",
        "current_version": (
            "K0TaskService.from_env builds a per-session service when a K0 runner is "
            "available; thought_request queues intents and harvest/deliver_only append "
            "unseen finished results into the mind event log as k0_result"
        ),
        "known_limitations": [
            "Only active when a K0 runner exists (JARVIS_K0_MODE); off or absent yields no self-initiated tasks.",
            "Enforces no isolation, limits or cancellation itself; those live in the K0 runner and handlers.",
            "Static wiring report only; not proof of runtime delivery.",
        ],
    }


__all__ = ["K0TaskService", "REFUSED_EVENT", "REQUEST_CATEGORY", "RESULT_EVENT", "service_session_id"]
