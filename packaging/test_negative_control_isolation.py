"""Test-only negative controls require explicit env, never marker registration."""
import ast
from pathlib import Path

import pytest

import task_workers as tw
import test_company_self_evaluate_modes as company_tests
import test_review_deadline_r3 as deadline_tests


@pytest.mark.parametrize('override', [None, '', 'retained'])
def test_company_negative_evidence_path(tmp_path, monkeypatch, override):
    monkeypatch.delenv('JARVIS_NEGATIVE_EVIDENCE_DIR', raising=False)
    explicit = tmp_path / 'retained'
    if override is not None:
        monkeypatch.setenv('JARVIS_NEGATIVE_EVIDENCE_DIR', str(explicit) if override else '')
    # Evaluate the real destination expression without running a mutation or
    # allowing the old default to write into the checkout under test.
    tree = ast.parse(Path(company_tests.__file__).read_text())
    function = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                    and n.name == 'test_regression_controls')
    assignment = next(n for n in ast.walk(function) if isinstance(n, ast.Assign)
                      and any(isinstance(t, ast.Name) and t.id == 'evidence'
                              for t in n.targets))
    expression = ast.Expression(assignment.value)
    destination = eval(compile(expression, '<negative-evidence-path>', 'eval'),
                       vars(company_tests),
                       {'tmp_path': tmp_path, 'base': Path(company_tests.__file__).parent})
    assert destination == (explicit if override else tmp_path / 'negative')


@pytest.mark.parametrize('mode', [None, '', 'off'])
def test_registered_markers_do_not_enable_deadline_mutation(monkeypatch, mode):
    monkeypatch.delenv('JARVIS_TEST_TASKPOOL_R3_NEGATIVE', raising=False)
    if mode is not None:
        monkeypatch.setenv('JARVIS_TEST_TASKPOOL_R3_NEGATIVE', mode)
    original = tw.TaskPool._review_attempt

    class Config:
        def getini(self, name):
            assert name == 'markers'
            return ['taskpool_r3_negative_no_cas',
                    'taskpool_r3_negative_no_revision',
                    'taskpool_r3_negative_no_state']

    class Request:
        config = Config()

    deadline_tests.deadline_negative_control.__wrapped__(monkeypatch, Request())
    assert tw.TaskPool._review_attempt is original


@pytest.mark.parametrize('mode', ['no_cas', 'no_revision', 'no_state'])
def test_explicit_env_enables_only_requested_deadline_mutation(monkeypatch, mode):
    monkeypatch.setenv('JARVIS_TEST_TASKPOOL_R3_NEGATIVE', mode)
    original = tw.TaskPool._review_attempt

    class Config:
        def getini(self, name):
            return []

    class Request:
        config = Config()

    deadline_tests.deadline_negative_control.__wrapped__(monkeypatch, Request())
    assert tw.TaskPool._review_attempt is not original
