"""Offline RUNNING-entry compatibility: real journals, handlers and rollback SQL."""

import importlib.util
import socket
import subprocess
from pathlib import Path

import pytest

import sys as _sys
import pathlib as _pathlib

_src = str(_pathlib.Path(__file__).resolve().parents[1] / "src")
while _src in _sys.path:
    _sys.path.remove(_src)
_sys.path.insert(0, _src)
_j = _sys.modules.get("jarvis")
if _j is not None and not hasattr(_j, "__path__"):
    del _sys.modules["jarvis"]

from jarvis.k0.tasks import runner as runner_module
from jarvis.k0.tasks.runner import TaskRunner


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("RUNNING regression must not use network or child processes")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setenv("JARVIS_REDTEAM_MODE", "off")


def queued(tmp_path, job="running-compat"):
    runner = TaskRunner(tmp_path / "k0")
    runner.submit(
        {
            "job_id": job,
            "kind": "workspace.write",
            "params": {"path": "once.txt", "mode": "create", "content": "once"},
        }
    )
    return runner, job


@pytest.mark.parametrize("event", [None, "recover", "recovered", "resume", "retry", "Start", ""])
def test_nonstart_running_is_rejected_without_partial_write(tmp_path, event):
    runner, job = queued(tmp_path)
    before = runner.journal.get(job), runner.journal.events(job)
    with pytest.raises(ValueError, match="must be journalled as start"):
        runner.journal.transition(
            job, "RUNNING", expect=("PENDING",), event=event, attempts=7, started_ms=1
        )
    assert (runner.journal.get(job), runner.journal.events(job)) == before
    assert runner.journal.transition(job, "RUNNING", expect=("PENDING",), event="start")
    assert [e["event"] for e in runner.journal.events(job)].count("start") == 1


def test_interrupted_running_recovery_is_unknown_and_never_reexecuted(tmp_path, monkeypatch):
    runner, job = queued(tmp_path)
    assert runner.journal.transition(
        job, "RUNNING", expect=("PENDING",), event="start", attempts=1, started_ms=100
    )
    restarted = TaskRunner(tmp_path / "k0")

    def forbidden(*args, **kwargs):
        pytest.fail("recovery/retry must not reexecute an uncertain side effect")

    monkeypatch.setattr(runner_module.handlers, "run", forbidden)
    assert restarted.recover() == [job]
    row = restarted.journal.get(job)
    assert row["state"] == "UNKNOWN" and row["effect_applied"] == 1
    assert row["attempts"] == 1 and row["error_code"] == "unknown_outcome"
    assert restarted.run(job)["state"] == "UNKNOWN"
    assert restarted.run_pending(limit=10) == []
    assert restarted.recover() == []
    events = restarted.journal.events(job)
    assert [e["event"] for e in events].count("start") == 1
    assert [e["event"] for e in events].count("recover.unknown") == 1


def test_deferred_pending_retry_uses_start_and_real_handler_once(tmp_path, monkeypatch):
    from jarvis.k0.tasks import runner as module

    runner, job = queued(tmp_path)

    class Budget:
        allowed = False
        notes = 0

        def before_action(self, action):
            return {"allowed": self.allowed, "state": "window", "reason": "fixture"}

        def note_action(self, action):
            self.notes += 1

    runner.budget_guard = budget = Budget()
    actual_run = module.handlers.run
    executions = []

    def observed(*args, **kwargs):
        executions.append(args[0].job_id)
        return actual_run(*args, **kwargs)

    monkeypatch.setattr(module.handlers, "run", observed)
    assert runner.run_pending()[0]["state"] == "PENDING"
    assert runner.journal.get(job)["attempts"] == 0
    budget.allowed = True
    assert runner.run_pending()[0]["state"] == "SUCCEEDED"
    assert executions == [job] and budget.notes == 1
    assert runner.journal.get(job)["attempts"] == 1
    assert (runner.root / "workspace" / "shadow" / "once.txt").read_text() == "once"
    assert runner.run(job)["state"] == "SUCCEEDED"
    assert runner.run_pending() == []
    assert executions == [job]
    events = [e["event"] for e in runner.journal.events(job)]
    assert events.count("budget.deferred") == events.count("start") == 1


def test_rollback_reviewing_then_recovery_and_retry_do_not_reenter_running(tmp_path, monkeypatch):
    runner, job = queued(tmp_path)
    assert runner.journal.transition(job, "RUNNING", expect=("PENDING",), event="start", attempts=1)
    assert runner.journal.transition(
        job,
        "REVIEWING",
        expect=("RUNNING",),
        event="redteam.review_queued",
        payload={"mode": "on"},
        result_json='{"summary":"checkpoint"}',
        effect_applied=1,
    )
    script = Path(__file__).resolve().parents[1] / "scripts" / "rollback_reviewing.py"
    spec = importlib.util.spec_from_file_location("running_rollback", script)
    rollback = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rollback)
    assert rollback.rollback_reviewing(runner.journal.path)["changed"] == 0
    assert runner.journal.get(job)["state"] == "REVIEWING"
    assert rollback.rollback_reviewing(runner.journal.path, apply=True)["changed"] == 1
    assert rollback.rollback_reviewing(runner.journal.path, apply=True)["changed"] == 0
    restarted = TaskRunner(tmp_path / "k0")

    def forbidden(*args, **kwargs):
        pytest.fail("quarantined review output must not be reexecuted")

    monkeypatch.setattr(runner_module.handlers, "run", forbidden)
    assert restarted.recover() == []
    assert restarted.run(job)["state"] == "UNKNOWN"
    assert restarted.run_pending() == []
    row = restarted.journal.get(job)
    assert row["error_code"] == "rollback_reviewing" and row["attempts"] == 1
    assert row["result_json"] == '{"summary":"checkpoint"}'
    assert row["effect_applied"] == 1
    events = [e["event"] for e in restarted.journal.events(job)]
    assert events.count("start") == events.count("rollback.reviewing") == 1
