"""Mutation switches require an explicit environment opt-in, never registration."""

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

SOURCE = Path(__file__).with_name("test_review_bounds_r4.py")


def _switch():
    tree = ast.parse(SOURCE.read_text())
    node = next(
        n
        for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "_negative_no_journal_enabled"
    )
    namespace = {}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(SOURCE), "exec"), namespace)
    return namespace[node.name]


def test_registered_marker_does_not_activate_mutation(monkeypatch, pytestconfig):
    pytestconfig.addinivalue_line("markers", "k0_r4_negative_no_journal: registered only")
    monkeypatch.delenv("JARVIS_TEST_NEGATIVE_NO_JOURNAL", raising=False)
    assert not _switch()()
    monkeypatch.setenv("JARVIS_TEST_NEGATIVE_NO_JOURNAL", "0")
    assert not _switch()()


def test_mutation_requires_exact_explicit_opt_in(monkeypatch):
    monkeypatch.setenv("JARVIS_TEST_NEGATIVE_NO_JOURNAL", "1")
    assert _switch()()
    monkeypatch.setenv("JARVIS_TEST_NEGATIVE_NO_JOURNAL", "true")
    assert not _switch()()


def test_bounds_mutation_calls_environment_switch_not_marker_registry():
    tree = ast.parse(SOURCE.read_text())
    node = next(
        n
        for n in tree.body
        if isinstance(n, ast.FunctionDef)
        and n.name == "test_failclosed_history_outage_unknown_replays_without_reexecution"
    )
    branch = next(n for n in node.body if isinstance(n, ast.If))
    assert isinstance(branch.test, ast.Call)
    assert isinstance(branch.test.func, ast.Name)
    assert branch.test.func.id == "_negative_no_journal_enabled"
    assert "pytestconfig" not in {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def test_legacy_marker_switch_is_detected_negative_control():
    config = SimpleNamespace(getini=lambda name: ["k0_r4_negative_no_journal"])

    def legacy_enabled() -> bool:
        return "k0_r4_negative_no_journal" in config.getini("markers")

    with pytest.raises(AssertionError):
        assert not legacy_enabled(), "registration must not enable mutation"
