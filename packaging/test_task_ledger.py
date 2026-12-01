"""P0 persistence/state invariants; all data belongs to pytest's temp directory."""
from concurrent.futures import ThreadPoolExecutor
import sqlite3

import pytest

ledger_module = pytest.importorskip("task_ledger", reason="P0 module absent in unchanged baseline")
TaskLedger = ledger_module.TaskLedger
EDGES = ledger_module.EDGES


def task(ledger):
    ledger.record_inbound("m1", {"text": "A"})
    return ledger.create_task("m1", "A")


def reach(ledger, tid, state):
    if state in {"running", "done", "failed", "waiting_sir"}:
        ledger.transition(tid, "running")
    if state != "queued" and state != "running":
        ledger.transition(tid, state)


@pytest.mark.parametrize("source", EDGES)
@pytest.mark.parametrize("target", EDGES)
def test_state_machine_all_edges(tmp_path, source, target):
    ledger = TaskLedger(tmp_path / "ledger.db")
    tid = task(ledger)
    reach(ledger, tid, source)
    before = ledger.get(tid)
    if target in EDGES[source]:
        ledger.transition(tid, target)
        assert ledger.get(tid).state_seq == before.state_seq + 1
    else:
        with pytest.raises(ledger_module.InvalidTransition):
            ledger.transition(tid, target)
        assert vars(ledger.get(tid)) == vars(before)


def test_concurrent_200_writes_zero_locked(tmp_path):
    path = tmp_path / "ledger.db"
    ledgers = [TaskLedger(path) for _ in range(8)]
    def write(i):
        ledgers[i % 8].record_inbound(str(i), {"text": f"message {i}"})
    with ThreadPoolExecutor(max_workers=32) as pool:
        list(pool.map(write, range(200)))  # any locked/error escapes and fails
    with ledgers[0].connection() as db:
        assert db.execute("SELECT count(*) FROM inbound_messages").fetchone()[0] == 200
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


def test_revision_and_event_atomicity_and_no_decrease(tmp_path):
    ledger = TaskLedger(tmp_path / "ledger.db")
    tid = task(ledger)
    ledger.record_inbound("m2", {"text": "B"})
    assert ledger.bump_revision(tid, "m2", "B") == 2
    assert [r["delta"] for r in ledger.revisions(tid)] == ["A", "B"]
    with pytest.raises(sqlite3.IntegrityError):
        with ledger.transaction() as db:
            db.execute("UPDATE tasks SET revision=1 WHERE task_id=?", (tid,))
    assert ledger.get(tid).revision == 2
    with pytest.raises(sqlite3.IntegrityError):
        with ledger.transaction() as db:
            db.execute("DELETE FROM task_events")
    ledger.transition(tid, "running")
    ledger.transition(tid, "done")
    with pytest.raises(ledger_module.InvalidTransition):
        ledger.bump_revision(tid, "m3", "C")
    assert ledger.get(tid).revision == 2


def test_one_live_attempt_index_and_aborted_not_overwritten(tmp_path):
    ledger = TaskLedger(tmp_path / "ledger.db")
    tid = task(ledger)
    ledger.start_attempt(tid, "a1")
    with pytest.raises(sqlite3.IntegrityError):
        with ledger.transaction() as db:
            db.execute("INSERT INTO task_attempts(attempt_id,task_id,revision,state,dispatched_at) VALUES('a2',?,1,'dispatched',0)", (tid,))
    ledger.finish_attempt("a1", "aborted")
    ledger.finish_attempt("a1", "completed", "late reply")
    assert ledger.attempt("a1").state == "aborted"


def test_recovery_excludes_unknown_and_dispatched(tmp_path):
    ledger = TaskLedger(tmp_path / "ledger.db")
    tid = task(ledger)
    ledger.start_attempt(tid, "a1")
    ledger.bump_revision(tid, "m2", "B")
    assert ledger.recoverable() == []
    ledger.finish_attempt("a1", "unknown")
    assert ledger.recoverable() == []


def test_env_path_and_stable_inbound_identity(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_TASK_LEDGER_DB", str(tmp_path / "override.db"))
    ledger = TaskLedger()
    ledger.record_inbound("same", {"text": "original"})
    ledger.record_inbound("same", {"text": "duplicate"})
    with ledger.connection() as db:
        assert db.execute("SELECT text FROM inbound_messages").fetchone()[0] == "original"


# ------------------------------------------------ S4.3.3 recoverable order

def test_recoverable_orders_by_priority(tmp_path):
    led = TaskLedger(tmp_path / "t.db")
    ids = []
    for i in range(3):
        led.record_inbound(f"m{i}", {"text": f"T{i}"})
        ids.append(led.create_task(f"m{i}", f"T{i}"))
    with led.connection() as db:
        db.execute("UPDATE tasks SET priority_score=? WHERE task_id=?", (1.0, ids[0]))
        db.execute("UPDATE tasks SET priority_score=? WHERE task_id=?", (5.0, ids[1]))
        db.execute("UPDATE tasks SET priority_score=? WHERE task_id=?", (3.0, ids[2]))
        db.commit()
    assert led.recoverable("dialogue") == [ids[1], ids[2], ids[0]]
