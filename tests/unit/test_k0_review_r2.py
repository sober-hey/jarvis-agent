"""R2 K0 bounded worker failure and cross-runner admission; no live models."""

import json
import os
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "packaging"))
sys.path.insert(0, str(ROOT / "src"))
import review_lane  # noqa: E402 - import after sys.path setup for the kernel

from jarvis.k0.tasks import runner as runner_module  # noqa: E402 - import after sys.path setup for the kernel
from jarvis.k0.tasks.journal import Journal  # noqa: E402 - import after sys.path setup for the kernel
from jarvis.k0.tasks.runner import TaskRunner  # noqa: E402 - import after sys.path setup for the kernel


class Clock:
    def __init__(self):
        self.value = 1000.0

    def monotonic(self):
        return self.value

    def ms(self):
        return int(self.value * 1000)


class Gate:
    def __init__(self, mode):
        self.mode = mode


@pytest.fixture
def setup(tmp_path, monkeypatch, pytestconfig):
    monkeypatch.setenv("JARVIS_REDTEAM_MODE", "off")
    controls = pytestconfig.getini("markers")
    if (
        os.environ.get("K0_R2_NEGATIVE_CONTROL") == "unbounded"
        or "k0_r2_negative_unbounded" in controls
    ):
        monkeypatch.setattr(runner_module, "MAX_REVIEW_WORKER_ERRORS", 1000000)
    clock = Clock()
    notes = []
    approval = SimpleNamespace(note_outcome=lambda job_id, **kw: notes.append((job_id, kw)))
    runners = []

    def make(mode="shadow"):
        journal = Journal(tmp_path / "journal" / "k0_tasks.sqlite3", clock=clock.ms)
        runner = TaskRunner(
            tmp_path,
            journal=journal,
            clock_ms=clock.ms,
            monotonic=clock.monotonic,
            redteam=Gate(mode),
        )
        runner.approval_gate = approval
        runners.append(runner)
        return runner

    yield make, clock, notes
    for runner in runners:
        assert runner.wait_redteam(5)


def checkpoint(runner, *, failed=False):
    approval, runner.approval_gate = runner.approval_gate, None
    try:
        view = runner.submit(
            {
                "job_id": "r2-review",
                "kind": "workspace.write",
                "params": {"path": "out.txt", "content": "output"},
            }
        )
    finally:
        runner.approval_gate = approval
    runner.journal.transition(
        view["job_id"],
        "REVIEWING",
        expect=("PENDING",),
        event="redteam.review_queued",
        payload={"mode": runner.redteam.mode},
        result_json=json.dumps({"summary": "checkpoint output"}),
        effect_applied=1,
        output_bytes=17,
        error_code="execution_failed" if failed else None,
    )
    return runner.journal.get(view["job_id"])


@pytest.mark.parametrize(
    "mode,failed,state",
    [
        ("shadow", False, "SUCCEEDED"),
        ("shadow", True, "FAILED"),
        ("on", False, "UNKNOWN"),
    ],
)
def test_outer_worker_errors_are_bounded_and_close_k1(setup, monkeypatch, mode, failed, state):
    make, clock, notes = setup
    runner = make(mode)
    row = checkpoint(runner, failed=failed)
    original = runner_module.job_review_mode
    calls = []

    def broken(*args, **kwargs):
        calls.append(clock.value)
        clock.value += 1
        if len(calls) <= 3:
            raise RuntimeError("outer worker setup failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(runner_module, "job_review_mode", broken)
    monkeypatch.setattr(
        review_lane,
        "run_review",
        lambda call, **kw: {"report": {"verdict": "pass", "severity": "none", "findings": []}},
    )
    runner.recover()
    assert runner.wait_redteam(5)
    view = runner.status(row["job_id"])
    assert view["state"] == state, view
    assert len(calls) == 3
    errors = [e for e in view["events"] if e["event"] == "redteam.worker_error"]
    assert len(errors) == 3
    assert view["result"]["redteam"]["verdict"] == "error"
    assert view["effect_applied"] and view["output_bytes"] == 17
    assert notes == [(row["job_id"], {"state": state, "error_code": view["error_code"]})]
    runner.recover()
    assert len(calls) == 3
    assert len(notes) == 1


def test_worker_error_limit_does_not_reset_for_new_process_identity(setup, monkeypatch):
    make, _, notes = setup
    runner = make("on")
    row = checkpoint(runner)
    for _ in range(3):
        runner.journal.event(
            row["job_id"], "redteam.worker_error", payload={"pid": -999, "error": "prior"}
        )
    calls = []
    monkeypatch.setattr(runner_module, "job_review_mode", lambda *a, **k: calls.append(1))
    runner.recover()
    assert runner.wait_redteam(5)
    assert calls == []
    assert runner.status(row["job_id"])["state"] == "UNKNOWN"
    assert len(notes) == 1


@pytest.mark.parametrize("mode,state", [("shadow", "SUCCEEDED"), ("on", "UNKNOWN")])
def test_single_deadline_survives_outer_retry_and_queue(setup, monkeypatch, mode, state):
    make, clock, notes = setup
    runner = make(mode)
    row = checkpoint(runner)
    original = runner_module.job_review_mode
    attempts = []
    deadlines = []

    def once(*args, **kwargs):
        attempts.append(clock.value)
        if len(attempts) == 1:
            clock.value += 599
            raise RuntimeError("retry consumed almost all budget")
        return original(*args, **kwargs)

    def queued(call, *, deadline=None):
        deadlines.append(deadline)
        assert deadline == 1600.0, "retry must not reset the 600s including queue budget"
        clock.value = deadline
        raise review_lane.ReviewDeadlineExceeded("queue used final second")

    monkeypatch.setattr(runner_module, "job_review_mode", once)
    monkeypatch.setattr(review_lane, "time", SimpleNamespace(monotonic=clock.monotonic))
    monkeypatch.setattr(review_lane, "run_review", queued)
    runner.recover()
    assert runner.wait_redteam(5)
    view = runner.status(row["job_id"])
    assert deadlines == [1600.0]
    assert view["state"] == state
    assert view["result"]["redteam"]["reason"] == "review_deadline_exceeded"
    assert len(notes) == 1


def test_recover_two_runner_objects_claim_once(setup, monkeypatch):
    make, _, _ = setup
    first, second = make(), make()
    row = checkpoint(first)
    entered, release = threading.Event(), threading.Event()
    calls = []

    def blocked(call, **kw):
        calls.append(1)
        entered.set()
        assert release.wait(5)
        return {"report": {"verdict": "error", "severity": "critical", "findings": []}}

    monkeypatch.setattr(review_lane, "run_review", blocked)
    try:
        assert first.recover() == [row["job_id"]]
        assert entered.wait(2)
        assert second.recover() == [], "another TaskRunner must not duplicate a claimed review"
        assert len(calls) == 1
    finally:
        release.set()
    assert first.wait_redteam(5)
    assert second.wait_redteam(5)


@pytest.mark.parametrize("same_id", [True, False])
def test_replay_returns_original_job_id_and_one_replay_event(setup, same_id):
    make, _, _ = setup
    runner = make()
    row = checkpoint(runner)
    approval, runner.approval_gate = runner.approval_gate, None
    try:
        replay = runner.submit(
            {
                "job_id": row["job_id"] if same_id else "other-id",
                "kind": "workspace.write",
                "params": {"path": "out.txt", "content": "output"},
            }
        )
    finally:
        runner.approval_gate = approval
    assert replay["job_id"] == row["job_id"]
    events = runner.journal.events(row["job_id"])
    assert sum(e["event"] == "submit.replay" for e in events) == 1


@pytest.mark.parametrize("mode,state", [("shadow", "SUCCEEDED"), ("on", "UNKNOWN")])
def test_real_lane_queue_wait_uses_checkpoint_remaining_budget(setup, monkeypatch, mode, state):
    make, clock, notes = setup
    runner = make(mode)
    row = checkpoint(runner)
    clock.value += 590  # queue budget begins at durable checkpoint, not worker start
    waits = []

    class Saturated:
        def acquire(self, *, timeout):
            waits.append(timeout)
            clock.value += timeout
            return False

    monkeypatch.setattr(review_lane, "time", SimpleNamespace(monotonic=clock.monotonic))
    monkeypatch.setattr(review_lane, "_SLOTS", Saturated())
    runner.recover()
    assert runner.wait_redteam(5)
    assert waits == [10.0]
    view = runner.status(row["job_id"])
    assert view["state"] == state
    assert view["error_code"] == "review_deadline_exceeded"
    assert len(notes) == 1


def test_dead_claim_is_recoverable_and_expired_live_claim_only_finalizes(setup, monkeypatch):
    make, clock, notes = setup
    runner = make()
    row = checkpoint(runner)
    runner.journal.event(
        row["job_id"], "redteam.review_claimed", payload={"pid": 999999999, "owner": "dead"}
    )
    monkeypatch.setattr(
        review_lane,
        "run_review",
        lambda call, **kw: {"report": {"verdict": "error", "severity": "critical", "findings": []}},
    )
    assert runner.recover() == [row["job_id"]]
    assert runner.wait_redteam(5)
    assert runner.status(row["job_id"])["state"] == "SUCCEEDED"
    assert len(notes) == 1
