"""M3/M4: real K1 planned ledger, fake I/O only, no model calls."""

import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "packaging")]
from jarvis.k0.tasks import journal as journal_module  # noqa: E402 - import after sys.path setup for the kernel
from jarvis.k0.tasks.handlers.web_fetch import FetchResult  # noqa: E402 - import after sys.path setup for the kernel
from jarvis.k0.tasks.journal import Journal  # noqa: E402 - import after sys.path setup for the kernel
from jarvis.k0.tasks.runner import TaskRunner  # noqa: E402 - import after sys.path setup for the kernel
from jarvis.k1_approval_outbox import ApprovalStore, K1ApprovalGate  # noqa: E402 - import after sys.path setup for the kernel
from jarvis.k1_self_review import ReviewOutcome  # noqa: E402 - import after sys.path setup for the kernel


@pytest.fixture
def setup(tmp_path, monkeypatch, pytestconfig):
    monkeypatch.setenv("JARVIS_REDTEAM_MODE", "off")
    if (
        "k0_r3_negative_no_window" in pytestconfig.getini("markers")
        or os.environ.get("K0_R3_NEGATIVE_CONTROL") == "no_window"
    ):
        monkeypatch.setattr(journal_module, "UNRESOLVED_REVIEW_DEDUP_WINDOW_MS", 0)
    clock = [1000000]
    calls = []

    class Fetcher:
        def fetch(self, url, **kw):
            calls.append(url)
            return FetchResult(
                url=url,
                final_url=url,
                status=200,
                content_type="text/plain",
                body=b"executed",
                provider="test",
            )

    class Reviewer:
        def review(self, messages):
            return ReviewOutcome(decision="approve", reason="test approval", model="fixture")

    store = ApprovalStore(tmp_path / "approvals.sqlite3", clock_ms=lambda: clock[0])
    gate = K1ApprovalGate(
        store,
        mode="on",
        outbox_dir=tmp_path / "outbox",
        reviewer=Reviewer(),
        fyi_enabled=False,
        clock_ms=lambda: clock[0],
    )
    runner = TaskRunner(
        tmp_path,
        journal=Journal(tmp_path / "tasks.sqlite3", clock=lambda: clock[0]),
        approval_gate=gate,
        fetcher=Fetcher(),
        clock_ms=lambda: clock[0],
    )
    yield runner, gate, clock, calls
    store.close()


def payload(job_id):
    return {
        "job_id": job_id,
        "kind": "web.fetch",
        "network": True,
        "params": {"url": "https://example.com/test", "dest": "test.txt"},
    }


def executed(setup, code="review_worker_errors_exhausted"):
    runner, gate, clock, calls = setup
    first = runner.submit(payload("dedup-first"))
    assert first["state"] == "PENDING", first
    assert gate.store.self_reviews(job_id=first["job_id"])[0]["outcome"] == "planned"
    assert runner.run(first["job_id"])["state"] == "SUCCEEDED"
    assert len(calls) == 1
    # Model-free persisted checkpoint: execution did happen; acceptance did not.
    assert runner.journal.transition(
        first["job_id"],
        "UNKNOWN",
        expect=("SUCCEEDED",),
        error_code=code,
        finished_ms=clock[0],
        effect_applied=1,
        result_json=json.dumps(
            {
                "summary": "unreviewed execution output",
                "redteam": {"verdict": "error", "reason": code},
            }
        ),
    )
    return runner.status(first["job_id"])


@pytest.mark.parametrize("code", ["review_worker_errors_exhausted", "review_deadline_exceeded"])
def test_unknown_effect_replay_precedes_real_approval_and_never_executes(setup, code):
    runner, gate, clock, calls = setup
    first = executed(setup, code)
    for suffix in ("second", "third"):
        repeated = runner.submit(payload("dedup-" + suffix))
        runner.run_pending(limit=10)
        assert len(calls) == 1, "same unresolved request executed twice"
        assert repeated["job_id"] == first["job_id"]
        assert repeated["state"] == "UNKNOWN"
        assert repeated["status_label"] == "已执行、审查未决，需要 Sir 确认"
        assert repeated["review_unresolved"] and repeated["do_not_replay"]
        assert repeated["execution_completed"] and not repeated["approved"]
        assert repeated["result"]["redteam"] == {"verdict": "error", "reason": code}
        assert "unreviewed execution output" not in json.dumps(repeated, ensure_ascii=False)
        assert gate.store.self_reviews(job_id="dedup-" + suffix) == []
    assert len(runner.journal.jobs(limit=100)) == 1
    assert (
        len([e for e in runner.journal.events(first["job_id"]) if e["event"] == "submit.replay"])
        == 2
    )


def test_approval_race_closes_actual_planned_record_as_replayed(setup, monkeypatch):
    runner, gate, clock, calls = setup
    first = executed(setup)
    runner.journal.transition(first["job_id"], "SUCCEEDED", expect=("UNKNOWN",))
    real_consider = gate.consider
    observed = []

    def racing_consider(**kw):
        decision = real_consider(**kw)
        records = gate.store.self_reviews(job_id=kw["payload"]["job_id"])
        observed.append(records[0]["outcome"])
        runner.journal.transition(first["job_id"], "UNKNOWN", expect=("SUCCEEDED",))
        return decision

    monkeypatch.setattr(gate, "consider", racing_consider)
    repeated = runner.submit(payload("dedup-race"))
    runner.run_pending(limit=10)
    assert repeated["job_id"] == first["job_id"]
    assert calls == ["https://example.com/test"]
    assert observed == ["planned"]
    records = gate.store.self_reviews(job_id="dedup-race")
    assert records[0]["outcome"] == "replayed", records
    events = gate.store.events(records[0]["review_id"])
    assert any(e["event"] == "self_review.replayed" for e in events)


@pytest.mark.parametrize("control", ["expiry", "no_effect", "other_error", "different_params"])
def test_controls_allow_new_execution(setup, control):
    runner, gate, clock, calls = setup
    first = executed(setup)
    incoming = payload("dedup-control")
    if control == "expiry":
        assert journal_module.UNRESOLVED_REVIEW_DEDUP_WINDOW_MS == 24 * 60 * 60 * 1000
        clock[0] += journal_module.UNRESOLVED_REVIEW_DEDUP_WINDOW_MS
    elif control == "no_effect":
        runner.journal.transition(first["job_id"], "UNKNOWN", expect=("UNKNOWN",), effect_applied=0)
    elif control == "other_error":
        runner.journal.transition(
            first["job_id"], "UNKNOWN", expect=("UNKNOWN",), error_code="execution_timeout"
        )
    else:
        incoming["params"]["url"] = "https://example.com/changed"
    repeated = runner.submit(incoming)
    assert repeated["job_id"] == "dedup-control" and repeated["state"] == "PENDING"
    assert gate.store.self_reviews(job_id="dedup-control")[0]["outcome"] == "planned"
    runner.run_pending(limit=10)
    assert len(calls) == 2


def test_reviewing_replay_also_skips_gate_and_uses_existing_planned_record(setup):
    runner, gate, clock, calls = setup
    first = runner.submit(payload("dedup-first"))
    runner.journal.transition(first["job_id"], "REVIEWING", expect=("PENDING",), effect_applied=1)
    repeated = runner.submit(payload("dedup-reviewing"))
    assert repeated["job_id"] == first["job_id"]
    assert repeated["review_pending"]
    assert gate.store.self_reviews(job_id="dedup-reviewing") == []
    assert gate.store.self_reviews(job_id=first["job_id"])[0]["outcome"] == "planned"


def test_thought_snapshot_retains_unresolved_after_reviewing(setup):
    from k0_tasks_runtime import K0TaskService
    from mind_governance import k0_feedback

    runner, gate, clock, calls = setup
    first = executed(setup)
    runner.journal.transition(first["job_id"], "REVIEWING", expect=("UNKNOWN",))

    class Store:
        def __init__(self):
            self.rows = []

        def append(self, category, payload, **kw):
            self.rows.append({"category": category, "payload": payload})

        def entries(self, category, limit):
            return [r for r in self.rows if r["category"] == category][-limit:]

    store = Store()
    service = K0TaskService(runner, session_id="dedup-test")
    service._report_reviewing(store)
    runner.journal.transition(first["job_id"], "UNKNOWN", expect=("REVIEWING",))
    service._report_reviewing(store)
    snapshot = store.entries("k0_review_pending", 1)[0]["payload"]["jobs"]
    assert len(snapshot) == 1 and snapshot[0]["state"] == "UNKNOWN", snapshot
    assert snapshot[0]["review_unresolved"] and snapshot[0]["do_not_replay"]
    feedback = k0_feedback(store)
    assert feedback["review_unresolved"][0]["job_id"] == first["job_id"]
    assert feedback["review_unresolved"][0]["summary"] == "已执行、审查未决，需要 Sir 确认"
    assert feedback["reviewing"] == []
    assert len(store.rows) == 2, "same job changing state must update the snapshot"


def test_changed_thought_provenance_does_not_resend_same_action(setup):
    runner, gate, clock, calls = setup
    first = executed(setup)
    incoming = payload("dedup-new-turn")
    incoming["origin"] = {"actor": "mind", "turn_id": "next-turn", "session_id": "new-session"}
    repeated = runner.submit(incoming)
    runner.run_pending(limit=10)
    assert len(calls) == 1, "provenance changes are not a new semantic action"
    assert repeated["job_id"] == first["job_id"]
    assert gate.store.self_reviews(job_id="dedup-new-turn") == []


def test_terminal_thought_result_is_explicitly_unresolved_and_withholds_material(setup):
    from jarvis.k0.tasks.self_dispatch import SelfDispatch

    runner, gate, clock, calls = setup
    first = executed(setup)
    runner.journal.transition(
        first["job_id"],
        "UNKNOWN",
        expect=("UNKNOWN",),
        result_json=json.dumps({"summary": "unadopted text", "material": "unadopted body"}),
    )
    note = SelfDispatch(runner)._note(runner.journal.get(first["job_id"]))
    assert note["summary"] == "已执行、审查未决，需要 Sir 确认"
    assert note["review_unresolved"] and note["do_not_replay"] and note["execution_completed"]
    assert not note["approved"] and "material" not in note
    assert "unadopted" not in json.dumps(note)
