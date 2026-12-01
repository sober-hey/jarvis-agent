"""Global review lane contracts; offline reviewers and event/fake-clock waits."""
import importlib
import importlib.util
import threading

import pytest


def test_lane_is_registered_with_owned_offline_self_evaluation():
    import integration_registry
    component = integration_registry.build_registry().get('review_lane')
    assert component.source_paths == ('review_lane.py',)
    assert component.wiring.self_evaluate is True
    assert integration_registry.REGISTRY._has_self_evaluate(component)
    assert 'test_review_lane.py' in component.wiring.tests


class ObservedSlots:
    def __init__(self):
        self.slots = threading.BoundedSemaphore(16)
        self.lock = threading.Lock()
        self.attempts = 0
        self.all_attempted = threading.Event()

    def acquire(self, *args, **kwargs):
        # For the nonblocking negative control count completed attempts, so the
        # main thread cannot release reviewers before the last skip happened.
        nonblocking = kwargs.get('blocking') is False
        acquired = self.slots.acquire(*args, **kwargs) if nonblocking else None
        with self.lock:
            self.attempts += 1
            if self.attempts == 20:
                self.all_attempted.set()
        return acquired if nonblocking else self.slots.acquire(*args, **kwargs)

    def release(self):
        self.slots.release()


def assert_twenty_reviews_wait(run, slots):
    release = threading.Event()
    sixteen_started = threading.Event()
    lock = threading.Lock()
    entered, results, errors = [], [], []

    def reviewer(number):
        with lock:
            entered.append(number)
            if len(entered) == 16:
                sixteen_started.set()
        assert release.wait(5), 'reviewers were not released'
        return number

    def caller(number):
        try:
            results.append(run(lambda: reviewer(number)))
        except BaseException as exc:
            errors.append(exc)

    callers = [threading.Thread(target=caller, args=(i,)) for i in range(20)]
    try:
        for thread in callers:
            thread.start()
        assert sixteen_started.wait(5), 'sixteen reviews must run concurrently'
        assert slots.all_attempted.wait(5), 'all callers must reach admission'
        with lock:
            assert len(entered) == 16, 'live review capacity must be 16'
    finally:
        release.set()
        for thread in callers:
            thread.join(5)
    assert not any(thread.is_alive() for thread in callers)
    assert not errors, errors
    assert None not in results, 'overflow must wait, never skip'
    assert sorted(results) == list(range(20)), 'overflow must wait, never skip'
    assert sorted(entered) == list(range(20)), 'every reviewer must be invoked'


def test_twenty_reviews_wait_instead_of_skipping(monkeypatch):
    module = lane()
    slots = ObservedSlots()
    monkeypatch.setattr(module, '_SLOTS', slots, raising=False)
    assert_twenty_reviews_wait(module.run_review, slots)


def test_skip_overflow_negative_control_is_detected():
    slots = ObservedSlots()

    def defective(call):
        if not slots.acquire(blocking=False):
            return None
        try:
            return call()
        finally:
            slots.release()

    # The control is local memory only; production source is never mutated.
    with pytest.raises(AssertionError, match='overflow must wait'):
        assert_twenty_reviews_wait(defective, slots)


def lane():
    assert importlib.util.find_spec('review_lane') is not None, 'global review lane missing'
    return importlib.import_module('review_lane')


def test_review_returns_original_result():
    result = object()
    assert lane().run_review(lambda: result) is result


class Clock:
    now = 100.0

    def monotonic(self):
        return self.now


class FakeSlots:
    def __init__(self, clock, delay=0.0, admit=True):
        self.clock, self.delay, self.admit = clock, delay, admit
        self.timeouts, self.released = [], 0

    def acquire(self, *, timeout):
        self.timeouts.append(timeout)
        self.clock.now += self.delay if self.admit else timeout
        return self.admit

    def release(self):
        self.released += 1


@pytest.mark.parametrize('deadline,expected', [(None, 600.0), (125.0, 25.0)])
def test_waiting_counts_against_default_or_explicit_deadline(monkeypatch, deadline, expected):
    module, clock = lane(), Clock()
    slots = FakeSlots(clock, admit=False)
    monkeypatch.setattr(module, 'time', clock, raising=False)
    monkeypatch.setattr(module, '_SLOTS', slots)
    calls = []
    with pytest.raises(module.ReviewDeadlineExceeded):
        module.run_review(lambda: calls.append(True), deadline=deadline)
    assert slots.timeouts == [expected]
    assert not calls
    assert slots.released == 0


def test_expired_deadline_never_starts_reviewer(monkeypatch):
    module, clock = lane(), Clock()
    slots = FakeSlots(clock)
    monkeypatch.setattr(module, 'time', clock, raising=False)
    monkeypatch.setattr(module, '_SLOTS', slots)
    with pytest.raises(module.ReviewDeadlineExceeded):
        module.run_review(lambda: pytest.fail('must not call'), deadline=100.0)
    assert not slots.timeouts


def test_reviewer_failure_is_propagated_and_slot_released():
    module = lane()
    error = ValueError('offline reviewer failed')
    def fail():
        raise error
    with pytest.raises(ValueError) as caught:
        module.run_review(fail)
    assert caught.value is error
    assert module.run_review(lambda: 'next') == 'next'


def test_stalled_reviewer_times_out_but_holds_slot_until_thread_ends(monkeypatch):
    import queue
    from types import SimpleNamespace
    module, clock = lane(), Clock()
    entered, release = threading.Event(), threading.Event()
    slots = threading.BoundedSemaphore(16)
    for _ in range(15):
        assert slots.acquire(blocking=False)
    workers, waits = [], []

    class DeadlineQueue(queue.Queue):
        def get(self, *, timeout):
            assert entered.wait(5), 'reviewer must start'
            waits.append(timeout)
            clock.now += timeout
            raise queue.Empty

    def make_thread(**kwargs):
        worker = threading.Thread(**kwargs)
        workers.append(worker)
        return worker

    def stalled():
        entered.set()
        assert release.wait(5)
        return 'late result'

    monkeypatch.setattr(module, 'time', clock, raising=False)
    monkeypatch.setattr(module, 'queue', SimpleNamespace(Queue=DeadlineQueue, Empty=queue.Empty), raising=False)
    monkeypatch.setattr(module, 'threading', SimpleNamespace(Thread=make_thread), raising=False)
    monkeypatch.setattr(module, '_SLOTS', slots)
    try:
        with pytest.raises(module.ReviewDeadlineExceeded):
            module.run_review(stalled, deadline=110.0)
        assert waits == [10.0]
        assert len(workers) == 1
        assert workers[0].is_alive(), 'timed-out reviewer is really stalled'
        assert not slots.acquire(blocking=False), 'abandoned thread must retain admission'
    finally:
        release.set()
        for worker in workers:
            worker.join(5)
    assert not workers[0].is_alive()
    assert slots.acquire(blocking=False), 'slot becomes available only after reviewer ends'
    for _ in range(16):
        slots.release()


def test_admission_and_execution_share_one_deadline(monkeypatch):
    import queue
    from types import SimpleNamespace
    module, clock = lane(), Clock()
    slots, targets, waits = FakeSlots(clock, delay=4.0), [], []

    class PendingQueue(queue.Queue):
        def get(self, *, timeout):
            waits.append(timeout)
            clock.now += timeout
            raise queue.Empty

    class PendingThread:
        def __init__(self, *, target, **kwargs):
            targets.append(target)
        def start(self):
            pass

    monkeypatch.setattr(module, 'time', clock)
    monkeypatch.setattr(module, '_SLOTS', slots)
    monkeypatch.setattr(module, 'queue', SimpleNamespace(Queue=PendingQueue, Empty=queue.Empty))
    monkeypatch.setattr(module, 'threading', SimpleNamespace(Thread=PendingThread))
    with pytest.raises(module.ReviewDeadlineExceeded):
        module.run_review(lambda: 'late', deadline=110.0)
    assert slots.timeouts == [10.0]
    assert waits == [6.0]
    assert slots.released == 0
    targets[0]()  # Finish the fake abandoned invocation and only then release.
    assert slots.released == 1


def test_admitted_after_expiry_releases_without_invoking(monkeypatch):
    module, clock = lane(), Clock()
    slots = FakeSlots(clock, delay=10.0)
    monkeypatch.setattr(module, 'time', clock)
    monkeypatch.setattr(module, '_SLOTS', slots)
    with pytest.raises(module.ReviewDeadlineExceeded):
        module.run_review(lambda: pytest.fail('expired'), deadline=110.0)
    assert slots.released == 1


def test_thread_start_failure_releases_admission(monkeypatch):
    from types import SimpleNamespace
    module, clock = lane(), Clock()
    slots = FakeSlots(clock)
    class BrokenThread:
        def __init__(self, **kwargs):
            pass
        def start(self):
            raise RuntimeError('cannot start')
    monkeypatch.setattr(module, 'time', clock)
    monkeypatch.setattr(module, '_SLOTS', slots)
    monkeypatch.setattr(module, 'threading', SimpleNamespace(Thread=BrokenThread))
    with pytest.raises(RuntimeError, match='cannot start'):
        module.run_review(lambda: None)
    assert slots.released == 1


def test_late_result_is_not_returned_as_success(monkeypatch):
    from types import SimpleNamespace
    module, clock = lane(), Clock()
    slots = FakeSlots(clock)
    class InlineThread:
        def __init__(self, *, target, **kwargs):
            self.target = target
        def start(self):
            self.target()
    def late():
        clock.now = 110.0
        return 'late'
    monkeypatch.setattr(module, 'time', clock)
    monkeypatch.setattr(module, '_SLOTS', slots)
    monkeypatch.setattr(module, 'threading', SimpleNamespace(Thread=InlineThread))
    with pytest.raises(module.ReviewDeadlineExceeded):
        module.run_review(late, deadline=110.0)
    assert slots.released == 1
