"""R7: only an explicitly typed task-output failure counts; unknown is excluded."""
import pytest
import company_runner as runner
import moa_ceo as moa
from test_company_runner import make_service
from test_moa_r6_gate import STEP as GATE_STEP, attempt
from test_moa_ceo import available_planning_models  # noqa: F401 -- autouse candidate fixture
STEP = {**GATE_STEP, "role": "执行部", "model_id": "deepseek-flash", "effort": "medium",
        "moa": False, "parallel_group": 0, "needs_redteam": True}


@pytest.mark.parametrize("failure", [
    RuntimeError("bwrap unavailable"), RuntimeError("NotDispatched"),
    TimeoutError("line timeout"), ConnectionError("network unavailable"),
    PermissionError("key read failed"), OSError("disk/IO unavailable"),
    RuntimeError("engine startup failed"), RuntimeError("model unavailable"),
    RuntimeError("unrecognized error"), runner.StepFailed("step_task_failed"),
])
def test_environment_failure_twice_does_not_admit(tmp_path, failure):
    def fail(step, context):
        raise failure
    service, ledger, _ = make_service(tmp_path, runner=fail)
    task = ledger.create_task("web", "environment")
    for round_ in (1, 2):
        with pytest.raises(type(failure)):
            service._execute_steps(task, {"steps": [STEP]}, round_, "environment", [])
    assert moa.moa_eligibility(STEP, ledger, task, 0)[2] == 0
    events = [e["detail"] for e in ledger.task_detail(task)["decisions"]
              if e["kind"] == "moa_execution_failure"]
    assert len(events) == 2 and all(e["category"] != "task" for e in events)
    assert all(e["exception_type"] == type(failure).__name__ for e in events)


def test_explicit_task_output_failure_twice_admits(tmp_path):
    def fail(step, context):
        raise runner.TaskOutputFailed("answer violates requested contract")
    service, ledger, _ = make_service(tmp_path, runner=fail)
    task = ledger.create_task("web", "task failure")
    for round_ in (1, 2):
        with pytest.raises(runner.TaskOutputFailed):
            service._execute_steps(task, {"steps": [STEP]}, round_, "task failure", [])
    assert moa.moa_eligibility(STEP, ledger, task, 0) == (True, "repeated_failure", 2)


def test_unclassified_historical_failed_rows_fail_closed(tmp_path):
    import company_ledger
    ledger = company_ledger.CompanyLedger(root=tmp_path)
    task = ledger.create_task("web", "legacy unknown")
    for round_ in (1, 2):
        attempt(ledger, task, round_, step=STEP)
    assert moa.moa_eligibility(STEP, ledger, task, 0)[2] == 0


@pytest.mark.parametrize("field", ["task_id", "step_id", "round", "identity"])
def test_task_failure_evidence_must_match_attempt(tmp_path, field):
    import company_ledger
    ledger = company_ledger.CompanyLedger(root=tmp_path)
    task = ledger.create_task("web", "scope")
    for round_ in (1, 2):
        sid = attempt(ledger, task, round_, step=STEP)
        value = dict(task_id=task, step_id=sid, round=round_,
                     identity=moa._moa_step_identity(STEP), category="task")
        value[field] = 99 if field == "round" else "wrong"
        ledger.decide("ceo", "moa_execution_failure", value)
    assert moa.moa_eligibility(STEP, ledger, task, 0)[2] == 0
