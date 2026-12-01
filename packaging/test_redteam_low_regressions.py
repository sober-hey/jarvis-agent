"""Low-severity redteam regressions: fake clocks/transports, no real models."""
import json
from types import SimpleNamespace

import pytest
import redteam_gate as rg
import redteam_pin as pin

PASS = json.dumps({'verdict': 'pass', 'findings': [], 'reason': 'offline ok'})


@pytest.mark.parametrize('remaining', [0.0, -1.0])
def test_exhausted_total_never_dispatches_fallback(monkeypatch, remaining):
    now, calls, records = [0.0], [], []
    monkeypatch.setattr(rg, 'time', SimpleNamespace(monotonic=lambda: now[0]))

    def dispatch(call, *, timeout_s, **kwargs):
        calls.append((kwargs['model'], timeout_s))
        if len(calls) == 1:
            now[0] = pin.TOTAL_TIMEOUT_S - remaining
            raise rg.ReviewUnavailable('deadline_exceeded')
        return PASS

    monkeypatch.setattr(rg, '_call_with_deadline', dispatch)
    report = rg.review('review', 'ordinary artifact', sign=False, recorder=records.append)
    assert calls == [(pin.MODEL, pin.CANDIDATE_TIMEOUT_S)], 'exhausted review must not start a billable fallback'
    for receipt in (report, records[0]):
        assert receipt['verdict'] == 'error'
        assert receipt['attempts'][-1]['model'] == pin.FALLBACK_MODEL
        assert receipt['attempts'][-1]['unavailable'] == 'deadline_exceeded'
        assert receipt['attempts'][-1].get('abandoned') is not True


@pytest.mark.parametrize('remaining', [14.0, 0.01])
def test_positive_fallback_budget_is_not_inflated(monkeypatch, remaining):
    now, calls = [0.0], []
    monkeypatch.setattr(rg, 'time', SimpleNamespace(monotonic=lambda: now[0]))

    def dispatch(call, *, timeout_s, **kwargs):
        calls.append(timeout_s)
        if len(calls) == 1:
            now[0] = pin.TOTAL_TIMEOUT_S - remaining
            raise rg.ReviewUnavailable('deadline_exceeded')
        return PASS

    monkeypatch.setattr(rg, '_call_with_deadline', dispatch)
    report = rg.review('review', 'ordinary artifact', sign=False, recorder=lambda entry: None)
    assert report['verdict'] == 'pass'
    assert calls == pytest.approx([pin.CANDIDATE_TIMEOUT_S, remaining])


@pytest.mark.parametrize('configured', ['1', '0', '-5'])
@pytest.mark.parametrize('mode,blocked', [('on', True), ('shadow', False)])
def test_single_live_slot_stalled_primary_fails_closed(monkeypatch, tmp_path, configured, mode, blocked):
    import queue
    now, workers, condition_waits = [0.0], [], []
    monkeypatch.setenv(rg.MAX_LIVE_REVIEWS_ENV, configured)
    monkeypatch.setenv('JARVIS_REDTEAM_RECEIPT_KEY', str(tmp_path / 'receipt.key'))
    monkeypatch.setattr(rg, 'time', SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(rg, '_LIVE_TOKENS', set())
    monkeypatch.setattr(rg, '_CALL_STATE', {'abandoned': 0})
    assert rg._max_live_reviews() == 1

    class StalledThread:
        def __init__(self, **kwargs):
            workers.append(kwargs)
        def start(self):
            pass  # Fake a live primary which will never return.

    class DeadlineQueue(queue.Queue):
        def get(self, *, timeout):
            now[0] += timeout
            raise queue.Empty

    class Condition:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def wait(self, *, timeout):
            condition_waits.append(timeout)
            now[0] += timeout

    monkeypatch.setattr(rg, 'threading', SimpleNamespace(Thread=StalledThread))
    monkeypatch.setattr(rg, 'queue', SimpleNamespace(Queue=DeadlineQueue, Empty=queue.Empty))
    monkeypatch.setattr(rg, '_LIVE_CONDITION', Condition())
    outcome = rg.RedteamGate(mode=mode, reviewer=lambda **kwargs: pytest.fail('fake thread only'),
        recorder=lambda receipt: None).check(task_brief='review', artifact='ordinary artifact',
        executor_model='worker')
    assert outcome['blocked'] is blocked
    report = outcome['report']
    assert report['verdict'] == 'error'
    assert [a['unavailable'] for a in report['attempts']] == ['deadline_exceeded', 'reviewer_backlog']
    assert len(workers) == 1, 'fallback cannot bypass abandoned primary slot'
    # 只在等"活槽位让出来"，等多久不是契约，**有界且不超过总预算**才是。
    assert condition_waits and all(0 < wait <= pin.TOTAL_TIMEOUT_S for wait in condition_waits)
    assert report['elapsed_s'] <= pin.TOTAL_TIMEOUT_S
    assert report['reviewer_calls_live'] == report['reviewer_calls_abandoned'] == 1


def test_invalid_judgement_fallback_has_explicit_audit_warning(caplog):
    calls, records = [], []
    def reviewer(**kwargs):
        calls.append(kwargs['model'])
        return '{}' if len(calls) == 1 else PASS
    with caplog.at_level('WARNING', logger='jarvis.redteam'):
        report = rg.review('review', 'ordinary artifact', reviewer=reviewer,
                           recorder=records.append, sign=False)
    assert report['verdict'] == 'pass'
    assert report['fallback_reason'].startswith('invalid_judgement')
    assert report['audit_warnings'] == ['invalid_judgement_fallback']
    assert records[0]['audit_warnings'] == ['invalid_judgement_fallback']
    assert any('invalid_judgement_fallback' in record.message for record in caplog.records)
