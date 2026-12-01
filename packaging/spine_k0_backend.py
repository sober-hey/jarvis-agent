"""K0 backend for the K3.1 control plane.

A spine run maps to one K0 job.  The rule owns the fixed kind/params; an event
can never inject argv, cwd or access.  K0 remains the only system side-effect
channel.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from jarvis.k0.tasks.kinds import get_kind


class K0BackendError(RuntimeError):
    """The K0 backend could not create or read a job."""


@dataclass(frozen=True)
class BackendState:
    state: str
    summary: str = ""
    error: str | None = None
    detail: Mapping[str, Any] | None = None


K0_STATES = {
    "PENDING": "queued",
    "RUNNING": "running",
    "REVIEWING": "reviewing",
    "SUCCEEDED": "done",
    "FAILED": "failed",
    "CANCELED": "cancelled",
    "REJECTED": "failed",
    "UNKNOWN": "unknown",
}


class K0Backend:
    name = "k0"

    def __init__(self, runner: Any, *, autorun: bool = False) -> None:
        self.runner = runner
        self.autorun = autorun

    def enqueue(self, run: Mapping[str, Any], rule: Any, events: list[Mapping[str, Any]] | None = None) -> str:
        run_id = int(run["id"])
        spec = getattr(rule, "params", {}) or {}
        kind = str(spec.get("kind") or "sandbox.exec")
        params = spec.get("params") or {}
        if not isinstance(params, dict):
            raise K0BackendError("rule.params.params must be an object")
        get_kind(kind)  # reject an unregistered kind before touching the ledger
        job_id = f"spine-{run_id:04d}"
        view = self.runner.submit(
            {
                "job_id": job_id,
                "kind": kind,
                "params": params,
                "origin": {
                    "source": "spine",
                    "request_key": f"run:{run_id}",
                    "session_id": str(run.get("session") or ""),
                },
            }
        )
        returned = str(view.get("job_id") or "")
        if not returned:
            raise K0BackendError("K0 returned no job id")
        if self.autorun and hasattr(self.runner, "run"):
            thread = threading.Thread(
                target=self._run_one,
                args=(returned,),
                name=f"spine-k0-{returned}",
                daemon=True,
            )
            thread.start()
        return returned

    def _run_one(self, job_id: str) -> None:
        try:
            self.runner.run(job_id, actor="spine")
        except Exception:  # noqa: BLE001 - the journal records the failure; runtime polls it
            pass

    def poll(self, job_id: str) -> BackendState:
        row = self.runner.journal.get(job_id)
        if row is None:
            raise K0BackendError(f"K0 job not found: {job_id}")
        view = self.runner.view(row)
        state = K0_STATES.get(str(row["state"]), "unknown")
        return BackendState(
            state=state,
            summary=str(view.get("summary") or ""),
            error=str(view.get("error_code") or "") or None,
            detail={
                "job_id": job_id,
                "state": str(row["state"]),
                "kind": str(row.get("kind") or ""),
                "attempts": int(row.get("attempts") or 0),
            },
        )

    def cancel(self, job_id: str, *, reason: str = "spine cancel", actor: str = "spine") -> None:
        self.runner.cancel(job_id, reason=reason, actor=actor)

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "spine_k0_backend",
        "domain": "feature_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
