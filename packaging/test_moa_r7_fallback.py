"""R7 unavailable CEO: named execution or independent roster choice, never blind fail."""
import pytest
import company_runner
import moa_ceo as moa
from test_company_runner import make_service
from test_moa_ceo import STEP, CONTEXT, FakeCaller, FakeLedger, FakeEntry, ROSTER, policy, roster
from test_moa_r6_fallback import denied_step
from test_moa_ceo import available_planning_models  # noqa: F401 -- autouse candidate fixture


@pytest.mark.parametrize("missing", [True, False])
def test_unavailable_ceo_before_references_uses_named_step(tmp_path, missing):
    table = dict(ROSTER)
    if missing:
        table.pop("ceo-model-9")
    else:
        table["ceo-model-9"] = FakeEntry(disabled="offline")
    caller, ledger = FakeCaller(), FakeLedger()
    with roster(table):
        result = moa.run_step(STEP["moa"], step=STEP, context=CONTEXT,
                              policy=policy(), caller=caller, ledger=ledger, root=tmp_path)
    assert caller.models == [STEP["model_id"]]
    assert result["model_id"] == STEP["model_id"]
    assert ledger.find("moa_degraded")[0]["cost_cny"] == 0


def test_ceo_disappears_after_paid_references_keeps_cost(tmp_path):
    table = dict(ROSTER)
    class DisablingCaller(FakeCaller):
        def __call__(self, *, model_id, messages, effort="medium", timeout=0.0, role=""):
            result = super().__call__(model_id=model_id, messages=messages, effort=effort,
                                      timeout=timeout, role=role)
            if role == "reference":
                table["ceo-model-9"] = FakeEntry(disabled="offline")
            return result
    caller, ledger = DisablingCaller(cost=0.1), FakeLedger()
    with roster(table):
        result = moa.run_step(STEP["moa"], step=STEP, context=CONTEXT,
                              policy=policy(), caller=caller, ledger=ledger, root=tmp_path)
    assert "ceo-model-9" not in caller.models
    assert caller.models[-1] == STEP["model_id"]
    assert result["cost_cny"] == pytest.approx(0.4)
    assert ledger.find("moa_degraded")[-1]["prior_cost_cny"] == pytest.approx(0.3)


def test_denied_unnamed_step_with_unavailable_ceo_selects_independent_roster_model(tmp_path):
    seen = []
    def ordinary(step, context):
        seen.append(step)
        return {"output": "ordinary", "model_id": step["model_id"]}
    pol = policy(ceo_model="offline")
    service, ledger, _ = make_service(tmp_path, runner=ordinary, policy=pol)
    task = ledger.create_task("web", "roster fallback")
    step = denied_step(model_id="", goal="X" * 3000 + "REQUIRED_TAIL")
    plan = {"steps": [step],
            "redteam": {"model_id": "kimi-k9", "effort": "high"}}
    with roster():
        service._execute_steps(task, plan, 1, "fallback", [])
    assert seen[0]["goal"].startswith(step["goal"])
    assert seen[0]["model_id"] in ROSTER and seen[0]["model_id"] != "kimi-k9"
    events = ledger.task_detail(task)["decisions"]
    choice = next(e["detail"] for e in events if e["kind"] == "moa_single_model_choice")
    assert choice["reason"] == "ceo_unavailable_roster_selected"
    assert choice["unavailable_ceo"] == "offline"


def test_no_independent_available_fallback_fails_before_execution(tmp_path):
    seen = []
    service, ledger, _ = make_service(tmp_path, runner=lambda s, c: seen.append(s),
                                      policy=policy(ceo_model="offline"))
    task = ledger.create_task("web", "none independent")
    plan = {"steps": [denied_step(model_id="")],
            "redteam": {"model_id": "kimi-k9", "effort": "high"}}
    with roster({"kimi-k9": FakeEntry()}), pytest.raises(moa.MoaFailed, match="no_independent_available"):
        service._execute_steps(task, plan, 1, "fallback", [])
    assert not seen


@pytest.mark.parametrize("failure", [moa.MoaModelUnavailable("model missing"),
                                      ConnectionError("offline"), TimeoutError("timeout")])
def test_synthesis_call_unavailable_falls_back_and_keeps_reference_cost(tmp_path, failure):
    class UnavailableCaller(FakeCaller):
        def __call__(self, *, model_id, messages, effort="medium", timeout=0.0, role=""):
            if role == "aggregator":
                raise failure
            return super().__call__(model_id=model_id, messages=messages, effort=effort,
                                    timeout=timeout, role=role)
    caller, ledger = UnavailableCaller(cost=0.1), FakeLedger()
    with roster():
        result = moa.run_step(STEP["moa"], step=STEP, context=CONTEXT,
                              policy=policy(), caller=caller, ledger=ledger, root=tmp_path)
    assert result["model_id"] == STEP["model_id"]
    refs = sum(e["cost_cny"] for e in ledger.find("moa_reference"))
    aggregate = sum(e["cost_cny"] for e in ledger.find("moa_aggregate"))
    assert result["cost_cny"] == pytest.approx(refs + aggregate)
    assert ledger.find("moa_degraded")[-1]["prior_cost_cny"] >= 0.3


def test_roster_choice_skips_disabled_disallowed_and_reviewer_family():
    pol = {"roles": {"ceo": {"model_id": "offline", "reasoning_effort": "high"}},
           "models": {"allow": ["gpt-5", "gpt-4.1", "allowed-independent", "disabled"]}}
    table = {"disabled": {"available": False}, "not-authorized": {"available": True},
             "gpt-5": {"available": True}, "gpt-4.1": {"available": True},
             "allowed-independent": {"available": True}}
    model, _, choice = moa.single_model_choice({}, pol, table=table, redteam_model="gpt-5")
    assert model == "allowed-independent"
    assert choice["unavailable_ceo"] == "offline"
