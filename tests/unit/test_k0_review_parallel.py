"""K0 asynchronous review: event-controlled, isolated, no live models."""

import json
import os
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "packaging"))
sys.path.insert(0, str(ROOT / "src"))
import review_lane  # noqa: E402 - import after sys.path setup for the kernel

from jarvis.k0.tasks import runner as runner_module  # noqa: E402 - import after sys.path setup for the kernel
from jarvis.k0.tasks.errors import TaskRejected  # noqa: E402 - import after sys.path setup for the kernel
from jarvis.k0.tasks.outcome import Outcome  # noqa: E402 - import after sys.path setup for the kernel
from jarvis.k0.tasks.runner import TaskRunner  # noqa: E402 - import after sys.path setup for the kernel


class Gate:
    def __init__(self, mode="shadow", verdict="error", blocked=False):
        self.mode, self.verdict = mode, verdict
        self.entered = threading.Event()
        self.sixteen_entered = threading.Event()
        self.release = threading.Event()
        self.calls = []
        self.threads = []
        self.blocked = blocked

    def check_job(self, **kw):
        self.calls.append(kw)
        if len(self.calls) == 16:
            self.sixteen_entered.set()
        self.threads.append(threading.current_thread().name)
        self.entered.set()
        if self.blocked:
            assert self.release.wait(10), "test did not release simulated 180-second review"
        return {
            "report": {
                "verdict": self.verdict,
                "severity": "critical",
                "findings": [],
                "reason": "both_reviewers_unavailable",
            }
        }


def payload(job_id="review-1", text="secret"):
    return {
        "job_id": job_id,
        "kind": "workspace.write",
        "params": {"path": "output.txt", "content": text},
    }


@pytest.fixture
def factory(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_REDTEAM_MODE", "off")
    executed = []

    def execute(request, context):
        executed.append(request.job_id)
        return Outcome(
            result={"summary": "private unapproved output", "redteam": {"verdict": "pass"}},
            output_bytes=25,
            effect_applied=True,
        )

    monkeypatch.setattr(runner_module.handlers, "run", execute)
    # Opt-in in-memory mutations prove these behavioral tests can reject the
    # synchronous and executor-replay regressions without changing source files.
    control = os.environ.get("K0_NEGATIVE_CONTROL")
    if control == "sync":

        def synchronous(self, row, *, actor):
            with self._redteam_cv:
                self._redteam_jobs.add(row["job_id"])
                self._redteam_inflight += 1
            self._review_checkpoint(row, self.redteam, actor)
            return True

        monkeypatch.setattr(TaskRunner, "_start_review", synchronous)
    elif control == "replay":
        original_recover = TaskRunner.recover

        def replay(self):
            for row in self.journal.jobs(state="REVIEWING"):
                request = runner_module.TaskRequest.from_record(json.loads(row["request_json"]))
                runner_module.handlers.run(request, None)
            return original_recover(self)

        monkeypatch.setattr(TaskRunner, "recover", replay)
    runners = []

    def make(gate=None, root=None):
        item = TaskRunner(root or tmp_path, redteam=gate or Gate())
        runners.append(item)
        return item

    yield make, executed
    for item in runners:
        if item.redteam is not None:
            item.redteam.release.set()
        assert item.wait_redteam(10)


def run_nonblocking(runner, job_id):
    box = []
    done = threading.Event()

    def run():
        try:
            box.append(runner.run(job_id))
        finally:
            done.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert done.wait(1), "review blocked the thought/execution caller"
    thread.join()
    return box[0]


@pytest.mark.parametrize("mode", ["shadow", "on"])
def test_review_180_second_barrier_never_blocks_thought_and_hides_output(factory, mode):
    make, executed = factory
    gate = Gate(mode, blocked=True)
    runner = make(gate)
    runner.submit(payload())
    try:
        view = run_nonblocking(runner, "review-1")
        assert gate.entered.wait(2)
        assert view["state"] == "REVIEWING"
        assert view["phase"] == "reviewing" and view["status_label"] == "已执行，审查中"
        assert view["result"] is None
        assert runner.status("review-1")["result"] is None
        row = runner.journal.get("review-1")
        checkpoint = json.loads(row["result_json"])
        assert checkpoint == {"summary": "private unapproved output"}
        assert row["effect_applied"] == 1 and row["output_bytes"] == 25
        assert row["finished_ms"] is None
        assert runner.journal.results_since() == []
        assert executed == ["review-1"]
        assert all(name != threading.current_thread().name for name in gate.threads)
    finally:
        gate.release.set()
    assert runner.wait_redteam(5)
    assert runner.status("review-1")["state"] == ("FAILED" if mode == "on" else "SUCCEEDED")


def test_many_reviews_share_16_slots_wait_without_skips(factory, monkeypatch):
    make, executed = factory
    slots = threading.BoundedSemaphore(16)
    monkeypatch.setattr(review_lane, "_SLOTS", slots)
    gate = Gate(blocked=True)
    runner = make(gate)
    try:
        for i in range(20):
            job_id = f"many-job-{i}"
            runner.submit(payload(job_id, text=str(i)))
            assert run_nonblocking(runner, job_id)["state"] == "REVIEWING"
        assert len(executed) == 20
        assert gate.sixteen_entered.wait(3)
        assert len(gate.calls) == 16
        assert runner.redteam_shadow_stats()["skipped"] == 0
        assert runner.redteam_shadow_stats()["capacity"] == 16
    finally:
        gate.release.set()
    assert runner.wait_redteam(10)
    assert len(gate.calls) == 20
    assert all(row["state"] == "SUCCEEDED" for row in runner.list_jobs())


def test_cancel_during_review_preserves_audit_but_never_delivers(factory):
    make, _ = factory
    gate = Gate(blocked=True)
    runner = make(gate)
    runner.submit(payload())
    try:
        assert run_nonblocking(runner, "review-1")["state"] == "REVIEWING"
        assert gate.entered.wait(2)
        assert runner.cancel("review-1", reason="stop", actor="test")["cancel"]["reason"] == "stop"
    finally:
        gate.release.set()
    assert runner.wait_redteam(5)
    view = runner.status("review-1")
    assert view["state"] == "CANCELED" and view["effect_applied"]
    assert runner.journal.results_since() == []
    assert json.loads(runner.journal.get("review-1")["result_json"])["summary"]


def test_digest_dedupe_new_id_and_same_id_conflict(factory):
    make, executed = factory
    gate = Gate(blocked=True)
    runner = make(gate)
    runner.submit(payload())
    try:
        assert run_nonblocking(runner, "review-1")["state"] == "REVIEWING"
        duplicate = runner.submit(payload("review-2"))
        assert duplicate["job_id"] == "review-1" and duplicate["state"] == "REVIEWING"
        assert runner.journal.get("review-2") is None
        with pytest.raises(TaskRejected, match="different payload"):
            runner.submit(payload("review-1", "different"))
        assert executed == ["review-1"]
    finally:
        gate.release.set()


def seed_reviewing(runner):
    runner.submit(payload())
    # A job only reaches RUNNING through a journalled dispatch: since rrtp8 the
    # journal refuses a RUNNING transition that does not record `start`, because
    # "no start event" is what proves non-execution on the accounting side.
    runner.journal.transition(
        "review-1",
        "RUNNING",
        expect=("PENDING",),
        attempts=1,
        event="start",
        payload={"attempt": 1},
    )
    runner.journal.transition(
        "review-1",
        "REVIEWING",
        expect=("RUNNING",),
        result_json=json.dumps({"summary": "persisted checkpoint"}),
        output_bytes=25,
        effect_applied=1,
    )


def test_restart_only_reviews_checkpoint_never_executes(factory):
    make, executed = factory
    first = make()
    seed_reviewing(first)
    gate = Gate(blocked=True)
    restarted = make(gate, first.root)
    try:
        assert "review-1" in restarted.recover()
        assert gate.entered.wait(2)
        restarted.recover()  # same runner must not spawn a duplicate review
        assert executed == []
        assert len(gate.calls) == 1
        assert gate.calls[0]["result"] == {"summary": "persisted checkpoint"}
    finally:
        gate.release.set()
    assert restarted.wait_redteam(5)
    assert restarted.status("review-1")["state"] == "SUCCEEDED"
    assert restarted.status("review-1")["attempts"] == 1


@pytest.mark.parametrize("mode,state", [("shadow", "SUCCEEDED"), ("on", "UNKNOWN")])
def test_lane_ten_minute_deadline_is_error_with_mode_policy(factory, monkeypatch, mode, state):
    make, _ = factory
    calls = []

    def expired(call, *, deadline=None):
        calls.append(deadline)
        raise review_lane.ReviewDeadlineExceeded("simulated 600 seconds including admission")

    monkeypatch.setattr(review_lane, "run_review", expired)
    runner = make(Gate(mode))
    runner.submit(payload())
    runner.run("review-1")
    assert runner.wait_redteam(5)
    view = runner.status("review-1")
    assert view["state"] == state
    assert view["result"]["redteam"]["verdict"] == "error"
    assert "deadline" in view["result"]["redteam"]["reason"]
    assert len(calls) == 1


def test_off_and_readonly_do_not_review(factory):
    make, _ = factory
    runner = make(Gate("off"))
    runner.submit(payload())
    assert runner.run("review-1")["state"] == "SUCCEEDED"
    runner.redteam = Gate("on")
    runner.submit({"job_id": "read-job-1", "kind": "skill.read", "params": {"name": "test"}})
    assert runner.run("read-job-1")["state"] == "SUCCEEDED"
    assert runner.redteam.calls == []


def test_real_gate_signed_pass_finishes_async_and_keeps_stripped_artifact(
    factory, tmp_path, monkeypatch
):
    import redteam_gate as rg

    make, _ = factory
    monkeypatch.setenv("JARVIS_REDTEAM_RECEIPT_KEY", str(tmp_path / "receipt.key"))
    calls = []

    def reviewer(**kw):
        calls.append(kw)
        return json.dumps({"verdict": "pass", "severity": "none", "findings": [], "reason": "ok"})

    gate = rg.RedteamGate(
        mode="on", policy={}, reviewer=reviewer, recorder=lambda _: None, source="test"
    )
    gate.release = threading.Event()
    runner = make(gate)
    runner.executor_model = "independent-executor"
    runner.submit(payload())
    assert runner.run("review-1")["state"] == "REVIEWING"
    assert runner.wait_redteam(5)
    view = runner.status("review-1")
    assert view["state"] == "SUCCEEDED"
    assert view["result"]["redteam"]["receipt_verified"] is True
    assert len(calls) == 1
    assert "private unapproved output" in json.dumps(calls[0]["messages"])


@pytest.mark.parametrize("mode,state", [("shadow", "SUCCEEDED"), ("on", "FAILED")])
def test_real_gate_primary_and_fallback_unavailable(factory, tmp_path, monkeypatch, mode, state):
    import redteam_gate as rg

    make, _ = factory
    monkeypatch.setenv("JARVIS_REDTEAM_RECEIPT_KEY", str(tmp_path / "receipt.key"))
    calls = []

    def reviewer(**kw):
        calls.append(kw)
        raise rg.ReviewUnavailable("simulated-provider-unavailable")

    gate = rg.RedteamGate(
        mode=mode, policy={}, reviewer=reviewer, recorder=lambda _: None, source="test"
    )
    gate.release = threading.Event()
    runner = make(gate)
    runner.executor_model = "independent-executor"
    runner.submit(payload())
    assert runner.run("review-1")["state"] == "REVIEWING"
    assert runner.wait_redteam(5)
    view = runner.status("review-1")
    assert view["state"] == state
    assert view["result"]["redteam"]["verdict"] == "error"
    assert len(calls) == 2
    assert calls[0]["model"] != calls[1]["model"]


def test_hard_exit_new_process_reviews_durable_checkpoint_without_reexecute(tmp_path):
    import subprocess

    program = r"""
import json, os, sys, threading
from pathlib import Path
from jarvis.k0.tasks.runner import TaskRunner
from jarvis.k0.tasks import runner as module
from jarvis.k0.tasks.outcome import Outcome
root, stage = Path(sys.argv[1]), sys.argv[2]
class Gate:
    mode = 'shadow'
    def check_job(self, **kw):
        if stage == 'execute':
            threading.Event().wait()
        assert kw['result'] == {'summary': 'durable result'}
        return {'report': {'verdict': 'error', 'severity': 'critical', 'findings': []}}
def handler(request, context):
    with (root / 'execution.log').open('a') as stream:
        stream.write('executed\n')
    if stage != 'execute':
        raise AssertionError('recovery replayed executor')
    return Outcome(result={'summary': 'durable result'}, output_bytes=14, effect_applied=True)
module.handlers.run = handler
runner = TaskRunner(root, redteam=Gate())
if stage == 'execute':
    runner.submit({'job_id': 'hard-exit-review', 'kind': 'workspace.write',
                   'params': {'path': 'output.txt', 'content': 'value'}})
    assert runner.run('hard-exit-review')['state'] == 'REVIEWING'
    os._exit(0)
assert runner.recover() == ['hard-exit-review']
assert runner.wait_redteam(5)
view = runner.status('hard-exit-review')
assert view['state'] == 'SUCCEEDED' and view['attempts'] == 1
print(json.dumps({'state': view['state'], 'attempts': view['attempts']}))
"""
    env = {
        **os.environ,
        "JARVIS_REDTEAM_MODE": "off",
        "PYTHONPATH": os.pathsep.join([str(ROOT / "src"), str(ROOT / "packaging")]),
    }
    for stage in ("execute", "recover"):
        result = subprocess.run(
            [sys.executable, "-c", program, str(tmp_path), stage],
            env=env,
            text=True,
            capture_output=True,
            timeout=15,
        )
        assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout) == {"state": "SUCCEEDED", "attempts": 1}
    assert (tmp_path / "execution.log").read_text().splitlines() == ["executed"]


def test_recovery_cannot_downgrade_persisted_on_requirement(factory):
    make, executed = factory
    runner = make(Gate("on"))
    seed_reviewing(runner)
    runner.journal.event("review-1", "redteam.review_queued", actor="test", payload={"mode": "on"})
    restarted = make(Gate("off"), runner.root)
    restarted.recover()
    assert restarted.wait_redteam(5)
    assert executed == []
    assert restarted.status("review-1")["state"] == "FAILED"


def test_finish_compare_and_set_does_not_double_finalize(factory):
    make, _ = factory
    runner = make()
    seed_reviewing(runner)
    for _ in range(2):
        runner._finish(
            "review-1", "SUCCEEDED", actor="test", event="finish", result={"summary": "ok"}
        )
    assert len([e for e in runner.journal.events("review-1") if e["event"] == "finish"]) == 1


def test_atomic_cancel_recheck_at_final_transition(factory, monkeypatch):
    make, _ = factory
    runner = make()
    seed_reviewing(runner)
    original = runner.journal.transition

    def cancellation_wins(job_id, state, **kw):
        if state == "SUCCEEDED":
            runner.journal.request_cancel(job_id, actor="race", reason="cancel at commit")
        return original(job_id, state, **kw)

    monkeypatch.setattr(runner.journal, "transition", cancellation_wins)
    runner._finish("review-1", "SUCCEEDED", actor="test", event="finish", result={"summary": "ok"})
    assert runner.status("review-1")["state"] == "CANCELED"
