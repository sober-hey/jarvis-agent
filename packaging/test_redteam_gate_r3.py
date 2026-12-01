"""R3 budgets and failover contracts: fake clock/transport, no live calls."""
import traceback

import pytest
import redteam_gate as rg
import redteam_pin as pin
from test_redteam_gate_r2 import PASS, FAIL


def test_default_budgets_and_owner_pin_ignore_policy(monkeypatch):
    monkeypatch.delenv(rg.TIMEOUT_ENV, raising=False)
    monkeypatch.delenv(rg.TOTAL_TIMEOUT_ENV, raising=False)
    assert rg.DEFAULT_TOTAL_REVIEW_S == pin.TOTAL_TIMEOUT_S
    assert rg.DEFAULT_REVIEW_TIMEOUT_S == pin.CANDIDATE_TIMEOUT_S
    assert pin.FALLBACK_RESERVE_S == 90.0
    assert rg.default_policy()['total_timeout_s'] == pin.TOTAL_TIMEOUT_S
    assert rg.default_policy()['timeout_s'] == pin.CANDIDATE_TIMEOUT_S
    assert rg._total_timeout({}) == pin.TOTAL_TIMEOUT_S
    assert rg._review_timeout({}) == pin.CANDIDATE_TIMEOUT_S
    assert rg._total_timeout({'total_timeout_s': 0}) == pin.TOTAL_TIMEOUT_S
    assert rg._total_timeout({'total_timeout_s': pin.TOTAL_TIMEOUT_S + 1}) == pin.TOTAL_TIMEOUT_S
    monkeypatch.setenv(rg.TIMEOUT_ENV, '1')
    monkeypatch.setenv(rg.TOTAL_TIMEOUT_ENV, '2')
    assert rg._review_timeout({'timeout_s': 3}) == pin.CANDIDATE_TIMEOUT_S
    assert rg._total_timeout({'total_timeout_s': 4}) == pin.TOTAL_TIMEOUT_S
    assert rg._default_reviewer({}).timeout_s == pin.CANDIDATE_TIMEOUT_S
    assert rg._default_reviewer({'moa': True}).timeout_s == pin.CANDIDATE_TIMEOUT_S


# 主选预算 = min(单次上限, 总预算 - 备用预留)
@pytest.mark.parametrize('total,primary', [(pin.TOTAL_TIMEOUT_S, pin.CANDIDATE_TIMEOUT_S), (150.0, 150.0 - 90.0)])
def test_primary_full_timeout_leaves_sixty_seconds(monkeypatch, total, primary):
    # Budget branch exercise only: caller policy cannot shorten production pins.
    monkeypatch.setattr(pin, 'TOTAL_TIMEOUT_S', total)
    clock, calls = [0.0], []
    monkeypatch.setattr(rg.time, 'monotonic', lambda: clock[0])
    def dispatch(call, *, timeout_s, **kwargs):
        calls.append((kwargs['model'], kwargs['provider'], timeout_s))
        if len(calls) == 1:
            clock[0] += timeout_s
            raise rg.ReviewUnavailable('deadline_exceeded')
        return PASS
    monkeypatch.setattr(rg, '_call_with_deadline', dispatch)
    report = rg.review('review', 'ordinary artifact', policy={'total_timeout_s': total}, sign=False)
    assert report['verdict'] == 'pass', report
    assert calls[1][2] >= pin.FALLBACK_RESERVE_S, f'fallback budget {calls[1][2]} < 60 seconds'
    # 备线拿到的是"总预算减去主选已经用掉的"，且不少于预留
    assert calls[0] == (pin.MODEL, pin.PROVIDER, primary), calls
    assert calls[1][0] == pin.FALLBACK_MODEL, calls
    assert calls[1][2] >= pin.FALLBACK_RESERVE_S, calls
    assert calls[1][2] == max(pin.FALLBACK_RESERVE_S, total - primary), calls


@pytest.mark.parametrize('failure', ['connect', 'http_503', 'timeout', 'credentials'])
def test_primary_failure_is_not_retried(monkeypatch, failure):
    calls = []
    def reviewer(**kwargs):
        calls.append(kwargs['model'])
        if kwargs['model'] == pin.MODEL:
            if failure == 'invalid_json':
                return '{'
            raise rg.ReviewUnavailable(failure)
        return PASS
    report = rg.review('review', 'ordinary artifact', reviewer=reviewer, sign=False)
    assert calls.count(pin.MODEL) == 1, f'primary calls: {calls}'
    assert calls == [pin.MODEL, pin.FALLBACK_MODEL]
    assert report['verdict'] == 'pass', report


def test_default_http_socket_timeout_and_one_attempt(monkeypatch):
    import urllib.error
    import json
    calls = []
    monkeypatch.setattr(rg, '_pinned_api_key', lambda: 'offline-primary')
    monkeypatch.setattr(rg, '_fallback_api_key', lambda: 'offline-official')
    class Response:
        status = 200
        def read(self):
            return json.dumps({'choices': [{'message': {'content': PASS}}]}).encode()
        def close(self):
            pass
    def opener(request, timeout=None):
        calls.append((request.full_url, timeout))
        if len(calls) == 1:
            raise urllib.error.HTTPError(request.full_url, 503, 'offline', {}, None)
        return Response()
    client = rg._default_reviewer({})
    client._opener = opener
    report = rg.review('review', 'ordinary artifact', reviewer=client, sign=False)
    assert report['verdict'] == 'pass', report
    assert calls == [(pin.BASE_URL + '/chat/completions', pin.CANDIDATE_TIMEOUT_S),
                     (pin.FALLBACK_BASE_URL + '/chat/completions', pin.CANDIDATE_TIMEOUT_S)]


def test_next_review_always_restarts_primary():
    calls = []
    def reviewer(**kwargs):
        calls.append(kwargs['model'])
        if len(calls) == 1:
            raise rg.ReviewUnavailable('http_503')
        return PASS
    first = rg.review('review', 'ordinary artifact', reviewer=reviewer, sign=False)
    second = rg.review('review', 'ordinary artifact', reviewer=reviewer, sign=False)
    assert first['fallback_used'] is True
    assert second['fallback_used'] is False
    assert calls == [pin.MODEL, pin.FALLBACK_MODEL, pin.MODEL]


def test_fail_verdict_does_not_retry_or_fallback():
    calls = []
    def reviewer(**kwargs):
        calls.append(kwargs['model'])
        return FAIL
    report = rg.review('review', 'ordinary artifact', reviewer=reviewer, sign=False)
    assert report['verdict'] == 'fail', report
    assert report['fallback_used'] is False
    assert calls == [pin.MODEL]


def test_negative_old_reserve_turns_budget_contract_red():
    """业主承诺"备线至少拿到 90 秒"——把预留常量调小就等于违约，这里守住它。"""
    assert pin.FALLBACK_RESERVE_S >= 90.0, (
        f'fallback reserve {pin.FALLBACK_RESERVE_S} < 90 seconds')
    assert pin.TOTAL_TIMEOUT_S >= pin.FALLBACK_RESERVE_S + pin.CANDIDATE_TIMEOUT_S or (
        pin.TOTAL_TIMEOUT_S >= pin.FALLBACK_RESERVE_S), 'total budget cannot fit the reserve'


def test_negative_primary_retry_turns_one_call_contract_red():
    """传输层失败只打一次主线 —— 如果谁给主线加了"失败再问一次"，这里立刻变红。

    旧写法是把 `_call_with_deadline` 包一层重试再去跑另一个用例；但那个用例走的是
    注入评审器的路径，根本不经过 `_call_with_deadline`，等于测了个假对象。现在直接
    在真实路径上数调用次数。
    """
    calls = []
    def reviewer(**kw):
        calls.append(kw['model'])
        if kw['model'] == pin.MODEL:
            raise rg.ReviewUnavailable('http_503')
        return PASS
    report = rg.review('review', 'ordinary artifact', reviewer=reviewer, sign=False)
    assert report['verdict'] == 'pass', report
    assert calls == [pin.MODEL, pin.FALLBACK_MODEL], calls
    assert calls.count(pin.MODEL) == 1, f'primary calls: {calls}'
