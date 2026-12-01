"""Offline notice retries: real SQLite/outbox faults, never a mail/model sender."""
import hashlib
import inspect
import subprocess
import sys
import time
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from email import message_from_bytes, policy

import pytest
import task_workers as tw
from task_ledger import TaskLedger

ENV = {"JARVIS_SIR_EMAIL": "sir@example.invalid", "JARVIS_SIR_CONFIRM_MAIL": "on"}


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.delenv("JARVIS_TASK_LEDGER_DB", raising=False)
    ledger = TaskLedger(tmp_path / "task-ledger.db")
    tid = ledger.create_task("notice", "notice", lane="background")
    ledger.transition(tid, "running")
    ledger.transition(tid, "waiting_sir")
    return tmp_path, ledger, tid


def effects(ledger, tid):
    with ledger.connection() as db:
        return [dict(r) for r in db.execute(
            "SELECT * FROM task_effects WHERE task_id=? AND kind='sir_notice'", (tid,))]


def notify(rig):
    root, ledger, _ = rig
    return tw.notify_paused_tasks(ledger, root, environ=ENV)


def notice_path(rig, seq=1):
    root, ledger, tid = rig
    task = ledger.get(tid)
    return root / "outbox" / f"sir-confirm-{tid}-r{task.revision}-s{task.state_seq}-{seq}.eml"


def test_real_outbox_failure_retries_same_slot_without_skipping_sequence(rig, monkeypatch):
    root, ledger, tid = rig
    blocker = root / "outbox"
    blocker.write_text("not a directory", encoding="utf-8")
    assert notify(rig) == []
    failed = effects(ledger, tid)
    assert len(failed) == 1 and failed[0]["state"] == "failed"
    assert ledger.get(tid).state == "waiting_sir"
    assert any(e.event == "sir_notice_failed" for e in ledger.events(tid))
    # rrel14b M4: a failed notice is retried after the backoff window, not on the
    # next poll -- otherwise an unwritable outbox rewrites the reservation (and
    # used to append an event) every second for as long as it stays broken.
    assert notify(rig) == []
    assert effects(ledger, tid)[0]["state"] == "failed"
    assert len([e for e in ledger.events(tid) if e.event == "sir_notice_failed"]) == 1
    blocker.unlink()
    # 失败本身有界退避（_WAITING_NOTICE_RETRY_SECONDS=300s）：立刻重试仍被压住，
    # 防止 outbox 坏掉时每个 poll 周期都写一次失败事件。
    assert notify(rig) == []
    with ledger.transaction() as db:
        db.execute("UPDATE task_effects SET at=? WHERE task_id=? AND kind='sir_notice'",
                   (time.time() - tw._WAITING_NOTICE_RETRY_SECONDS - 1, tid))
    written = notify(rig)
    assert len(written) == 1, "failed reservation must be retryable after the backoff (real filesystem repaired)"
    assert written == [str(notice_path(rig))]
    mail = message_from_bytes(notice_path(rig).read_bytes(),
                              policy=policy.default)
    assert mail["Message-ID"] == f"<{notice_path(rig).stem}@jarvis.local>"
    assert "第 1 次停下通知" in mail.get_content()
    committed = effects(ledger, tid)
    assert len(committed) == 1 and committed[0]["state"] == "committed"
    assert committed[0]["effect_key"] == failed[0]["effect_key"]
    snapshot = (committed, notice_path(rig).read_bytes(),
                len(ledger.events(tid)))
    assert notify(rig) == []
    assert snapshot == (effects(ledger, tid),
                        notice_path(rig).read_bytes(),
                        len(ledger.events(tid)))


def seed(ledger, tid, state, *, age=0, suffix=None):
    task = ledger.get(tid)
    suffix = suffix or f"{task.revision}:{task.state_seq}"
    key = hashlib.sha256(f"{tid}|{task.revision}|sir_notice|{suffix}".encode()).hexdigest()
    with ledger.transaction() as db:
        db.execute("INSERT INTO task_effects VALUES(?,?,?,?,0,?,?)",
                   (key, tid, task.revision, "sir_notice", state, time.time() - age))
    return key


def test_only_committed_notices_count_toward_sequence(rig):
    root, ledger, tid = rig
    seed(ledger, tid, "committed", suffix="old-committed")
    seed(ledger, tid, "failed", suffix="old-failed")
    seed(ledger, tid, "planned", suffix="old-planned")
    assert notify(rig) == [str(notice_path(rig, 2))]


def test_fresh_planned_is_not_reclaimed_but_stale_is(rig):
    root, ledger, tid = rig
    key = seed(ledger, tid, "planned")
    assert notify(rig) == []
    assert not (root / "outbox").exists()
    with ledger.transaction() as db:
        db.execute("UPDATE task_effects SET at=? WHERE effect_key=?", (time.time() - 3600, key))
    assert notify(rig) == [str(notice_path(rig))]
    assert effects(ledger, tid)[0]["state"] == "committed"


@pytest.mark.parametrize("location", ["", "sent", "failed"])
def test_real_process_death_after_draft_recovers_without_rewrite(rig, location):
    root, ledger, tid = rig
    seed(ledger, tid, "planned", age=3600)
    # Crash a real child immediately after atomic outbox write, before DB commit.
    code = '''import os, sys
from pathlib import Path
from task_api import write_outbox_draft
write_outbox_draft(Path(sys.argv[1]) / "outbox",
 message_id=f"<{sys.argv[3]}@jarvis.local>",
 to_addr="sir@example.invalid", subject="crash receipt", text="durable draft",
 file_stem=sys.argv[3], kind="sir_waiting")
os._exit(37)
'''
    child = subprocess.run([sys.executable, "-c", code, str(root), tid, notice_path(rig).stem],
                           cwd=Path(tw.__file__).parent, timeout=15, capture_output=True)
    assert child.returncode == 37, child.stderr.decode()
    path = notice_path(rig)
    if location:
        destination = path.parent / location
        destination.mkdir()
        path = path.rename(destination / path.name)
    before = (path.read_bytes(), path.stat().st_mtime_ns)
    assert notify(rig) == []  # recovered receipt, not another queued draft
    assert effects(ledger, tid)[0]["state"] == "committed"
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert list((root / "outbox").rglob("*.eml")) == [path]
    assert notify(rig) == []


def test_concurrent_stale_reclaim_has_one_durable_winner(rig):
    root, ledger, tid = rig
    seed(ledger, tid, "planned", age=3600)
    def run(_):
        return tw.notify_paused_tasks(TaskLedger(ledger.path), root, environ=ENV)
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(run, range(6)))
    assert sum(map(len, results)) == 1
    assert len(list((root / "outbox").glob("*.eml"))) == 1
    assert effects(ledger, tid)[0]["state"] == "committed"


@pytest.mark.parametrize("after_write", [False, True])
def test_actual_queue_process_crash_rolls_back_then_recovers(rig, after_write):
    root, ledger, tid = rig
    code = '''import os, sys
from pathlib import Path
import task_api, task_workers
from task_ledger import TaskLedger
real_write = task_api.write_outbox_draft
def crash(*a, **k):
    if sys.argv[3] == "after":
        real_write(*a, **k)
    os._exit(38)
task_api.write_outbox_draft = crash
task_workers.queue_waiting_notice(TaskLedger(Path(sys.argv[1]) / "task-ledger.db"),
 Path(sys.argv[1]), sys.argv[2], environ={"JARVIS_SIR_EMAIL": "sir@example.invalid"})
'''
    child = subprocess.run([sys.executable, "-c", code, str(root), tid,
                            "after" if after_write else "before"],
                           cwd=Path(tw.__file__).parent, timeout=15, capture_output=True)
    assert child.returncode == 38, child.stderr.decode()
    assert effects(ledger, tid) == []  # uncommitted SQLite reservation rolled back
    path = notice_path(rig)
    before = (path.read_bytes(), path.stat().st_mtime_ns) if after_write else None
    assert notify(rig) == ([] if after_write else [str(path)])
    assert effects(ledger, tid)[0]["state"] == "committed"
    if after_write:
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert notify(rig) == []


@pytest.mark.parametrize("change", ["revision", "state_seq", "legacy"])
@pytest.mark.parametrize("location", ["", "sent", "failed"])
def test_crashed_draft_cannot_be_claimed_by_a_different_pause(rig, change, location):
    root, ledger, tid = rig
    old_task = ledger.get(tid)
    # Exercise the real queue transaction and atomic writer, then die before commit.
    code = '''import os, sys
from pathlib import Path
import task_api, task_workers
from task_ledger import TaskLedger
real_write = task_api.write_outbox_draft
def crash(*a, **k):
    real_write(*a, **k)
    os._exit(39)
task_api.write_outbox_draft = crash
task_workers.queue_waiting_notice(TaskLedger(Path(sys.argv[1]) / "task-ledger.db"),
 Path(sys.argv[1]), sys.argv[2], environ={"JARVIS_SIR_EMAIL": "sir@example.invalid"})
'''
    child = subprocess.run([sys.executable, "-c", code, str(root), tid],
                           cwd=Path(tw.__file__).parent, timeout=15, capture_output=True)
    assert child.returncode == 39, child.stderr.decode()
    assert effects(ledger, tid) == [], "crashed reservation must roll back"
    drafts = list((root / "outbox").glob("*.eml"))
    assert len(drafts) == 1
    old = drafts[0]
    if change == "legacy":
        old = old.rename(old.with_name(f"sir-confirm-{tid}-1.eml"))
    if location:
        destination = old.parent / location
        destination.mkdir()
        old = old.rename(destination / old.name)
    before = (old.read_bytes(), old.stat().st_mtime_ns)
    if change == "revision":
        ledger.bump_revision(tid, "correction", "corrected task")
    elif change == "state_seq":
        ledger.transition(tid, "queued")
    if change != "legacy":
        ledger.transition(tid, "running")
        ledger.transition(tid, "waiting_sir")
    current = ledger.get(tid)
    assert current.revision > old_task.revision if change == "revision" else current.revision == old_task.revision
    assert current.state_seq > old_task.state_seq if change != "legacy" else current.state_seq == old_task.state_seq
    written = notify(rig)
    assert len(written) == 1, "another pause/legacy draft must not suppress the current notice"
    new = Path(written[0])
    stem = f"sir-confirm-{tid}-r{current.revision}-s{current.state_seq}-1"
    assert new == root / "outbox" / f"{stem}.eml"
    mail = message_from_bytes(new.read_bytes(), policy=policy.default)
    assert mail["Message-ID"] == f"<{stem}@jarvis.local>"
    if change != "legacy":
        assert mail["Message-ID"] != message_from_bytes(before[0])["Message-ID"]
    assert (old.read_bytes(), old.stat().st_mtime_ns) == before
    assert len(effects(ledger, tid)) == 1
    assert effects(ledger, tid)[0]["revision"] == current.revision
    assert effects(ledger, tid)[0]["state"] == "committed"
    event = [e for e in ledger.events(tid) if e.event == "sir_notice"][-1]
    assert event.revision == current.revision and event.payload["state_seq"] == current.state_seq
    assert event.payload["recovered"] is False
    assert notify(rig) == []
    assert set((root / "outbox").rglob("*.eml")) == {old, new}
    assert (old.read_bytes(), old.stat().st_mtime_ns) == before


@pytest.mark.parametrize("change", ["revision", "state_seq", "legacy"])
def test_in_memory_negative_control_restores_cross_pause_collision(rig, monkeypatch, change):
    source = inspect.getsource(tw.queue_waiting_notice)
    old = '''stem = f"sir-confirm-{tid}-r{row['revision']}-s{row['state_seq']}-{seq}"'''
    assert source.count(old) == 1
    mutant = source.replace(old, 'stem = f"sir-confirm-{tid}-{seq}"')
    namespace = dict(tw.__dict__)
    exec(compile(mutant, "<notice-negative:pause-identity>", "exec"), namespace)
    real_run = subprocess.run

    def run_mutated_child(args, **kwargs):
        args = list(args)
        marker = "real_write = task_api.write_outbox_draft"
        assert marker in args[2]
        args[2] = args[2].replace(marker, f"exec({mutant!r}, task_workers.__dict__)\n" + marker)
        return real_run(args, **kwargs)

    monkeypatch.setattr(tw, "queue_waiting_notice", namespace["queue_waiting_notice"])
    monkeypatch.setattr(subprocess, "run", run_mutated_child)
    with pytest.raises(AssertionError, match="must not suppress the current notice"):
        test_crashed_draft_cannot_be_claimed_by_a_different_pause(rig, change, "sent")


def test_in_memory_negative_controls_kill_each_retry_guard(rig, monkeypatch):
    """Mutate only cloned function globals, never source files or another checkout."""
    reserve_source = inspect.getsource(tw._reserve_waiting_notice)
    queue_source = inspect.getsource(tw.queue_waiting_notice)
    mutants = [
        ("failed retry", "reserve", 'if prior["state"] == "committed" or (',
         'if prior["state"] in {"committed", "failed"} or (',
         lambda local, patch: test_real_outbox_failure_retries_same_slot_without_skipping_sequence(
             local, patch)),
        ("stale reclaim", "reserve", 'now - prior["at"] < _WAITING_NOTICE_LEASE_SECONDS',
         'True', lambda local, patch: test_fresh_planned_is_not_reclaimed_but_stale_is(local)),
        ("committed sequence", "reserve", '"AND state=\'committed\'"',
         '""', lambda local, patch: test_only_committed_notices_count_toward_sequence(local)),
        ("outbox receipt", "queue", 'if (folder / name).is_file()',
         'if False', None),
    ]
    for label, target, old, new, check in mutants:
        source = reserve_source if target == "reserve" else queue_source
        assert source.count(old) == 1, label
        namespace = dict(tw.__dict__)
        exec(compile(source.replace(old, new), f"<notice-negative:{label}>", "exec"), namespace)
        function_name = "_reserve_waiting_notice" if target == "reserve" else "queue_waiting_notice"
        # Each probe needs a separate task/outbox, but no repository copy.
        root = rig[0] / label.replace(" ", "-")
        root.mkdir()
        ledger = TaskLedger(root / "task-ledger.db")
        tid = ledger.create_task(label, label, lane="background")
        ledger.transition(tid, "running")
        ledger.transition(tid, "waiting_sir")
        local = (root, ledger, tid)
        with monkeypatch.context() as patch:
            patch.setattr(tw, function_name, namespace[function_name])
            with pytest.raises(AssertionError):
                if check is not None:
                    check(local, patch)
                else:
                    test_real_process_death_after_draft_recovers_without_rewrite(local, "sent")


def test_concurrent_notice_failure_records_one_event(rig):
    """rrel16j: check-and-insert happen in one write transaction."""
    _, ledger, tid = rig
    task = ledger.get(tid)
    row = {"task_id": tid, "revision": task.revision, "state_seq": task.state_seq}
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: tw._record_notice_failure(ledger, row, "boom"), range(32)))
    assert len([e for e in ledger.events(tid) if e.event == "sir_notice_failed"]) == 1
