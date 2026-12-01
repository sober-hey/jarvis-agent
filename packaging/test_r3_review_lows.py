"""Exact recovered TaskPool budget handoff; fake clocks and local ledgers only."""
from types import SimpleNamespace

import pytest
import review_lane
import task_workers as tw
from test_task_review_parallel import env, checkpoint, make_pool


@pytest.mark.parametrize('elapsed,lane_limit', [(0.0, 600.0), (476.75, 600.0), (599.875, 600.0), (0.0, 0.05)])
def test_recovered_review_hands_remaining_original_budget_to_lane(env, monkeypatch, elapsed, lane_limit):
    _, ledger, deliveries = env
    tid = tw.submit(ledger, 'remaining review budget', 'brief', 'web')
    result = checkpoint(ledger, tid)
    task = ledger.get(tid)
    received = []
    def lane(call, *, deadline=None):
        received.append(deadline)
        return call()
    monkeypatch.setattr(review_lane, 'run_review', lane)
    monkeypatch.setattr(review_lane, 'TOTAL_TIMEOUT_S', lane_limit)
    monkeypatch.setattr(tw, 'time', SimpleNamespace(time=lambda: 1000.0, monotonic=lambda: 5000.0))
    pool = make_pool(env, lambda *_: pytest.fail('execution replay'),
                     SimpleNamespace(mode='shadow', check=lambda **_: None))
    pool._review_attempt(task, 'finished', result, review_mode='shadow',
                         started_at=1000.0 - elapsed)
    assert received == [5000.0 + min(lane_limit, tw.REVIEW_TOTAL_TIMEOUT_S - elapsed)]
    assert deliveries == [(tid, 'saved output')]


def test_recovered_review_admission_uses_remaining_not_fresh_timeout(env, monkeypatch):
    _, ledger, deliveries = env
    tid = tw.submit(ledger, 'admission expiry', 'brief', 'web')
    result = checkpoint(ledger, tid)
    waits, checks = [], []
    class NoAdmission:
        def acquire(self, *, timeout):
            waits.append(timeout)
            return False
    monkeypatch.setattr(review_lane, '_SLOTS', NoAdmission())
    pool = make_pool(env, lambda *_: pytest.fail('execution replay'),
                     SimpleNamespace(mode='on', check=lambda **_: checks.append(1)))
    pool._review_attempt(ledger.get(tid), 'finished', result, review_mode='on',
                         started_at=tw.time.time() - tw.REVIEW_TOTAL_TIMEOUT_S + 0.25)
    assert len(waits) == 1
    assert 0 < waits[0] <= 0.25
    assert checks == deliveries == []
    assert ledger.get(tid).state == 'waiting_sir'
