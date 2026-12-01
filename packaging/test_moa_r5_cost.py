"""Fanout accounting regressions; fake calls only, no database or provider."""
import ast
from pathlib import Path
from concurrent.futures import TimeoutError as FutureTimeout

import pytest
import moa_ceo as moa


class Audit:
    def __init__(self):
        self.events = []

    def decide(self, actor, kind, detail):
        self.events.append((kind, detail))


def fanout(monkeypatch, tmp_path, failure, *, fake_future=False):
    audit = Audit()
    calls = []

    def caller(**kwargs):
        calls.append(kwargs)
        raise AssertionError("provider must not be called")

    def fail(*args, **kwargs):
        raise failure

    if fake_future:
        class Future:
            def result(self, timeout):
                raise failure

        class Pool:
            def __init__(self, **kwargs):
                pass

            def submit(self, *args, **kwargs):
                return Future()

            def shutdown(self, **kwargs):
                pass

        monkeypatch.setattr(moa, "ThreadPoolExecutor", Pool)
    else:
        # Exercise the outer future-error boundary independently of the inner
        # coordinator handler (which may return its own audited fallback).
        monkeypatch.setattr(moa, "_run_global_call", fail)
    price = {"input_cny_per_mtok": 321.0, "output_cny_per_mtok": 654.0}
    results = moa._fanout(caller, [{"model_id": "test-ref", "reasoning_effort": "high"}],
                          "accounting probe", 0.01, default_effort="medium", max_workers=None,
                          root=tmp_path, ledger=audit, task_id="task-cost", index=2,
                          prices={"test-ref": price})
    assert not calls
    assert len(results) == len(audit.events) == 1
    result = results[0]
    kind, event = audit.events[0]
    assert event["call_id"] == result["call_id"]
    assert event["task_id"] == "task-cost" and event["index"] == 2
    assert event["model_id"] == "test-ref"
    assert "cost_cny" in event
    assert event["cost_cny"] == result["cost_cny"]
    return result, kind, event, price


def test_fanout_future_timeout_records_cost_field(monkeypatch, tmp_path):
    result, kind, event, price = fanout(monkeypatch, tmp_path, FutureTimeout(), fake_future=True)
    expected = moa._unknown_cost("test-ref", "high", moa._messages("accounting probe"), price)
    assert expected > 0
    assert kind == "moa_call_timeout"
    assert result["cost_cny"] == event["estimated_cost_cny"] == expected
    assert result["result_unknown"] is event["result_unknown"] is True
    assert result["price_unknown"] is True
    assert result["why"] == "timeout_result_unknown"


def test_fanout_unclassified_exception_is_unknown_error_not_timeout(monkeypatch, tmp_path):
    result, kind, event, price = fanout(monkeypatch, tmp_path, RuntimeError("future failed"),
                                      fake_future=True)
    expected = moa._unknown_cost("test-ref", "high", moa._messages("accounting probe"), price)
    assert expected > 0
    assert kind == "moa_call_error"
    assert result["cost_cny"] == event["estimated_cost_cny"] == expected
    assert result["result_unknown"] is event["result_unknown"] is True
    assert result["price_unknown"] is True
    assert "RuntimeError: future failed" in result["why"]


@pytest.mark.parametrize("reason", ["moa_coordinator_state_invalid", "moa_coordinator_state_unreadable"])
def test_fanout_known_pre_call_coordinator_error_is_zero_not_timeout(monkeypatch, tmp_path, reason):
    result, kind, event, _ = fanout(monkeypatch, tmp_path, moa.MoaFailed(reason))
    assert kind == "moa_call_error"
    assert result["cost_cny"] == event["estimated_cost_cny"] == 0.0
    assert result["result_unknown"] is event["result_unknown"] is False
    assert result["price_unknown"] is False
    assert reason in result["why"]


def test_unwired_late_cost_projection_helpers_are_removed():
    tree = ast.parse(Path(moa.__file__).read_text())
    names = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
    assert not names.intersection({"_step_calls", "_step_cost", "_has_unknown_call_outcome"})
