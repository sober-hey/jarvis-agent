"""Production review binding: only admit/run_once creates reviews, never fixtures.

Run on the isolated server copy. No model, credential, or production access.
"""
from copy import deepcopy

import pytest

import company_ledger as cl
import company_model_selection
import company_runner as cr
import moa_ceo as moa


@pytest.fixture(autouse=True)
def available_planning_models(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("JARVIS_COMPANY_ROOT", str(tmp_path))
    rows = [{"id": name, "line": "test-direct", "capabilities": ["chat", "reasoning"],
             "benchmark": None, "price": None, "task_types": ["chat", "reasoning"],
             "benchmarks": []}
            for name in ("deepseek-v4-pro", cl.DEFAULT_REDTEAM_MODEL, "ceo-fixture")]
    monkeypatch.setattr(company_model_selection, "candidates", lambda root=None: [dict(row) for row in rows])


def _plan(count):
    # Match normalize_plan's execution-shape defaults: missing values hash as
    # None, whereas real attempts bind read_only=False and side_effect=False.
    return {
        "steps": [{"role": "执行部", "goal": f"核对来源 {i}",
                   "model_id": "deepseek-v4-pro", "effort": "medium",
                   "read_only": False, "side_effect": False,
                   "pure_text": True, "moa": False, "parallel_group": i,
                   "needs_redteam": True} for i in range(count)],
        "redteam": {"model_id": cl.DEFAULT_REDTEAM_MODEL, "effort": "high"},
        "why_not_self": "执行部逐项核对，CEO 验收",
    }


def _run(tmp_path, monkeypatch, *, count=1, findings=None, verdict="fail",
         rounds=3, mutate=None, accept_verdict="pass", bind=True):
    plan = _plan(count)
    policy = cl.default_policy()
    policy["roles"]["ceo"]["model_id"] = "ceo-fixture"
    policy["guardrails"]["max_rounds"] = rounds
    ledger = cl.CompanyLedger(root=tmp_path)
    # Only the routing boundary is deterministic; admission, execution, reviews,
    # durable identities, retries, acceptance and ledger reads are the real code.
    monkeypatch.setattr(cr.secretary, "triage", lambda *a, **kw: {
        "route": "ceo", "reason": "fixture", "difficulty": "hard", "source": "fixture"})
    observations = []
    reviewed = []
    if not bind:
        original = ledger.decide

        def decide(actor, kind, detail=None):
            if kind == "moa_step_identity":
                return "identity-deliberately-absent"
            return original(actor, kind, detail)

        monkeypatch.setattr(ledger, "decide", decide)

    def runner(step, context):
        observations.append((context["round"], context["index"],
                             moa.moa_eligibility(step, ledger, context["task_id"], context["index"])))
        return {"output": f"本轮产出 {context['round']}:{context['index']}", "cost_cny": 0}

    def redteam(task, current_plan, results, round_):
        reviewed.append(deepcopy(results))
        if mutate:
            mutate(current_plan, results, round_)
        return {"verdict": "pass" if round_ == 3 else verdict,
                "reviewer_model": "redteam-fixture",
                "findings": deepcopy(findings if findings is not None else [
                    {"issue": "来源证据不完整", "evidence": "缺原文", "fix": "补来源"}])}

    service = cr.CompanyService(
        root=tmp_path, ledger=ledger, planner=lambda request: plan,
        step_runner=runner, redteam=redteam, policy=policy, autostart=False,
        accept=lambda request, results: {"verdict": accept_verdict,
            "summary": "验收结论", "issues": [], "model": "ceo-fixture", "source": "model"},
        deliver=lambda *a: None)
    ack = service.admit("核对三份公告并做对照表", "web", identity="rmoa6-review")
    assert ack is not None
    assert service.run_once() is True
    return ledger, ack["task_id"], plan, observations, reviewed


def _bindings(detail):
    return [event["detail"] for event in detail["decisions"]
            if event["kind"] == "moa_redteam_step_failure"]


def test_single_review_binds_two_real_sendbacks_before_third_round(tmp_path, monkeypatch):
    ledger, task, plan, observations, reviewed = _run(tmp_path, monkeypatch)
    detail = ledger.task_detail(task)
    failures = _bindings(detail)
    assert [row["round"] for row in failures] == [1, 2]
    reviews = {row["id"]: row for row in detail["reviews"]}
    identities = {e["detail"]["step_id"]: e["detail"]["identity"]
                  for e in detail["decisions"] if e["kind"] == "moa_step_identity"}
    for row, results in zip(failures, reviewed):
        assert row["task_id"] == task
        assert row["step_id"] == results[0]["step_id"]
        assert row["identity"] == identities[row["step_id"]]
        assert row["reason"].strip()
        assert reviews[row["review_id"]]["verdict"] == "fail"
        assert reviews[row["review_id"]]["step_id"] is None
    assert detail["task"]["status"] == "done"


def test_third_round_eligibility_comes_from_real_review_bindings(tmp_path, monkeypatch):
    _, _, _, observations, _ = _run(tmp_path, monkeypatch)
    assert observations == [
        (1, 0, (False, "failure_threshold_not_met", 0)),
        (2, 0, (False, "failure_threshold_not_met", 1)),
        (3, 0, (True, "repeated_failure", 2)),
    ]


@pytest.mark.parametrize("field", ["issue", "fix"])
def test_issue_or_fix_step_zero_binds_only_named_step(tmp_path, monkeypatch, field):
    finding = {"issue": "来源不完整", "evidence": "缺原文", "fix": "补来源"}
    finding[field] = "step[0] 缺来源"
    ledger, task, plan, _, reviewed = _run(tmp_path, monkeypatch, count=2, findings=[finding])
    detail = ledger.task_detail(task)
    failures = _bindings(detail)
    assert len(failures) == 2
    assert {row["step_id"] for row in failures} == {
        reviewed[0][0]["step_id"], reviewed[1][0]["step_id"]}
    assert moa.moa_eligibility(plan["steps"][0], ledger, task, 0) == (True, "repeated_failure", 2)
    assert moa.moa_eligibility(plan["steps"][1], ledger, task, 1) == (
        False, "failure_threshold_not_met", 0)


@pytest.mark.parametrize("count,finding", [
    (2, {"issue": "缺来源", "fix": "补证据"}),
    (1, {"issue": "step[99] 缺来源"}),
    (1, {"step": "unknown", "issue": "缺来源"}),
    (1, {"issue": "step[unknown] 缺来源"}),
    (1, {"step_index": True, "issue": "缺来源"}),
    (1, {"step_id": "unknown", "issue": "缺来源"}),
    (2, {"issue": "step[0] 缺来源", "fix": "修 step[1]"}),
])
def test_unbound_unknown_or_ambiguous_findings_do_not_count(tmp_path, monkeypatch, count, finding):
    ledger, task, plan, _, _ = _run(tmp_path, monkeypatch, count=count, findings=[finding], rounds=2)
    assert _bindings(ledger.task_detail(task)) == []
    for index, step in enumerate(plan["steps"]):
        assert moa.moa_eligibility(step, ledger, task, index) == (
            False, "failure_threshold_not_met", 0)


@pytest.mark.parametrize("verdict,accept_verdict", [("error", "pass"), ("pass", "fail")])
def test_error_or_ceo_acceptance_fail_is_not_redteam_sendback(
        tmp_path, monkeypatch, verdict, accept_verdict):
    ledger, task, _, _, _ = _run(tmp_path, monkeypatch, verdict=verdict,
                                accept_verdict=accept_verdict, rounds=1)
    assert _bindings(ledger.task_detail(task)) == []


def test_review_freezes_identity_and_result_mapping_before_callback(tmp_path, monkeypatch):
    original_step = deepcopy(_plan(1)["steps"][0])

    def mutate(plan, results, round_):
        plan["steps"][0]["goal"] = "换成完全不同的目标"
        results[0]["step_id"] = "not-an-attempt"
        results[0]["index"] = 99

    ledger, task, _, _, reviewed = _run(tmp_path, monkeypatch, mutate=mutate, rounds=1)
    failures = _bindings(ledger.task_detail(task))
    assert len(failures) == 1
    assert failures[0]["step_id"] == reviewed[0][0]["step_id"]
    assert failures[0]["identity"] == moa._moa_step_identity(original_step)
    assert moa.moa_eligibility(original_step, ledger, task, 0) == (
        False, "failure_threshold_not_met", 1)
    changed = {**original_step, "goal": "换成完全不同的目标"}
    assert moa.moa_eligibility(changed, ledger, task, 0) == (
        False, "failure_threshold_not_met", 0)


def test_missing_attempt_identity_is_not_reconstructed_from_plan(tmp_path, monkeypatch):
    ledger, task, _, _, _ = _run(tmp_path, monkeypatch, bind=False, rounds=1)
    assert _bindings(ledger.task_detail(task)) == []
