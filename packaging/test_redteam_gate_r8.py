"""Release 8 redteam regressions: fake reviewers only, no model or real sleep."""
import json

import pytest
import redteam_gate as rg

PASS = json.dumps({'verdict': 'pass', 'findings': []})

DECISIONS = [
    ('{"verdict":"fail","verdict":"pass","findings":[]}', 'fail'),
    ('{"verdict":"pass","verdict":"fail","findings":[]}', 'fail'),
    ('{"verdict":"pass","nested":{"verdict":"fail"},"findings":[]}', 'fail'),
    ('{"VerDiCt":" FaIl ","verdict":"pass","findings":[]}', 'fail'),
    ('{"verdict":"pass","nested":[{"VERDICT":"FAIL"}],"findings":[]}', 'fail'),
    ('[{"verdict":"fail"}]', 'fail'),
    ('prefix {"verdict":"fail"} trailing', 'fail'),
    ('{"verdict":"fail",', 'fail'),
    ('{"verdict":"pass","nested":{"verdict":"pass"}}', 'error'),
    ('{"VERDICT":"PASS","findings":[]}', 'error'),
    ('{"verdict":"pass",', 'error'),
    ('{"nested":{"verdict":"pass"}}', 'error'),
    ('{"verdict":"pass","findings":[],"findings":[]}', 'error'),
]


def assert_primary_decision(raw, expected):
    calls = []

    def reviewer(**kwargs):
        calls.append(kwargs)
        return raw if len(calls) == 1 else PASS

    report = rg.review('review', 'ordinary artifact', reviewer=reviewer, sign=False)
    assert report['verdict'] == expected, report
    assert len(calls) == 1, 'readable decision must not be replaced'
    assert report['fallback_used'] is False


@pytest.mark.parametrize('raw,expected', DECISIONS)
def test_m1_readable_decision_never_replaced(raw, expected):
    assert_primary_decision(raw, expected)


@pytest.mark.parametrize('raw', ['no decision', '{"reason":"no decision"}',
    '{"verdict":"unknown"}', '{"reason":"quoted \\"verdict\\":\\"fail\\""}'])
def test_m1_no_readable_decision_uses_backup(raw):
    calls = []

    def reviewer(**kwargs):
        calls.append(kwargs)
        return raw if len(calls) == 1 else PASS

    report = rg.review('review', 'ordinary artifact', reviewer=reviewer, sign=False)
    assert report['verdict'] == 'pass'
    assert len(calls) == 2
    assert report['fallback_used'] is True


def test_m1_valid_pass_and_fail_remain_valid():
    assert_primary_decision(PASS, 'pass')
    assert_primary_decision('{"verdict":"fail","findings":[]}', 'fail')


def test_m1_legacy_duplicate_parser_negative_control(monkeypatch):
    """Restore only the old duplicate-verdict admission rule in memory."""
    current = rg.parse_judgement

    def legacy(text, **kwargs):
        pairs = json.loads(text, object_pairs_hook=lambda items: items)
        verdicts = [value for key, value in pairs if key == 'verdict']
        if verdicts and any(value != verdicts[-1] for value in verdicts):
            raise rg.JudgementInvalid('verdict 字段冲突，无法读取结论')
        return current(text, **kwargs)

    monkeypatch.setattr(rg, 'parse_judgement', legacy)
    with pytest.raises(AssertionError) as caught:
        assert_primary_decision(DECISIONS[0][0], 'fail')
    print(f'NEGATIVE CONTROL legacy duplicate verdict: {caught.value}')


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def __getattr__(self, name):
        import time
        return getattr(time, name)


class SlotCondition:
    """Advance a fake clock on wait; never sleep or run a model."""
    def __init__(self, clock, release=None):
        self.clock, self.release = clock, release
        self.waits = []
        self.notifications = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def wait(self, timeout):
        self.waits.append(timeout)
        if self.release:
            self.clock.now += 2.0
            rg._LIVE_TOKENS.remove(self.release)
            self.release = None
        else:
            self.clock.now += timeout

    def notify_all(self):
        self.notifications += 1


@pytest.mark.parametrize('configured,expected', [(None, 40), ('100', 40),
    ('40', 40), ('invalid', 40), ('2', 2)])
def test_m2_live_and_abandoned_cap_40(monkeypatch, configured, expected):
    monkeypatch.delenv(rg.MAX_LIVE_REVIEWS_ENV, raising=False)
    if configured is not None:
        monkeypatch.setenv(rg.MAX_LIVE_REVIEWS_ENV, configured)
    assert rg._max_live_reviews() == expected


def slot_harness(monkeypatch, *, release):
    import threading
    clock = FakeClock()
    tokens = {object() for _ in range(40)}
    slot = next(iter(tokens)) if release else None
    condition = SlotCondition(clock, slot)
    monkeypatch.setattr(rg, 'time', clock)
    monkeypatch.setattr(rg, '_LIVE_TOKENS', tokens)
    monkeypatch.setattr(rg, '_CALL_STATE', {'abandoned': 40})
    monkeypatch.setattr(rg, '_LIVE_CONDITION', condition, raising=False)
    monkeypatch.delenv(rg.MAX_LIVE_REVIEWS_ENV, raising=False)

    class InlineThread:
        def __init__(self, *, target, **kwargs):
            self.target = target

        def start(self):
            self.target()

    monkeypatch.setattr(threading, 'Thread', InlineThread)
    return clock, condition


def test_m2_full_pool_waits_then_calls_with_remaining_budget(monkeypatch):
    clock, condition = slot_harness(monkeypatch, release=True)
    calls = []
    result = rg._call_with_deadline(lambda **kw: calls.append(kw) or PASS, timeout_s=5)
    assert result == PASS
    assert calls == [{}]
    assert condition.waits == [5]
    assert clock.now == 2
    assert len(rg._LIVE_TOKENS) == 39
    assert condition.notifications == 1


def test_m2_full_pool_exhausts_budget_without_starting_worker(monkeypatch):
    clock, condition = slot_harness(monkeypatch, release=False)
    calls = []
    with pytest.raises(rg.ReviewUnavailable) as caught:
        rg._call_with_deadline(lambda **kw: calls.append(kw) or PASS, timeout_s=5)
    assert caught.value.reason == 'reviewer_backlog'
    assert condition.waits == [5]
    assert clock.now == 5
    assert calls == []
    assert len(rg._LIVE_TOKENS) == 40


def test_m2_slot_wait_and_worker_share_one_deadline(monkeypatch):
    import queue
    clock, condition = slot_harness(monkeypatch, release=True)
    waits = []

    class StalledQueue:
        def __init__(self, **kwargs):
            pass

        def put(self, value):
            pass

        def get(self, *, timeout):
            waits.append(timeout)
            clock.now += timeout
            raise queue.Empty

    monkeypatch.setattr(queue, 'Queue', StalledQueue)
    with pytest.raises(rg.ReviewUnavailable) as caught:
        rg._call_with_deadline(lambda **kw: PASS, timeout_s=5)
    assert caught.value.reason == 'deadline_exceeded'
    assert condition.waits == [5]
    assert waits == [3]
    assert clock.now == 5


def assert_sixteen_backups(monkeypatch):
    """16 real concurrent callers, fake monotonic time and stalled reviewers."""
    import concurrent.futures
    import queue
    import threading
    import types
    from redteam_pin import MODEL

    original_queue = queue.Queue
    local = threading.local()
    barrier = threading.Barrier(16)
    release = threading.Event()
    started = []
    workers = []
    lock = threading.Lock()
    actual_time = rg.time

    def monotonic():
        return getattr(local, 'now', 0.0)

    monkeypatch.setattr(rg, 'time', types.SimpleNamespace(
        monotonic=monotonic, time=actual_time.time, strftime=actual_time.strftime,
        gmtime=actual_time.gmtime))
    monkeypatch.setattr(rg, '_LIVE_TOKENS', set())
    monkeypatch.setattr(rg, '_CALL_STATE', {'abandoned': 0})
    monkeypatch.delenv(rg.MAX_LIVE_REVIEWS_ENV, raising=False)

    class NoSlotCondition(SlotCondition):
        def wait(self, timeout):
            local.now = getattr(local, 'now', 0.0) + timeout

    monkeypatch.setattr(rg, '_LIVE_CONDITION', NoSlotCondition(FakeClock()), raising=False)

    class DeadlineQueue(original_queue):
        def get(self, block=True, timeout=None):
            if not getattr(local, 'primary_timed_out', False):
                local.primary_timed_out = True
                try:
                    barrier.wait(timeout=2)
                except threading.BrokenBarrierError:
                    pass  # old cap cannot admit all 16 primaries
                local.now = 120.0
                raise queue.Empty
            return super().get(block=block, timeout=timeout)

    monkeypatch.setattr(queue, 'Queue', DeadlineQueue)

    def reviewer(**kw):
        with lock:
            started.append((kw['model'], len(rg._LIVE_TOKENS)))
            workers.append(threading.current_thread())
        if kw['model'] == MODEL:
            assert release.wait(timeout=5), 'test cleanup failed to release fake primary'
        return PASS

    def review_one():
        local.now = 0.0
        local.primary_timed_out = False
        return rg.review('review', 'ordinary artifact', reviewer=reviewer, sign=False)

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
            reports = list(pool.map(lambda _: review_one(), range(16)))
        assert all(report['verdict'] == 'pass' for report in reports), reports
        assert all(report['fallback_used'] for report in reports)
        assert sum(model == MODEL for model, _ in started) == 16
        assert sum(model != MODEL for model, _ in started) == 16
        assert all(model == MODEL for model, _ in started[:16])
        assert max(live for _, live in started) <= 40
        assert rg.review_call_stats()['abandoned'] == 16
        assert len(rg._LIVE_TOKENS) == 16
    finally:
        release.set()
        for worker in workers:
            worker.join(timeout=2)
        assert not rg._LIVE_TOKENS


def test_m2_sixteen_stalled_primaries_still_invoke_all_backups(monkeypatch):
    assert_sixteen_backups(monkeypatch)


def test_m2_old_cap_negative_control(monkeypatch):
    monkeypatch.setattr(rg, '_max_live_reviews', lambda: 4)
    with pytest.raises(AssertionError) as caught:
        assert_sixteen_backups(monkeypatch)
    print(f'NEGATIVE CONTROL old live cap=4: {caught.value}')
