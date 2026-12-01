"""Reviewing is pending acceptance, not a failure or success; fake stores only."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "packaging"))
sys.path.insert(0, str(ROOT / "src"))


def test_thinking_harvest_reports_review_pending_once_without_terminal_delivery():
    from k0_tasks_runtime import K0TaskService

    from jarvis.k0.tasks.self_dispatch import SelfDispatch

    row = {
        "job_id": "job-review",
        "kind": "workspace.write",
        "state": "REVIEWING",
        "result_json": json.dumps(
            {"summary": "private unapproved output", "material": "do not leak"}
        ),
        "origin_json": "{}",
        "release": "test",
        "error_code": None,
        "effect_applied": 1,
        "finished_ms": None,
    }
    journal = SimpleNamespace(
        jobs=lambda **kw: [row] if kw.get("state") == "REVIEWING" else [],
        cursor=lambda _: (0, ""),
        results_after=lambda **kw: [],
    )
    runner = SimpleNamespace(journal=journal)
    dispatch = SelfDispatch.__new__(SelfDispatch)
    dispatch.runner = runner
    service = K0TaskService(runner, session_id="test", dispatch=dispatch)
    entries = []
    store = SimpleNamespace(
        append=lambda category, payload, **kw: entries.append(
            {"payload": payload, "category": category}
        ),
        entries=lambda category, limit: [x for x in entries if x["category"] == category][-limit:],
    )
    assert service.deliver_only(store) == 0
    assert len(entries) == 1
    assert entries[0]["category"] == "k0_review_pending"
    note = entries[0]["payload"]["jobs"][0]
    assert note["state"] == "REVIEWING" and note["review_pending"] is True
    assert note["approved"] is False and note["execution_completed"] is True
    assert "已执行，审查中" in note["summary"] and "不要重发" in note["summary"]
    assert "private unapproved" not in json.dumps(note) and "material" not in note
    service.deliver_only(store)
    assert len(entries) == 1
    journal.jobs = lambda **kw: []
    # Restart with an old pending snapshot must explicitly clear it.
    restarted = K0TaskService(runner, session_id="restarted", dispatch=dispatch)
    restarted.deliver_only(store)
    assert entries[-1]["payload"] == {"jobs": []}
    import mind_governance as mg

    assert mg.k0_feedback(store) is None


def test_reviewing_is_neither_fault_nor_accepted_progress():
    import mind_governance as mg

    assert mg._fault_state("REVIEWING") is False
    assert mg._origin_of("k0_result", "k0", {"state": "REVIEWING"}) is None
    assert mg._is_progress_row("k0_result", {"state": "REVIEWING"}) is False
    assert mg._fault_state("FAILED") is True


def test_feedback_contains_pending_review_without_failure_or_output():
    import mind_governance as mg

    pending = {
        "job_id": "job-review",
        "kind": "workspace.write",
        "state": "REVIEWING",
        "summary": "已执行，审查中；不要重发",
    }
    store = SimpleNamespace(
        entries=lambda category, limit: (
            [{"payload": {"jobs": [pending]}}] if category == "k0_review_pending" else []
        )
    )
    feedback = mg.k0_feedback(store)
    assert feedback["reviewing"][0]["state"] == "REVIEWING"
    assert "不要重发" in feedback["reviewing"][0]["summary"]


def test_background_api_exposes_review_phase_only_for_valid_current_checkpoint(
    tmp_path, monkeypatch
):
    import task_workers as tw
    from task_ledger import TaskLedger
    from web_server import Handler

    ledger = TaskLedger(tmp_path / "tasks.db")
    tid = tw.submit(ledger, "msg", "review fixture", "web")
    ledger.start_attempt(tid, "attempt")
    task = ledger.get(tid)
    with ledger.transaction() as db:
        db.execute("UPDATE task_attempts SET state='completed' WHERE attempt_id='attempt'")
    ledger.event(
        tid,
        task.revision,
        "review_pending",
        {
            "attempt_id": "attempt",
            "result": {"attempt_id": "attempt", "revision": task.revision, "text": "private"},
        },
    )
    monkeypatch.setattr(tw, "open_ledger", lambda *a, **kw: ledger)
    replies = []
    handler = SimpleNamespace(
        path="/api/tasks/background?status=active",
        dev=SimpleNamespace(root=tmp_path),
        send=lambda code, data: replies.append((code, data)),
    )
    Handler.task_get(handler)
    assert replies[-1][0] == 200
    view = replies[-1][1]["tasks"][0]
    assert view["state"] == "running"
    assert view["phase"] == "reviewing" and view["status_label"] == "已执行，审查中"
    assert view["review_pending"] is True
    assert "private" not in json.dumps(view)
    replies.clear()
    handler.path = "/api/tasks/" + tid
    Handler.task_get(handler)
    assert replies[-1][1]["phase"] == "reviewing"
    assert replies[-1][1]["result"] is None
    handler.path = "/api/tasks/background?status=active"
    with ledger.transaction() as db:
        db.execute("UPDATE task_attempts SET state='unknown' WHERE attempt_id='attempt'")
    Handler.task_get(handler)
    assert replies[-1][1]["tasks"][0]["review_pending"] is False
