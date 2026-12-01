"""Durable review recovery guards; no providers or external deliveries."""
import json
import os
import time
from types import SimpleNamespace

import pytest
import task_workers as tw
from test_task_review_parallel import env, make_pool, join, checkpoint


def test_recovery_delivery_exception_is_not_retried(env, monkeypatch):
    _, ledger, _ = env
    tid = tw.submit(ledger, 'delivery failure', 'brief', 'web')
    checkpoint(ledger, tid)
    reviews, sends = [], []
    def send(*_):
        sends.append(1)
        raise RuntimeError('after external send')
    monkeypatch.setattr(tw, 'deliver', send)
    pool = make_pool(env, lambda *_: pytest.fail('execution replay'),
                     SimpleNamespace(mode='shadow', check=lambda **_: reviews.append(1)))
    for _ in range(6):
        pool.pump()
        join(pool)
    assert ledger.get(tid).state == 'waiting_sir'
    assert len(sends) == 1
    assert len(reviews) == 1
    assert any(e.event == 'delivery_unknown' for e in ledger.events(tid))


def test_review_retry_limit_survives_new_pool(env, monkeypatch):
    _, ledger, _ = env
    if os.environ.get('JARVIS_TEST_TASK_REVIEW_NEGATIVE_UNBOUNDED') == '1':
        monkeypatch.setattr(tw, 'REVIEW_ATTEMPT_LIMIT', 1000000)
    tid = tw.submit(ledger, 'review failures', 'brief', 'web')
    checkpoint(ledger, tid)
    calls = []
    def broken(*_, **__):
        calls.append(1)
        raise RuntimeError('worker outer failure')
    monkeypatch.setattr(tw.TaskPool, '_review_attempt', broken, raising=False)
    for _ in range(7):
        pool = make_pool(env, lambda *_: pytest.fail('execution replay'), None)
        pool.pump()
        join(pool)
    assert len(calls) == 3
    assert ledger.get(tid).state == 'waiting_sir'


def test_delivery_started_checkpoint_never_reissues_send(env, monkeypatch):
    _, ledger, deliveries = env
    tid = tw.submit(ledger, 'already sent', 'brief', 'web')
    checkpoint(ledger, tid)
    ledger.event(tid, 1, 'review_delivery_started', {'attempt_id': 'finished'})
    pool = make_pool(env, lambda *_: pytest.fail('execution replay'), None)
    pool.pump()
    join(pool)
    assert deliveries == []
    assert ledger.get(tid).state == 'waiting_sir'


def test_checkpoint_total_deadline_does_not_reset(env, monkeypatch):
    _, ledger, deliveries = env
    tid = tw.submit(ledger, 'expired', 'brief', 'web')
    result = checkpoint(ledger, tid)
    ledger.event(tid, 1, 'review_pending', {'attempt_id': 'finished', 'result': result,
                 'review_started_at': time.time() - 601, 'review_mode': 'shadow'})
    calls = []
    pool = make_pool(env, lambda *_: pytest.fail('execution replay'),
                     SimpleNamespace(mode='shadow', check=lambda **_: calls.append(1)))
    pool.pump()
    join(pool)
    assert calls == deliveries == []
    assert ledger.get(tid).state == 'waiting_sir'


@pytest.mark.parametrize('current', ['off', 'shadow'])
def test_recovery_cannot_downgrade_checkpoint_on(env, monkeypatch, current):
    _, ledger, deliveries = env
    tid = tw.submit(ledger, 'on requirement', 'brief', 'web')
    result = checkpoint(ledger, tid)
    ledger.event(tid, 1, 'review_pending', {'attempt_id': 'finished', 'result': result,
                 'review_mode': 'on', 'review_started_at': time.time()})
    monkeypatch.setenv('JARVIS_REDTEAM_MODE', current)
    gate = None if current == 'off' else SimpleNamespace(mode=current, check=lambda **_: None)
    pool = make_pool(env, lambda *_: pytest.fail('execution replay'), gate)
    pool.pump()
    join(pool)
    assert deliveries == []
    assert ledger.get(tid).state == 'waiting_sir'


def test_execution_records_review_mode_in_checkpoint(env, monkeypatch):
    _, ledger, _ = env
    tid = tw.submit(ledger, 'mode checkpoint', 'brief', 'web')
    def execute(*_):
        monkeypatch.setenv('JARVIS_REDTEAM_MODE', 'off')
        return {'text': 'result'}
    monkeypatch.setenv('JARVIS_REDTEAM_MODE', 'on')
    pool = make_pool(env, execute, SimpleNamespace(mode='off', check=lambda **_: None))
    pool.pump()
    join(pool)
    payload = next(e.payload for e in ledger.events(tid) if e.event == 'review_pending')
    if isinstance(payload, str):
        payload = json.loads(payload)
    assert payload['review_mode'] == 'on'


def test_prior_delivery_effect_is_never_sent_again(env):
    _, ledger, deliveries = env
    tid = tw.submit(ledger, 'effect exists', 'brief', 'web')
    checkpoint(ledger, tid)
    task = ledger.get(tid)
    assert tw.reserve_effect(ledger, task, 'finished', 'web_post')
    pool = make_pool(env, lambda *_: pytest.fail('execution replay'), None)
    pool.pump()
    join(pool)
    assert deliveries == []
    assert ledger.get(tid).state == 'waiting_sir'
