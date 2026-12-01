"""TaskPool backend for the K3.1 control plane.

One spine run maps to one durable `task-ledger.db` background task.  The task
ledger stays authoritative for execution; this adapter only creates, polls and
cancels it.  `identity=spine:<run_id>` plus the ledger's `inbound_messages`
unique key makes enqueue idempotent.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import task_workers

TASK_STATES = {
    "queued": "queued",
    "running": "running",
    "waiting_sir": "waiting_input",
    "done": "done",
    "failed": "failed",
    "cancelled": "cancelled",
    "superseded": "cancelled",
}


class TaskBackendError(RuntimeError):
    """The TaskPool backend could not create or read a task."""


@dataclass(frozen=True)
class BackendState:
    state: str
    summary: str = ""
    error: str | None = None
    session: str | None = None
    detail: Mapping[str, Any] | None = None


class TaskPoolBackend:
    name = "task"

    def __init__(self, ledger: Any = None, *, root: Any = None) -> None:
        self.root = root
        self.ledger = ledger or (
            task_workers.open_internal_ledger(root) if task_workers.split_mode() == "on"
            else task_workers.open_ledger(root))

    def enqueue(self, run: Mapping[str, Any], rule: Any, events: list[Mapping[str, Any]] | None = None) -> str:
        run_id = int(run["id"])
        text = self._text(run, rule, events or [])
        task_id = task_workers.submit_internal(
            self.root, "spine", f"spine:{run_id}", text,
            metadata={
                "spine_run": run_id,
                "spine_rule": getattr(rule, "name", ""),
                "spine_backend": "task",
            },
        )
        if not task_id:
            raise TaskBackendError("task_ledger returned no task id")
        return task_id

    def poll(self, task_id: str) -> BackendState:
        task = self.ledger.get(task_id)
        if task is None:
            raise TaskBackendError(f"task not found: {task_id}")
        state = TASK_STATES.get(str(task.state), "unknown")
        detail: dict[str, Any] = {
            "task_id": task_id,
            "revision": int(getattr(task, "revision", 0) or 0),
            "state": str(task.state),
        }
        result_json = getattr(task, "result_json", None)
        if result_json:
            try:
                stored = json.loads(result_json)
            except (ValueError, TypeError):
                stored = {}
            if isinstance(stored, dict) and isinstance(stored.get("question"), dict):
                detail["ask"] = stored["question"]
        return BackendState(
            state=state,
            summary=str(getattr(task, "title", "") or ""),
            error=str(getattr(task, "error", "") or "") or None,
            session=str(getattr(task, "agent_session", "") or "") or None,
            detail=detail,
        )

    def cancel(self, task_id: str) -> None:
        task_workers.cancel(self.ledger, task_id)

    @staticmethod
    def _text(run: Mapping[str, Any], rule: Any, events: list[Mapping[str, Any]]) -> str:
        parts = [
            str(getattr(rule, "prompt", "") or getattr(rule, "skill", "") or getattr(rule, "name", "") or "").strip()
        ]
        if not parts[0]:
            parts[0] = "处理这条事件"
        # Only validated routing words go into the prompt; event detail stays data.
        if events:
            happened = ", ".join(
                f"{event.get('source', '')} {event.get('type', '')} {event.get('subject', '')}".strip()
                for event in events
            )
            parts.append(f"发生了：{happened}")
        if run.get("answer_to"):
            parts.append("这是一轮对之前提问的回答；先读回答，再接着做。")
        return "\n\n".join(parts)

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "spine_task_backend",
        "domain": "feature_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
