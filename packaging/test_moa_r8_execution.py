"""R8 production output validation; no fabricated failure ledger rows."""
import ast
import inspect
import json
import textwrap
from types import SimpleNamespace

import company_ledger as cl
import company_runner as cr
import moa_ceo as moa
import pytest
import redteam_pin
import task_workers as tw
from test_company_runner import _pool_for, admit, make_service, plan_two_steps
from test_moa_ceo import ROSTER, FakeCaller, roster


@pytest.fixture(autouse=True)
def available_planning_models(tmp_path, monkeypatch):
    # Plan admission has a separate catalogue from MoA's runtime roster.
    import company_model_selection
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("JARVIS_COMPANY_ROOT", str(tmp_path))
    names = (*ROSTER, cl.DEFAULT_REDTEAM_MODEL)
    rows = [{"id": name, "line": line, "capabilities": ["chat", "reasoning"],
             "task_types": ["chat", "reasoning"], "benchmarks": [],
             "benchmark": None, "price": None} for name in dict.fromkeys(names)
            for line in ("dashscope", "77api-gpt")]
    monkeypatch.setattr(company_model_selection, "candidates",
                        lambda root=None: [dict(row) for row in rows])


def setup_service(tmp_path, monkeypatch, execute):
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "on")
    monkeypatch.setenv("JARVIS_TASK_WORKERS", "1")
    monkeypatch.setenv("JARVIS_TURN_JUDGE", "on")
    monkeypatch.setenv("JARVIS_TASK_LEDGER_DB", str(tmp_path / "task-ledger.db"))
    plan = plan_two_steps()
    plan["redteam"]["effort"] = redteam_pin.EFFORT
    step = {**plan["steps"][0], "model_id": "deepseek-flash", "pure_text": True,
            "read_only": True, "moa": {"reference_models": ["kimi-k9", "llama-9-70b", "mistral-z"]}}
    plan["steps"] = [step]
    policy = cl.default_policy()
    policy["roles"]["ceo"]["model_id"] = "ceo-model-9"
    policy["guardrails"]["max_rounds"] = 3
    service, ledger, _ = make_service(tmp_path, plan=plan, policy=policy)
    service._injected_runner = None  # exercise production make_task_worker_runner
    service._injected_moa_caller = FakeCaller()
    pool = _pool_for(tmp_path, execute)
    return service, ledger, pool, step


def test_admit_run_once_two_completed_empty_outputs_allow_third_moa(tmp_path, monkeypatch):
    attempts = []
    def execute(task, prompt, directory, decision):
        attempts.append(task.task_id)
        return {"text": " \n"}
    service, ledger, pool, step = setup_service(tmp_path, monkeypatch, execute)
    try:
        with roster():
            ack = admit(service)
            assert service.run_once()
        detail = ledger.task_detail(ack["task_id"])
        admissions = [e["detail"] for e in detail["decisions"] if e["kind"] == "moa_admission"]
        assert [(v["allowed"], v["failure_count"]) for v in admissions] == [(False, 0), (False, 1), (True, 2), (True, 2)]
        failures = [e["detail"] for e in detail["decisions"] if e["kind"] == "moa_execution_failure"]
        assert len(attempts) == len(failures) == 2
        assert all(v["category"] == "task" and v["reason"] == "step_output_empty" for v in failures)
        assert [v["round"] for v in failures] == [1, 2]
        bound_step = json.loads(detail["task"]["ceo_plan_json"])["steps"][0]
        assert all(v["task_id"] == ack["task_id"] and v["index"] == 0
                   and v["identity"] == moa._moa_step_identity(bound_step) and v["step_id"] for v in failures)
        assert len(service._injected_moa_caller.calls) == 4
        assert detail["task"]["status"] == "done"
        print("R8 business gate: admissions=[(False,0),(False,1),(True,2)]; completed workers=2; MoA calls=4")
    finally:
        pool.stop()


@pytest.mark.parametrize("failure", [OSError("IO failure"), TimeoutError("timeout")])
def test_two_worker_infrastructure_failures_never_enable_moa(tmp_path, monkeypatch, failure):
    attempts = []
    def execute(task, prompt, directory, decision):
        attempts.append(task.task_id)
        raise failure
    service, ledger, pool, step = setup_service(tmp_path, monkeypatch, execute)
    def ordinary(step, context):
        attempts.append(context["round"])
        raise failure
    service._injected_runner = ordinary
    try:
        with roster():
            ack = admit(service)
            assert service.run_once()
            # Explicitly requeue the same admitted task; no synthetic failure rows.
            ledger.set_status(ack["task_id"], "triage")
            assert service.run_once()
        assert len(attempts) == 2
        assert moa.moa_eligibility(step, ledger, ack["task_id"], 0)[2] == 0
        events = ledger.task_detail(ack["task_id"])["decisions"]
        failures = [e["detail"] for e in events if e["kind"] == "moa_execution_failure"]
        assert len(failures) == 2 and all(v["category"] == "unclassified" for v in failures)
        assert not service._injected_moa_caller.calls
        print(f"R8 infra negative control: {type(failure).__name__} twice; failure_count=0; MoA calls=0")
    finally:
        pool.stop()


@pytest.mark.parametrize("payload,expected", [({}, cr.StepFailed), ({"output": None}, cr.StepFailed),
    ({"output": ""}, cr.TaskOutputFailed), ({"output": " \t"}, cr.TaskOutputFailed)])
def test_return_envelope_validation(payload, expected):
    context = {"task_id": "c", "step_id": "s", "index": 0, "round": 2, "identity": "v2:test"}
    with pytest.raises(expected) as caught:
        cr._validated_step_output(payload, context)
    assert type(caught.value) is expected
    if expected is cr.TaskOutputFailed:
        assert caught.value.binding == context


def test_free_text_failure_is_not_a_task_contract_signal():
    result = {"output": "FAILED: timeout or task impossible"}
    assert cr._validated_step_output(result, {}) is result


def test_memory_negative_control_detects_missing_validator(tmp_path, monkeypatch):
    monkeypatch.setattr(cr, "_validated_step_output", lambda result, context: result)
    with pytest.raises(AssertionError) as caught:
        test_admit_run_once_two_completed_empty_outputs_allow_third_moa(tmp_path, monkeypatch)
    assert "[(False, 0)]" in str(caught.value)
    print("NEGATIVE CONTROL: removing output validation in memory makes production gate assertion fail: " + str(caught.value))


@pytest.mark.parametrize("raw", ["{broken", "{}", "[]", '{"text":null}'])
def test_unreadable_worker_result_is_not_business_evidence(tmp_path, monkeypatch, raw):
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "off")   # internal-split P2：Sir 旧路径用例
    monkeypatch.setattr(tw, "enabled", lambda: True)
    monkeypatch.setattr(tw, "open_ledger", lambda root: SimpleNamespace(
        get=lambda task_id: SimpleNamespace(state="done", result_json=raw)))
    monkeypatch.setattr(tw, "submit_company_step", lambda *a, **kw: "t-test")
    monkeypatch.setattr(cr, "codex_line_available", lambda root: False)
    run = cr.make_task_worker_runner(tmp_path, timeout=1)
    with pytest.raises(cr.StepFailed) as caught:
        run({"role": "执行部", "goal": "contract"},
            {"task_id": "c-test", "index": 0, "round": 1})
    assert type(caught.value) is cr.StepFailed


@pytest.mark.parametrize("unsafe", ["side_effect", "requires_tool", "not_read_only"])
def test_unsafe_empty_report_never_retries(tmp_path, monkeypatch, unsafe):
    attempts = []
    def execute(task, prompt, directory, decision):
        attempts.append(task.task_id)
        return {"text": " "}
    service, ledger, pool, step = setup_service(tmp_path, monkeypatch, execute)
    try:
        if unsafe == "not_read_only":
            step["read_only"] = False
        else:
            step[unsafe] = True
        with roster():
            ack = admit(service)
            assert service.run_once()
        detail = ledger.task_detail(ack["task_id"])
        retries = [e["detail"] for e in detail["decisions"] if e["kind"] == "task_output_retry"]
        failures = [e["detail"] for e in detail["decisions"] if e["kind"] == "moa_execution_failure"]
        # Worker count alone misses a retry masked by the effect-done cache.
        assert retries == [], f"unsafe retry decisions: {retries}"
        assert [v["round"] for v in failures] == [1], failures
        assert all(v["category"] == "task" and v["reason"] == "step_output_empty" for v in failures)
        assert len(attempts) == 1
        assert detail["task"]["status"] == "failed"
        if unsafe == "side_effect":
            effect = cl.open_ledger(tmp_path).effect(ack["task_id"] + ":s0")
            assert effect["done"] and not effect.get("released")
        assert not service._injected_moa_caller.calls
    finally:
        pool.stop()


def test_done_effect_empty_report_is_cached_in_second_round(tmp_path, monkeypatch):
    attempts, submissions = [], []
    def execute(task, prompt, directory, decision):
        attempts.append(task.task_id)
        return {"text": " "}
    _service, _ledger, pool, step = setup_service(tmp_path, monkeypatch, execute)
    submit = tw.submit_company_step
    def counted_submit(*args, **kwargs):
        submissions.append(kwargs["round_"])
        return submit(*args, **kwargs)
    monkeypatch.setattr(tw, "submit_company_step", counted_submit)
    try:
        step["side_effect"] = True
        runner = cr.make_task_worker_runner(tmp_path, poll_seconds=0.01, timeout=15)
        context = {"task_id": "c-done", "index": 0, "round": 1,
                   "side_effect": True, "idempotency_key": "c-done:s0"}
        with pytest.raises(cr.TaskOutputFailed, match="step_output_empty"):
            runner(step, context)
        effect = cl.open_ledger(tmp_path).effect(context["idempotency_key"])
        assert effect["done"] and effect["output"] == " " and not effect.get("released")
        second, report_error = None, None
        try:
            second = runner(step, {**context, "round": 2})
        except cr.TaskOutputFailed as exc:
            report_error = exc
        assert submissions == [1], f"done key resubmitted: {submissions}"
        assert len(attempts) == 1
        assert report_error is None
        assert second == {"output": " ", "cost_cny": 0.0, "effect_cached": True}
        assert cl.open_ledger(tmp_path).effect(context["idempotency_key"]) == effect
    finally:
        pool.stop()


def _memory_variant(function, mutate):
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    assert mutate(tree) == 1, "negative-control mutation must match exactly once"
    namespace = dict(function.__globals__)
    exec(compile(ast.fix_missing_locations(tree), "<rmoa-memory-negative-control>", "exec"), namespace)
    return namespace[function.__name__]


@pytest.mark.parametrize("unsafe", ["side_effect", "requires_tool", "not_read_only"])
def test_memory_negative_control_detects_retry_safe_always_true(tmp_path, monkeypatch, unsafe):
    def mutate(tree):
        matches = 0
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and any(
                    isinstance(target, ast.Name) and target.id == "retry_safe" for target in node.targets):
                node.value = ast.Constant(True)
                matches += 1
        return matches
    with monkeypatch.context() as patch:
        patch.setattr(cr.CompanyService, "_process", _memory_variant(cr.CompanyService._process, mutate))
        with pytest.raises(AssertionError, match="unsafe retry decisions") as caught:
            test_unsafe_empty_report_never_retries(tmp_path, patch, unsafe)
    print(f"NEGATIVE CONTROL retry_safe=True ({unsafe}): {caught.value}")


def test_memory_negative_control_detects_done_cache_replay(tmp_path, monkeypatch):
    def mutate(tree):
        matches = 0
        for node in ast.walk(tree):
            if (isinstance(node, ast.If) and node.body
                    and isinstance(node.body[0], ast.Assign)
                    and ast.unparse(node.body[0].value) == "company.effect(key)"):
                # Disable the done-key preflight only for the second round;
                # first-round claim/finish stay real and produce the done key.
                node.test = ast.BoolOp(op=ast.And(), values=[node.test,
                    ast.parse('int(context.get("round") or 0) < 2', mode="eval").body])
                matches += 1
        return matches
    with monkeypatch.context() as patch:
        patch.setattr(cr, "make_task_worker_runner", _memory_variant(cr.make_task_worker_runner, mutate))
        with pytest.raises(AssertionError, match="done key resubmitted") as caught:
            test_done_effect_empty_report_is_cached_in_second_round(tmp_path, patch)
    print(f"NEGATIVE CONTROL done-cache replay: {caught.value}")
