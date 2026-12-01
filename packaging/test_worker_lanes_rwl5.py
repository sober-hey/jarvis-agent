"""RWL4 regressions: isolated fake executors only."""
import json
import threading
from dataclasses import replace

import pytest
import task_workers as tw
from test_task_workers import env, _engine, Allowed, pool


def multi_engine(env, monkeypatch):
    import sandbox_backend
    ex, root, ledger, _ = _engine(env)
    ex.ledger = ledger
    ex.settings = replace(ex.settings, mode='on', worker_lanes=2, max_parallel=2)
    monkeypatch.setattr(sandbox_backend, 'available', lambda: True)
    monkeypatch.setattr(tw, 'worker_lane_plan', lambda *a: (2, {'purpose_types': ['task', 'task']}))
    return ex, root, ledger


@pytest.mark.parametrize('change', ['cancel', 'revise'])
def test_changed_multilane_attempt_is_aborted_after_receipts(env, monkeypatch, change):
    import delegation_lane as lane
    ex, root, ledger = multi_engine(env, monkeypatch)
    tid = tw.submit(ledger, 'changed-' + change, 'research task')
    barrier = threading.Barrier(2)
    changed = threading.Event()
    lock = threading.Lock()

    def runner(**kwargs):
        barrier.wait(timeout=5)
        with lock:
            if not changed.is_set():
                if change == 'cancel':
                    tw.cancel(ledger, tid)
                else:
                    with ledger.transaction() as db:
                        db.execute('UPDATE tasks SET revision=revision+1 WHERE task_id=?', (tid,))
                changed.set()
        (kwargs['job_dir'] / 'result.md').write_text('obsolete result')
        return lane.ChildResult(0)

    ex.runner = runner
    p = pool(env, ex)
    p.redteam = None
    p.pump(); p.children[tid].join(10)
    assert ledger.attempts(tid)[0].state == 'aborted'
    receipts = list((root / 'tasks' / tid).glob('*.receipts/worker-usage-*.json'))
    assert len(receipts) == 2
    assert ledger.get(tid).error != 'redteam_rejected'


@pytest.mark.parametrize('exit_code', [0, -15])
def test_deadline_stop_is_timeout_even_without_runner_flag(env, monkeypatch, exit_code):
    import delegation_lane as lane
    ex, root, ledger = multi_engine(env, monkeypatch)
    clock = tw.time.monotonic
    expired = threading.Event()
    monkeypatch.setattr(tw.time, 'monotonic', lambda: clock() + (10000 if expired.is_set() else 0))

    def runner(**kwargs):
        expired.set()
        assert kwargs['stop_requested']()
        (kwargs['job_dir'] / 'result.md').write_text('late success')
        return lane.ChildResult(exit_code, timed_out=False)

    monkeypatch.setattr(lane, 'default_runner', runner)
    ex.runner = runner
    tid = tw.submit(ledger, 'deadline-' + str(exit_code), 'research task')
    job = root / 'deadline-job'; job.mkdir()
    result = ex(ledger.get(tid), 'brief', job, Allowed())
    assert not result['worker_lanes_complete']
    assert all(m['status'] == 'timeout' for m in result['worker_lanes'])
    receipts = list(root.glob('deadline-job.receipts/worker-usage-*.json'))
    assert len(receipts) == 2
    assert all(json.loads(p.read_text())['status'] == 'timeout' for p in receipts)


@pytest.mark.parametrize('status,expected', [('timeout', 'task_child_timeout'), ('incomplete', 'worker_lanes_incomplete')])
def test_pool_records_worker_failure_not_redteam_rejection(env, status, expected):
    root, ledger = env
    tid = tw.submit(ledger, 'pool-' + status, 'research task')
    p = pool(env, lambda *_: {'text': '', 'worker_lanes_complete': False,
                            'worker_lanes': [{'status': status}]})
    p.redteam = lambda *_: pytest.fail('execution failure must not be reviewed')
    p.pump(); p.children[tid].join(10)
    assert ledger.attempts(tid)[0].state == 'failed'
    assert ledger.attempts(tid)[0].error == expected
    assert ledger.get(tid).error == expected
    assert ledger.get(tid).state == 'waiting_sir'


@pytest.mark.parametrize('outcome', ['success', 'exception', 'preflight'])
def test_off_executor_does_not_write_or_ingest_worker_receipts(env, monkeypatch, outcome):
    import cost_ledger as cl
    import sandbox_backend
    ex, root, ledger, _ = _engine(env)
    ex.settings = replace(ex.settings, mode='off')
    monkeypatch.setattr(sandbox_backend, 'available', lambda: outcome != 'preflight')
    if outcome == 'exception':
        ex.runner = lambda **_: (_ for _ in ()).throw(RuntimeError('fake failure'))
    tid = tw.submit(ledger, 'off-' + outcome, 'research task')
    job = root / 'tasks' / tid / 'off-attempt'; job.mkdir(parents=True)
    try:
        ex(ledger.get(tid), 'brief', job, Allowed())
    except Exception:
        assert outcome != 'success'
    assert not list(job.parent.glob('*.receipts/worker-usage-*.json'))
    assert cl._splits_from_delegation(root) == {}
    receipt = job.parent / 'old.receipts' / 'worker-usage-single.json'
    receipt.parent.mkdir()
    receipt.write_text(json.dumps({'estimated_cost_usd': 2, 'api_calls': 3}))
    monkeypatch.setenv('JARVIS_DELEGATION_MODE', 'off')
    assert len(cl._splits_from_delegation(root)) == 1


@pytest.mark.parametrize('purpose,brief', [('image', '画张图'), ('video', '生成视频'), ('delegation', '用 MoA 分析')])
def test_off_real_decision_keeps_legacy_dispatch_deferral(env, monkeypatch, purpose, brief):
    import cost_ledger as cl
    monkeypatch.setenv('JARVIS_DELEGATION_MODE', 'off')
    root, ledger = env
    denied = replace(cl.evaluate(root)[1], enforced=True, allow_image=False,
                     allow_video=False, allow_delegation=False, delegation_priority='none')
    tid = tw.submit(ledger, 'off-denied-' + purpose, brief)
    p = pool(env, lambda *_: pytest.fail('legacy budget bypass'))
    p.gate = lambda _: denied
    p.pump()
    assert ledger.attempts(tid) == []
    assert ledger.get(tid).error == 'budget_deferred'


def test_off_engine_keeps_real_decision_tool_restrictions(env, monkeypatch):
    import cost_ledger as cl
    import sandbox_backend
    ex, root, ledger, _ = _engine(env)
    ex.settings = replace(ex.settings, mode='off')
    monkeypatch.setattr(sandbox_backend, 'available', lambda: True)
    denied = replace(cl.evaluate(root)[1], enforced=True, allow_image=False,
                     allow_video=False, allow_delegation=False, delegation_priority='none')
    tid = tw.submit(ledger, 'off-tools', 'research task')
    job = root / 'off-tools'; job.mkdir()
    ex(ledger.get(tid), 'brief', job, denied)
    toolsets = json.loads((job / 'task.json').read_text())['toolsets'].split(',')
    assert not {'image_gen', 'video_gen', 'delegation'} & set(toolsets)


@pytest.mark.parametrize('route', ['codex', 'workbuddy'])
@pytest.mark.parametrize('outcome', ['success', 'exception'])
def test_external_executor_does_not_emit_hermes_preflight_receipt(env, monkeypatch, route, outcome):
    import sandbox_backend
    ex, root, ledger, _ = _engine(env)
    ex.settings = replace(ex.settings, mode='on')
    monkeypatch.setattr(sandbox_backend, 'available', lambda: True)
    monkeypatch.setattr(tw, 'is_codex_step', lambda _: route == 'codex')
    monkeypatch.setattr(tw, 'is_workbuddy_step', lambda _: route == 'workbuddy')
    seen = []

    def execute(*args, **kwargs):
        seen.append(route)
        if outcome == 'exception':
            raise RuntimeError('external executor failed')
        return {'text': 'external success'}

    monkeypatch.setattr(tw, 'run_' + route + '_step', execute)
    tid = tw.submit(ledger, 'external-' + route + outcome, 'research task')
    job = root / 'external-job'; job.mkdir()
    if outcome == 'exception':
        with pytest.raises(RuntimeError, match='external executor failed'):
            ex(ledger.get(tid), 'brief', job, Allowed())
    else:
        assert ex(ledger.get(tid), 'brief', job, Allowed())['text'] == 'external success'
    assert seen == [route]
    assert not list(root.glob('external-job.receipts/worker-usage-*.json'))
