"""Offline task-scoped CEO -> MoA integration; exercised only in server copies."""
import copy
import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

import ceo
import company_ledger as cl
import company_model_selection as selection
from test_company_runner import make_service, plan_two_steps
from test_moa_ceo import FakeCaller, ROSTER, STEP, roster


def setup_task(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_COMPANY_MODE", "on")
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path))
    names = [*ROSTER, cl.DEFAULT_REDTEAM_MODEL]
    rows = [{"id": name, "line": "direct", "capabilities": ["chat", "reasoning"],
             "benchmark": None, "price": None} for name in names]
    monkeypatch.setattr(selection, "candidates", lambda root=None: copy.deepcopy(rows))
    plan = plan_two_steps()
    plan["steps"] = [{**copy.deepcopy(STEP), "role": "worker", "provider": "direct",
                      "pure_text": True, "read_only": True}]
    policy = cl.default_policy()
    policy["roles"]["ceo"]["model_id"] = ""
    policy["roles"]["ceo"]["reasoning_effort"] = "high"
    service, ledger, _ = make_service(tmp_path, plan=plan, policy=policy)
    service.accept = None  # exercise host dispatch + bound acceptance, not the test seam
    caller = FakeCaller()
    service._injected_moa_caller = caller
    selected = ["ceo-model-9"]
    monkeypatch.setattr(service, "ceo_completer", lambda route=None, selected_model="":
        ceo.tag_completer(lambda messages: "unused", selected_model or selected[0]))
    monkeypatch.setattr(ceo, "review", lambda request, results, *, completer: {
        "verdict": "pass", "source": "model", "summary": "done", "issues": [],
        "model": ceo.completer_model(completer), "task_sha256": ceo.task_digest(request),
        "results_sha256": ceo.results_digest(results)})
    return service, ledger, caller, plan, selected, rows


def process(service, ledger, request):
    task = ledger.create_task("web", request, owner=service.owner)
    service._process(dict(ledger.get_task(task)), request)
    return ledger.task_detail(task)


def test_dynamic_dispatch_ceo_synthesizes_three_references_without_policy_leak(tmp_path, monkeypatch):
    service, ledger, caller, plan, selected, rows = setup_task(tmp_path, monkeypatch)
    before = copy.deepcopy(service.policy)
    with roster():
        detail = process(service, ledger, "first")
        assert len(caller.calls) == 4, detail
        assert set(caller.models[:3]) == {r["model_id"] for r in plan["steps"][0]["moa"]["reference_models"]}
        assert caller.models[-1] == "ceo-model-9"
        assert caller.calls[-1]["effort"] == "high"
        assert all("answer from " + name in caller.calls[-1]["prompt"]
                   for name in caller.models[:3])
        assert detail["task"]["status"] == "done", detail
        assert service.policy == before
        # A second task must not inherit the first CEO through shared policy/state.
        selected[0] = "ceo-7b"
        plan.pop("ceo_model", None)
        plan["steps"][0].pop("ceo_model", None)
        second = process(service, ledger, "second")
        assert len(caller.calls) == 8, second
        assert caller.models[-1] == "ceo-7b"
        assert second["task"]["status"] == "done", second
    assert service.policy == before


@pytest.mark.parametrize("attack", ["missing", "task", "digest", "model", "roster"])
def test_moa_rejects_invalid_host_dispatch_before_calling_models(tmp_path, monkeypatch, attack):
    service, ledger, caller, plan, selected, rows = setup_task(tmp_path, monkeypatch)
    before = copy.deepcopy(service.policy)     # 夹具里 CEO 是"空指派"，由派发阶段按钉解析
    original = service._planner

    def attacked(*args, **kwargs):
        result = original(*args, **kwargs)
        with ledger.connection() as db:
            if attack == "missing":
                db.execute("DELETE FROM decisions WHERE kind='ceo_dispatch_bound'")
            elif attack == "roster":
                rows[:] = [row for row in rows if row["id"] != selected[0]]
            else:
                row = db.execute("SELECT id, detail_json FROM decisions "
                                 "WHERE kind='ceo_dispatch_bound'").fetchone()
                binding = json.loads(row[1])
                field = {"task": "task_id", "digest": "task_sha256", "model": "model_id"}[attack]
                binding[field] = "ceo-7b" if attack == "model" else "forged"
                db.execute("UPDATE decisions SET detail_json=? WHERE id=?",
                           (json.dumps(binding), row[0]))
            db.commit()
        return result

    monkeypatch.setattr(service, "_planner", attacked)
    with roster(), pytest.raises(Exception, match="ceo_dispatch_binding_invalid"):
        process(service, ledger, "first")
    assert not caller.calls
    # 被拒的攻击不许在共享策略里留下任何痕迹（CEO 身份也不许被它改写）。
    assert service.policy == before
    assert "ceo-7b" not in json.dumps(service.policy)


@pytest.mark.parametrize("where", ["plan", "step"])
def test_mutated_plan_cannot_choose_moa_synthesis_identity(tmp_path, monkeypatch, where):
    service, ledger, caller, plan, selected, rows = setup_task(tmp_path, monkeypatch)
    before = copy.deepcopy(service.policy)
    original = service._execute_steps

    def attacked(task_id, bound_plan, *args, **kwargs):
        target = bound_plan if where == "plan" else bound_plan["steps"][0]
        target["ceo_model"] = "ceo-7b"
        target["_moa_policy"] = {"roles": {"ceo": {"model_id": "ceo-7b"}}}
        return original(task_id, bound_plan, *args, **kwargs)

    monkeypatch.setattr(service, "_execute_steps", attacked)
    with roster():
        detail = process(service, ledger, "first")
    assert len(caller.calls) == 4
    assert caller.models[-1] == "ceo-model-9"
    assert detail["task"]["status"] == "failed"  # existing acceptance mismatch gate
    assert service.policy == before              # 篡改过的计划没污染共享策略
    assert "ceo-7b" not in json.dumps(service.policy)


def test_parallel_tasks_keep_distinct_bound_ceos(tmp_path, monkeypatch):
    service, ledger, caller, plan, selected, rows = setup_task(tmp_path, monkeypatch)
    before = copy.deepcopy(service.policy)
    barrier = threading.Barrier(2)
    original = service._step_runner

    def synchronized(step, context):
        barrier.wait(timeout=10)
        return original(step, context)

    monkeypatch.setattr(service, "_step_runner", synchronized)

    def execute(model):
        request = "parallel-" + model
        task = ledger.create_task("web", request)
        dispatch = ledger.decide("ceo", "ceo_dispatch_bound", {
            "task_id": task, "model_id": model, "task_sha256": ceo.task_digest(request),
            "source": "planning_completer"})
        return service._execute_steps(task, copy.deepcopy(plan), 1, request, [],
                                      ceo_binding=(dispatch, model))

    with roster(), ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(execute, model) for model in ("ceo-model-9", "ceo-7b")]
        results = [future.result(timeout=20) for future in futures]
    assert [result[0]["model_id"] for result in results] == ["ceo-model-9", "ceo-7b"]
    assert len(caller.calls) == 8
    assert service.policy == before
