"""TaskPool's outer review deadline must not overwrite a stale task snapshot."""
import inspect
import os
import threading
import textwrap
import time
from types import SimpleNamespace

import pytest
import task_workers as tw
from test_task_review_parallel import checkpoint, env, make_pool


@pytest.fixture(autouse=True)
def deadline_negative_control(monkeypatch, request):
    """Opt-in in-memory mutations; normal runs always exercise the real method."""
    mode = os.environ.get('JARVIS_TEST_TASKPOOL_R3_NEGATIVE', '')
    if mode in {'', 'off'}:
        return
    assert mode in {'no_cas', 'no_revision', 'no_state'}, 'unknown deadline negative control'
    source = textwrap.dedent(inspect.getsource(tw.TaskPool._review_attempt))
    original = source
    if mode == 'no_cas':
        source = source.replace("WHERE task_id=? AND state='running' AND revision=?",
                                'WHERE task_id=?')
        source = source.replace('(time.time(), tid, task.revision)).rowcount',
                                '(time.time(), tid)).rowcount')
    elif mode == 'no_revision':
        source = source.replace("WHERE task_id=? AND state='running' AND revision=?",
                                "WHERE task_id=? AND state='running'")
        source = source.replace('(time.time(), tid, task.revision)).rowcount',
                                '(time.time(), tid)).rowcount')
    elif mode == 'no_state':
        source = source.replace("WHERE task_id=? AND state='running' AND revision=?",
                                'WHERE task_id=? AND revision=?')
    assert source != original, 'negative-control target not found'
    namespace = {}
    exec(compile(source, '<taskpool-r3-negative-control>', 'exec'), tw.__dict__, namespace)
    monkeypatch.setattr(tw.TaskPool, '_review_attempt', namespace['_review_attempt'])


def _expire_review(env, monkeypatch, change):
    import review_lane

    _, ledger, deliveries = env
    tid = tw.submit(ledger, 'deadline fence', 'old output', 'web')
    result = checkpoint(ledger, tid)
    snapshot = ledger.get(tid)
    pool = make_pool(env, lambda *_: None, None)
    entered, release = threading.Event(), threading.Event()
    threads, current, finished, prior_events = [], {}, [], []
    clock = [time.monotonic()]
    admitted = []

    def run_review(call, *, deadline):
        # Admit with a live remaining budget, then block the real review callback.
        # Lane admission itself is covered elsewhere; this fixture owns timeout CAS.
        assert deadline > clock[0], 'review admitted after its deadline'
        admitted.append(deadline)
        return call()

    def stalled_review(*args, **kwargs):
        change(ledger, tid)
        current.update(vars(ledger.get(tid)))
        prior_events.extend(ledger.events(tid))
        entered.set()
        if not release.wait(5):
            raise AssertionError('test did not release review')
        finished.append(True)
        return {'report': {'verdict': 'pass', 'severity': 'low'}}

    class ReviewThread(threading.Thread):
        def start(self):
            threads.append(self)
            super().start()
            assert entered.wait(5), 'review never reached state-change barrier'
            # Mutation is durable and the callback remains blocked before outer CAS.
            assert len(admitted) == 1
            clock[0] += tw.REVIEW_TOTAL_TIMEOUT_S + 1

    monkeypatch.setattr(review_lane, 'run_review', run_review)
    monkeypatch.setattr(pool, '_redteam_check', stalled_review)
    monkeypatch.setattr(tw, 'time', SimpleNamespace(
        time=time.time, monotonic=lambda: clock[0]))
    monkeypatch.setattr(tw, 'threading', SimpleNamespace(
        Event=threading.Event, Thread=ReviewThread))
    try:
        pool._review_attempt(snapshot, 'finished', result, review_mode='shadow',
                             started_at=time.time())
        after_timeout = vars(ledger.get(tid))
        events = ledger.events(tid)
        assert tid not in pool.reviewing
    finally:
        release.set()
        for thread in threads:
            thread.join(5)
            assert not thread.is_alive()
    assert finished == [True]
    assert deliveries == []
    assert vars(ledger.get(tid)) == after_timeout
    assert len(events) == len(prior_events) + 1
    assert [vars(e) for e in ledger.events(tid)] == [vars(e) for e in events]
    return snapshot, current, after_timeout, events


def test_current_running_review_timeout_transitions_once(env, monkeypatch):
    snapshot, current, actual, events = _expire_review(env, monkeypatch, lambda *_: None)
    assert current['state'] == 'running'
    assert actual['state'] == 'waiting_sir'
    assert actual['revision'] == snapshot.revision
    assert actual['state_seq'] == current['state_seq'] + 1
    assert actual['result_json'] == current['result_json']
    assert actual['error'] == current['error']
    assert actual['updated_at'] >= current['updated_at']
    deadline = [e for e in events if e.event == 'transition'
                and e.payload.get('reason') == 'review_deadline_exceeded']
    assert len(deadline) == 1
    assert deadline[0].revision == snapshot.revision
    assert deadline[0].payload['to'] == 'waiting_sir'
    assert deadline[0].payload['attempt_id'] == 'finished'
    assert not any(e.event == 'stale_result_suppressed' for e in events)


def test_cancel_during_review_timeout_preserves_cancelled_row(env, monkeypatch):
    snapshot, current, actual, events = _expire_review(env, monkeypatch, tw.cancel)
    assert current['state'] == 'cancelled'
    assert actual == current
    stale = [e for e in events if e.event == 'stale_result_suppressed']
    assert len(stale) == 1
    assert stale[0].revision == snapshot.revision
    assert stale[0].payload['attempt_id'] == 'finished'
    assert not any(e.event in {'review_deadline_exceeded', 'transition'}
                   for e in events if e.id > stale[0].id)


@pytest.mark.parametrize('restarted', [False, True], ids=['requeued', 'new-running'])
def test_revision_during_review_timeout_preserves_new_revision(env, monkeypatch, restarted):
    def revise(ledger, tid):
        ledger.bump_revision(tid, 'deadline-correction', 'new instruction')
        if restarted:
            ledger.start_attempt(tid, 'new-revision-attempt')

    snapshot, current, actual, events = _expire_review(env, monkeypatch, revise)
    assert current['revision'] == snapshot.revision + 1
    assert current['state'] == ('running' if restarted else 'queued')
    assert actual == current
    stale = [e for e in events if e.event == 'stale_result_suppressed']
    assert len(stale) == 1
    assert stale[0].revision == snapshot.revision
    assert stale[0].payload['attempt_id'] == 'finished'
    assert not any(e.event == 'transition' for e in events if e.id > stale[0].id)
