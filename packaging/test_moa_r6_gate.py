"""R6 gate regressions; run only via the parent's isolated server test copy.

Failed rows require the runner's pre-executor moa_execution_started decision
and post-finish TaskOutputFailed classification (category task), both
scoped to task_id/step_id/round/identity. Missing evidence fails closed;
old unbound rows never acquire today's identity.
A validated red-team send-back is separate evidence, not an execution failure.
"""
from copy import deepcopy

import pytest

import company_ledger
import moa_ceo as moa


STEP = {"role": "ceo", "goal": "check contract", "pure_text": True,
        "read_only": True}
DENIED = (False, "failure_threshold_not_met", 0)
ADMITTED = (True, "repeated_failure", 2)


@pytest.fixture
def history(tmp_path):
    ledger = company_ledger.CompanyLedger(root=tmp_path)
    return ledger, ledger.create_task("web", "gate regression")


def attempt(ledger, task, round_, *, step=None, status="failed", summary="",
            started=True, bound=True, index=0, task_failure=False):
    step = STEP if step is None else step
    sid = ledger.start_step(task, step["role"], "fixture", "low", False,
                            index=index, round_=round_)
    identity = moa._moa_step_identity(step)
    detail = {"task_id": task, "step_id": sid, "round": round_,
              "index": index, "identity": identity}
    if bound:
        ledger.decide("ceo", "moa_step_identity", detail)
    if started:
        ledger.decide("ceo", "moa_execution_started", detail)
    ledger.finish_step(sid, status, output_summary=summary)
    if status == "failed" and task_failure:
        # Explicit opt-in keeps unclassified-history consumers fail-closed.
        ledger.decide("ceo", "moa_execution_failure", {
            **detail, "category": "task",
            "exception_type": "TaskOutputFailed",
            "reason": "answer violates requested contract", "cost_cny": 0.0})
    return sid


def send_back(ledger, task, sid, round_, *, verdict="fail", bound=True):
    rid = ledger.add_review(task, None, round_, "fixture", verdict, [])
    detail = {"task_id": task, "review_id": rid, "round": round_,
              "step_id": sid, "identity": moa._moa_step_identity(STEP),
              "reason": "red team requires this step to be redone"}
    if bound:
        ledger.decide("ceo", "moa_redteam_step_failure", detail)
    return rid, detail


def test_gate_real_failed_attempts_admit_after_two_rounds(history):
    ledger, task = history
    attempt(ledger, task, 1, task_failure=True)
    assert moa.moa_eligibility(STEP, ledger, task, 0)[2] == 1
    attempt(ledger, task, 2, task_failure=True)
    assert moa.moa_eligibility(STEP, ledger, task, 0) == ADMITTED


def test_gate_bound_failed_rows_without_execution_evidence_do_not_count(history):
    ledger, task = history
    for round_ in (1, 2):
        attempt(ledger, task, round_, started=False, task_failure=True)
    assert moa.moa_eligibility(STEP, ledger, task, 0) == DENIED


@pytest.mark.parametrize("field", ["task_id", "step_id", "round", "identity"])
def test_gate_execution_evidence_must_match_attempt(history, field):
    ledger, task = history
    for round_ in (1, 2):
        sid = attempt(ledger, task, round_, started=False, task_failure=True)
        evidence = {"task_id": task, "step_id": sid, "round": round_,
                    "identity": moa._moa_step_identity(STEP)}
        evidence[field] = 99 if field == "round" else "wrong"
        ledger.decide("ceo", "moa_execution_started", evidence)
    assert moa.moa_eligibility(STEP, ledger, task, 0) == DENIED


def test_gate_execution_evidence_outside_attempt_window_does_not_count(history):
    ledger, task = history
    for round_ in (1, 2):
        attempt(ledger, task, round_, task_failure=True)
    detail = deepcopy(ledger.task_detail(task))
    for event in detail["decisions"]:
        if event["kind"] == "moa_execution_started":
            event["at"] = 0
    class Snapshot:
        def task_detail(self, _task):
            return detail
    assert moa.moa_eligibility(STEP, Snapshot(), task, 0) == DENIED


def test_gate_legacy_identity_version_does_not_prove_execution_shape(history):
    ledger, task = history
    for round_ in (1, 2):
        attempt(ledger, task, round_, task_failure=True)
    detail = deepcopy(ledger.task_detail(task))
    for event in detail["decisions"]:
        if event["kind"] == "moa_step_identity":
            event["detail"]["identity"] = "v1:legacy-unproven-shape"
    class Snapshot:
        def task_detail(self, _task):
            return detail
    assert moa.moa_eligibility(STEP, Snapshot(), task, 0) == DENIED


@pytest.mark.parametrize("summary", [
    "CapabilityDenied:write", "step_rejected:policy", "relay_line_095_high_risk:write",
    "executor_model_unverified", "executor_model_not_allowed",
    "gate_reviewer_not_independent", "StepIndependenceStop:policy",
    "independence_stop:policy", "moa_global_parallel_limit",
    "moa_coordinator_state_invalid", "moa_coordinator_state_unreadable",
])
def test_gate_policy_or_infra_failures_never_count_even_with_reviews(history, summary):
    ledger, task = history
    for round_ in (1, 2):
        sid = attempt(ledger, task, round_, summary=summary, task_failure=True)
        ledger.add_review(task, sid, round_, "fixture", "fail", [])
        send_back(ledger, task, sid, round_)
    assert moa.moa_eligibility(STEP, ledger, task, 0) == DENIED


@pytest.mark.parametrize("kind", ["step_capability_denied", "step_model_rejected",
                                  "independence_stop", "step_rejected"])
def test_gate_policy_decisions_exclude_flattened_failures(history, kind):
    ledger, task = history
    for round_ in (1, 2):
        attempt(ledger, task, round_, summary="executor stopped", task_failure=True)
        detail = {"task_id": task, "round": round_, "index": 0}
        if kind == "step_rejected":
            detail = {"task_id": task, "round": round_,
                      "rejected": [{"index": 0, "reason": "policy"}]}
        ledger.decide("ceo", kind, detail)
    assert moa.moa_eligibility(STEP, ledger, task, 0) == DENIED


@pytest.mark.parametrize("kind", ["step_capability_denied", "independence_stop",
                                  "step_model_rejected", "step_rejected"])
@pytest.mark.parametrize("mismatch", ["task", "round", "index"])
def test_gate_policy_decisions_do_not_poison_unrelated_attempts(history, kind, mismatch):
    ledger, task = history
    for round_ in (1, 2):
        attempt(ledger, task, round_, task_failure=True)
        detail = {"task_id": task, "round": round_, "index": 0}
        detail[{"task": "task_id", "round": "round", "index": "index"}[mismatch]] = (
            "other" if mismatch == "task" else 99)
        if kind == "step_rejected":
            detail["rejected"] = [{"index": detail.pop("index"), "reason": "policy"}]
        ledger.decide("ceo", kind, detail)
    assert moa.moa_eligibility(STEP, ledger, task, 0) == ADMITTED


@pytest.mark.parametrize("change", [
    {"pure_text": False}, {"read_only": False}, {"side_effect": True},
    {"requires_tool": True}, {"requires_tools": True}, {"tool_required": True},
    {"tools_required": True}, {"tools": ["fetch"]}, {"tool_calls": [{"name": "fetch"}]},
    {"tool_policy": {"allow": ["fetch"]}}, {"execution_requires_tool_policy": True},
])
def test_gate_execution_shape_change_cannot_inherit_failures(history, change):
    ledger, task = history
    for round_ in (1, 2):
        attempt(ledger, task, round_, task_failure=True)
    assert moa.moa_eligibility({**STEP, **change}, ledger, task, 0) == DENIED


def test_gate_model_effort_index_and_whitespace_do_not_change_identity(history):
    ledger, task = history
    for round_ in (1, 2):
        attempt(ledger, task, round_, task_failure=True)
    moved = {**STEP, "goal": "  check   contract\n", "model_id": "other",
             "effort": "high", "moa_difficulty": "normal"}
    assert moa.moa_eligibility(moved, ledger, task, 9) == ADMITTED


def test_gate_unbound_legacy_rows_and_taskwide_reviews_do_not_count(history):
    ledger, task = history
    for round_ in (1, 2):
        sid = attempt(ledger, task, round_, bound=False, task_failure=True)
        ledger.add_review(task, sid, round_, "fixture", "fail", [])
        send_back(ledger, task, sid, round_, bound=False)
    assert moa.moa_eligibility(STEP, ledger, task, 0) == DENIED


def test_gate_production_bound_taskwide_redteam_failures_admit(history):
    ledger, task = history
    for round_ in (1, 2):
        sid = attempt(ledger, task, round_, status="ok", started=False)
        send_back(ledger, task, sid, round_)
    assert moa.moa_eligibility(STEP, ledger, task, 0) == ADMITTED


def test_gate_taskwide_review_without_production_binding_never_counts(history):
    ledger, task = history
    for round_ in (1, 2):
        sid = attempt(ledger, task, round_, status="ok")
        send_back(ledger, task, sid, round_, bound=False)
    assert moa.moa_eligibility(STEP, ledger, task, 0) == DENIED


@pytest.mark.parametrize("field", ["task_id", "review_id", "round", "step_id", "identity"])
def test_gate_redteam_decision_must_match_review_and_attempt(history, field):
    ledger, task = history
    for round_ in (1, 2):
        sid = attempt(ledger, task, round_, status="ok")
        _, detail = send_back(ledger, task, sid, round_, bound=False)
        detail[field] = 99 if field == "round" else "wrong"
        ledger.decide("ceo", "moa_redteam_step_failure", detail)
    assert moa.moa_eligibility(STEP, ledger, task, 0) == DENIED


@pytest.mark.parametrize("change", [
    {"verdict": "pass"}, {"task_id": "other"}, {"round": 99},
    {"step_id": "other-step"},
])
def test_gate_redteam_review_crosscheck_is_not_just_decision_existence(history, change):
    ledger, task = history
    for round_ in (1, 2):
        sid = attempt(ledger, task, round_, status="ok")
        send_back(ledger, task, sid, round_)
    detail = deepcopy(ledger.task_detail(task))
    for review in detail["reviews"]:
        review.update(change)
    class Snapshot:
        def task_detail(self, _task):
            return detail
    assert moa.moa_eligibility(STEP, Snapshot(), task, 0) == DENIED


@pytest.mark.parametrize("status", ["running", "reused"])
def test_gate_redteam_binding_cannot_count_unfinished_or_reused_attempt(history, status):
    ledger, task = history
    for round_ in (1, 2):
        sid = attempt(ledger, task, round_, status="ok")
        send_back(ledger, task, sid, round_)
    detail = deepcopy(ledger.task_detail(task))
    for row in detail["steps"]:
        row["status"] = status
    class Snapshot:
        def task_detail(self, _task):
            return detail
    assert moa.moa_eligibility(STEP, Snapshot(), task, 0) == DENIED


def test_gate_bound_redteam_and_execution_failures_share_failed_round_set(history):
    ledger, task = history
    for _ in range(2):
        sid = attempt(ledger, task, 1, task_failure=True)
        ledger.add_review(task, sid, 1, "fixture", "fail", [])
        send_back(ledger, task, sid, 1)
        send_back(ledger, task, sid, 1)
    assert moa.moa_eligibility(STEP, ledger, task, 0) == (
        False, "failure_threshold_not_met", 1)
    sid = attempt(ledger, task, 2, status="ok")
    send_back(ledger, task, sid, 2)
    assert moa.moa_eligibility(STEP, ledger, task, 0) == ADMITTED


@pytest.mark.parametrize("reason", [None, "", " \n "])
def test_gate_extreme_still_requires_a_nonblank_reason(history, reason):
    ledger, task = history
    step = {**STEP, "moa_difficulty": "extreme", "moa_reason": reason}
    assert moa.moa_eligibility(step, ledger, task, 0) == (
        False, "extreme_reason_missing", 0)


def test_gate_extreme_reason_is_not_a_new_semantic_quality_gate(history):
    ledger, task = history
    step = {**STEP, "moa_difficulty": "extreme", "moa_reason": "!!!"}
    assert moa.moa_eligibility(step, ledger, task, 0) == (
        True, "extreme_difficulty", 0)
