"""RWL6: failures must not erase already-dispatched worker usage."""
import json
from dataclasses import replace

import pytest
import task_workers as tw
from test_task_workers import env, _engine, Allowed
from test_worker_lanes_rwl5 import multi_engine


@pytest.mark.parametrize('failure', ['result', 'summary', 'receipt', 'usage'])
def test_every_lane_has_receipt_despite_aggregation_failure(env, monkeypatch, failure):
    ex, root, ledger = multi_engine(env, monkeypatch)
    tid = tw.submit(ledger, 'aggregation failure', 'research task')
    job = root / 'aggregate'; job.mkdir()
    if failure == 'usage':
        monkeypatch.setattr(tw, '_read_worker_usage', lambda *a, **k: (_ for _ in ()).throw(OSError('usage read failed')))
    elif failure == 'result':
        monkeypatch.setattr(tw, '_read_result_text', lambda *a, **k: (_ for _ in ()).throw(OSError('result read failed')))
    elif failure == 'summary':
        original = type(job).write_text
        def write(path, *a, **k):
            if path.name == 'worker-lanes.json':
                raise OSError('summary write failed')
            return original(path, *a, **k)
        monkeypatch.setattr(type(job), 'write_text', write)
    else:
        original = tw._write_worker_usage_receipt
        failed = []
        def write(*a, **k):
            if not failed:
                failed.append(True)
                raise OSError('transient receipt write failed')
            return original(*a, **k)
        monkeypatch.setattr(tw, '_write_worker_usage_receipt', write)
    try:
        ex(ledger.get(tid), 'task', job, Allowed())
    except OSError:
        assert failure in ('result', 'summary', 'usage')
    receipts = list((root / 'aggregate.receipts').glob('worker-usage-*.json'))
    assert len(receipts) == 2
    assert all(json.loads(p.read_text())['api_calls_unknown'] for p in receipts)


def test_partial_old_receipt_does_not_suppress_preflight(env, monkeypatch):
    import sandbox_backend
    import chat_launcher
    ex, root, ledger, _ = _engine(env)
    ex.settings = replace(ex.settings, mode='on')
    monkeypatch.setattr(sandbox_backend, 'available', lambda: False)
    tid = tw.submit(ledger, 'preflight', 'task')
    job = root / 'preflight'; job.mkdir()
    receipts = root / 'preflight.receipts'; receipts.mkdir()
    (receipts / 'worker-usage-old.json').write_text('{}')
    with pytest.raises(chat_launcher.NotDispatched):
        ex(ledger.get(tid), 'task', job, Allowed())
    receipt = json.loads((receipts / 'worker-usage-preflight.json').read_text())
    assert receipt['api_calls'] == 0
    assert receipt['api_calls_unknown'] is False
    assert receipt['status'] == 'preflight_failed'
    import cost_ledger as cl
    # Put this receipt under the real ledger discovery path.
    target = root / 'tasks' / tid / 'preflight.receipts'
    target.parent.mkdir(parents=True)
    (receipts / 'worker-usage-old.json').unlink()
    receipts.rename(target)
    rows = cl._splits_from_delegation(root)
    assert sum(row.calls for row in rows.values()) == 0
    assert not any(row.cost_unknown for row in rows.values())


def test_multilane_custom_runner_has_legacy_signature(env, monkeypatch):
    import delegation_lane as lane
    ex, root, ledger = multi_engine(env, monkeypatch)
    seen = []
    def runner(*, argv, env, job_dir, timeout):
        seen.append(job_dir)
        (job_dir / 'result.md').write_text('done')
        return lane.ChildResult(0)
    ex.runner = runner
    tid = tw.submit(ledger, 'custom-runner', 'task')
    job = root / 'custom'; job.mkdir()
    result = ex(ledger.get(tid), 'task', job, Allowed())
    assert result['worker_lanes_complete'] is True and len(seen) == 2


@pytest.mark.parametrize('reader_mode', ['off', 'shadow', 'on', None])
def test_existing_worker_receipt_is_ingested_in_every_reader_mode(env, monkeypatch, reader_mode):
    import cost_ledger as cl
    root, ledger = env
    tid = tw.submit(ledger, 'receipt', 'task')
    receipt_dir = root / 'tasks' / tid / 'attempt.receipts'
    receipt_dir.parent.mkdir(parents=True)
    tw._write_worker_usage_receipt(receipt_dir, 'one', 'fake', 'fake-model', None, None, True,
                                   attempt_id='attempt', api_calls_unknown=True)
    data = json.loads((receipt_dir / 'worker-usage-one.json').read_text())
    assert data['mode'] == 'on'
    if reader_mode is None:
        monkeypatch.delenv('JARVIS_DELEGATION_MODE', raising=False)
    else:
        monkeypatch.setenv('JARVIS_DELEGATION_MODE', reader_mode)
    rows = cl._splits_from_delegation(root)
    assert len(rows) == 1
    assert cl.summarize_rows(rows.values(), cl.PriceBook({})).to_dict()['cost_unknown'] is True


@pytest.mark.parametrize('mismatch', ['base_url', 'key_env', 'capabilities', None])
def test_aux_slot_uses_exact_roster_binding(env, monkeypatch, mismatch):
    import model_roster
    from types import SimpleNamespace
    root, _ = env
    provider = 'jarvis-77api'
    key_env = tw.WORKER_PROVIDER_KEYS[provider]
    endpoint = 'https://example.invalid/v1'
    route = SimpleNamespace(id='vision-row', model='vision-model', relay='77api',
                            key_file='synthetic-only', base_url=endpoint,
                            disabled=False, capabilities=('vision',))
    # Keep the real product_config.worker_model_route matcher, only stub storage.
    monkeypatch.setattr(model_roster, 'load_existing', lambda *_: SimpleNamespace(
        models={'vision-row': route}, relays={'77api': SimpleNamespace(disabled=False)}))
    monkeypatch.setattr(model_roster, 'key_file_problem', lambda *_: '')
    reads = []
    monkeypatch.setattr(model_roster, 'read_key_file', lambda *a: reads.append(a) or 'FAKE-AUX')
    entry = {'model': 'vision-row', 'provider': provider, 'base_url': endpoint, 'key_env': key_env}
    if mismatch == 'capabilities':
        route.capabilities = ('chat',)
    elif mismatch:
        entry[mismatch] = 'WRONG-BINDING'
    cfg = {'auxiliary': {'vision': entry}}
    keys, tools, disabled = tw._worker_capabilities(cfg, ['vision'], {}, root=root)
    if mismatch:
        assert 'vision' not in cfg['auxiliary']
        assert 'vision' not in tools and key_env not in keys
        assert reads == []
        assert {'capability': 'vision', 'reason': 'aux_' + mismatch + '_mismatch'} in disabled
    else:
        assert keys == {key_env: 'FAKE-AUX'} and tools == ['vision'] and disabled == []
