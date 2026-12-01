"""Cross-ledger `why` for one K3.1 run.

Read-only.  It joins the spine (events/runs/receipts/cards) with the execution
ledger behind `backend_ref`; business text is reduced to summaries.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from jarvis.spine import Store

TASK_DB = "task-ledger.db"
K0_DB = "k0/journal/k0_tasks.sqlite3"
COMPANY_DB = "company.db"


class WhyError(RuntimeError):
    """The run or one of its ledgers cannot be read."""


def collect(
    store: Store,
    run_id: int,
    *,
    root: str | Path | None = None,
    task_ledger: Any = None,
    k0_db: str | Path | None = None,
    company_db: str | Path | None = None,
    delegation_root: str | Path | None = None,
) -> dict[str, Any]:
    run = store.view.get("runs", run_id)
    if run is None:
        raise WhyError(f"run not found: {run_id}")
    root_path = Path(root) if root is not None else None
    events = _events(store, run_id)
    receipts = [row for row in store.view.rows("receipts") if int(row["run_id"]) == run_id]
    cards = [row for row in store.view.rows("cards") if int(row.get("run_id") or -1) == run_id]
    result: dict[str, Any] = {
        "run": _public_run(run),
        "events": events,
        "receipts": [_public_receipt(row) for row in receipts],
        "cards": [_public_card(row) for row in cards],
        "backend": None,
    }
    ref = str(run.get("backend_ref") or "")
    backend = str(run.get("backend") or "")
    if not ref:
        return result
    if backend == "task":
        result["backend"] = _task(task_ledger, ref, root_path)
    elif backend == "k0":
        result["backend"] = _k0(k0_db or _path(root_path, K0_DB), ref)
    elif backend == "company":
        result["backend"] = _company(company_db or _path(root_path, COMPANY_DB), ref)
    elif backend == "delegation":
        root = Path(delegation_root) if delegation_root is not None else root_path
        result["backend"] = _delegation(root, ref)
    return result


def format_text(data: Mapping[str, Any]) -> str:
    run = data["run"]
    lines = [
        f"第 {run['id']} 轮 · {run['rule']} · {run['state']}",
        f"后端: {run['backend']} {run.get('backend_ref') or ''}",
        f"事件: {len(data['events'])} 条 · 回执: {len(data['receipts'])} 条 · 卡片: {len(data['cards'])} 张",
    ]
    for event in data["events"]:
        lines.append(
            f"  事件 #{event['id']} {event['source']} {event['type']} {event['subject']} "
            f"hops={event['hops']} {event['state']}"
        )
    for receipt in data["receipts"]:
        lines.append(f"  回执 #{receipt['id']} {receipt['outcome']} {receipt['summary']}")
    for card in data["cards"]:
        lines.append(f"  卡片 #{card['id']} {card['state']} {card['title']}")
    backend = data.get("backend")
    if backend:
        ref = backend.get("task_id") or backend.get("job_id") or backend.get("run_id") or ""
        state = backend.get("state") or backend.get("status") or ""
        lines.append(f"  执行: {state} {ref}".strip())
    return "\n".join(lines)


def _public_run(run: Mapping[str, Any]) -> dict[str, Any]:
    return {
        key: run.get(key)
        for key in (
            "id",
            "rule",
            "rule_version",
            "lane",
            "state",
            "backend",
            "backend_ref",
            "session",
            "attempts",
            "hops",
            "created_at",
            "started_at",
            "finished_at",
            "summary",
            "error",
        )
    }


def _public_receipt(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": row.get("id"),
        "attempt": row.get("attempt"),
        "outcome": row.get("outcome"),
        "summary": row.get("summary"),
        "error": row.get("error"),
        "usage": _load(row.get("usage_json")),
    }


def _public_card(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": row.get("id"),
        "kind": row.get("kind"),
        "title": row.get("title"),
        "state": row.get("state"),
        "answer_event": row.get("answer_event"),
    }


def _events(store: Store, run_id: int) -> list[dict[str, Any]]:
    ids = [
        int(row["event_id"])
        for row in store.view.rows("run_events")
        if int(row["run_id"]) == run_id
    ]
    result: list[dict[str, Any]] = []
    for event_id in ids:
        row = store.view.get("events", event_id)
        if row is None:
            continue
        result.append(
            {
                "id": row.get("id"),
                "source": row.get("source"),
                "type": row.get("type"),
                "subject": row.get("subject"),
                "hops": row.get("hops"),
                "state": row.get("state"),
            }
        )
    return result


def _path(root: Path | None, rel: str) -> Path:
    if root is None:
        raise WhyError("root is required for backend lookup")
    return root / rel


def _task(ledger: Any, task_id: str, root: Path | None) -> dict[str, Any]:
    if ledger is None:
        if root is None:
            raise WhyError("task ledger is required")
        from task_ledger import TaskLedger

        ledger = TaskLedger(root / TASK_DB, readonly=True)
    task = ledger.get(task_id)
    if task is None:
        raise WhyError(f"task not found: {task_id}")
    return {
        "task_id": task_id,
        "state": str(task.state),
        "revision": int(task.revision),
        "error": task.error,
        "agent_session": getattr(task, "agent_session", ""),
        "waiting_kind": getattr(task, "waiting_kind", ""),
    }


def _k0(path: str | Path, job_id: str) -> dict[str, Any]:
    db = sqlite3.connect(f"file:{Path(path)}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        row = db.execute("SELECT * FROM k0_jobs WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            raise WhyError(f"K0 job not found: {job_id}")
        events = [
            dict(item)
            for item in db.execute(
                "SELECT event,actor,payload_json,at_ms FROM k0_job_events WHERE job_id=? ORDER BY seq",
                (job_id,),
            )
        ]
        return {
            "job_id": job_id,
            "state": row["state"],
            "error": row["error_code"],
            "attempts": row["attempts"],
            "events": events,
        }
    finally:
        db.close()


def _company(path: str | Path, task_id: str) -> dict[str, Any]:
    db = sqlite3.connect(f"file:{Path(path)}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        row = db.execute("SELECT id,status,result_summary,cost_cny FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise WhyError(f"company task not found: {task_id}")
        steps = [
            dict(item)
            for item in db.execute(
                "SELECT role,status,cost_cny,output_summary FROM steps WHERE task_id=? ORDER BY started_at",
                (task_id,),
            )
        ]
        return {"task_id": task_id, "state": row["status"], "summary": row["result_summary"], "steps": steps}
    finally:
        db.close()


def _delegation(root: Path | None, run_id: str) -> dict[str, Any]:
    if root is None:
        raise WhyError("delegation root is required")
    path = root / run_id / "run.json"
    if not path.is_file():
        return {"run_id": run_id, "state": "running"}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {"run_id": run_id, "state": data.get("status"), "summary": data.get("summary")}


def _load(value: Any) -> Any:
    if not value:
        return None
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return None

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "spine_why",
        "domain": "tool_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
