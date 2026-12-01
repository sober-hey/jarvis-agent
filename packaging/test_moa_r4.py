"""Owner's fixed-three, escalation-only MoA contract. Fake models only."""
import json
import threading
import time

import pytest
import company_ledger
import moa_ceo as moa
from test_moa_ceo import FakeCaller, FakeLedger, STEP, CONTEXT, policy, roster, spec


def run(caller=None, ledger=None, step=None):
    return moa.run_step(spec("kimi-k9", "llama-9-70b", "mistral-z"),
                        step=STEP if step is None else step, context=CONTEXT,
                        policy=policy(), caller=caller or FakeCaller(), ledger=ledger)


def test_exactly_three_parallel_then_ceo_checks_all_material():
    barrier = threading.Barrier(3)
    lock = threading.Lock()
    active = peak = 0
    completed = []
    def caller(**kw):
        nonlocal active, peak
        if kw["role"] == "reference":
            with lock:
                active += 1
                peak = max(peak, active)
            barrier.wait(timeout=2)
            with lock:
                active -= 1
                completed.append(kw["model_id"])
            return {"text": "material:" + kw["model_id"], "cost_cny": 0.1, "finish_reason": "stop"}
        assert len(completed) == 3
        material = str(kw["messages"])
        assert all("material:" + name in material for name in completed)
        return {"text": "CEO checked conclusion", "cost_cny": 0.2, "finish_reason": "stop"}
    with roster():
        result = run(caller)
    assert peak == 3
    assert result["output"] == "CEO checked conclusion"
    assert result["cost_cny"] == pytest.approx(0.5)


@pytest.mark.parametrize("count", [0, 1, 2, 4, 8])
def test_plan_must_name_exactly_three(count):
    with roster():
        assert moa.validate_spec({"reference_models": list(__import__("test_moa_ceo").ROSTER)[:count]})


def test_preset_removed():
    with pytest.raises(moa.MoaError, match="moa_presets_removed"):
        moa.parse_spec({"preset": "old"})


@pytest.mark.parametrize("failed,extreme,reason,allowed", [
    (0, False, "", False), (1, False, "", False), (2, False, "", True),
    (0, True, "存在无法直接消解的冲突约束", True), (0, True, "   ", False),
])
def test_entry_escalation_gate_uses_durable_failures(tmp_path, failed, extreme, reason, allowed):
    ledger = company_ledger.CompanyLedger(root=tmp_path)
    task = ledger.create_task("web", "test")
    step = {**STEP, "moa_difficulty": "extreme" if extreme else "", "moa_reason": reason}
    for round_ in range(1, failed + 1):
        _gate_attempt(ledger, task, step, round_)
    caller = FakeCaller()
    with roster():
        result = moa.run_step(spec("kimi-k9", "llama-9-70b", "mistral-z"), step=step,
                             context={**CONTEXT, "task_id": task}, policy=policy(),
                             caller=caller, ledger=ledger)
    assert len(caller.calls) == (4 if allowed else 1)
    events = ledger.task_detail(task)["decisions"]
    admission = [x["detail"] for x in events if x["kind"] == "moa_admission"]
    assert admission[-1]["allowed"] is allowed
    assert result["output"]


def test_cost_is_observational_never_budget_gate(monkeypatch):
    monkeypatch.setattr(moa.cost_ledger, "evaluate", lambda *a: (_ for _ in ()).throw(AssertionError("budget called")))
    caller = FakeCaller(cost=1000)
    with roster():
        monkeypatch.setattr(moa.cost_ledger, "evaluate", lambda *a: (_ for _ in ()).throw(AssertionError("budget called")))
        result = run(caller)
    assert len(caller.calls) == 4
    assert result["cost_cny"] == 4000
    assert not hasattr(moa, "_reserve_budget")


@pytest.mark.parametrize("content", ["{broken", "[]", "{}", '{"leases": []}'])
def test_bad_state_reports_error_and_degrades_single_without_reset(content):
    caller = FakeCaller()
    ledger = FakeLedger()
    with roster():
        root = moa._roster_root()
        directory = root / "moa-coordinator"
        directory.mkdir()
        target = directory / "state.json"
        target.write_text(content)
        result = run(caller, ledger)
        assert target.read_text() == content
    assert len(caller.calls) == 1
    assert result["moa"]["degraded"]
    assert ledger.find("moa_coordinator_error")


def test_unreadable_state_degrades_single():
    caller = FakeCaller()
    with roster():
        directory = moa._roster_root() / "moa-coordinator/state.json"
        directory.mkdir(parents=True)
        result = run(caller, FakeLedger())
    assert len(caller.calls) == 1 and result["moa"]["degraded"]


def test_timeout_does_not_block_ceo_or_reuse_live_slots(monkeypatch):
    release = threading.Event()
    ledger = FakeLedger()
    completed = threading.Event()
    caller = FakeCaller()
    def slow(**kw):
        if kw["role"] == "reference":
            if kw["model_id"] == "kimi-k9":
                release.wait(2)
                completed.set()
        return caller(**{k: v for k, v in kw.items() if k != "max_tokens"})
    monkeypatch.setattr(moa, "SLOT_LEASE_SECONDS", 0.02)
    monkeypatch.setattr(moa, "SLOT_MAX_LIFETIME_SECONDS", 0.06)
    monkeypatch.setattr(moa, "SLOT_WAIT_SECONDS", 0.03)
    with roster():
        root = moa._roster_root()
        try:
            result = moa.run_step(spec("kimi-k9", "llama-9-70b", "mistral-z"), step=STEP,
                                 context=CONTEXT, policy=policy(), caller=slow, ledger=ledger, timeout_s=0.01)
            assert result["output"] and not completed.is_set()
            time.sleep(0.1)
            held = [moa._reserve_slot(root) for _ in range(2)]
            with pytest.raises(moa.MoaFailed, match="parallel_limit"):
                moa._reserve_slot(root)
            for lease in held:
                moa._release_slot(root, lease)
        finally:
            release.set()
            assert completed.wait(2)
            # Caller completion precedes coordinator late-result/lease cleanup.
            target = root / "moa-coordinator/state.json"
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                if not json.loads(target.read_text())["leases"]:
                    break
                time.sleep(0.01)
            assert not json.loads(target.read_text())["leases"]


def test_all_three_timeouts_still_return_to_ceo(monkeypatch):
    release = threading.Event()
    entered = threading.Barrier(3)
    finished = []
    def call(**kw):
        if kw["role"] == "reference":
            entered.wait(2)
            release.wait(2)
            finished.append(kw["model_id"])
        return {"text": "CEO own conclusion" if kw["role"] == "aggregator" else "late",
                "cost_cny": 0.1, "finish_reason": "stop"}
    with roster():
        try:
            result = moa.run_step(spec("kimi-k9", "llama-9-70b", "mistral-z"), step=STEP,
                                 context=CONTEXT, policy=policy(), caller=call, timeout_s=0.03)
            assert result["output"] == "CEO own conclusion" and not finished
        finally:
            release.set()
            deadline = time.monotonic() + 2
            while len(finished) < 3 and time.monotonic() < deadline:
                time.sleep(0.01)
            target = moa._roster_root() / "moa-coordinator/state.json"
            while time.monotonic() < deadline:
                if not json.loads(target.read_text())["leases"]:
                    break
                time.sleep(0.01)
            assert not json.loads(target.read_text())["leases"]


GATE_STEP = {"role": "ceo", "goal": "check contract", "pure_text": True}


def _gate_attempt(ledger, task, step, round_, index=0, status="failed", summary=""):
    """Exercise admission while the real durable attempt is running."""
    sid = ledger.start_step(task, step["role"], "fixture", "low", False,
                            index=index, round_=round_)
    moa.moa_eligibility(step, ledger, task, index)
    # Match the runner's positive evidence inside the durable attempt window.
    ledger.decide("ceo", "moa_execution_started", {
        "task_id": task, "step_id": sid, "index": index,
        "round": round_, "identity": moa._moa_step_identity(step)})
    if summary == "flattened_slot_rejection":
        ledger.decide("ceo", "moa_global_slot_rejected", {
            "task_id": task, "index": index, "reason": "moa_global_parallel_limit"})
        summary = "moa_all_reference_models_failed"
    ledger.finish_step(sid, status, output_summary=summary)
    if status == "failed":
        # Match TaskOutputFailed classification after the durable row closes.
        ledger.decide("ceo", "moa_execution_failure", {
            "task_id": task, "step_id": sid, "index": index,
            "round": round_, "identity": moa._moa_step_identity(step),
            "category": "task", "exception_type": "TaskOutputFailed",
            "reason": "answer violates requested contract", "cost_cny": 0.0})
    return sid


@pytest.mark.parametrize("index", [0, 1])
def test_gate_task_reviews_never_count_for_any_step(tmp_path, index):
    ledger = company_ledger.CompanyLedger(root=tmp_path)
    task = ledger.create_task("web", "test")
    for round_ in (1, 2):
        ledger.add_review(task, None, round_, "fixture", "fail", [])
    assert moa.moa_eligibility(GATE_STEP, ledger, task, index) == (
        False, "failure_threshold_not_met", 0)


def test_review_failures_deduplicate_round_and_ignore_other_tasks_steps(tmp_path):
    ledger = company_ledger.CompanyLedger(root=tmp_path)
    task = ledger.create_task("web", "test")
    other = ledger.create_task("web", "other")
    for round_ in (1, 2):
        _gate_attempt(ledger, other, GATE_STEP, round_)
        wrong = _gate_attempt(ledger, task, {**GATE_STEP, "goal": "unrelated"}, round_, 9)
        ledger.add_review(task, wrong, round_, "fixture", "fail", [])
    assert moa.moa_eligibility(GATE_STEP, ledger, task, 0)[2] == 0
    sid = _gate_attempt(ledger, task, GATE_STEP, 1)
    for _ in range(2):
        ledger.add_review(task, sid, 1, "fixture", "fail", [])
    assert moa.moa_eligibility(GATE_STEP, ledger, task, 0)[2] == 1
    sid = _gate_attempt(ledger, task, GATE_STEP, 2, status="ok")
    ledger.add_review(task, sid, 2, "fixture", "fail", [])
    assert moa.moa_eligibility(GATE_STEP, ledger, task, 0) == (True, "repeated_failure", 2)


@pytest.mark.parametrize("change", [{"goal": "check invoice"}, {"role": "legal"},
                                  {"step_key": "replacement"}])
def test_gate_replan_same_index_does_not_inherit_failures(tmp_path, change):
    ledger = company_ledger.CompanyLedger(root=tmp_path)
    task = ledger.create_task("web", "test")
    step = {**GATE_STEP, "step_key": "contract"}
    for round_ in (1, 2):
        _gate_attempt(ledger, task, step, round_)
    assert moa.moa_eligibility({**step, **change}, ledger, task, 0) == (
        False, "failure_threshold_not_met", 0)


def test_gate_normalized_identity_survives_model_and_index_changes(tmp_path):
    ledger = company_ledger.CompanyLedger(root=tmp_path)
    task = ledger.create_task("web", "test")
    for round_ in (1, 2):
        _gate_attempt(ledger, task, GATE_STEP, round_)
    step = {**GATE_STEP, "goal": "  check   contract\n", "model_id": "different"}
    assert moa.moa_eligibility(step, ledger, task, 7) == (True, "repeated_failure", 2)


def test_gate_unbound_legacy_rows_cannot_borrow_current_plan_identity(tmp_path):
    ledger = company_ledger.CompanyLedger(root=tmp_path)
    task = ledger.create_task("web", "test")
    ledger.set_plan(task, {"steps": [GATE_STEP]})
    for round_ in (1, 2):
        sid = ledger.start_step(task, "ceo", index=0, round_=round_)
        ledger.finish_step(sid, "failed")
        ledger.add_review(task, sid, round_, "fixture", "fail", [])
    assert moa.moa_eligibility(GATE_STEP, ledger, task, 0)[2] == 0


@pytest.mark.parametrize("summary", ["moa_global_parallel_limit",
    "moa_coordinator_state_invalid", "moa_coordinator_state_unreadable",
    "moa_all_reference_models_failed:moa_global_parallel_limit",
    "flattened_slot_rejection"])
def test_gate_slot_and_coordinator_failures_are_not_task_difficulty(tmp_path, summary):
    ledger = company_ledger.CompanyLedger(root=tmp_path)
    task = ledger.create_task("web", "test")
    for round_ in (1, 2):
        sid = _gate_attempt(ledger, task, GATE_STEP, round_, summary=summary)
        ledger.add_review(task, sid, round_, "fixture", "fail", [])
    assert moa.moa_eligibility(GATE_STEP, ledger, task, 0)[2] == 0


def test_gate_extreme_with_reason_does_not_require_readable_history(tmp_path, monkeypatch):
    ledger = company_ledger.CompanyLedger(root=tmp_path)
    task = ledger.create_task("web", "test")
    def unreadable(_task):
        raise OSError("fixture history unavailable")
    monkeypatch.setattr(ledger, "task_detail", unreadable)
    step = {**GATE_STEP, "moa_difficulty": "extreme", "moa_reason": "conflicting constraints"}
    assert moa.moa_eligibility(step, ledger, task, 0) == (True, "extreme_difficulty", 0)


def test_gate_same_round_attempts_and_reviews_count_once(tmp_path):
    ledger = company_ledger.CompanyLedger(root=tmp_path)
    task = ledger.create_task("web", "test")
    for _ in range(2):
        sid = _gate_attempt(ledger, task, GATE_STEP, 1)
        ledger.add_review(task, sid, 1, "fixture", "fail", [])
    assert moa.moa_eligibility(GATE_STEP, ledger, task, 0) == (
        False, "failure_threshold_not_met", 1)
