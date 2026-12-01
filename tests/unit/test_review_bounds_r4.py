"""Medium2: real journal + thought consumer, fake clock, no model/network."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "packaging")]
from k0_tasks_runtime import K0TaskService  # noqa: E402 - import after sys.path setup for the kernel
from mind_governance import k0_feedback  # noqa: E402 - import after sys.path setup for the kernel

from jarvis.k0.tasks import journal as journal_module  # noqa: E402 - import after sys.path setup for the kernel
from jarvis.k0.tasks.journal import Journal  # noqa: E402 - import after sys.path setup for the kernel


class Store:
    def __init__(self):
        self.rows = []

    def append(self, category, payload, **kw):
        self.rows.append({"category": category, "payload": payload})

    def entries(self, category, limit):
        return [row for row in self.rows if row["category"] == category][-limit:]

    def snapshot(self):
        return self.entries("k0_review_pending", 1)[-1]["payload"]


@pytest.fixture
def env(tmp_path):
    clock = [1000000]
    journal = Journal(tmp_path / "tasks.sqlite3", clock=lambda: clock[0])
    store = Store()
    service = K0TaskService(SimpleNamespace(journal=journal), session_id="bounds")
    return journal, clock, store, service


def seed(env, job_id, *, state="UNKNOWN", code="review_deadline_exceeded", effect=1):
    journal, clock, store, service = env
    request = {"job_id": job_id, "kind": "workspace.write", "params": {"path": job_id}}
    journal.register(
        job_id=job_id,
        kind="workspace.write",
        request_digest=job_id,
        request=request,
        release="test",
        network=False,
        timeout_s=1,
        max_output_bytes=100,
        origin={},
    )
    assert journal.transition(
        job_id,
        state,
        expect=("PENDING",),
        error_code=code,
        finished_ms=clock[0],
        effect_applied=effect,
        result_json=json.dumps({"material": "UNAPPROVED-SECRET"}),
    )
    return request


def test_snapshot_caps_combined_rows_and_exposes_overflow_to_thought(env):
    journal, clock, store, service = env
    for i in range(56):
        seed(env, f"bound-{i:03}", state="REVIEWING" if i % 2 else "UNKNOWN")
    service._report_reviewing(store)
    snapshot = store.snapshot()
    assert len(snapshot["jobs"]) == 50, "snapshot must cap combined pending/unresolved rows"
    assert snapshot["overflow_count"] == 6
    assert snapshot["overflow_summary"] == "另有6条已执行审查中或未决任务；不要重复执行。"
    feedback = k0_feedback(store)
    assert feedback["review_overflow"] == {
        "count": 6,
        "summary": snapshot["overflow_summary"],
        "do_not_replay": True,
    }
    assert len(feedback["reviewing"]) + len(feedback["review_unresolved"]) == 50
    assert "UNAPPROVED-SECRET" not in json.dumps([snapshot, feedback])
    service._report_reviewing(store)
    K0TaskService(SimpleNamespace(journal=journal), session_id="restart")._report_reviewing(store)
    assert len(store.rows) == 1, "unchanged bounded snapshot must not be appended again"
    # Removing an undisplayed row changes only overflow: consumers still need an update.
    hidden = next(
        row["job_id"]
        for row in journal.jobs(state="UNKNOWN", limit=100)
        if row["job_id"] not in {job["job_id"] for job in snapshot["jobs"]}
    )
    journal.resolve_review(hidden, actor="sir", reason="confirmed effect", apply=True)
    service._report_reviewing(store)
    assert store.snapshot()["overflow_count"] == 5
    assert len(store.rows) == 2


def replay(journal, request):
    incoming = dict(request, job_id="new-" + request["job_id"], origin={"turn_id": "next"})
    return journal.replay(
        job_id=incoming["job_id"],
        kind=incoming["kind"],
        request_digest=incoming["job_id"],
        request=incoming,
    )


@pytest.mark.parametrize(
    "code",
    ["review_worker_errors_exhausted", "review_deadline_exceeded", "review_journal_unavailable"],
)
def test_all_unresolved_errors_share_window_snapshot_and_replay(env, code):
    journal, clock, store, service = env
    request = seed(env, "window", code=code)
    service._report_reviewing(store)
    assert store.snapshot()["jobs"][0]["review_unresolved"]
    assert replay(journal, request)["job_id"] == "window"
    clock[0] += journal_module.UNRESOLVED_REVIEW_DEDUP_WINDOW_MS - 1
    assert replay(journal, request)["job_id"] == "window"
    service._report_reviewing(store)
    assert len(store.rows) == 1
    clock[0] += 1
    assert replay(journal, request) is None
    # Restart must compare to persisted status, not forget stale UNKNOWN rows.
    K0TaskService(SimpleNamespace(journal=journal), session_id="expired")._report_reviewing(store)
    assert store.snapshot() == {"jobs": []}
    assert k0_feedback(store) is None


@pytest.mark.parametrize(
    "control", ["resolved", "expired", "no_effect", "unrelated", "null_finish"]
)
def test_snapshot_and_replay_exclude_identical_controls(env, control):
    journal, clock, store, service = env
    request = seed(env, "control")
    service._report_reviewing(store)
    if control == "resolved":
        # Neither a non-Sir event nor a dry run releases replay protection.
        journal.event("control", "redteam.review_resolved", actor="worker", payload={})
        journal.resolve_review("control", actor="sir", reason="dry run", apply=False)
        assert replay(journal, request)["job_id"] == "control"
        service._report_reviewing(store)
        assert len(store.rows) == 1
        journal.resolve_review("control", actor="sir", reason="effect confirmed", apply=True)
    elif control in ("expired", "null_finish"):
        if control == "null_finish":
            journal.transition("control", "UNKNOWN", expect=("UNKNOWN",), finished_ms=None)
        clock[0] += journal_module.UNRESOLVED_REVIEW_DEDUP_WINDOW_MS
    elif control == "no_effect":
        journal.transition("control", "UNKNOWN", expect=("UNKNOWN",), effect_applied=0)
    else:
        journal.transition(
            "control", "UNKNOWN", expect=("UNKNOWN",), error_code="execution_unknown"
        )
    assert replay(journal, request) is None
    service._report_reviewing(store)
    assert store.snapshot() == {"jobs": []}
    assert k0_feedback(store) is None
    assert journal.get("control")["state"] == "UNKNOWN"


def test_reviewing_never_expires_and_overflow_survives_consumer_without_rows(env):
    journal, clock, store, service = env
    request = seed(env, "reviewing", state="REVIEWING")
    clock[0] += journal_module.UNRESOLVED_REVIEW_DEDUP_WINDOW_MS * 2
    assert replay(journal, request)["job_id"] == "reviewing"
    service._report_reviewing(store)
    assert store.snapshot()["jobs"][0]["state"] == "REVIEWING"
    store.append(
        "k0_review_pending", {"jobs": [], "overflow_count": 7, "overflow_summary": "另有7条"}
    )
    assert k0_feedback(store)["review_overflow"]["count"] == 7


def _negative_no_journal_enabled():
    import os

    return os.environ.get("JARVIS_TEST_NEGATIVE_NO_JOURNAL") == "1"


def test_failclosed_history_outage_unknown_replays_without_reexecution(tmp_path, monkeypatch):
    from jarvis.k0.tasks import runner as runner_module
    from jarvis.k0.tasks.runner import TaskRunner

    monkeypatch.setenv("JARVIS_REDTEAM_MODE", "off")
    monkeypatch.setattr(runner_module.time, "sleep", lambda _: None)
    if _negative_no_journal_enabled():
        monkeypatch.setattr(
            journal_module,
            "UNRESOLVED_REVIEW_ERRORS",
            ("review_worker_errors_exhausted", "review_deadline_exceeded"),
        )
    runner = TaskRunner(tmp_path, redteam=SimpleNamespace(mode="on"))
    request = {
        "job_id": "history-outage",
        "kind": "workspace.write",
        "params": {"path": "out.txt", "content": "executed once"},
    }
    first = runner.submit(request)
    assert runner.journal.transition(
        first["job_id"],
        "REVIEWING",
        expect=("PENDING",),
        event="redteam.review_queued",
        payload={"mode": "on"},
        effect_applied=1,
        result_json=json.dumps({"summary": "UNAPPROVED-SECRET"}),
    )
    row = runner.journal.get(first["job_id"])
    reads = []

    def unavailable(job_id):
        reads.append(job_id)
        raise RuntimeError("injected history outage")

    monkeypatch.setattr(runner.journal, "events", unavailable)
    runner._redteam_jobs.add(row["job_id"])
    runner._redteam_inflight += 1
    runner._review_checkpoint(row, runner.redteam, "bounds-integration")
    assert runner.wait_redteam(0)
    final = runner.journal.get(row["job_id"])
    assert final["state"] == "UNKNOWN" and final["effect_applied"] == 1
    assert final["error_code"] == "review_journal_unavailable" and len(reads) >= 3
    for suffix in ("history-second", "history-third"):
        repeated = runner.submit(dict(request, job_id=suffix, origin={"turn_id": suffix}))
        assert repeated["job_id"] == row["job_id"], (
            "failclosed UNKNOWN must not become a new execution"
        )
        assert repeated["review_unresolved"] and repeated["do_not_replay"]
        assert "UNAPPROVED-SECRET" not in json.dumps(repeated)
        assert runner.run_pending(limit=10) == []
    assert len(runner.journal.jobs(limit=100)) == 1
    store = Store()
    K0TaskService(runner, session_id="failclosed")._report_reviewing(store)
    assert k0_feedback(store)["review_unresolved"][0]["job_id"] == row["job_id"]


def test_snapshot_filters_before_limit_and_counts_beyond_old_10000_cutoff(env):
    journal, clock, store, service = env
    request = seed(env, "old-relevant")
    # Real schema, one transaction: many newer unrelated rows must not hide it.
    connection = journal._connect()
    try:
        connection.execute("BEGIN")
        columns = [row[1] for row in connection.execute("PRAGMA table_info(k0_jobs)")]
        original = journal.get("old-relevant")
        rows = []
        for i in range(10003):
            row = dict(
                original,
                job_id=f"noise-{i:05}",
                created_ms=clock[0] + 1,
                error_code="execution_unknown",
            )
            rows.append(tuple(row[column] for column in columns))
        connection.executemany(
            "INSERT INTO k0_jobs VALUES (" + ",".join("?" for _ in columns) + ")", rows
        )
        connection.commit()
    finally:
        connection.close()
    service._report_reviewing(store)
    assert [row["job_id"] for row in store.snapshot()["jobs"]] == ["old-relevant"]
    assert replay(journal, request)["job_id"] == "old-relevant"
    connection = journal._connect()
    try:
        connection.execute("UPDATE k0_jobs SET error_code='review_deadline_exceeded'")
        connection.commit()
    finally:
        connection.close()
    service._report_reviewing(store)
    assert len(store.snapshot()["jobs"]) == 50
    assert store.snapshot()["overflow_count"] == 9954
    assert k0_feedback(store)["review_overflow"]["count"] == 9954
