"""R9 evidence-first accounting: real SQLite/journal, exhaustive ownership table."""
from types import SimpleNamespace

import pytest
from test_k0_outcome_ownership_r5 import insert, legacy_submit, rig

MODES = ['on', 'shadow', 'off']
DECISIONS = ['allow', 'deny']
OWNERSHIP = ['owned', 'proven_unlisted', 'mixed', 'legacy']
STATES = ['SUCCEEDED', 'FAILED', 'UNKNOWN', 'REJECTED', 'CANCELED']


def expected(mode, decision, ownership, state):
    if mode == 'on' and decision == 'deny' and state in {'REJECTED', 'CANCELED'}:
        return 'denied'
    if ownership == 'owned':
        return {'SUCCEEDED': 'committed', 'FAILED': 'failed'}.get(state, 'unknown')
    if mode == 'on' and ownership == 'proven_unlisted':
        return 'superseded'
    return 'unknown'


@pytest.mark.parametrize('mode', MODES)
@pytest.mark.parametrize('decision', DECISIONS)
@pytest.mark.parametrize('ownership', OWNERSHIP)
@pytest.mark.parametrize('state', STATES)
def test_outcome_matrix(rig, monkeypatch, mode, decision, ownership, state):
    runner, store = rig
    runner.approval_gate = None
    job = 'matrix-r9'
    request = {'job_id': job, 'kind': 'workspace.write',
               'params': {'path': 'matrix.txt', 'content': 'once'}}
    if ownership in {'mixed', 'legacy'}:
        legacy_submit(runner, monkeypatch, request)
    else:
        runner.submit(request)
    if ownership in {'owned', 'mixed'}:
        runner.journal.event(job, 'submit', payload={
            'k1_review_ids': ['matrix-review'] if ownership == 'owned' else []})
    insert(store, 'matrix-review', job, decision=decision, mode=mode)
    runner.approval_gate = SimpleNamespace(store=store)
    assert runner.journal.transition(job, state, expect=('PENDING',),
                                     effect_applied=int(state in {'SUCCEEDED', 'FAILED', 'UNKNOWN'}))
    assert runner.harvest_outcomes() == [job]
    actual = store.self_reviews(job_id=job)[0]['outcome']
    assert actual == expected(mode, decision, ownership, state)
    assert runner.harvest_outcomes() == []


@pytest.mark.parametrize('mode', [None, 'ON', ''])
def test_non_exact_mode_cannot_prove_non_execution(rig, mode):
    runner, store = rig
    runner.approval_gate = None
    runner.submit({'job_id': 'mode-job-r9', 'kind': 'workspace.write',
                   'params': {'path': 'mode.txt', 'content': 'once'}})
    insert(store, 'mode-review', 'mode-job-r9')
    row = store.self_reviews(job_id='mode-job-r9')[0]
    row.update(mode=mode, decision='deny')
    runner.approval_gate = SimpleNamespace(store=store)
    runner._note_owned_outcome('mode-job-r9', state='SUCCEEDED', reviews=[row])
    assert store.self_reviews(job_id='mode-job-r9')[0]['outcome'] == 'unknown'


@pytest.mark.parametrize('state', ['REJECTED', 'CANCELED'])
def test_effect_applied_prevents_false_denied(rig, state):
    runner, store = rig
    runner.approval_gate = None
    runner.submit({'job_id': 'effect-proof-r9', 'kind': 'workspace.write',
                   'params': {'path': 'effect.txt', 'content': 'once'}})
    runner.journal.event('effect-proof-r9', 'submit', payload={'k1_review_ids': ['effect-review']})
    insert(store, 'effect-review', 'effect-proof-r9', decision='deny', mode='on')
    runner.approval_gate = SimpleNamespace(store=store)
    assert runner.journal.transition('effect-proof-r9', state, expect=('PENDING',), effect_applied=1)
    runner.harvest_outcomes()
    assert store.self_reviews(job_id='effect-proof-r9')[0]['outcome'] == 'unknown'


@pytest.mark.parametrize('value', [None, 1, 'review', {}, [1]])
def test_malformed_submit_ownership_is_unknown(rig, value):
    runner, store = rig
    runner.approval_gate = None
    runner.submit({'job_id': 'malformed-r9', 'kind': 'workspace.write',
                   'params': {'path': 'malformed.txt', 'content': 'once'}})
    runner.journal.event('malformed-r9', 'submit', payload={'k1_review_ids': value})
    insert(store, 'malformed-review', 'malformed-r9')
    runner.approval_gate = SimpleNamespace(store=store)
    assert runner.journal.transition('malformed-r9', 'SUCCEEDED', expect=('PENDING',))
    assert runner.harvest_outcomes() == ['malformed-r9']
    assert store.self_reviews(job_id='malformed-r9')[0]['outcome'] == 'unknown'


@pytest.mark.parametrize('mode', MODES)
@pytest.mark.parametrize('decision', DECISIONS)
def test_real_gate_submit_binding(tmp_path, monkeypatch, mode, decision):
    from jarvis.k0.tasks.runner import TaskRunner
    from jarvis.k1_approval_outbox import gate_from_env
    monkeypatch.setenv('JARVIS_REDTEAM_MODE', 'off')
    gate = gate_from_env({'JARVIS_K1_MODE': mode, 'JARVIS_DATA_ROOT': str(tmp_path),
                          'JARVIS_K1_FYI': '0'})
    runner = TaskRunner(tmp_path / 'k0', approval_gate=gate)
    request = ({'job_id': 'gate-binding-r9', 'kind': 'system.maintain',
                'params': {'command': 'restart-unit', 'unit': 'not-whitelisted-r9'}}
               if decision == 'deny' else
               {'job_id': 'gate-binding-r9', 'kind': 'workspace.write',
                'params': {'path': 'notes/r9.txt', 'content': 'once'}})
    view = runner.submit(request)
    if mode == 'off':
        assert gate is None  # off intentionally creates no K1 review at all.
        reviews = []
    else:
        reviews = gate.store.self_reviews(job_id='gate-binding-r9')
        assert len(reviews) == 1
        assert reviews[0]['tier'] == ('deny' if decision == 'deny' else 'auto')
    submits = [e for e in runner.journal.events('gate-binding-r9') if e['event'] == 'submit']
    if mode == 'on' and decision == 'deny':
        assert view['blocked'] is True
        assert submits == []  # no execution owner when interception blocks registration.
    else:
        assert view['state'] == 'PENDING'
        assert submits[0]['payload']['k1_review_ids'] == [r['review_id'] for r in reviews]
        if mode == 'shadow' and decision == 'deny':
            # Observed denial did not intercept; it owns the execution and
            # must remain reconcilable rather than being marked skipped.
            assert reviews[0]['outcome'] == 'planned'
            assert runner.journal.transition('gate-binding-r9', 'SUCCEEDED',
                                             expect=('PENDING',), effect_applied=1)
            runner.harvest_outcomes()
            assert gate.store.self_reviews(job_id='gate-binding-r9')[0]['outcome'] == 'committed'
    if gate:
        gate.store.close()


def test_unknown_budget_and_review_consumers(tmp_path, monkeypatch):
    import json

    from jarvis import k1_self_review
    from jarvis.k0.tasks import runner as module
    from jarvis.k0.tasks.errors import TaskFailure
    from jarvis.k0.tasks.runner import TaskRunner
    from jarvis.k1_approval_outbox import gate_from_env
    monkeypatch.setenv('JARVIS_REDTEAM_MODE', 'off')
    gate = gate_from_env({'JARVIS_K1_MODE': 'on', 'JARVIS_DATA_ROOT': str(tmp_path),
                          'JARVIS_K1_BUDGET_ACTIONS': '1', 'JARVIS_K1_FYI': '0'})
    runner = TaskRunner(tmp_path / 'k0', approval_gate=gate, budget_guard=gate.budget)
    runner.submit({'job_id': 'unknown-budget-r9', 'kind': 'workspace.write',
                   'params': {'path': 'unknown.txt', 'content': 'once'}})
    review = gate.store.self_reviews(job_id='unknown-budget-r9')[0]
    gate.store.update_self_review(review['review_id'], outcome='planned')
    def unknown_handler(request, context):
        context.effect_applied = True
        # Model a lost-worker receipt after dispatch; retain the real budget
        # entry and journal rather than manufacturing outcome/budget rows.
        assert runner.journal.transition(request.job_id, 'UNKNOWN', expect=('RUNNING',),
                                         effect_applied=1)
        raise RuntimeError('execution response lost')
    monkeypatch.setattr(module.handlers, 'run', unknown_handler)
    runner.run('unknown-budget-r9')
    runner.harvest_outcomes()
    assert gate.store.self_reviews(job_id='unknown-budget-r9')[0]['outcome'] == 'unknown'
    assert gate.budget.ledger.get_usage()['actions'] == 1
    assert gate.budget.before_action('k0.workspace.write')['allowed'] is False
    recent = gate.store.recent_same_kind('workspace.write')
    grade = k1_self_review.classify('workspace.write', {'path': 'unknown.txt'},
                                    risk='LOW', operation_type='k0.workspace.write')
    messages = k1_self_review.build_messages(task_kind='workspace.write', params={}, grade=grade,
        risk='LOW', operation_type='k0.workspace.write', irreversible=False, recent=recent)
    payload = json.loads(messages[1]['content'])
    assert payload['execution_accounting']['possibly_executed'] == 1
    assert payload['execution_accounting']['proven_not_executed'] == 0
    assert payload['recent_same_kind'][0]['outcome'] == 'unknown'
    gate.budget.ledger.close()
    gate.store.close()


def test_unknown_feedback_is_possible_execution():
    from mind_governance import k0_feedback
    rows = {'k0_intent': [{'payload': {'job_id': 'unknown-feedback-r9'}}],
            'k0_result': [{'payload': {'job_id': 'unknown-feedback-r9', 'state': 'UNKNOWN',
                                      'effect_applied': True}}]}
    store = SimpleNamespace(entries=lambda category, limit: rows.get(category, []))
    result = k0_feedback(store)['results'][0]
    assert result['possibly_executed'] is True
    assert result['do_not_replay'] is True
    assert result['effect_applied'] is True


def _accounting(recent):
    import json

    from jarvis import k1_self_review
    grade = SimpleNamespace(tier='auto', rule='fixture', reason='fixture')
    messages = k1_self_review.build_messages(
        task_kind='workspace.write', params={}, grade=grade, risk='low',
        operation_type='write', irreversible=False, recent=recent)
    return json.loads(messages[1]['content'])['execution_accounting']


def test_dispatched_cancel_is_not_proven_non_execution(rig):
    """② RUNNING→CANCELED with effect_applied still 0: the handler may have acted."""
    runner, store = rig
    runner.approval_gate = None
    job = 'running-cancel-r9'
    runner.submit({'job_id': job, 'kind': 'workspace.write',
                   'params': {'path': 'canceled.txt', 'content': 'once'}})
    runner.journal.event(job, 'submit', payload={'k1_review_ids': ['cancel-review']})
    insert(store, 'cancel-review', job, decision='deny', mode='on')
    runner.approval_gate = SimpleNamespace(store=store)
    # 'start' is what the real runner writes when it dispatches the handler.
    assert runner.journal.transition(job, 'RUNNING', expect=('PENDING',), event='start')
    assert runner.journal.transition(job, 'CANCELED', expect=('RUNNING',),
                                     event='cancel.effective', effect_applied=0)
    assert runner.harvest_outcomes() == [job]
    assert store.self_reviews(job_id=job)[0]['outcome'] == 'unknown'


def test_replayed_is_not_proven_non_execution():
    """④ A replayed review says nothing about the original attempt."""
    counts = _accounting([{'outcome': 'replayed'}, {'outcome': 'denied'},
                          {'outcome': 'superseded'}, {'outcome': 'unknown'}])
    assert counts['proven_not_executed'] == 2
    assert counts['possibly_executed'] == 2
    assert counts['unknown'] == 1


# ------------------------------------------------------------------ rrtp8
# M3: effect_applied unknown is not zero.
# M4: "never dispatched" needs positive evidence, not a missing event name.


@pytest.mark.parametrize(('applied', 'proven'), [
    (0, True), (False, True),
    (None, False), ('unknown', False), ('0', False), (1, False), (True, False),
])
def test_effect_applied_must_be_a_positive_zero(applied, proven):
    """Only a real zero proves no effect; None/unknown/non-numeric say nothing."""
    from jarvis.k0.tasks.runner import _proven_nonexecution
    assert _proven_nonexecution('REJECTED', {'effect_applied': applied}, False) is proven


@pytest.mark.parametrize('state', ['REJECTED', 'CANCELED'])
def test_non_numeric_effect_applied_is_unknown_and_closes(rig, state):
    """A non-numeric value used to raise inside the pump and leave planned forever."""
    runner, store = rig
    runner.approval_gate = None
    job = 'effect-unknown-r9'
    runner.submit({'job_id': job, 'kind': 'workspace.write',
                   'params': {'path': 'effect-unknown.txt', 'content': 'once'}})
    runner.journal.event(job, 'submit', payload={'k1_review_ids': ['effect-unknown-review']})
    insert(store, 'effect-unknown-review', job, decision='deny', mode='on')
    runner.approval_gate = SimpleNamespace(store=store)
    assert runner.journal.transition(job, state, expect=('PENDING',), effect_applied=0)
    connection = runner.journal._connect()
    try:
        connection.execute("UPDATE k0_jobs SET effect_applied='unknown' WHERE job_id=?", (job,))
        connection.commit()
    finally:
        connection.close()
    # No exception, and the receipt is settled: the old int() coercion threw here.
    assert runner.harvest_outcomes() == [job]
    assert store.self_reviews(job_id=job)[0]['outcome'] == 'unknown'


@pytest.mark.parametrize('marker', ['start', 'dispatch', 'recover', 'resume', 'retry'])
def test_run_without_the_start_event_name_is_not_proven_non_execution(rig, marker):
    """rrtp8 M4: only the name 'start' was checked, so another entry point slipped."""
    from jarvis.k0.tasks.runner import _dispatch_evidence
    runner, store = rig
    runner.approval_gate = None
    job = f'alias-dispatch-{marker}-r9'
    runner.submit({'job_id': job, 'kind': 'workspace.write',
                   'params': {'path': 'alias.txt', 'content': 'once'}})
    runner.journal.event(job, 'submit', payload={'k1_review_ids': [f'alias-{marker}-review']})
    insert(store, f'alias-{marker}-review', job, decision='deny', mode='on')
    runner.approval_gate = SimpleNamespace(store=store)
    # Same terminal pair as the start case, but the dispatch left another trace.
    runner.journal.event(job, f'{marker}.handler', payload={})
    assert runner.journal.transition(job, 'CANCELED', expect=('PENDING',), effect_applied=0)
    events = runner.journal.events(job)
    assert _dispatch_evidence(runner.journal.get(job), events) is True
    runner.harvest_outcomes()
    assert store.self_reviews(job_id=job)[0]['outcome'] == 'unknown'


def test_journal_refuses_a_running_transition_that_is_not_start(rig):
    """rrtp8 M4, enforced where the trace is written: RUNNING must say start."""
    runner, _store = rig
    runner.approval_gate = None
    job = 'unnamed-running-r9'
    runner.submit({'job_id': job, 'kind': 'workspace.write',
                   'params': {'path': 'unnamed.txt', 'content': 'once'}})
    with pytest.raises(ValueError, match='must be journalled as start'):
        runner.journal.transition(job, 'RUNNING', expect=('PENDING',), event='recovered')
    # The job is untouched, so the refusal cannot half-apply.
    assert runner.journal.get(job)['state'] == 'PENDING'
    assert runner.journal.transition(job, 'RUNNING', expect=('PENDING',), event='start')


def test_shadow_registration_failure_reaps_orphan_planned(tmp_path, monkeypatch):
    """③ Shadow receipt whose job never registered has no terminal state to wait for."""
    from jarvis.k0.tasks import runner as runner_module
    from jarvis.k0.tasks.runner import TaskRunner
    from jarvis.k1_approval_outbox import gate_from_env
    monkeypatch.setenv('JARVIS_REDTEAM_MODE', 'off')
    gate = gate_from_env({'JARVIS_K1_MODE': 'shadow', 'JARVIS_DATA_ROOT': str(tmp_path),
                          'JARVIS_K1_FYI': '0'})
    runner = TaskRunner(tmp_path / 'k0', approval_gate=gate)

    def broken(**kwargs):
        raise RuntimeError('registration failed before the submit event')

    monkeypatch.setattr(runner.journal, 'register', broken)
    with pytest.raises(RuntimeError):
        runner.submit({'job_id': 'orphan-r9', 'kind': 'workspace.write',
                       'params': {'path': 'orphan.txt', 'content': 'once'}})
    assert runner.journal.get('orphan-r9') is None
    review = gate.store.self_reviews(job_id='orphan-r9')[0]
    assert review['outcome'] == 'planned'  # the gate receipt survives the failure
    runner.harvest_outcomes()
    # Inside the grace window a submit could still be in flight: never reap early.
    assert gate.store.self_reviews(job_id='orphan-r9')[0]['outcome'] == 'planned'
    gate.store.connection.execute(
        'UPDATE k1_self_reviews SET created_ms=created_ms-? WHERE review_id=?',
        (runner_module.ORPHAN_PLANNED_GRACE_MS + 1, review['review_id']))
    runner.harvest_outcomes()
    assert gate.store.self_reviews(job_id='orphan-r9')[0]['outcome'] == 'unknown'
    runner.harvest_outcomes()  # idempotent once reaped
    assert gate.store.self_reviews(job_id='orphan-r9')[0]['outcome'] == 'unknown'
    gate.store.close()


def test_shadow_planned_receipt_consumers_unchanged(tmp_path, monkeypatch):
    """③ Shadow now records planned instead of skipped: consumer counts must not move."""
    from jarvis.k0.tasks.runner import TaskRunner
    from jarvis.k1_approval_outbox import gate_from_env
    monkeypatch.setenv('JARVIS_REDTEAM_MODE', 'off')
    gate = gate_from_env({'JARVIS_K1_MODE': 'shadow', 'JARVIS_DATA_ROOT': str(tmp_path),
                          'JARVIS_K1_FYI': '0'})
    runner = TaskRunner(tmp_path / 'k0', approval_gate=gate)
    runner.submit({'job_id': 'shadow-consumer-r9', 'kind': 'workspace.write',
                   'params': {'path': 'shadow.txt', 'content': 'once'}})
    review = gate.store.self_reviews(job_id='shadow-consumer-r9')[0]
    assert review['outcome'] == 'planned'
    # Consumer 1: the in-flight retry queue is the only source of closeout rows.
    queued = gate.store.planned_self_reviews(job_id='shadow-consumer-r9')
    assert [row['review_id'] for row in queued] == [review['review_id']]
    # Consumer 2: the review prompt accounting counts planned exactly like skipped.
    assert _accounting([review]) == _accounting([{'outcome': 'skipped'}])
    assert _accounting([review])['possibly_executed'] == 1
    gate.store.close()
