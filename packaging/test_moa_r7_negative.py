"""Executable single-fault controls: restore each bug and require its regression to fail."""
import inspect
import textwrap
import traceback
import pytest
import company_runner as runner
import moa_ceo as moa
import test_moa_r7_infra as infra
import test_moa_r7_fallback as fallback
from test_moa_ceo import available_planning_models  # noqa: F401 -- autouse candidate fixture


def mutate(monkeypatch, target, name, old, new):
    fn = getattr(target, name)
    source = textwrap.dedent(inspect.getsource(fn))
    assert source.count(old) == 1
    namespace = {}
    exec(compile(source.replace(old, new), "<r7-single-fault-control>", "exec"), fn.__globals__, namespace)
    monkeypatch.setattr(target, name, namespace[name])


def killed(label, call):
    with pytest.raises((AssertionError, moa.MoaFailed, runner.StepIndependenceStop)) as caught:
        call()
    print("CONTROL_KILLED " + label)
    print("".join(traceback.format_exception(type(caught.value), caught.value, caught.value.__traceback__)))


def test_control_unknown_failure_counts_again(monkeypatch, tmp_path):
    mutate(monkeypatch, moa, "moa_eligibility", 'and row["id"] in task_failures', 'and True')
    killed("unknown-failure-counted", lambda: infra.test_environment_failure_twice_does_not_admit(
        tmp_path, RuntimeError("unrecognized executor outage")))


def test_control_unavailable_ceo_direct_fail_again(monkeypatch, tmp_path):
    mutate(monkeypatch, moa, "run_step", 'return policy_fallback(reason)\n    legacy_aggregator',
           'raise MoaFailed(reason)\n    legacy_aggregator')
    killed("unavailable-ceo-direct-fail", lambda: fallback.test_unavailable_ceo_before_references_uses_named_step(tmp_path, True))


def test_control_synthesis_roster_not_rechecked(monkeypatch, tmp_path):
    mutate(monkeypatch, moa, "_run_reference_step", 'if not current.get(aggregator, {}).get("available"):', 'if False:')
    killed("paid-references-ceo-disappeared", lambda: fallback.test_ceo_disappears_after_paid_references_keeps_cost(tmp_path))


def test_control_call_unavailability_direct_fail(monkeypatch, tmp_path):
    mutate(monkeypatch, moa, "_run_reference_step", 'if not aggregate["ok"] and aggregate.get("model_unavailable"):', 'if False:')
    killed("synthesis-route-unavailable", lambda: fallback.test_synthesis_call_unavailable_falls_back_and_keeps_reference_cost(
        tmp_path, moa.MoaModelUnavailable("offline")))


def test_control_ceo_unavailable_selects_offline_again(monkeypatch, tmp_path):
    mutate(monkeypatch, moa, "single_model_choice",
           'states = available_models(policy, root=root) if table is None else table',
           'return ceo, effort, {"reason": "unnamed_step_ceo_selected", "why_self": "old behavior"}')
    killed("denied-step-offline-ceo-selected", lambda: fallback.test_denied_unnamed_step_with_unavailable_ceo_selects_independent_roster_model(tmp_path))


def test_control_roster_independence_removed(monkeypatch):
    mutate(monkeypatch, moa, "single_model_choice",
           'and not (redteam_model and (company_ledger.same_model(model, redteam_model)\n                                           or company_ledger.same_family(model, redteam_model)))',
           'and True')
    killed("roster-reviewer-independence-removed", fallback.test_roster_choice_skips_disabled_disallowed_and_reviewer_family)


def test_control_goal_truncated_again(monkeypatch, tmp_path):
    mutate(monkeypatch, runner.CompanyService, "_execute_steps", '"goal": str(step.get("goal") or "")',
           '"goal": str(step.get("goal") or "")[:2000]')
    killed("long-goal-truncated", lambda: fallback.test_denied_unnamed_step_with_unavailable_ceo_selects_independent_roster_model(tmp_path))
