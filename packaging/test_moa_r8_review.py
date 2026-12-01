"""R8 review fixes: synthetic callers and memory-only negative controls."""
import inspect
import json

import pytest

import moa_ceo as moa
from test_moa_ceo import STEP, CONTEXT, FakeCaller, FakeLedger, policy, roster


@pytest.mark.parametrize("failure_type", [moa.MoaModelUnavailable, ConnectionError, TimeoutError])
def test_unavailable_synthesis_audits_single_choice(tmp_path, failure_type):
    class UnavailableCaller(FakeCaller):
        def __call__(self, *, model_id, messages, effort="medium", timeout=0.0, role=""):
            if role == "aggregator":
                raise failure_type("synthetic unavailable")
            return super().__call__(model_id=model_id, messages=messages, effort=effort,
                                    timeout=timeout, role=role)

    caller, ledger = UnavailableCaller(cost=0.1), FakeLedger()
    context = {**CONTEXT, "redteam_model": "synthetic-reviewer"}
    with roster():
        result = moa.run_step(STEP["moa"], step=STEP, context=context,
                              policy=policy(), caller=caller, ledger=ledger, root=tmp_path)
    choice, = ledger.find("moa_single_model_choice")
    assert choice["model_id"] == STEP["model_id"] == result["model_id"]
    assert choice["effort"] == STEP["effort"]
    assert choice["reason"] == "explicit_step_model"
    assert choice["redteam_model"] == context["redteam_model"]
    assert choice["fallback_reason"] == "moa_aggregator_unavailable:ceo-model-9"
    assert ledger.find("moa_degraded")[-1]["reason"] == choice["fallback_reason"]
    paid = sum(row["cost_cny"] for kind in ("moa_reference", "moa_aggregate")
               for row in ledger.find(kind))
    assert result["cost_cny"] == pytest.approx(paid)


NEW_CHECKS = {"unclassified_execution_failure_excluded", "task_execution_failure_counted",
              "task_failure_scope_bound", "task_failure_requires_execution_start",
              "single_choice_independent_and_allowed"}


def test_self_evaluate_covers_classified_failures_and_choice():
    result = moa.self_evaluate()
    print("R8_SELFEVAL " + json.dumps(result, sort_keys=True))
    assert NEW_CHECKS <= result["checks"].keys()
    assert all(result["checks"][key] is True for key in NEW_CHECKS)
    assert result["ok"] is True


@pytest.mark.parametrize("old,new,expected", [
    ('value.get("category") == "task"', 'True', "unclassified_execution_failure_excluded"),
    ('value.get("category") == "task"', 'False', "task_execution_failure_counted"),
    ('value.get("identity") == identity', 'True', "task_failure_scope_bound"),
    ('value.get("task_id") == task_id', 'True', "task_failure_scope_bound"),
    ('value.get("round") == row.get("round")', 'True', "task_failure_scope_bound"),
    ('event.get("at", -1) >= (row.get("ended_at") or float("inf"))',
     'True', "task_failure_scope_bound"),
    ('row["id"] in executed', 'True', "task_failure_requires_execution_start"),
])
def test_self_evaluate_detects_failure_gate_mutation(monkeypatch, old, new, expected):
    source = inspect.getsource(moa.moa_eligibility)
    assert old in source
    namespace = {}
    exec(compile(source.replace(old, new), "<r8-memory-negative-control>", "exec"),
         moa.__dict__, namespace)
    monkeypatch.setattr(moa, "moa_eligibility", namespace["moa_eligibility"])
    result = moa.self_evaluate()
    print("R8_NEGATIVE " + json.dumps(result, sort_keys=True))
    assert result["checks"][expected] is False
    assert result["ok"] is False


@pytest.mark.parametrize("model", ["self-reviewer-1", "self-reviewer-2", "unauthorized-1",
                                   "disabled-1"])
def test_self_evaluate_detects_bad_single_choice(monkeypatch, model):
    monkeypatch.setattr(moa, "single_model_choice", lambda *a, **kw: (model, "high", {}))
    result = moa.self_evaluate()
    assert result["checks"]["single_choice_independent_and_allowed"] is False
    assert result["ok"] is False
