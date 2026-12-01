"""R4 #3: event-read failures are not evidence of worker exhaustion.

Server-only, fake review callbacks, real journal and terminal transitions.
The unmodified runner is the RED negative control; keep its full output.
"""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

# packaging/jarvis.py otherwise shadows the src package in server pytest.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import sys as _sys
import pathlib as _pathlib
_src = str(_pathlib.Path(__file__).resolve().parents[1] / "src")
while _src in _sys.path:
    _sys.path.remove(_src)
_sys.path.insert(0, _src)
_j = _sys.modules.get("jarvis")
if _j is not None and not hasattr(_j, "__path__"):
    del _sys.modules["jarvis"]

from jarvis.k0.tasks.runner import TaskRunner
from jarvis.k0.tasks import runner as runner_module


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setenv('JARVIS_REDTEAM_MODE', 'off')
    sleeps = []
    monkeypatch.setattr(runner_module.time, 'sleep', sleeps.append)
    runners = []

    def make(mode, *, durable_mode=None, failed=False):
        runner = TaskRunner(tmp_path, redteam=SimpleNamespace(mode=mode))
        view = runner.submit({'job_id': 'read-failclosed', 'kind': 'workspace.write',
                              'params': {'path': 'out.txt', 'content': 'executed'}})
        assert runner.journal.transition(view['job_id'], 'REVIEWING', expect=('PENDING',),
            event='redteam.review_queued', payload={'mode': durable_mode or mode},
            result_json=json.dumps({'summary': 'original executed output'}),
            effect_applied=1, output_bytes=17,
            error_code='execution_failed' if failed else None)
        runners.append(runner)
        return runner, runner.journal.get(view['job_id'])

    yield make, sleeps
    for runner in runners:
        assert runner.wait_redteam(5)


def invoke(runner, row):
    # Synchronous invocation of the real worker, with its ownership invariant.
    runner._redteam_jobs.add(row['job_id'])
    runner._redteam_inflight += 1
    runner._review_checkpoint(row, runner.redteam, 'read-failclosed-test')
    assert runner._redteam_inflight == 0
    assert row['job_id'] not in runner._redteam_jobs
    assert runner.wait_redteam(0)


def break_reads(monkeypatch, runner, failures):
    original = runner.journal.events
    calls = []

    def events(job_id):
        calls.append(job_id)
        if failures is None or len(calls) <= failures:
            raise RuntimeError('injected event read unavailable')
        return original(job_id)

    monkeypatch.setattr(runner.journal, 'events', events)
    return original, calls


@pytest.mark.parametrize('mode', ['on', 'shadow'])
def test_transient_worker_history_read_retries_without_false_exhaustion(rig, monkeypatch, mode):
    make, sleeps = rig
    runner, row = make(mode)
    original, reads = break_reads(monkeypatch, runner, 1)
    reviews = []

    from redteam_gate import RedteamGate

    def reviewer(**kwargs):
        reviews.append(kwargs)
        return json.dumps({'verdict': 'pass', 'severity': 'none', 'findings': []})

    runner.redteam = RedteamGate(
        mode=mode, reviewer=reviewer, recorder=lambda _: None, source='test',
        policy={'redteam': {'model_id': 'deepseek-v4-pro', 'provider': 'dashscope',
                            'effort': 'high', 'max_rounds': 1, 'fallback': []},
                'guardrails': {'redteam_differs_from_executor': True}})
    runner.executor_model = 'gpt-5.1'
    invoke(runner, row)
    assert len(reviews) == 1, 'a transient read outage must not skip review'
    assert len(reads) == 3  # Failed history read, successful retry, durable mode.
    assert sleeps and 0 < sleeps[0] <= 1
    final = runner.journal.get(row['job_id'])
    assert final['state'] == 'SUCCEEDED'
    assert final['error_code'] is None
    assert json.loads(final['result_json'])['redteam']['verdict'] == 'pass'
    events = original(row['job_id'])
    assert not any(e['event'] == 'redteam.worker_exhausted' for e in events)
    assert any(e['event'] == 'redteam.journal_error' for e in events)


@pytest.mark.parametrize('mode,failed,state', [
    ('on', False, 'UNKNOWN'), ('shadow', False, 'SUCCEEDED'), ('shadow', True, 'FAILED')])
def test_bounded_read_outage_records_distinct_review_error(rig, monkeypatch, mode, failed, state):
    make, sleeps = rig
    runner, row = make(mode, failed=failed)
    original, reads = break_reads(monkeypatch, runner, 3)
    reviews = []
    monkeypatch.setattr(runner, '_review_checkpoint_once', lambda *a: reviews.append(a))
    invoke(runner, row)
    final = runner.journal.get(row['job_id'])
    assert final['state'] == state
    assert final['error_code'] == 'review_journal_unavailable'
    result = json.loads(final['result_json'])
    assert result['summary'] == 'original executed output'
    assert result['redteam']['verdict'] == 'error'
    assert result['redteam']['reason'] == 'review_journal_unavailable'
    assert final['effect_applied'] == 1 and final['output_bytes'] == 17
    assert reviews == [] and len(reads) == 4
    assert len(sleeps) == 2 and 0 < sleeps[0] < sleeps[1] <= 1
    events = original(row['job_id'])
    errors = [e for e in events if e['event'] == 'redteam.journal_error']
    assert len(errors) == 3
    assert [e['payload']['count'] for e in errors] == [1, 2, 3]
    reports = [e['payload'] for e in events if e['event'] == 'redteam.review']
    assert reports[-1]['mode'] == mode and reports[-1]['verdict'] == 'error'
    assert not any(e['event'] == 'redteam.worker_error' for e in events)


def test_current_shadow_cannot_downgrade_durable_on_after_read_failure(rig, monkeypatch):
    make, _ = rig
    runner, row = make('shadow', durable_mode='on')
    break_reads(monkeypatch, runner, 3)
    invoke(runner, row)
    final = runner.journal.get(row['job_id'])
    assert final['state'] == 'UNKNOWN'
    assert final['error_code'] == 'review_journal_unavailable'


@pytest.mark.parametrize('mode', ['on', 'shadow'])
def test_permanent_journal_outage_never_claims_approval(rig, monkeypatch, mode):
    make, _ = rig
    runner, row = make(mode)
    original, reads = break_reads(monkeypatch, runner, None)
    invoke(runner, row)
    final = runner.journal.get(row['job_id'])
    # A live shadow setting cannot disprove a stricter unreadable durable mode.
    assert final['state'] == 'UNKNOWN'
    assert final['error_code'] == 'review_journal_unavailable'
    assert len(reads) == 7  # Three reads, three closeout attempts, final CAS mode probe.
    assert json.loads(final['result_json'])['redteam']['verdict'] == 'error'
    assert len([e for e in original(row['job_id'])
                if e['event'] == 'redteam.journal_error']) == 3


@pytest.mark.parametrize('mode,state', [('on', 'UNKNOWN'), ('shadow', 'SUCCEEDED')])
def test_failed_diagnostic_write_does_not_approve_or_strand(rig, monkeypatch, mode, state):
    make, _ = rig
    runner, row = make(mode)
    original, _ = break_reads(monkeypatch, runner, 3)
    event = runner.journal.event

    def write(job_id, name, **kwargs):
        if name == 'redteam.journal_error':
            raise RuntimeError('diagnostic write unavailable')
        return event(job_id, name, **kwargs)

    monkeypatch.setattr(runner.journal, 'event', write)
    invoke(runner, row)
    final = runner.journal.get(row['job_id'])
    assert final['state'] == state
    assert final['error_code'] == 'review_journal_unavailable'
    assert json.loads(final['result_json'])['redteam']['verdict'] == 'error'
    assert any(e['event'] == 'redteam.review_released' for e in original(row['job_id']))


def test_read_retry_cannot_extend_original_review_deadline(rig, monkeypatch):
    make, sleeps = rig
    runner, row = make('on')
    now = [1000.0]
    monkeypatch.setattr(runner, '_monotonic', lambda: now[0])
    row['_review_deadline'] = now[0] + 0.01
    original, reads = break_reads(monkeypatch, runner, 1)
    reviews = []
    monkeypatch.setattr(runner, '_review_checkpoint_once', lambda *a: reviews.append(a))

    def advance(delay):
        sleeps.append(delay)
        now[0] += delay + 0.001

    monkeypatch.setattr(runner_module.time, 'sleep', advance)
    invoke(runner, row)
    final = runner.journal.get(row['job_id'])
    assert final['state'] == 'UNKNOWN'
    assert final['error_code'] == 'review_deadline_exceeded'
    assert reviews == []
    assert 0 < sleeps[0] <= 0.011


@pytest.mark.parametrize('read_failures', [0, 1])
def test_existing_worker_exhaustion_still_blocks_without_review(rig, monkeypatch, read_failures):
    make, _ = rig
    runner, row = make('on')
    for _ in range(runner_module.MAX_REVIEW_WORKER_ERRORS):
        runner.journal.event(row['job_id'], 'redteam.worker_error', payload={})
    break_reads(monkeypatch, runner, read_failures)
    reviews = []
    monkeypatch.setattr(runner, '_review_checkpoint_once', lambda *a: reviews.append(a))
    invoke(runner, row)
    final = runner.journal.get(row['job_id'])
    assert final['state'] == 'UNKNOWN'
    assert final['error_code'] == 'review_worker_errors_exhausted'
    assert reviews == []
