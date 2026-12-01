"""Audit-result write outages must not erase paid MoA calls (fake callers only)."""
import logging

import pytest

import moa_ceo as moa
from test_company_runner import make_service
from test_moa_ceo import CONTEXT, STEP, FakeCaller, FakeLedger, policy, roster, spec
from test_moa_ceo import available_planning_models  # noqa: F401 -- autouse candidate fixture


RESULT_AUDITS = (
    "moa_reference", "moa_aggregate", "moa_round", "moa_failed",
    "moa_degraded", "moa_coordinator_error", "moa_global_slot_rejected",
    "moa_call_timeout", "moa_call_error", "moa_call_late_result", "slot_reclaimed",
)


def fail_audit(monkeypatch, ledger, kind):
    original = ledger.decide
    failure = OSError("audit storage unavailable")
    attempts = []

    def decide(actor, event_kind, detail=None):
        if event_kind == kind:
            attempts.append(dict(detail or {}))
            raise failure
        return original(actor, event_kind, detail)

    monkeypatch.setattr(ledger, "decide", decide)
    return failure, attempts


@pytest.mark.parametrize("kind", RESULT_AUDITS)
def test_result_audit_outage_is_observable_not_fatal(monkeypatch, caplog, kind):
    ledger = FakeLedger()
    _, attempts = fail_audit(monkeypatch, ledger, kind)
    detail = {"task_id": "booking-task", "index": 2, "cost_cny": 0.75}
    with caplog.at_level(logging.WARNING, logger="moa_ceo"):
        moa._book(ledger, kind, detail)
    assert attempts == [detail]
    records = [record for record in caplog.records
               if record.name == "moa_ceo" and "moa_audit_write_failed" in record.message]
    assert len(records) == 1
    assert kind in records[0].message and "OSError" in records[0].message
    assert records[0].task_id == "booking-task"
    assert records[0].cost_cny == 0.75


@pytest.mark.parametrize("kind", [
    "moa_step_identity", "moa_admission", "moa_plan", "future_control_write",
])
def test_control_and_unknown_write_errors_still_propagate(monkeypatch, kind):
    ledger = FakeLedger()
    failure, attempts = fail_audit(monkeypatch, ledger, kind)
    with pytest.raises(OSError) as raised:
        moa._book(ledger, kind, {"task_id": "control-task"})
    assert raised.value is failure
    assert len(attempts) == 1


@pytest.mark.parametrize("kind", ["moa_reference", "moa_aggregate", "moa_round"])
def test_paid_round_audit_outage_preserves_steps_and_task_cost(
        tmp_path, monkeypatch, caplog, kind):
    service, ledger, _ = make_service(tmp_path, policy=policy())
    caller = FakeCaller(cost=0.25)
    service._injected_moa_caller = caller
    task = ledger.create_task("web", "paid MoA booking regression")
    _, attempts = fail_audit(monkeypatch, ledger, kind)
    step = {**STEP, "pure_text": True}
    with roster(), caplog.at_level(logging.WARNING, logger="moa_ceo"):
        service._execute_steps(task, {"steps": [step]}, 1, "test booking", [])
    detail = ledger.task_detail(task)
    assert len(caller.calls) == 4
    assert attempts
    assert detail["steps"][0]["status"] == "ok"
    assert detail["steps"][0]["cost_cny"] == pytest.approx(1.0)
    assert detail["task"]["cost_cny"] == pytest.approx(1.0)
    assert "moa_audit_write_failed" in caplog.text and kind in caplog.text


@pytest.mark.parametrize("empty_models, expected_cost, expected_calls", [
    (("ceo-model-9",), 1.0, 4),
    (("kimi-k9", "llama-9-70b", "mistral-z"), 0.75, 3),
])
def test_failed_result_audit_outage_keeps_moafailed_cost(
        monkeypatch, empty_models, expected_cost, expected_calls):
    caller = FakeCaller(cost=0.25, empty=empty_models)
    ledger = FakeLedger()
    _, attempts = fail_audit(monkeypatch, ledger, "moa_failed")
    with roster(), pytest.raises(moa.MoaFailed) as raised:
        moa.run_step(spec("kimi-k9", "llama-9-70b", "mistral-z"),
                     step=STEP, context=CONTEXT, policy=policy(), caller=caller, ledger=ledger)
    assert attempts
    assert len(caller.calls) == expected_calls
    assert raised.value.cost_cny == pytest.approx(expected_cost)


def test_degraded_audit_outage_preserves_paid_references_and_synthesis(monkeypatch):
    caller = FakeCaller(cost=0.25, empty=("kimi-k9",))
    ledger = FakeLedger()
    _, attempts = fail_audit(monkeypatch, ledger, "moa_degraded")
    with roster():
        result = moa.run_step(spec("kimi-k9", "llama-9-70b", "mistral-z"),
                              step=STEP, context=CONTEXT, policy=policy(),
                              caller=caller, ledger=ledger)
    assert attempts
    assert len(caller.calls) == 4
    assert result["moa"]["degraded"] is True
    assert result["cost_cny"] == pytest.approx(1.0)


@pytest.mark.parametrize("kind", ["moa_admission", "moa_step_identity"])
def test_control_write_failure_stops_before_any_paid_call(monkeypatch, kind):
    ledger = FakeLedger()
    fail_audit(monkeypatch, ledger, kind)
    caller = FakeCaller()
    with roster(), pytest.raises(OSError):
        if kind == "moa_step_identity":
            # This is the runner's pre-call binding, not an outcome audit.
            moa._book(ledger, kind, {"task_id": "binding-task", "identity": "bound"})
        moa.run_step(spec("kimi-k9", "llama-9-70b", "mistral-z"),
                     step=STEP, context=CONTEXT, policy=policy(), caller=caller, ledger=ledger)
    assert caller.calls == []


def test_successful_audit_write_keeps_original_payload():
    ledger = FakeLedger()
    detail = {"cost_cny": 0.75, "task_id": "success"}
    moa._book(ledger, "moa_round", detail)
    assert ledger.events == [("moa_round", detail)]
    assert ledger.events[0][1] is detail
