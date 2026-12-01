"""release-14b release/redo regressions: isolated SQLite, no model or SMTP."""
import json

import pytest
import task_workers as tw
from task_ledger import TaskLedger
from test_sir_confirm2 import rig, pause, finished_pause


def row(ledger, tid):
    return vars(ledger.get(tid)).copy()


def test_release_binds_only_the_saved_attempt(rig):
    tid = finished_pause(rig, reason="redteam_rejected", aid="selected")
    with rig.ledger.transaction() as db:
        db.execute("INSERT INTO task_attempts(attempt_id,task_id,revision,state,dispatched_at) "
                   "VALUES(?,?,1,'completed',0)", ("other", tid))
    for aid in ("selected", "other"):
        rig.ledger.event(tid, 1, "redteam_rejected", {"attempt_id": aid, "mode": "on"})
    answer = tw.sir_confirm_task("release", tid, ledger=rig.ledger, root=rig.root)
    assert answer["task"]["state"] == "done"
    events = [e for e in rig.ledger.events(tid) if e.event == "sir_released"]
    assert len(events) == 1
    assert events[0].payload.get("attempt_id") == "selected"
    reopened = TaskLedger(rig.ledger.path)
    assert reopened.can_deliver(tid, "selected") == (True, "ok")
    assert reopened.can_deliver(tid, "other") == (False, "review_rejected")


def test_release_without_output_cannot_authorize_any_attempt(rig):
    tid = finished_pause(rig, reason="redteam_rejected")
    with rig.ledger.transaction() as db:
        db.execute("UPDATE tasks SET result_json=NULL WHERE task_id=?", (tid,))
    answer = tw.sir_confirm_task("release", tid, ledger=rig.ledger, root=rig.root)
    # rrel16g contract: with nothing deliverable the pause stays open for 重做,
    # it is not closed as done (closing would claim a release that delivered nothing).
    assert answer["task"]["state"] == "waiting_sir"
    assert rig.ledger.get(tid).state == "waiting_sir"
    assert "没有可交付" in answer["reply"]
    assert not [e for e in rig.ledger.events(tid) if e.event == "sir_released"]
    assert rig.ledger.can_deliver(tid, "finished")[0] is False


def test_close_pause_rolls_back_if_release_event_fails(rig, monkeypatch):
    tid = finished_pause(rig, reason="redteam_rejected")
    before = row(rig.ledger, tid)
    events = rig.ledger.events(tid)
    original = rig.ledger._event

    def fail_event(db, task_id, revision, event, payload=None):
        if event == "sir_released":
            # The done update has happened on this connection, not committed yet.
            assert db.execute("SELECT state FROM tasks WHERE task_id=?", (tid,)).fetchone()[0] == "done"
            raise RuntimeError("between done and sir_released")
        return original(db, task_id, revision, event, payload)

    monkeypatch.setattr(rig.ledger, "_event", fail_event)
    with pytest.raises(RuntimeError, match="between done"):
        tw._close_pause(rig.ledger, before, delivered=True, attempt_id="finished")
    assert row(rig.ledger, tid) == before
    assert rig.ledger.events(tid) == events


def test_close_pause_process_death_rolls_back(rig):
    import os
    import subprocess
    import sys

    tid = finished_pause(rig, reason="redteam_rejected")
    before = row(rig.ledger, tid)
    events = rig.ledger.events(tid)
    code = """
import os, sys
import task_workers as tw
from task_ledger import TaskLedger
ledger = TaskLedger(sys.argv[1])
task = vars(ledger.get(sys.argv[2]))
ledger._event = lambda *args, **kw: os._exit(75)
tw._close_pause(ledger, task, delivered=True, attempt_id='finished')
"""
    child = subprocess.run([sys.executable, "-c", code, str(rig.ledger.path), tid],
                           env=os.environ.copy(), timeout=15)
    assert child.returncode == 75
    reopened = TaskLedger(rig.ledger.path)
    assert row(reopened, tid) == before
    assert reopened.events(tid) == events


def test_close_pause_rejects_a_stale_revision(rig):
    tid = finished_pause(rig)
    old = row(rig.ledger, tid)
    with rig.ledger.transaction() as db:
        db.execute("UPDATE tasks SET revision=2 WHERE task_id=?", (tid,))
    before = row(rig.ledger, tid)
    assert tw._close_pause(rig.ledger, old, delivered=True, attempt_id="finished") is False
    assert row(rig.ledger, tid) == before


def redo_pause(rig):
    tid = tw.submit(rig.ledger, "redo-isolated", "original brief")
    rig.ledger.start_attempt(tid, "current-unknown")
    rig.ledger.finish_attempt("current-unknown", "unknown")
    rig.ledger.transition(tid, "waiting_sir", "orphaned_attempt_unknown")
    with rig.ledger.transaction() as db:
        db.execute("UPDATE tasks SET result_json=?,error='orphaned_attempt_unknown',retry_after=42,dispatch_ready=0 WHERE task_id=?",
                   (json.dumps({"old": "result"}), tid))
    return tid


def snapshot(ledger, tid):
    return (row(ledger, tid), [vars(a) for a in ledger.attempts(tid)],
            ledger.revisions(tid), [vars(e) for e in ledger.events(tid)])


@pytest.mark.parametrize("failure", [ValueError, RuntimeError])
def test_redo_rolls_back_all_when_revision_transition_fails(rig, monkeypatch, failure):
    tid = redo_pause(rig)
    before = snapshot(rig.ledger, tid)

    def fail_transition(*args):
        raise failure("injected revision transition failure")

    monkeypatch.setattr(rig.ledger, "_transition", fail_transition)
    answer = tw.redo_waiting(rig.ledger, row(rig.ledger, tid))
    assert answer["error"] == "redo_rejected"
    assert "状态没有改动" in answer["reply"]
    assert snapshot(rig.ledger, tid) == before


@pytest.mark.parametrize("state", ["queued", "running", "done", "cancelled"])
def test_redo_revalidates_waiting_inside_transaction(rig, state):
    tid = redo_pause(rig)
    old = row(rig.ledger, tid)
    with rig.ledger.transaction() as db:
        db.execute("UPDATE tasks SET state=? WHERE task_id=?", (state, tid))
    before = snapshot(rig.ledger, tid)
    answer = tw.redo_waiting(rig.ledger, old)
    assert answer["error"] == "redo_rejected"
    assert snapshot(rig.ledger, tid) == before


def test_redo_only_closes_unknown_in_the_current_revision(rig):
    tid = redo_pause(rig)
    with rig.ledger.transaction() as db:
        db.execute("INSERT INTO task_attempts(attempt_id,task_id,revision,state,dispatched_at) "
                   "VALUES('historical-unknown',?,0,'unknown',0)", (tid,))
    answer = tw.redo_waiting(rig.ledger, row(rig.ledger, tid))
    assert answer["task"]["revision"] == 2
    current = rig.ledger.get(tid)
    assert (current.state, current.result_json, current.error, current.retry_after, current.dispatch_ready) == ("queued", None, None, 0, 1)
    assert rig.ledger.attempt("current-unknown").state == "failed"
    assert rig.ledger.attempt("historical-unknown").state == "unknown"
    events = [e for e in rig.ledger.events(tid) if e.event == "redo_closed_unknown_attempt"]
    assert [(e.revision, e.payload["closed"]) for e in events] == [(1, 1)]


def test_redo_rejects_stale_revision_without_mutation(rig):
    tid = redo_pause(rig)
    old = row(rig.ledger, tid)
    with rig.ledger.transaction() as db:
        db.execute("UPDATE tasks SET revision=2 WHERE task_id=?", (tid,))
    before = snapshot(rig.ledger, tid)
    assert tw.redo_waiting(rig.ledger, old)["error"] == "redo_rejected"
    assert snapshot(rig.ledger, tid) == before


@pytest.mark.parametrize("mode,blocked", [("on", True), ("shadow", False), ("off", False)])
def test_rejection_event_only_blocks_on(rig, mode, blocked):
    tid = finished_pause(rig, reason="review_deadline_exceeded")
    with rig.ledger.transaction() as db:
        db.execute("UPDATE tasks SET state='running',error=NULL WHERE task_id=?", (tid,))
    rig.ledger.event(tid, 1, "redteam_rejected", {"attempt_id": "finished", "mode": mode})
    assert rig.ledger.can_deliver(tid, "finished")[0] is not blocked


@pytest.mark.parametrize("waiting_at_write", [True, False])
def test_missing_mode_captures_state_at_write_not_delivery(rig, waiting_at_write):
    tid = finished_pause(rig, reason="review_deadline_exceeded")
    if not waiting_at_write:
        with rig.ledger.transaction() as db:
            db.execute("UPDATE tasks SET state='running',error=NULL WHERE task_id=?", (tid,))
    rig.ledger.event(tid, 1, "redteam_rejected", {"attempt_id": "finished"})
    event = [e for e in rig.ledger.events(tid) if e.event == "redteam_rejected"][-1]
    assert event.payload.get("mode") == ("on" if waiting_at_write else "shadow")
    with rig.ledger.transaction() as db:
        db.execute("UPDATE tasks SET state='done',error=NULL WHERE task_id=?", (tid,))
    assert rig.ledger.can_deliver(tid, "finished")[0] is not waiting_at_write


def test_shadow_rejection_history_does_not_stop_real_delivery(rig, monkeypatch):
    from test_redteam_integration import Allowed, make_gate, RecordingReviewer
    monkeypatch.setenv("JARVIS_REDTEAM_MODE", "shadow")
    monkeypatch.setenv("JARVIS_MEDIA_MODE", "off")
    tid = tw.submit(rig.ledger, "shadow-e2e", "make a report", "web")
    rig.ledger.event(tid, 1, "redteam_rejected", {"mode": "shadow"})
    pool = tw.TaskPool(rig.root, rig.ledger, executor=lambda *_: {"text": "shadow delivery", "executor_model": "test"},
                       gate=lambda _: Allowed(), resources=lambda: 3, poll_seconds=0.01,
                       redteam=make_gate("shadow", reviewer=RecordingReviewer("fail")))
    pool.pump()
    pool.children[tid].join(20)
    assert not pool.children[tid].is_alive()
    task = rig.ledger.get(tid)
    assert task.state == "done"
    assert json.loads(task.result_json)["redteam"]["verdict"] == "fail"
    import chat_launcher
    assert [m["content"] for m in chat_launcher.read_timeline(rig.root)] == ["shadow delivery"]


def test_blocking_worker_rejection_records_explicit_mode(rig, monkeypatch):
    from test_redteam_integration import run_task, make_gate
    monkeypatch.setenv("JARVIS_REDTEAM_MODE", "on")
    monkeypatch.setenv("JARVIS_MEDIA_MODE", "off")
    tid, task = run_task((rig.root, rig.ledger), redteam=make_gate("on", "fail"))
    assert task.state == "waiting_sir"
    events = [e for e in rig.ledger.events(tid) if e.event == "redteam_rejected"]
    assert len(events) == 1
    assert events[0].payload.get("mode") == "on"


@pytest.mark.parametrize("waiting_at_write", [True, False])
def test_old_mode_less_rows_use_historical_state(rig, waiting_at_write):
    import time
    tid = finished_pause(rig, reason="review_deadline_exceeded")
    # Seed the legacy history directly (bypass today's mode-stamping writer).
    with rig.ledger.transaction() as db:
        db.execute("UPDATE tasks SET state='running',error=NULL WHERE task_id=?", (tid,))
    if waiting_at_write:
        rig.ledger.transition(tid, "waiting_sir", "legacy_pause")
    with rig.ledger.transaction() as db:
        # Legacy rows had no mode; the immediately preceding transition is their write-time state.
        db.execute("INSERT INTO task_events(task_id,revision,event,payload,at) VALUES(?,1,'redteam_rejected',?,?)",
                   (tid, json.dumps({"attempt_id": "finished"}), time.time()))
        db.execute("UPDATE tasks SET state='done',error=NULL WHERE task_id=?", (tid,))
    assert TaskLedger(rig.ledger.path).can_deliver(tid, "finished")[0] is not waiting_at_write
