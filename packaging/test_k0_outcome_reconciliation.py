"""R4 medium4: repair lost K0 -> K1 terminal receipts, never replay execution.

Real SQLite journals and ApprovalStore; the unmodified runner is the RED control.
"""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import sys as _sys
import pathlib as _pathlib
_src = str(_pathlib.Path(__file__).resolve().parents[1] / "src")
while _src in _sys.path:
    _sys.path.remove(_src)
_sys.path.insert(0, _src)
_j = _sys.modules.get("jarvis")
if _j is not None and not hasattr(_j, "__path__"):
    del _sys.modules["jarvis"]

from jarvis.k0.tasks.runner import TaskRunner
from jarvis.k1_approval_outbox import ApprovalStore, K1ApprovalGate
from k0_tasks_runtime import K0TaskService


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setenv('JARVIS_REDTEAM_MODE', 'off')
    store = ApprovalStore(tmp_path / 'k1.sqlite')
    gate = K1ApprovalGate(store, mode='on', outbox_dir=tmp_path / 'outbox', fyi_enabled=False)
    runner = TaskRunner(tmp_path / 'k0')

    def seed(job_id='orphan', *, state='REVIEWING', outcome='planned'):
        job_id = 'outcome-' + job_id
        runner.submit({'job_id': job_id, 'kind': 'workspace.write',
                       'params': {'path': job_id + '.txt', 'content': 'once'}})
        if state != 'PENDING':
            # A job only reaches RUNNING through a journalled dispatch: since
            # rrtp8 the journal refuses a RUNNING transition without `start`.
            assert runner.journal.transition(
                job_id, state, expect=('PENDING',),
                event='start' if state == 'RUNNING' else None,
                result_json=json.dumps({'summary': 'original output'}), effect_applied=1)
        store.insert_self_review(review_id='review-' + job_id, job_id=job_id,
            task_kind='workspace.write', operation_type='write', target=job_id,
            risk='low', tier='allow', rule='fixture', rule_reason='fixture',
            mode='on', irreversible=True, decision='allow', outcome=outcome)
        # Fixture represents a persisted execution-owner binding (r5 contract).
        runner.journal.event(job_id, 'submit', actor='fixture',
            payload={'k1_review_ids': ['review-' + job_id]})
        return job_id

    yield runner, gate, store, seed
    assert runner.wait_redteam(5)
    store.close()


def receipts(store):
    return [dict(row) for row in store.connection.execute(
        "SELECT * FROM k1_events WHERE event='self_review.outcome' ORDER BY id")]


def service(runner):
    def no_execution(*_args, **_kwargs):
        pytest.fail('compensation must not replay execution')
    runner.run = no_execution
    dispatch = SimpleNamespace(run=no_execution, deliver=lambda *_args, **_kwargs: 0)
    return K0TaskService(runner, session_id='reconcile', dispatch=dispatch)


@pytest.mark.parametrize('pump', ['harvest', 'deliver_only'])
@pytest.mark.parametrize('state,outcome', [
    ('SUCCEEDED', 'committed'), ('FAILED', 'failed'), ('UNKNOWN', 'unknown'),
    ('CANCELED', 'unknown'), ('REJECTED', 'unknown'),
])
def test_lost_first_notification_is_repaired_idempotently(rig, monkeypatch, pump, state, outcome):
    runner, gate, store, seed = rig
    job_id = seed()
    runner.approval_gate = gate
    original = store.finish_planned_self_review
    attempts = []

    def fail_first(*args, **kwargs):
        attempts.append(args[0])
        if len(attempts) == 1:
            raise OSError('injected first K1 notification failure')
        return original(*args, **kwargs)

    monkeypatch.setattr(store, 'finish_planned_self_review', fail_first)
    error = None if state == 'SUCCEEDED' else 'fixture-' + state.lower()
    runner._finish(job_id, state, actor='test', event='finish', error_code=error,
                   effect_applied=True, result={'summary': 'original output'})
    terminal = runner.journal.get(job_id)
    assert terminal['state'] == state
    assert store.self_reviews(job_id=job_id)[0]['outcome'] == 'planned'
    assert receipts(store) == []
    assert any(e['event'] == 'self_review.note_failed' for e in runner.journal.events(job_id))

    # Restart the runner/service: no process-local retry queue may be required.
    restarted = TaskRunner(runner.root, approval_gate=gate)
    svc = service(restarted)
    mind = SimpleNamespace(append=lambda *_args, **_kwargs: None, entries=lambda *_args: [])
    kwargs = {'max_jobs': 0} if pump == 'harvest' else {}
    getattr(svc, pump)(mind, **kwargs)
    assert store.self_reviews(job_id=job_id)[0]['outcome'] == outcome
    first_receipts = receipts(store)
    assert len(first_receipts) == 1
    assert json.loads(first_receipts[0]['payload_json']) == {
        'state': state, 'error_code': error, 'outcome': outcome}
    assert restarted.journal.get(job_id) == terminal
    for _ in range(3):
        getattr(svc, pump)(mind, **kwargs)
    assert receipts(store) == first_receipts
    assert attempts == ['review-outcome-orphan', 'review-outcome-orphan']


def test_scan_skips_nonterminal_and_missing_jobs_and_old_final_receipts(rig):
    runner, gate, store, seed = rig
    for state in ('PENDING', 'RUNNING', 'REVIEWING'):
        seed(state.lower(), state=state)
    seed('final', state='SUCCEEDED', outcome='committed')
    seed('missing')
    store.update_self_review('review-outcome-missing', job_id='not-in-k0')
    runner.approval_gate = gate
    before = store.self_reviews(limit=100)
    assert runner.harvest_outcomes() == []
    assert store.self_reviews(limit=100) == before
    assert receipts(store) == []


def test_old_orphan_is_not_starved_by_newer_rows_and_transient_retry(rig, monkeypatch):
    runner, gate, store, seed = rig
    seed('old', state='SUCCEEDED')
    for index in range(55):
        seed('new-' + str(index), state='SUCCEEDED', outcome='committed')
    seed('other', state='FAILED')
    runner.approval_gate = gate
    original = runner._note_owned_outcome
    failed = []

    def fail_old_once(job_id, **kwargs):
        if job_id == 'outcome-old' and not failed:
            failed.append(job_id)
            raise OSError('temporary K1 outage during compensation')
        return original(job_id, **kwargs)

    monkeypatch.setattr(runner, '_note_owned_outcome', fail_old_once)
    assert runner.harvest_outcomes() == ['outcome-other']
    assert store.self_reviews(job_id='outcome-old')[0]['outcome'] == 'planned'
    assert runner.harvest_outcomes() == ['outcome-old']
    assert runner.harvest_outcomes() == []
    assert len(receipts(store)) == 2
