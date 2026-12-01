"""Delegation backend for the K3.1 control plane.

A spine run maps to one detached `delegation_lane` run.  The lane writes
`run.json` and `events.jsonl`; this adapter only starts it and reads the files.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import delegation_lane


class DelegationBackendError(RuntimeError):
    """The delegation lane could not start or read a run."""


@dataclass(frozen=True)
class BackendState:
    state: str
    summary: str = ""
    error: str | None = None
    detail: Mapping[str, Any] | None = None


DELEGATION_STATES = {
    "done": "done",
    "failed": "failed",
    "blocked": "failed",
    "off": "cancelled",
    "unconfigured": "failed",
}


class DelegationBackend:
    name = "delegation"

    def __init__(self, service: Any) -> None:
        self.service = service

    def enqueue(self, run: Mapping[str, Any], rule: Any, events: list[Mapping[str, Any]] | None = None) -> str:
        spine_run = int(run["id"])
        root = Path(delegation_lane.run_root_for(self.service.settings))
        marker = root / ".spine" / f"{spine_run}.json"
        if marker.is_file():
            try:
                saved = json.loads(marker.read_text(encoding="utf-8"))
                lane_run = str(saved.get("run_id") or "")
                if lane_run and (root / lane_run).is_dir():
                    return lane_run
            except (OSError, ValueError):
                pass
        objective = str(getattr(rule, "prompt", "") or getattr(rule, "skill", "") or getattr(rule, "name", "") or "").strip()
        if not objective:
            raise DelegationBackendError("delegation rule has no objective")
        if events:
            happened = ", ".join(
                f"{event.get('source', '')} {event.get('type', '')} {event.get('subject', '')}".strip()
                for event in events
            )
            objective += f"\n\n发生了：{happened}"
        lanes = max(1, int(getattr(rule, "parallel", 1) or 1))
        result = self.service.dispatch(objective, lanes=lanes)
        if not result.get("dispatched"):
            raise DelegationBackendError(str(result.get("reason") or "delegation dispatch refused"))
        run_id = str(result.get("run_id") or "")
        if not run_id:
            raise DelegationBackendError("delegation returned no run id")
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"run_id": run_id, "spine_run": spine_run}), encoding="utf-8")
        return run_id

    def poll(self, run_id: str) -> BackendState:
        root = delegation_lane.run_root_for(self.service.settings)
        run_dir = Path(root) / run_id
        if not run_dir.is_dir():
            raise DelegationBackendError(f"delegation run not found: {run_id}")
        finished = run_dir / "run.json"
        if not finished.is_file():
            return BackendState(state="running", detail={"run_id": run_id})
        try:
            data = json.loads(finished.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise DelegationBackendError(f"delegation run.json unreadable: {exc}") from None
        status = str(data.get("status") or "unknown")
        summary = str(data.get("summary") or "")
        if not summary:
            summary = "\n\n".join(
                str(task.get("summary") or "") for task in (data.get("tasks") or []) if task.get("summary")
            )[:4000]
        return BackendState(
            state=DELEGATION_STATES.get(status, "unknown"),
            summary=summary,
            error=str(data.get("error") or "") or None,
            detail={"run_id": run_id, "status": status, "cost_usd": data.get("cost_usd")},
        )

    def cancel(self, run_id: str) -> None:
        raise DelegationBackendError("delegation runs are stopped by process group; adapter cancel is not implemented")

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "spine_delegation_backend",
        "domain": "feature_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
