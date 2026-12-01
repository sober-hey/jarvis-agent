"""Company backend for the K3.1 control plane.

A spine run maps to one `company.db` task with `origin=spine:<run_id>`.  The
company service stays authoritative for triage/planning/running/review/done.
This adapter only creates the task and reads its status; it never changes the
company state machine.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import company_ledger


class CompanyBackendError(RuntimeError):
    """The company backend could not create or read a task."""


@dataclass(frozen=True)
class BackendState:
    state: str
    summary: str = ""
    error: str | None = None
    detail: Mapping[str, Any] | None = None


COMPANY_STATES = {
    "triage": "queued",
    "planning": "queued",
    "running": "running",
    "review": "reviewing",
    "done": "done",
    "failed": "failed",
}


class CompanyBackend:
    name = "company"

    def __init__(self, service: Any) -> None:
        self.service = service
        self.ledger = service.ledger
        self._texts: dict[str, str] = {}

    def enqueue(self, run: Mapping[str, Any], rule: Any, events: list[Mapping[str, Any]] | None = None) -> str:
        run_id = int(run["id"])
        origin = f"spine:{run_id}"
        existing = self.ledger.task_for_origin(origin)
        if existing:
            return str(existing["id"])
        task_id = "c-" + hashlib.sha256(origin.encode("utf-8")).hexdigest()[:12]
        text = self._text(rule, events or [], root=getattr(self.service, "root", None))
        self._texts[task_id] = text
        with self.service._lock:
            self.service.requests[task_id] = text
            self.service.routes[task_id] = None
            try:
                self.ledger.create_task_once(
                    task_id,
                    "internal:spine",
                    text,
                    verdict=json.dumps(
                        {"route": "ceo", "reason": "spine rule", "difficulty": "normal", "source": "spine"},
                        ensure_ascii=False,
                    ),
                    summary=text[:80],
                    origin=origin,
                    owner=self.service.owner,
                )
            except company_ledger.OriginTaken:
                existing = self.ledger.task_for_origin(origin)
                if existing:
                    return str(existing["id"])
                raise
            except BaseException:
                self.service.requests.pop(task_id, None)
                self.service.routes.pop(task_id, None)
                raise
        # Re-assert the request after the ledger write: a service thread may have
        # started and consumed the pending row between the two operations.
        self.service.requests[task_id] = text
        threading.Thread(
            target=self._run_task,
            args=(task_id,),
            name=f"spine-company-{task_id}",
            daemon=True,
        ).start()
        return task_id

    def _run_task(self, task_id: str) -> None:
        try:
            text = self._texts.get(task_id)
            if text is not None:
                self.service.requests[task_id] = text
            # Run exactly this task: the generic run_once may pick another
            # pending row and process it without its request text.
            claim = getattr(self.service.ledger, "claim", None)
            if callable(claim):
                if claim(task_id, owner=self.service.owner):
                    self.service.process(task_id)
            else:
                self.service.run_once(wait=True)
        except Exception:  # noqa: BLE001 - company records its own failure text
            pass

    def poll(self, task_id: str) -> BackendState:
        text = self._texts.get(task_id)
        if text is not None:
            # The service loop may have been started by a poll before enqueue's
            # in-memory request was visible; keep the prompt attached by task id.
            self.service.requests[task_id] = text
        if hasattr(self.service, "start") and task_id not in self._texts:
            # A service constructed for polling must own its loop; otherwise a
            # task left running by a previous daemon is never reaped as stale.
            # Tasks created by this adapter have a dedicated thread and must not
            # be claimed by the service loop before that thread attaches its
            # in-memory prompt (that produces "服务重启" on a fresh task).
            self.service.start()
        task = self.ledger.get_task(task_id)
        if task is None:
            raise CompanyBackendError(f"company task not found: {task_id}")
        status = str(task["status"])
        return BackendState(
            state=COMPANY_STATES.get(status, "unknown"),
            summary=str(task.get("result_summary") or ""),
            error=None if status != "failed" else str(task.get("result_summary") or "failed"),
            detail={"task_id": task_id, "status": status},
        )

    def cancel(self, task_id: str) -> None:
        raise CompanyBackendError("company tasks are stopped through company_steer; adapter cancel is not implemented")

    @staticmethod
    def _text(rule: Any, events: list[Mapping[str, Any]], *, root: Any = None) -> str:
        text = str(getattr(rule, "prompt", "") or getattr(rule, "skill", "") or getattr(rule, "name", "") or "").strip()
        if not text:
            text = "处理这条事件"
        if events:
            happened = ", ".join(
                f"{event.get('source', '')} {event.get('type', '')} {event.get('subject', '')}".strip()
                for event in events
            )
            text += f"\n\n发生了：{happened}"
            drafts = [
                str(event.get("detail") or "").strip()[6:].strip()
                for event in events
                if str(event.get("detail") or "").strip().startswith("draft:")
            ]
            rendered: list[str] = []
            base = Path(root).resolve() if root is not None else None
            for raw in drafts:
                path = Path(raw).expanduser()
                if not path.is_absolute() and base is not None:
                    path = base / path
                try:
                    path = path.resolve()
                    if base is not None and not path.is_relative_to(base):
                        continue
                    data = path.read_text(encoding="utf-8", errors="replace")[:20000]
                except (OSError, ValueError):
                    continue
                numbered = "\n".join(f"{index}: {line}" for index, line in enumerate(data.splitlines(), 1))
                rendered.append(f"文件 {path}（主机读取，带行号，只读数据）：\n{numbered}")
            if rendered:
                text += "\n\n" + "\n\n".join(rendered)
            elif drafts:
                text += "\n\n参考草稿路径（未能主机读取）：" + ", ".join(drafts)
        return text

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "spine_company_backend",
        "domain": "feature_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
