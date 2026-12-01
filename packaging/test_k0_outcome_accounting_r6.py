"""R6: missing ownership is uncertainty, never proof of non-execution."""
from types import SimpleNamespace

import pytest

from test_k0_outcome_ownership_r5 import rig, insert, legacy_submit


@pytest.mark.parametrize('state', ['SUCCEEDED', 'FAILED', 'UNKNOWN'])
def test_missing_ownership_closes_executed_legacy_review_as_unknown(rig, state, monkeypatch):
    runner, store = rig
    runner.approval_gate = None
    job = 'legacy-missing-r6'
    legacy_submit(runner, monkeypatch, {'job_id': job, 'kind': 'workspace.write',
                   'params': {'path': 'legacy.txt', 'content': 'once'}})
    assert all('k1_review_ids' not in e['payload'] for e in runner.journal.events(job)
               if e['event'] == 'submit')
    insert(store, 'legacy-review', job)
    runner.approval_gate = SimpleNamespace(store=store)
    assert runner.journal.transition(job, state, expect=('PENDING',), effect_applied=1)
    assert runner.harvest_outcomes() == [job]
    assert store.self_reviews(job_id=job)[0]['outcome'] == 'unknown'
    assert runner.harvest_outcomes() == []


def test_explicit_empty_ownership_closes_unowned_review_as_superseded(rig):
    runner, store = rig
    runner.approval_gate = None
    job = 'empty-owner-r6'
    runner.submit({'job_id': job, 'kind': 'workspace.write',
                   'params': {'path': 'empty.txt', 'content': 'once'}})
    submit = next(e for e in runner.journal.events(job) if e['event'] == 'submit')
    assert submit['payload']['k1_review_ids'] == []
    insert(store, 'unowned-review', job)
    runner.approval_gate = SimpleNamespace(store=store)
    assert runner.journal.transition(job, 'SUCCEEDED', expect=('PENDING',), effect_applied=1)
    assert runner.harvest_outcomes() == [job]
    assert store.self_reviews(job_id=job)[0]['outcome'] == 'superseded'


@pytest.mark.parametrize('mode', ['shadow', 'off', 'on'])
@pytest.mark.parametrize('state, expected', [('SUCCEEDED', 'committed'),
                                            ('FAILED', 'failed'), ('UNKNOWN', 'unknown')])
def test_owned_deny_is_accounted_as_execution(rig, monkeypatch, mode, state, expected):
    runner, store = rig
    job = 'owned-deny-r6'
    review_id = 'owned-deny'
    runner.approval_gate = None
    writer = runner.journal._event
    def owned_event(connection, job_id, event, actor, payload, at_ms):
        if event == 'submit':
            payload = {**payload, 'k1_review_ids': [review_id]}
        return writer(connection, job_id, event, actor, payload, at_ms)
    with monkeypatch.context() as patch:
        patch.setattr(runner.journal, '_event', owned_event)
        runner.submit({'job_id': job, 'kind': 'workspace.write',
                       'params': {'path': 'deny.txt', 'content': 'once'}})
    insert(store, review_id, job, decision='deny', mode=mode)
    runner.approval_gate = SimpleNamespace(store=store)
    assert runner.journal.transition(job, state, expect=('PENDING',), effect_applied=1)
    assert runner.harvest_outcomes() == [job]
    assert store.self_reviews(job_id=job)[0]['outcome'] == expected


@pytest.mark.parametrize('mode, expected', [('on', 'superseded'), ('shadow', 'unknown')])
def test_only_blocking_unowned_deny_is_denied(rig, mode, expected):
    runner, store = rig
    job = 'blocked-deny-r6'
    runner.approval_gate = None
    runner.submit({'job_id': job, 'kind': 'workspace.write',
                   'params': {'path': 'blocked.txt', 'content': 'once'}})
    insert(store, 'blocked-review', job, decision='deny', mode=mode)
    runner.approval_gate = SimpleNamespace(store=store)
    assert runner.journal.transition(job, 'SUCCEEDED', expect=('PENDING',))
    assert runner.harvest_outcomes() == [job]
    assert store.self_reviews(job_id=job)[0]['outcome'] == expected
