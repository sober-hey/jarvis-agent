"""Owned offline hooks and declaration edges for asynchronous review helpers."""
import ast
import importlib
from pathlib import Path
from unittest import TestCase

import pytest

from test_ops_self_evaluation import evaluate


def test_review_components_have_registered_sources_and_real_consumer_edges():
    from integration_registry import REGISTRY

    for name in ('review_lane', 'task_presentation'):
        component = REGISTRY.get(name)
        assert component.source_paths == (name + '.py',)
        assert component.wiring.self_evaluate
        assert REGISTRY._has_self_evaluate(component)
        assert 'test_review_integration_evaluation.py' in component.wiring.tests
        assert name not in {item.component_id for item in REGISTRY.orphans()}
    assert 'review_lane' in REGISTRY.get('task_workers').wiring.reads_from
    assert 'task_presentation' in REGISTRY.get('web_server').wiring.reads_from
    assert REGISTRY.get('task_presentation').wiring.reads_from == ('task_workers',)
    for consumer, helper, entrypoint in (
        ('task_workers', 'review_lane', 'run_review'),
        ('web_server', 'task_presentation', 'review_phase'),
    ):
        tree = ast.parse((Path(__file__).parent / (consumer + '.py')).read_text())
        assert any(isinstance(n, ast.ImportFrom) and n.module == helper
                   and any(a.name == entrypoint for a in n.names) for n in ast.walk(tree))
        assert any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                   and n.func.id == entrypoint for n in ast.walk(tree))
    # K0 runner is not a packaging component: verify its real import and call,
    # rather than fabricate an edge from the unrelated packaging/jarvis.py CLI.
    runner = Path(__file__).resolve().parents[1] / 'src/jarvis/k0/tasks/runner.py'
    tree = ast.parse(runner.read_text())
    assert any(isinstance(n, ast.Import) and any(a.name == 'review_lane' for a in n.names)
               for n in ast.walk(tree))
    assert any(isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
               and isinstance(n.func.value, ast.Name) and n.func.value.id == 'review_lane'
               and n.func.attr == 'run_review' for n in ast.walk(tree))


@pytest.mark.parametrize('name', ['review_lane', 'task_presentation'])
def test_owned_hooks_are_offline_and_return_detached_reports(name, monkeypatch):
    module = importlib.import_module(name)

    def forbidden(*args, **kwargs):
        raise AssertionError('offline evaluation must not execute reviews or query state')

    monkeypatch.setattr(module, 'run_review' if name == 'review_lane' else '_review_checkpoint', forbidden)
    if name == 'review_lane':
        monkeypatch.setattr(module.threading, 'Thread', forbidden)
        monkeypatch.setattr(module._SLOTS, 'acquire', forbidden)
    _, first = evaluate(TestCase(), name)
    assert first['ok']
    first['known_limitations'].append('caller mutation')
    _, fresh = evaluate(TestCase(), name)
    assert 'caller mutation' not in fresh['known_limitations']


@pytest.mark.parametrize('field,value', [('MAX_LIVE_REVIEWS', 0), ('TOTAL_TIMEOUT_S', 0),
                                          ('TOTAL_TIMEOUT_S', float('inf'))])
def test_lane_hook_reports_invalid_live_limits(field, value, monkeypatch):
    import review_lane
    monkeypatch.setattr(review_lane, field, value)
    _, report = evaluate(TestCase(), 'review_lane')
    assert not report['ok']


def test_presentation_hook_reports_missing_checkpoint_resolver(monkeypatch):
    import task_presentation
    monkeypatch.setattr(task_presentation, '_review_checkpoint', None)
    _, report = evaluate(TestCase(), 'task_presentation')
    assert not report['ok']
