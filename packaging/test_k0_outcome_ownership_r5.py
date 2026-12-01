"""R5: exact receipt ownership, bounded SQL queue, best-effort delivery."""
import json
from types import SimpleNamespace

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

from jarvis.k0.tasks.runner import TaskRunner
from jarvis.k0.tasks.errors import TaskRejected
from jarvis.k0.tasks.paths import Workspace
from jarvis.k1_approval_outbox import ApprovalStore, K1ApprovalGate
from k0_tasks_runtime import K0TaskService


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setenv('JARVIS_REDTEAM_MODE', 'off')
    store = ApprovalStore(tmp_path / 'approvals.sqlite')
    gate = K1ApprovalGate(store, mode='on', outbox_dir=tmp_path / 'outbox', fyi_enabled=False)
    runner = TaskRunner(tmp_path / 'k0', approval_gate=gate)
    yield runner, store
    assert runner.wait_redteam(5)
    store.close()


def insert(store, review_id, job_id, *, decision='allow', outcome='planned', mode='on'):
    store.insert_self_review(review_id=review_id, job_id=job_id,
        task_kind='workspace.write', operation_type='write', target=job_id,
        risk='low', tier='allow', rule='fixture', rule_reason='fixture',
        mode=mode, irreversible=True, decision=decision, outcome=outcome)


def test_only_atomic_submit_owner_can_be_committed(rig):
    runner, store = rig
    job = 'ownership-r5'
    runner.submit({'job_id': job, 'kind': 'workspace.write',
        'params': {'path': 'owner.txt', 'content': 'one'}})
    winners = store.self_reviews(job_id=job)
    assert len(winners) == 1
    winner = winners[0]['review_id']
    # Reversible workspace writes are normally skipped; model a lost receipt
    # for this genuinely registered execution owner, retaining decision=execute.
    store.update_self_review(winner, outcome='planned')
    assert any(winner in e['payload'].get('k1_review_ids', [])
               for e in runner.journal.events(job) if e['event'] == 'submit')
    insert(store, 'loser', job)
    insert(store, 'deny', job, decision='deny')
    assert runner.journal.transition(job, 'SUCCEEDED', expect=('PENDING',), effect_applied=1)
    assert runner.harvest_outcomes() == [job]
    outcomes = {r['review_id']: r['outcome'] for r in store.self_reviews(job_id=job)}
    assert outcomes == {winner: 'committed', 'loser': 'superseded', 'deny': 'superseded'}
    assert runner.harvest_outcomes() == []


def legacy_submit(runner, monkeypatch, request):
    """Write a real old-format submit without modifying append-only history."""
    event_writer = runner.journal._event
    def old_event(connection, job_id, event, actor, payload, at_ms):
        payload = dict(payload)
        if event == 'submit':
            payload.pop('k1_review_ids', None)
        return event_writer(connection, job_id, event, actor, payload, at_ms)
    with monkeypatch.context() as patch:
        patch.setattr(runner.journal, '_event', old_event)
        return runner.submit(request)


def test_legacy_unbound_review_is_not_guessed_as_winner(rig, monkeypatch):
    runner, store = rig
    runner.approval_gate = None
    legacy_submit(runner, monkeypatch, {'job_id': 'legacy-r5', 'kind': 'workspace.write',
        'params': {'path': 'legacy.txt', 'content': 'one'}})
    insert(store, 'unbound', 'legacy-r5')
    runner.approval_gate = SimpleNamespace(store=store)
    assert runner.journal.transition('legacy-r5', 'SUCCEEDED', expect=('PENDING',))
    runner.harvest_outcomes()
    assert store.self_reviews(job_id='legacy-r5')[0]['outcome'] == 'unknown'


def test_sql_reads_only_planned_and_caps_result_queue(rig, monkeypatch):
    runner, store = rig
    for index in range(1000):
        insert(store, 'history-' + str(index), 'missing', outcome='committed')
    for index in range(405):
        insert(store, 'pending-' + str(index), 'missing')
    queries = []
    store.connection.set_trace_callback(queries.append)
    monkeypatch.setattr(store, 'self_reviews', lambda **kw: pytest.fail('all-history read'))
    first = store.planned_self_reviews(limit=999999)
    assert len(first) == 200 and all(r['outcome'] == 'planned' for r in first)
    runner.harvest_outcomes()
    cursor1 = runner._outcome_cursor
    runner.harvest_outcomes()
    cursor2 = runner._outcome_cursor
    runner.harvest_outcomes()
    cursor3 = runner._outcome_cursor
    assert cursor1 < cursor2 < cursor3
    runner.harvest_outcomes()
    assert runner._outcome_cursor == cursor1
    selects = [q for q in queries if 'SELECT * FROM k1_self_reviews' in q]
    assert selects and all("outcome='planned'" in q and 'LIMIT 200' in q for q in selects)


def test_registration_cleanup_error_preserves_original_conflict(rig, monkeypatch):
    runner, store = rig
    def conflict(**kw):
        raise TaskRejected('request_conflict', 'injected registration conflict')
    def unavailable(*a, **kw):
        raise OSError('injected cleanup outage')
    monkeypatch.setattr(runner.journal, 'register', conflict)
    monkeypatch.setattr(store, 'finish_planned_self_review', unavailable)
    with pytest.raises(TaskRejected) as exc:
        runner.submit({'job_id': 'cleanup-r5', 'kind': 'workspace.write',
            'params': {'path': 'cleanup.txt', 'content': 'one'}})
    assert exc.value.code == 'request_conflict'


@pytest.mark.parametrize('operation', ['ensure_dir', 'open_parent'])
def test_directory_close_failure_transfers_fd_ownership_first(tmp_path, monkeypatch, operation):
    import os
    import jarvis.k0.tasks.paths as paths
    workspace = Workspace(tmp_path / 'workspace', create=True)
    parent, child = 12345, 23456  # synthetic: never operate on real descriptors
    monkeypatch.setattr(workspace, '_open_root', lambda: parent)
    monkeypatch.setattr(workspace, '_descend', lambda *a, **kw: child)
    closes = []
    def close(fd):
        closes.append(fd)
        if fd == parent:
            raise OSError('injected parent close error')
    monkeypatch.setattr(paths.os, 'close', close)
    with pytest.raises(OSError, match='injected parent'):
        if operation == 'ensure_dir':
            workspace.ensure_dir('child')
        else:
            workspace._open_parent(('child', 'leaf'), create=True)
    assert closes == [parent, child]


@pytest.mark.parametrize('pump', ['harvest', 'deliver_only'])
def test_reconcile_exception_does_not_block_delivery(rig, monkeypatch, pump):
    runner, _ = rig
    def broken():
        raise OSError('injected reconciliation failure')
    monkeypatch.setattr(runner, 'harvest_outcomes', broken)
    delivered = []
    dispatch = SimpleNamespace(run=lambda **kw: [],
        deliver=lambda sink, **kw: delivered.append(True) or 1)
    service = K0TaskService(runner, session_id='r5', dispatch=dispatch)
    mind = SimpleNamespace(append=lambda *a, **kw: None, entries=lambda *a: [])
    kwargs = {'max_jobs': 0} if pump == 'harvest' else {}
    result = getattr(service, pump)(mind, **kwargs)
    assert delivered == [True]
    assert (result['delivered'] if isinstance(result, dict) else result) == 1
