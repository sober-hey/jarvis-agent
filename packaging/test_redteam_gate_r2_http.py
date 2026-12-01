"""R2 fake-HTTP integration: both routes, credentials, timeout reserve."""
import json
import urllib.error
import pytest
import redteam_gate as rg
import redteam_pin as pin
from test_redteam_gate_r2 import PASS

@pytest.mark.parametrize('failure', ['connect', 'http', 'timeout', 'invalid', 'empty'])
def test_fake_http_primary_outage_reaches_official(monkeypatch, failure):
    calls = []
    monkeypatch.setattr(rg, '_pinned_api_key', lambda: 'offline-primary')
    monkeypatch.setattr(rg, '_fallback_api_key', lambda: 'offline-official')
    class Response:
        status = 200
        def __init__(self, content): self.content = content
        def read(self): return json.dumps({'choices': [{'message': {'content': self.content}}]}).encode()
        def close(self): pass
    def opener(request, timeout=None):
        calls.append((request.full_url, json.loads(request.data)))
        if len(calls) == 1:
            if failure == 'connect': raise urllib.error.URLError('offline-connect')
            if failure == 'http': raise urllib.error.HTTPError(request.full_url, 503, 'offline', {}, None)
            if failure == 'timeout': raise TimeoutError('offline-timeout')
            return Response('')
        return Response(PASS)
    report = rg.review('review', 'ordinary artifact', reviewer=rg.HttpReviewer(opener=opener), sign=False)
    assert report['verdict'] == 'pass', report
    assert [x[0] for x in calls] == [pin.BASE_URL + '/chat/completions',
        'https://api.deepseek.com/v1/chat/completions']
    assert [(x[1]['model'], x[1]['reasoning_effort']) for x in calls] == [
        (pin.MODEL, 'high'), (pin.FALLBACK_MODEL, 'high')]
    assert calls[0][1]['max_tokens'] == 32000
    assert calls[1][1]['max_tokens'] == 32000
    assert report['fallback_used'] is True
    assert report['fallback_reason']



def test_length_finish_reason_is_unavailable_and_reaches_fallback(monkeypatch):
    calls = []
    monkeypatch.setattr(rg, '_pinned_api_key', lambda: 'offline-primary')
    monkeypatch.setattr(rg, '_fallback_api_key', lambda: 'offline-official')

    class Response:
        status = 200
        def __init__(self, payload): self.payload = payload
        def read(self): return json.dumps(self.payload).encode()
        def close(self): pass

    def opener(request, timeout=None):
        calls.append(json.loads(request.data))
        if len(calls) == 1:
            return Response({'choices': [{'finish_reason': 'length', 'message': {'content': ''}}]})
        return Response({'choices': [{'finish_reason': 'stop', 'message': {'content': PASS}}]})

    report = rg.review('review', 'ordinary artifact', reviewer=rg.HttpReviewer(opener=opener), sign=False)
    assert report['verdict'] == 'pass'
    assert report['fallback_used'] is True
    assert report['fallback_reason'] == 'finish_reason_length'


@pytest.mark.parametrize('remaining', [14.0, 0.01, 0.0, -1.0])
def test_backup_dispatch_respects_actual_remaining_budget(monkeypatch, remaining):
    clock, calls = [0.0], []
    monkeypatch.setattr(rg.time, 'monotonic', lambda: clock[0])
    def dispatch(call, *, timeout_s, **kwargs):
        calls.append((kwargs['model'], timeout_s))
        if len(calls) == 1:
            clock[0] = pin.TOTAL_TIMEOUT_S - remaining
            raise rg.ReviewUnavailable('deadline_exceeded')
        return PASS
    monkeypatch.setattr(rg, '_call_with_deadline', dispatch)
    report = rg.review('review', 'ordinary artifact', sign=False)
    assert calls[0] == (pin.MODEL, pin.CANDIDATE_TIMEOUT_S)
    if remaining > 0:
        assert report['verdict'] == 'pass'
        assert len(calls) == 2
        assert calls[1][0] == pin.FALLBACK_MODEL
        assert calls[1][1] == pytest.approx(remaining)
        assert calls[1][1] <= remaining  # No minimum timeout may inflate budget.
    else:
        assert report['verdict'] == 'error'
        assert calls == [(pin.MODEL, pin.CANDIDATE_TIMEOUT_S)]  # Unstarted fallback consumes no call.
        assert report['reason'] == '评审总墙钟预算耗尽'
        fallback = report['attempts'][-1]
        assert fallback['model'] == pin.FALLBACK_MODEL
        assert fallback['unavailable'] == 'deadline_exceeded'
        assert 'abandoned' not in fallback  # No thread was started or abandoned.
