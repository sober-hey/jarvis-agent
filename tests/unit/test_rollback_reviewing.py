"""Rollback uses only temporary journals; never opens the deployed database."""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "rollback_reviewing.py"
sys.path.insert(0, str(ROOT / "src"))


def load_script():
    spec = importlib.util.spec_from_file_location("rollback_reviewing", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def stopped_daemon(tmp_path, monkeypatch):
    import os

    bindir = tmp_path / "fake-bin"
    bindir.mkdir()
    systemctl = bindir / "systemctl"
    systemctl.write_text("#!/bin/sh\nprintf 'inactive\\n'\nexit 3\n")
    systemctl.chmod(0o700)
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ.get("PATH", ""))


@pytest.fixture
def database(tmp_path):
    from jarvis.k0.tasks.journal import Journal

    path = tmp_path / "journal.sqlite3"
    journal = Journal(path)
    # Initialization without any executor or model.
    journal.jobs()
    with sqlite3.connect(path) as db:
        for n in range(125):
            db.execute(
                "INSERT INTO k0_jobs (job_id,kind,request_digest,request_json,state,release,timeout_s,max_output_bytes,origin_json,created_ms,result_json,effect_applied) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    f"job-{n:03}",
                    "test",
                    "d" * 64,
                    "{}",
                    "REVIEWING",
                    "test",
                    1,
                    10,
                    "{}",
                    n,
                    '{"summary":"keep"}',
                    1,
                ),
            )
        db.execute("UPDATE k0_jobs SET state='SUCCEEDED' WHERE job_id='job-124'")
    return path


def snapshot(path):
    with sqlite3.connect(path) as db:
        return db.execute("SELECT * FROM k0_jobs ORDER BY job_id").fetchall(), db.execute(
            "SELECT * FROM k0_job_events ORDER BY seq"
        ).fetchall()


def test_default_dry_run_preserves_every_byte_of_rows(database):
    before = snapshot(database)
    result = load_script().rollback_reviewing(database)
    assert result["matched"] == 124 and result["changed"] == 0
    assert result["dry_run"] is True
    assert snapshot(database) == before


def test_apply_all_rows_preserves_result_and_records_event_idempotently(database):
    result = load_script().rollback_reviewing(database, apply=True)
    assert result["matched"] == result["changed"] == 124
    with sqlite3.connect(database) as db:
        rows = db.execute(
            "SELECT state,result_json,effect_applied,finished_ms FROM k0_jobs WHERE job_id!='job-124'"
        ).fetchall()
        assert all(
            state == "UNKNOWN" and value == '{"summary":"keep"}' and effect == 1 and finished
            for state, value, effect, finished in rows
        )
        events = db.execute("SELECT job_id,event,actor,payload_json FROM k0_job_events").fetchall()
        assert len(events) == 124
        assert all(
            event == "rollback.reviewing"
            and actor == "rollback"
            and json.loads(payload)["from_state"] == "REVIEWING"
            and json.loads(payload)["to_state"] == "UNKNOWN"
            for _, event, actor, payload in events
        )
        assert (
            db.execute("SELECT state FROM k0_jobs WHERE job_id='job-124'").fetchone()[0]
            == "SUCCEEDED"
        )
    before = snapshot(database)
    assert load_script().rollback_reviewing(database, apply=True)["changed"] == 0
    assert snapshot(database) == before


def test_event_failure_rolls_back_entire_batch(database):
    with sqlite3.connect(database) as db:
        db.execute(
            "CREATE TRIGGER fail_event BEFORE INSERT ON k0_job_events WHEN NEW.job_id='job-061' BEGIN SELECT RAISE(ABORT, 'fixture failure'); END"
        )
    before = snapshot(database)
    with pytest.raises(sqlite3.IntegrityError, match="fixture failure"):
        load_script().rollback_reviewing(database, apply=True)
    assert snapshot(database) == before


def test_cli_defaults_to_dry_run_and_requires_explicit_apply(database):
    before = snapshot(database)
    dry = subprocess.run(
        [sys.executable, str(SCRIPT), str(database)], capture_output=True, text=True
    )
    assert dry.returncode == 0, dry.stderr
    assert json.loads(dry.stdout)["changed"] == 0
    assert snapshot(database) == before
    applied = subprocess.run(
        [sys.executable, str(SCRIPT), str(database), "--apply"], capture_output=True, text=True
    )
    assert applied.returncode == 0, applied.stderr
    assert json.loads(applied.stdout)["changed"] == 124


def task_fixture(tmp_path):
    sys.path.insert(0, str(ROOT / "packaging"))
    from task_ledger import TaskLedger

    path = tmp_path / "tasks.sqlite3"
    ledger = TaskLedger(path)
    targets = []
    for kind in ("valid", "stale", "incomplete", "malformed", "ordinary", "done"):
        tid = ledger.create_task(kind, kind, lane="background")
        ledger.transition(tid, "running")
        aid = "attempt-" + kind
        with ledger.transaction() as db:
            db.execute(
                "INSERT INTO task_attempts(attempt_id,task_id,revision,state,dispatched_at,outbound_text) VALUES(?,?,?,?,?,?)",
                (aid, tid, 1, "dispatched" if kind == "incomplete" else "completed", 1, "preserve"),
            )
        if kind == "malformed":
            with ledger.transaction() as db:
                db.execute(
                    "INSERT INTO task_events(task_id,revision,event,payload,at) VALUES(?,1,'review_pending','[]',1)",
                    (tid,),
                )
        elif kind != "ordinary":
            rev = 0 if kind == "stale" else 1
            result = {"attempt_id": aid, "revision": rev, "text": "preserve"}
            ledger.event(tid, rev, "review_pending", {"attempt_id": aid, "result": result})
        if kind == "done":
            ledger.transition(tid, "done")
        targets.append(tid)
    return path, targets


def task_snapshot(path):
    with sqlite3.connect(path) as db:
        return tuple(
            db.execute(f"SELECT * FROM {table}").fetchall()
            for table in ("tasks", "task_attempts", "task_events")
        )


def test_taskpool_quarantine_valid_checkpoint_only(database, tmp_path):
    tasks, ids = task_fixture(tmp_path)
    before = task_snapshot(tasks)
    mod = load_script()
    dry = mod.rollback_reviewing(database, task_database=tasks)
    assert dry["task_matched"] == 1 and dry["task_changed"] == 0
    assert task_snapshot(tasks) == before
    changed = mod.rollback_reviewing(database, apply=True, task_database=tasks)
    assert changed["task_changed"] == 1
    with sqlite3.connect(tasks) as db:
        rows = dict(db.execute("SELECT task_id,state FROM tasks"))
        assert rows[ids[0]] == "waiting_sir"
        assert all(rows[tid] == "running" for tid in ids[1:-1])
        assert rows[ids[-1]] == "done"
        event, payload = db.execute(
            "SELECT event,payload FROM task_events WHERE event='rollback.reviewing'"
        ).fetchone()
        assert json.loads(payload)["attempt_id"] == "attempt-valid"
        assert json.loads(payload)["to_state"] == "waiting_sir"
    assert task_snapshot(tasks)[1] == before[1]
    after = task_snapshot(tasks)
    assert mod.rollback_reviewing(database, apply=True, task_database=tasks)["task_changed"] == 0
    assert task_snapshot(tasks) == after


def test_taskpool_event_failure_rolls_back_both_databases(database, tmp_path):
    tasks, _ = task_fixture(tmp_path)
    with sqlite3.connect(tasks) as db:
        db.execute(
            "CREATE TRIGGER fail_rollback BEFORE INSERT ON task_events WHEN NEW.event='rollback.reviewing' BEGIN SELECT RAISE(ABORT,'task receipt failed'); END"
        )
    before, task_before = snapshot(database), task_snapshot(tasks)
    with pytest.raises(sqlite3.IntegrityError, match="task receipt failed"):
        load_script().rollback_reviewing(database, apply=True, task_database=tasks)
    assert snapshot(database) == before
    assert task_snapshot(tasks) == task_before


def k1_fixture(tmp_path):
    from jarvis.k1_approval_outbox import ApprovalStore

    path = tmp_path / "approvals.sqlite3"
    with ApprovalStore(path) as store:
        for n in range(27):
            store.insert_self_review(
                review_id=f"r-{n}",
                job_id="job-000",
                task_kind="test",
                operation_type="test",
                target="fixture",
                risk="low",
                tier="test",
                rule="test",
                rule_reason="offline",
                mode="on",
                irreversible=True,
                decision="execute",
                outcome="planned",
            )
        for review_id, job_id, outcome in (
            ("finished", "job-000", "committed"),
            ("other", "job-124", "planned"),
        ):
            store.insert_self_review(
                review_id=review_id,
                job_id=job_id,
                task_kind="test",
                operation_type="test",
                target="fixture",
                risk="low",
                tier="test",
                rule="test",
                rule_reason="offline",
                mode="on",
                irreversible=True,
                decision="execute",
                outcome=outcome,
            )
    return path


def k1_snapshot(path):
    with sqlite3.connect(path) as db:
        return (
            db.execute("SELECT * FROM k1_self_reviews ORDER BY id").fetchall(),
            db.execute("SELECT * FROM k1_events ORDER BY id").fetchall(),
        )


def test_k1_all_planned_receipts_backfilled_unknown(database, tmp_path):
    k1 = k1_fixture(tmp_path)
    before = k1_snapshot(k1)
    mod = load_script()
    assert mod.rollback_reviewing(database, k1_database=k1)["k1_matched"] == 27
    assert k1_snapshot(k1) == before
    assert mod.rollback_reviewing(database, apply=True, k1_database=k1)["k1_changed"] == 27
    with sqlite3.connect(k1) as db:
        rows = dict(db.execute("SELECT review_id,outcome FROM k1_self_reviews"))
        assert all(rows[f"r-{n}"] == "unknown" for n in range(27))
        assert rows["other"] == "planned" and rows["finished"] == "committed"
        events = db.execute("SELECT approval_id,event,payload_json FROM k1_events").fetchall()
        assert len(events) == 27
        assert all(
            event == "self_review.outcome"
            and json.loads(raw)["error_code"] == "rollback_reviewing"
            and json.loads(raw)["state"] == "UNKNOWN"
            for _, event, raw in events
        )
    after = k1_snapshot(k1)
    assert mod.rollback_reviewing(database, apply=True, k1_database=k1)["k1_changed"] == 0
    assert k1_snapshot(k1) == after


def test_k1_second_apply_repairs_omitted_ledger_only_for_rollback_unknown(database, tmp_path):
    k1 = k1_fixture(tmp_path)
    mod = load_script()
    assert mod.rollback_reviewing(database, apply=True)["changed"] == 124
    with sqlite3.connect(database) as db:
        db.execute(
            "UPDATE k0_jobs SET state='UNKNOWN',error_code='unrelated' WHERE job_id='job-124'"
        )
    before, k1_before = snapshot(database), k1_snapshot(k1)
    assert mod.rollback_reviewing(database, k1_database=k1)["k1_matched"] == 27
    assert snapshot(database) == before and k1_snapshot(k1) == k1_before
    repaired = mod.rollback_reviewing(database, apply=True, k1_database=k1)
    assert repaired["changed"] == 0 and repaired["k1_changed"] == 27
    assert snapshot(database) == before
    with sqlite3.connect(k1) as db:
        rows = dict(db.execute("SELECT review_id,outcome FROM k1_self_reviews"))
        assert all(rows[f"r-{n}"] == "unknown" for n in range(27))
        assert rows["other"] == "planned" and rows["finished"] == "committed"
    after = k1_snapshot(k1)
    assert mod.rollback_reviewing(database, apply=True, k1_database=k1)["k1_changed"] == 0
    assert k1_snapshot(k1) == after


def test_k1_event_failure_rolls_back_all(database, tmp_path):
    k1 = k1_fixture(tmp_path)
    with sqlite3.connect(k1) as db:
        db.execute(
            "CREATE TRIGGER fail_outcome BEFORE INSERT ON k1_events BEGIN SELECT RAISE(ABORT,'k1 receipt failed'); END"
        )
    before, k1_before = snapshot(database), k1_snapshot(k1)
    with pytest.raises(sqlite3.IntegrityError, match="k1 receipt failed"):
        load_script().rollback_reviewing(database, apply=True, k1_database=k1)
    assert snapshot(database) == before and k1_snapshot(k1) == k1_before


@pytest.mark.parametrize("status,code", [("active", 0), ("activating", 0), ("", 1)])
def test_cli_refuses_apply_unless_daemon_proven_stopped(database, tmp_path, status, code):
    systemctl = tmp_path / "fake-bin" / "systemctl"
    marker = tmp_path / "systemctl-args"
    systemctl.write_text(
        f"#!/bin/sh\nprintf '%s\\n' \"$*\" > '{marker}'\nprintf '%s\\n' '{status}'\nexit {code}\n"
    )
    before = snapshot(database)
    run = subprocess.run(
        [sys.executable, str(SCRIPT), str(database), "--apply"], capture_output=True, text=True
    )
    assert run.returncode != 0
    assert "jarvis-daemon" in run.stderr
    assert marker.read_text().strip() == "is-active jarvis-daemon"
    assert snapshot(database) == before
    dry = subprocess.run(
        [sys.executable, str(SCRIPT), str(database)], capture_output=True, text=True
    )
    assert dry.returncode == 0


def test_cli_explicit_task_and_k1_paths(database, tmp_path):
    tasks, ids = task_fixture(tmp_path)
    k1 = k1_fixture(tmp_path)
    run = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            str(database),
            "--apply",
            "--task-database",
            str(tasks),
            "--k1-database",
            str(k1),
        ],
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, run.stderr
    result = json.loads(run.stdout)
    assert result["task_changed"] == 1 and result["k1_changed"] == 27


@pytest.mark.parametrize("remaining", [0.01, 59.99, 60.0, 60.01, 60.99])
def test_primary_minimum_budget_never_spends_fallback_reserve(monkeypatch, remaining):
    sys.path.insert(0, str(ROOT / "packaging"))
    import redteam_gate as rg

    monkeypatch.setattr(rg.redteam_pin, "TOTAL_TIMEOUT_S", remaining)
    monkeypatch.setattr(rg.time, "monotonic", lambda: 0.0)
    calls = []

    def dispatch(call, *, timeout_s, **kwargs):
        calls.append((kwargs["model"], timeout_s))
        return json.dumps({"verdict": "pass", "findings": [], "reason": "offline"})

    monkeypatch.setattr(rg, "_call_with_deadline", dispatch)
    report = rg.review("review", "ordinary artifact", sign=False)
    assert calls == [(rg.redteam_pin.FALLBACK_MODEL, remaining)]
    assert report["attempts"][0]["unavailable"] == "insufficient_primary_budget"
    assert report["attempts"][0].get("abandoned") is not True


def test_primary_minimum_budget_exact_boundary_dispatches(monkeypatch):
    sys.path.insert(0, str(ROOT / "packaging"))
    import redteam_gate as rg

    monkeypatch.setattr(rg.redteam_pin, "TOTAL_TIMEOUT_S", 61.0)
    monkeypatch.setattr(rg.time, "monotonic", lambda: 0.0)
    calls = []

    def dispatch(call, *, timeout_s, **kwargs):
        calls.append((kwargs["model"], timeout_s))
        return json.dumps({"verdict": "pass", "findings": [], "reason": "offline"})

    monkeypatch.setattr(rg, "_call_with_deadline", dispatch)
    rg.review("review", "ordinary artifact", sign=False)
    assert calls == [(rg.redteam_pin.MODEL, 1.0)]


def test_missing_database_is_not_created(tmp_path):
    path = tmp_path / "absent.sqlite3"
    with pytest.raises(sqlite3.OperationalError):
        load_script().rollback_reviewing(path, apply=True)
    assert not path.exists()
