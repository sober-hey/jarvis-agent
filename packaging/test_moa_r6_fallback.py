"""r6: admission/spec fallback preserves named single-model routing and independence."""
import pytest

import company_runner
import moa_ceo as moa
from test_company_runner import make_service
from test_moa_ceo import STEP, CONTEXT, FakeCaller, FakeLedger, policy, roster
from test_moa_ceo import available_planning_models  # noqa: F401 -- autouse candidate fixture


def denied_step(**changes):
    return {**STEP, "pure_text": True, "moa_difficulty": "", "moa_reason": "", **changes}


@pytest.mark.parametrize("invalid", [False, True])
def test_direct_fallback_uses_explicit_model_and_effort(tmp_path, invalid):
    step = denied_step(effort="low")
    caller, ledger = FakeCaller(), FakeLedger()
    with roster():
        result = moa.run_step({"reference_models": []} if invalid else step["moa"],
            step=step, context=CONTEXT, policy=policy(), caller=caller, ledger=ledger,
            root=tmp_path)
    assert result["model_id"] == step["model_id"]
    assert [(c["model_id"], c["effort"]) for c in caller.calls] == [(step["model_id"], "low")]


@pytest.mark.parametrize("invalid", [False, True])
def test_runner_denial_or_invalid_spec_uses_ordinary_executor(tmp_path, invalid):
    seen = []
    def ordinary(step, context):
        seen.append((step, context))
        return {"output": "normal-tools-path", "model_id": step["model_id"]}
    service, ledger, _ = make_service(tmp_path, runner=ordinary, policy=policy())
    task = ledger.create_task("web", "fallback")
    step = denied_step(effort="low")
    if invalid:
        step["moa"] = {"reference_models": []}
    caller = FakeCaller()
    service._injected_moa_caller = caller
    with roster():
        result = service._execute_steps(task, {"steps": [step]}, 1, "fallback", [])
    assert not caller.calls
    assert len(seen) == 1 and seen[0][0]["moa"] is False
    assert seen[0][0]["model_id"] == step["model_id"] and seen[0][0]["effort"] == "low"
    assert result[0]["output"] == "normal-tools-path"
    row = ledger.task_detail(task)["steps"][0]
    assert row["model"] == step["model_id"] and not row["moa"]


def test_unnamed_fallback_selects_ceo_with_why_self_audit(tmp_path):
    seen = []
    def ordinary(step, context):
        seen.append(step)
        return {"output": "ceo single", "model_id": step["model_id"]}
    service, ledger, _ = make_service(tmp_path, runner=ordinary, policy=policy())
    task = ledger.create_task("web", "unnamed")
    with roster():
        service._execute_steps(task, {"steps": [denied_step(model_id="")]}, 1, "request", [])
    assert seen[0]["model_id"] == "ceo-model-9"
    assert seen[0]["role"] == "ceo" and seen[0]["why_self"].strip()
    events = ledger.task_detail(task)["decisions"]
    choices = [e["detail"] for e in events if e["kind"] == "moa_single_model_choice"]
    assert choices and choices[0]["reason"].strip() and choices[0]["why_self"].strip()


def test_ordinary_fallback_allows_pinned_reviewer_to_share_actual_model(tmp_path):
    seen = []
    def ordinary(step, context):
        seen.append(step)
        return {"output": "already ran", "model_id": "ceo-model-9"}
    service, ledger, _ = make_service(tmp_path, runner=ordinary, policy=policy())
    task = ledger.create_task("web", "independence")
    step = denied_step()
    plan = {"steps": [step], "redteam": {"model_id": "ceo-model-9", "effort": "high"}}
    # Owner pin deliberately allows the executor and reviewer to be identical.
    with roster():
        result = service._execute_steps(task, plan, 1, "request", [])
    assert result[0]["model_id"] == "ceo-model-9"
    assert seen and seen[0]["model_id"] == step["model_id"]
    assert ledger.task_detail(task)["steps"][0]["status"] == "ok"
