"""Restore c5eadcb6 in memory; every defect must fail the same matrix assertion."""
from pathlib import Path

import pytest
from test_k0_outcome_ownership_r5 import rig
from test_k1_accounting_r9 import test_outcome_matrix as matrix_case

import sys as _sys
import pathlib as _pathlib
_src = str(_pathlib.Path(__file__).resolve().parents[1] / "src")
while _src in _sys.path:
    _sys.path.remove(_src)
_sys.path.insert(0, _src)
_j = _sys.modules.get("jarvis")
if _j is not None and not hasattr(_j, "__path__"):
    del _sys.modules["jarvis"]

import jarvis.k0.tasks.runner as module


@pytest.mark.parametrize('issue,mode,decision,ownership,state', [
    ('H', 'shadow', 'allow', 'proven_unlisted', 'SUCCEEDED'),
    ('M1', 'on', 'allow', 'mixed', 'SUCCEEDED'),
    ('M2', 'on', 'deny', 'owned', 'REJECTED'),
])
def test_c5eadcb6_negative(rig, monkeypatch, tmp_path, issue, mode, decision, ownership, state):
    source = (Path(__file__).parent / 'fixtures/k1_outcome_c5eadcb6.txt').read_text()
    scope = dict(vars(module))
    exec(compile(source, '<c5eadcb6-accounting-negative>', 'exec'), scope)
    monkeypatch.setattr(module.TaskRunner, '_note_owned_outcome', scope['_note_owned_outcome'])
    with pytest.raises(AssertionError) as failure:
        matrix_case(rig, monkeypatch, mode, decision, ownership, state)
    message = str(failure.value)
    assert ('superseded' if issue in {'H', 'M1'} else 'failed') in message
    text = f'NEGATIVE {issue}: c5eadcb6 same regression is RED\n{message}\n'
    (tmp_path / f'negative-{issue}.txt').write_text(text)
    print(text)


@pytest.mark.parametrize('consumer', ['budget', 'self_review'])
def test_unknown_as_zero_negative(tmp_path, monkeypatch, consumer):
    from test_k1_accounting_r9 import test_unknown_budget_and_review_consumers as consumer_case
    if consumer == 'budget':
        from jarvis.autonomy_budget import AutonomyLedger
        original = AutonomyLedger.get_usage
        def bad_usage(self, *args, **kwargs):
            return {**original(self, *args, **kwargs), 'actions': 0}
        monkeypatch.setattr(AutonomyLedger, 'get_usage', bad_usage)
    else:
        import json

        from jarvis import k1_self_review
        original = k1_self_review.build_messages
        def bad_messages(*args, **kwargs):
            messages = original(*args, **kwargs)
            payload = json.loads(messages[1]['content'])
            payload['execution_accounting']['possibly_executed'] = 0
            messages[1]['content'] = json.dumps(payload)
            return messages
        monkeypatch.setattr(k1_self_review, 'build_messages', bad_messages)
    with pytest.raises(AssertionError) as failure:
        consumer_case(tmp_path, monkeypatch)
    assert '0' in str(failure.value) and '1' in str(failure.value)
    text = f'NEGATIVE M3 {consumer}: unknown-as-zero same regression is RED\n{failure.value}\n'
    (tmp_path / f'negative-M3-{consumer}.txt').write_text(text)
    print(text)


def test_dispatched_cancel_negative(rig, monkeypatch, tmp_path):
    """Restore the pre-fix predicate (no dispatch evidence) in memory: case must go red."""
    from test_k1_accounting_r9 import test_dispatched_cancel_is_not_proven_non_execution as case
    def old_predicate(state, job, dispatched):
        return state in {'REJECTED', 'CANCELED'} and job is not None and job.get('effect_applied') == 0
    monkeypatch.setattr(module, '_proven_nonexecution', old_predicate)
    with pytest.raises(AssertionError) as failure:
        case(rig)
    message = str(failure.value)
    assert 'denied' in message
    text = 'NEGATIVE M4: pre-fix denied predicate is RED\n' + message + '\n'
    (tmp_path / 'negative-M4.txt').write_text(text)
    print(text)


def test_replayed_proven_set_negative(tmp_path, monkeypatch):
    """Restore replayed into the proven-not-executed set: same accounting case goes red."""
    from test_k1_accounting_r9 import test_replayed_is_not_proven_non_execution as case

    from jarvis import k1_self_review
    monkeypatch.setattr(k1_self_review, '_PROVEN_NOT_EXECUTED',
                        frozenset({'denied', 'superseded', 'replayed'}))
    with pytest.raises(AssertionError) as failure:
        case()
    message = str(failure.value)
    assert '3 == 2' in message  # proven_not_executed now counts the replay
    text = 'NEGATIVE M5: replayed counted as proven non-execution is RED\n' + message + '\n'
    (tmp_path / 'negative-M5.txt').write_text(text)
    print(text)


def test_effect_unknown_negative(rig, monkeypatch, tmp_path):
    """rrtp8 M3: restore int(... or 0) and the unknown-effect case goes red."""
    from test_k1_accounting_r9 import test_non_numeric_effect_applied_is_unknown_and_closes as case

    def old_predicate(state, job, dispatched):
        return (state in {'REJECTED', 'CANCELED'} and job is not None
                and int(job.get('effect_applied') or 0) == 0 and not dispatched)

    monkeypatch.setattr(module, '_proven_nonexecution', old_predicate)
    with pytest.raises((AssertionError, ValueError)) as failure:
        case(rig, 'REJECTED')
    text = ('NEGATIVE M6: unknown effect_applied read as zero is RED\n'
            + ''.join(__import__('traceback').format_exception(failure.value)))
    (tmp_path / 'negative-M6.txt').write_text(text)
    print(text)


def test_effect_none_negative(tmp_path, monkeypatch):
    """rrtp8 M3: the same old predicate calls None (unknown) a proven zero."""
    from test_k1_accounting_r9 import test_effect_applied_must_be_a_positive_zero as case

    def old_predicate(state, job, dispatched):
        return (state in {'REJECTED', 'CANCELED'} and job is not None
                and int(job.get('effect_applied') or 0) == 0 and not dispatched)

    monkeypatch.setattr(module, '_proven_nonexecution', old_predicate)
    with pytest.raises(AssertionError) as failure:
        case(None, False)
    message = str(failure.value)
    assert 'True is False' in message
    text = 'NEGATIVE M3b: None effect_applied read as zero is RED\n' + message + '\n'
    (tmp_path / 'negative-M3b.txt').write_text(text)
    print(text)


def test_start_name_only_negative(rig, monkeypatch, tmp_path):
    """rrtp8 M4: back to "no start event means never dispatched" and it goes red."""
    from test_k1_accounting_r9 import (
        test_run_without_the_start_event_name_is_not_proven_non_execution as case,
    )

    def start_only(job, events):
        if job is None:
            return True
        return any(str(event.get('event') or '') == 'start' for event in events or ())

    monkeypatch.setattr(module, '_dispatch_evidence', start_only)
    with pytest.raises(AssertionError) as failure:
        case(rig, 'dispatch')
    text = 'NEGATIVE M7: only the start event name counted is RED\n' + str(failure.value) + '\n'
    (tmp_path / 'negative-M7.txt').write_text(text)
    print(text)
