"""R6 negative controls restore exactly one old predicate in memory."""
import inspect
import os
import textwrap
from pathlib import Path

import pytest
import sys as _sys
import pathlib as _pathlib
_src = str(_pathlib.Path(__file__).resolve().parents[1] / "src")
while _src in _sys.path:
    _sys.path.remove(_src)
_sys.path.insert(0, _src)
_j = _sys.modules.get("jarvis")
if _j is not None and not hasattr(_j, "__path__"):
    del _sys.modules["jarvis"]

import jarvis.k0.tasks.runner as runner_module
from test_k0_outcome_ownership_r5 import rig
import test_k0_outcome_accounting_r6 as regressions


@pytest.mark.parametrize('defect', ['missing_ownership', 'shadow_deny'])
def test_old_predicate_fails_same_regression(rig, monkeypatch, defect, tmp_path):
    source = textwrap.dedent(inspect.getsource(runner_module.TaskRunner._note_owned_outcome))
    if defect == 'missing_ownership':
        before = ('outcome = ("superseded" if ownership_proven and review.get("mode") == "on"\n'
                  '                       else "unknown")')
        after = 'outcome = "superseded"'
    else:
        before = ('if (review["decision"] == "deny" and review.get("mode") == "on" and blocked):')
        after = 'if review["decision"] not in {"allow", "execute"}:'
    assert source.count(before) == 1
    scope = dict(vars(runner_module))
    exec(compile(source.replace(before, after), '<rrtp5-negative-' + defect + '>', 'exec'), scope)
    monkeypatch.setattr(runner_module.TaskRunner, '_note_owned_outcome', scope['_note_owned_outcome'])
    with pytest.raises(AssertionError) as failure:
        if defect == 'missing_ownership':
            regressions.test_missing_ownership_closes_executed_legacy_review_as_unknown(
                rig, 'SUCCEEDED', monkeypatch)
        else:
            regressions.test_owned_deny_is_accounted_as_execution(
                rig, monkeypatch, 'shadow', 'SUCCEEDED', 'committed')
    message = str(failure.value)
    assert ('superseded' if defect == 'missing_ownership' else 'denied') in message
    record = tmp_path / 'rrtp5-negative.txt'
    with record.open('a') as stream:
        stream.write('NEGATIVE ' + defect + ': same regression is RED\n' + message + '\n')
