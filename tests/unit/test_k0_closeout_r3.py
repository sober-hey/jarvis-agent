"""R3 closeout fault injection: no models, virtual 600-second deadline."""

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "packaging"))
sys.path.insert(0, str(ROOT / "src"))
import review_lane  # noqa: E402 - import after sys.path setup for the kernel
from k0_tasks_runtime import K0TaskService  # noqa: E402 - import after sys.path setup for the kernel

from jarvis.k0.tasks import runner as runner_module  # noqa: E402 - import after sys.path setup for the kernel
from jarvis.k0.tasks.journal import Journal  # noqa: E402 - import after sys.path setup for the kernel
from jarvis.k0.tasks.runner import TaskRunner  # noqa: E402 - import after sys.path setup for the kernel


@pytest.fixture
def rig(tmp_path, monkeypatch, pytestconfig):
    monkeypatch.setenv("JARVIS_REDTEAM_MODE", "off")
    now = [1000.0]
    notes, runners = [], []
    sleeps = []
    monkeypatch.setattr(runner_module.time, "sleep", sleeps.append)

    def make(mode="shadow"):
        runner = TaskRunner(
            tmp_path,
            journal=Journal(tmp_path / "journal" / "k0.sqlite3", clock=lambda: int(now[0] * 1000)),
            clock_ms=lambda: int(now[0] * 1000),
            monotonic=lambda: now[0],
            redteam=SimpleNamespace(mode=mode),
        )
        runner.approval_gate = SimpleNamespace(
            note_outcome=lambda job_id, **kw: notes.append((job_id, kw))
        )
        runners.append(runner)
        return runner

    controls = pytestconfig.getini("markers")
    if os.environ.get("K0_CLOSEOUT_R3_CONTROL") == "no_harvest" or any(
        line.startswith("k0_closeout_r3_no_harvest:") for line in controls
    ):
        monkeypatch.setattr(TaskRunner, "harvest_reviews", lambda *a, **k: [], raising=False)
    if any(line.startswith("k0_closeout_r3_no_release:") for line in controls):
        monkeypatch.setattr(TaskRunner, "_review_release", lambda *a, **k: None, raising=False)
    yield make, now, notes, sleeps
    for runner in runners:
        assert runner.wait_redteam(5)


def checkpoint(runner, *, failed=False):
    gate, runner.approval_gate = runner.approval_gate, None
    try:
        view = runner.submit(
            {
                "job_id": "r3-closeout",
                "kind": "workspace.write",
                "params": {"path": "out.txt", "content": "original"},
            }
        )
    finally:
        runner.approval_gate = gate
    runner.journal.transition(
        view["job_id"],
        "REVIEWING",
        expect=("PENDING",),
        event="redteam.review_queued",
        payload={"mode": runner.redteam.mode},
        result_json=json.dumps({"summary": "original execution output"}),
        effect_applied=1,
        output_bytes=17,
        error_code="execution_failed" if failed else None,
    )
    return runner.journal.get(view["job_id"])


def assert_terminal(runner, row, notes, state):
    final = runner.journal.get(row["job_id"])
    assert final["state"] == state
    assert final["effect_applied"] == 1 and final["output_bytes"] == 17
    result = json.loads(final["result_json"])
    assert result["summary"] == "original execution output"
    assert result["redteam"]["verdict"] == "error"
    assert notes == [(row["job_id"], {"state": state, "error_code": final["error_code"]})]


@pytest.mark.parametrize(
    "mode,failed,state",
    [("shadow", False, "SUCCEEDED"), ("shadow", True, "FAILED"), ("on", False, "UNKNOWN")],
)
def test_closeout_itself_retries_backoff_then_cas(rig, monkeypatch, mode, failed, state):
    make, now, notes, sleeps = rig
    runner = make(mode)
    row = checkpoint(runner, failed=failed)
    now[0] += 601
    calls = []

    def broken(*args, **kwargs):
        calls.append(1)
        if len(calls) > 4:
            pytest.fail("closeout retries must be finite")
        raise RuntimeError("closeout infrastructure unavailable")

    monkeypatch.setattr(runner, "_review_failure", broken)
    runner.recover()
    assert runner.wait_redteam(5)
    assert_terminal(runner, row, notes, state)
    assert len(calls) == 3
    assert len(sleeps) == 2 and 0 < sleeps[0] < sleeps[1] <= 1
    runner.harvest_reviews()
    assert len(notes) == 1


@pytest.mark.parametrize("mode,state", [("shadow", "SUCCEEDED"), ("on", "UNKNOWN")])
def test_all_public_events_fail_cannot_strand_closeout(rig, monkeypatch, mode, state):
    make, _, notes, _ = rig
    runner = make(mode)
    row = checkpoint(runner)
    calls = []

    def broken_once(*args, **kwargs):
        calls.append(1)
        raise RuntimeError("worker setup failed")

    monkeypatch.setattr(runner, "_review_checkpoint_once", broken_once)
    monkeypatch.setattr(
        runner.journal,
        "event",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("public event unavailable")),
    )
    runner.recover()
    assert runner.wait_redteam(5)
    assert_terminal(runner, row, notes, state)
    assert len(calls) == 3


@pytest.mark.parametrize("mode,state", [("shadow", "SUCCEEDED"), ("on", "UNKNOWN")])
def test_transactional_event_failure_still_has_event_free_terminal_cas(
    rig, monkeypatch, mode, state
):
    make, now, notes, sleeps = rig
    runner = make(mode)
    row = checkpoint(runner)
    now[0] += 601
    original = runner.journal._event

    def broken(connection, job_id, event, *args):
        if event != "redteam.review_claimed":
            raise RuntimeError("event insert unavailable")
        return original(connection, job_id, event, *args)

    monkeypatch.setattr(runner.journal, "_event", broken)
    runner.recover()
    assert runner.wait_redteam(5)
    assert_terminal(runner, row, notes, state)
    assert sleeps == [0.05, 0.1]


@pytest.mark.parametrize("release_path", ["public", "all"])
def test_release_event_failure_does_not_keep_live_pid_claim(rig, monkeypatch, release_path):
    make, now, notes, _ = rig
    runner = make("on")
    row = checkpoint(runner)
    original_event = runner.journal.event
    original_transition = runner.journal.transition

    def event(job_id, name, **kwargs):
        if name == "redteam.review_released":
            raise RuntimeError("release event unavailable")
        return original_event(job_id, name, **kwargs)

    monkeypatch.setattr(runner.journal, "event", event)
    if release_path == "all":
        original_private_event = runner.journal._event

        def private_event(connection, job_id, name, *args):
            if name == "redteam.review_released":
                raise RuntimeError("release storage unavailable")
            return original_private_event(connection, job_id, name, *args)

        monkeypatch.setattr(runner.journal, "_event", private_event)
    monkeypatch.setattr(
        runner.journal,
        "transition",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("terminal write unavailable")),
    )
    monkeypatch.setattr(
        runner,
        "_review_checkpoint_once",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("review setup unavailable")),
    )
    runner.recover()
    assert runner.wait_redteam(5)
    assert runner.journal.get(row["job_id"])["state"] == "REVIEWING"
    assert notes == []
    # Same OS process, different runner, and no deadline advance/restart.
    other = make("on")
    monkeypatch.setattr(runner.journal, "transition", original_transition)
    if release_path == "all":
        # A real DB outage can defeat both release writers. Existing periodic
        # pumping must close that stale live-PID claim after its original budget.
        now[0] += 601
    other.harvest_reviews()
    assert other.wait_redteam(5)
    assert_terminal(other, row, notes, "UNKNOWN")


@pytest.mark.parametrize("mode,state", [("shadow", "SUCCEEDED"), ("on", "UNKNOWN")])
@pytest.mark.parametrize("pump", ["harvest", "deliver_only"])
def test_runtime_pump_closes_expired_live_pid_claim_without_restart(
    rig, monkeypatch, mode, state, pump
):
    make, now, notes, _ = rig
    runner = make(mode)
    row = checkpoint(runner)
    runner.journal.claim_review(
        row["job_id"],
        actor="lost-thread",
        owner=f"{os.getpid()}:lost-thread",
        now_ms=int(now[0] * 1000),
        timeout_ms=600000,
    )
    events = runner.journal.events(row["job_id"])
    assert events[-1]["payload"]["pid"] == os.getpid()
    now[0] += 601
    calls = []
    monkeypatch.setattr(review_lane, "run_review", lambda *a, **k: calls.append(1))
    store = SimpleNamespace(append=lambda *a, **k: None, entries=lambda *a: [])
    service = K0TaskService(
        runner,
        session_id="r3:live-pump",
        dispatch=SimpleNamespace(run=lambda **kw: [], deliver=lambda sink, **kw: 0),
    )
    if pump == "harvest":
        service.harvest(store, max_jobs=0)
    else:
        service.deliver_only(store)
    assert runner.wait_redteam(5)
    assert_terminal(runner, row, notes, state)
    assert calls == [], "expired claim may only finalize, never call review/model again"


def test_pump_does_not_steal_live_local_review(rig, monkeypatch):
    import threading

    make, now, _, _ = rig
    runner = make("on")
    row = checkpoint(runner)
    entered, release = threading.Event(), threading.Event()
    calls = []
    original = runner._review_checkpoint_once

    def blocked(*args, **kwargs):
        calls.append(1)
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(runner, "_review_checkpoint_once", blocked)
    monkeypatch.setattr(review_lane, "run_review", lambda *a, **k: {"report": {"verdict": "pass"}})
    runner.recover()
    try:
        assert entered.wait(5)
        now[0] += 601
        runner.harvest_reviews()
        other = make("on")
        other.harvest_reviews()
        assert other.wait_redteam(5)
        assert runner.journal.get(row["job_id"])["state"] == "REVIEWING"
        assert calls == [1]
    finally:
        release.set()
    assert runner.wait_redteam(5)
