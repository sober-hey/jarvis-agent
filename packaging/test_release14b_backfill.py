"""Backfill CLI regressions; synthetic ledgers only, no credentials or senders."""
import hashlib
import importlib.util
from pathlib import Path

import pytest

import task_workers
from task_ledger import TaskLedger


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "sir_notice_backfill.py"
spec = importlib.util.spec_from_file_location("sir_notice_backfill", SCRIPT)
assert spec is not None and spec.loader is not None
backfill = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backfill)


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.delenv("JARVIS_TASK_LEDGER_DB", raising=False)
    monkeypatch.setenv("JARVIS_SIR_EMAIL", "sir@example.invalid")
    monkeypatch.setenv("JARVIS_SIR_CONFIRM_MAIL", "on")
    return tmp_path, TaskLedger(tmp_path / "task-ledger.db")


def paused(ledger, label, *, lane="background"):
    tid = ledger.create_task(label, label, lane=lane)
    ledger.transition(tid, "running")
    ledger.transition(tid, "waiting_sir")
    return ledger.get(tid)


def effect(ledger, task, state, *, revision=None, state_seq=None,
           kind="sir_notice", task_id=None):
    tid = task.task_id if task_id is None else task_id
    revision = task.revision if revision is None else revision
    seq = task.state_seq if state_seq is None else state_seq
    key = hashlib.sha256(f"{tid}|{revision}|{kind}|{revision}:{seq}".encode()).hexdigest()
    with ledger.transaction() as db:
        db.execute("INSERT INTO task_effects VALUES(?,?,?,?,0,?,0)",
                   (key, tid, revision, kind, state))


def test_dry_run_counts_only_current_uncommitted_notice_keys(data, monkeypatch, capsys):
    root, ledger = data
    paused(ledger, "missing")
    for state in ("committed", "planned", "failed"):
        effect(ledger, paused(ledger, state), state)
    for label, fields in (
        ("old-seq", {"state_seq": 0}),
        ("old-revision", {"revision": 0}),
        ("other-kind", {"kind": "email_send"}),
        ("other-task", {"task_id": "t-other"}),
    ):
        effect(ledger, paused(ledger, label), "committed", **fields)
    paused(ledger, "dialogue", lane="dialogue")
    ledger.create_task("queued", "queued", lane="background")
    opens = []
    real_open = task_workers.open_ledger

    def track_open(root, *, readonly=False):
        opens.append(readonly)
        return real_open(root, readonly=readonly)

    monkeypatch.setattr(task_workers, "open_ledger", track_open)
    monkeypatch.setattr(task_workers, "notify_paused_tasks",
                        lambda *a, **k: pytest.fail("dry-run must not queue drafts"))
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.iterdir()}
    assert backfill.main(["--data-root", str(root), "--dry-run"]) == 0
    output = capsys.readouterr().out
    assert "waiting_sir=8 待补发=7 补发草稿=0" in output
    assert opens == [True]
    # SQLite mode=ro may create WAL/SHM coordination files, not ledger/draft writes.
    assert {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.iterdir()
            if p.name in before} == before
    assert {p.name for p in root.iterdir()} - before.keys() <= {
        "task-ledger.db-wal", "task-ledger.db-shm"}


@pytest.mark.parametrize("uid", [0, 123456])
def test_foreign_owner_refused_before_ledger_open(data, monkeypatch, capsys, uid):
    root, ledger = data
    paused(ledger, "foreign-owner")
    assert root.stat().st_uid != uid
    monkeypatch.setattr(backfill.os, "geteuid", lambda: uid)
    monkeypatch.setattr(task_workers, "open_ledger",
                        lambda *a, **k: pytest.fail("must reject before opening a writable ledger"))
    monkeypatch.setattr(task_workers, "notify_paused_tasks",
                        lambda *a, **k: pytest.fail("must not queue foreign-owned drafts"))
    assert backfill.main(["--data-root", str(root)]) == 2
    assert "属主" in capsys.readouterr().err
    assert not (root / "outbox").exists()


def test_foreign_owner_dry_run_is_readonly(data, monkeypatch, capsys):
    root, ledger = data
    paused(ledger, "readonly-foreign")
    monkeypatch.setattr(backfill.os, "geteuid", lambda: 0)
    real_open = task_workers.open_ledger

    def readonly_open(root, *, readonly=False):
        assert readonly
        return real_open(root, readonly=True)

    monkeypatch.setattr(task_workers, "open_ledger", readonly_open)
    assert backfill.main(["--data-root", str(root), "--dry-run"]) == 0
    assert "待补发=1 补发草稿=0" in capsys.readouterr().out
    assert not (root / "outbox").exists()


def test_owned_root_queues_once_and_dry_run_then_reports_zero(data, capsys):
    root, ledger = data
    task = paused(ledger, "owned")
    assert backfill.main(["--data-root", str(root)]) == 0
    assert "补发草稿=1" in capsys.readouterr().out
    files = sorted(p for p in (root / "outbox").rglob("*") if p.is_file())
    assert files
    with ledger.connection() as db:
        assert db.execute("SELECT state FROM task_effects WHERE task_id=? AND kind='sir_notice'",
                          (task.task_id,)).fetchone()[0] == "committed"
    assert backfill.main(["--data-root", str(root), "--dry-run"]) == 0
    assert "waiting_sir=1 待补发=0 补发草稿=0" in capsys.readouterr().out
    assert backfill.main(["--data-root", str(root)]) == 0
    assert "补发草稿=0" in capsys.readouterr().out
    assert sorted(p for p in (root / "outbox").rglob("*") if p.is_file()) == files
