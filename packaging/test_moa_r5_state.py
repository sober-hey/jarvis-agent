"""Runtime MoA infra failures degrade to CEO, fake calls and isolated roots only."""
from pathlib import Path

import pytest
import moa_ceo as moa
from test_moa_ceo import FakeLedger


SPEC = {"reference_models": ["ref-a", "ref-b", "ref-c"]}
POLICY = {"roles": {"ceo": {"model_id": "ceo", "reasoning_effort": "high"}}}
STEP = {"goal": "check", "moa_difficulty": "extreme", "moa_reason": "hard"}


@pytest.fixture
def harness(monkeypatch, tmp_path):
    table = {name: {"available": True} for name in ["ceo", *SPEC["reference_models"]]}
    monkeypatch.setattr(moa, "available_models", lambda *a, **kw: table)
    monkeypatch.setattr(moa, "moa_eligibility", lambda *a: (True, "extreme", 0))
    calls = []
    ledger = FakeLedger()

    def caller(**kw):
        calls.append(kw)
        return {"text": "CEO only" if kw["role"] == "single" else "material",
                "cost_cny": 0.4 if kw["role"] == "single" else 0.2, "finish_reason": "stop"}

    def run():
        return moa.run_step(SPEC, step=STEP, policy=POLICY, root=tmp_path,
                            context={"task_id": "task", "index": 2},
                            ledger=ledger, caller=caller, timeout_s=2)

    return run, calls, ledger, tmp_path


def broken_state(root, lane, value):
    directory = root / lane / "moa-coordinator" if lane else root / "moa-coordinator"
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "state.json"
    target.write_bytes(value)
    return target


@pytest.mark.parametrize("lane", ["", "moa-ceo-synthesis"])
@pytest.mark.parametrize("bad", [b"{", b"{}", b"\xff"])
def test_both_lanes_preflight_preserve_bad_state(harness, lane, bad):
    run, calls, ledger, root = harness
    target = broken_state(root, lane, bad)
    result = run()
    assert [(c["model_id"], c["role"]) for c in calls] == [("ceo", "single")]
    assert result["cost_cny"] == pytest.approx(0.4)
    assert result["moa"]["degraded"]
    assert ledger.find("moa_coordinator_error")
    assert ledger.find("moa_degraded")
    assert not ledger.find("moa_call_timeout")
    assert target.read_bytes() == bad


@pytest.mark.parametrize("lane", ["", "moa-ceo-synthesis"])
def test_both_lanes_preflight_unreadable(harness, monkeypatch, lane):
    run, calls, ledger, root = harness
    target = broken_state(root, lane, b'{"leases": {}}')
    read_text = Path.read_text

    def unreadable(path, *a, **kw):
        if path == target:
            raise PermissionError("fake read denied")
        return read_text(path, *a, **kw)

    monkeypatch.setattr(Path, "read_text", unreadable)
    result = run()
    assert [c["role"] for c in calls] == ["single"]
    assert result["moa"]["degraded"]
    assert "unreadable" in ledger.find("moa_coordinator_error")[-1]["reason"]


def ref_result(model="ref-a", *, why="", cost=0.2):
    return {"model_id": model, "role": "reference", "ok": not why,
            "why": why, "cost_cny": cost, "elapsed_ms": 0, "text": "material",
            "price_unknown": False, "call_id": "fake-" + model}


@pytest.mark.parametrize("phase", ["reference", "single_reference", "aggregator"])
@pytest.mark.parametrize("why", ["moa_coordinator_state_invalid", "moa_coordinator_state_unreadable",
                                "moa_global_parallel_limit"])
@pytest.mark.parametrize("fallback_fails", [False, True])
def test_toctou_fallback_preserves_spent_cost(harness, monkeypatch, phase, why, fallback_fails):
    run, calls, ledger, root = harness
    if phase == "single_reference":
        monkeypatch.setattr(moa, "available_models", lambda *a, **kw: {
            name: {"available": name in ("ceo", "ref-a")} for name in ["ceo", *SPEC["reference_models"]]})
    monkeypatch.setattr(moa, "_fanout", lambda *a, **kw: [
        ref_result(), ref_result("ref-b", why=why, cost=0) if phase == "reference"
        else ref_result("ref-b")])

    def global_call(root, call, model, *a, role, **kw):
        assert phase in ("aggregator", "single_reference")
        return {**ref_result(model, why=why, cost=0), "role": role}

    monkeypatch.setattr(moa, "_run_global_call", global_call)
    if fallback_fails:
        one_call = moa._one_call

        def failed(*a, **kw):
            return {**one_call(*a, **kw), "ok": False, "why": "CEO unavailable"}

        monkeypatch.setattr(moa, "_one_call", failed)
    expected = {"reference": 0.6, "single_reference": 0.4, "aggregator": 0.8}[phase]
    if fallback_fails:
        with pytest.raises(moa.MoaFailed) as failure:
            run()
        assert failure.value.cost_cny == pytest.approx(expected)
        assert ledger.find("moa_failed")[-1]["cost_cny"] == pytest.approx(expected)
    else:
        result = run()
        assert result["cost_cny"] == pytest.approx(expected)
        assert result["moa"]["degraded"]
    assert [(c["model_id"], c["role"]) for c in calls] == [("ceo", "single")]
    assert ledger.find("moa_degraded")[-1]["cost_cny"] == pytest.approx(expected)
    if why.startswith("moa_coordinator_"):
        assert ledger.find("moa_coordinator_error")
    assert not ledger.find("moa_call_timeout")


@pytest.mark.parametrize("named", [False, True])
@pytest.mark.parametrize("mode", ["missing", "exception", "stale_model", "second_read"])
def test_runtime_roster_failure_returns_audited_ceo_single(harness, monkeypatch, mode, named):
    run, calls, ledger, root = harness
    table = moa.available_models()
    # Named routing may proceed; unnamed steps fail closed without a roster.
    if named:
        monkeypatch.setitem(STEP, "model_id", "step-model")
        monkeypatch.setitem(STEP, "effort", "low")
    reads = 0

    def roster(*a, **kw):
        nonlocal reads
        reads += 1
        if mode == "missing":
            return {}
        if mode == "exception" or (mode == "second_read" and reads > 1):
            raise OSError("fake roster unavailable")
        if mode == "stale_model":
            return {"ceo": {"available": True}}
        return table

    monkeypatch.setattr(moa, "available_models", roster)
    if not named and mode != "stale_model":
        reason = ("moa_no_independent_available_single_model" if mode == "missing"
                  else "moa_roster_unreadable:OSError")
        with pytest.raises(moa.MoaFailed, match=reason) as failure:
            run()
        assert failure.value.cost_cny == 0.0
        assert calls == []
        failed, = ledger.find("moa_failed")
        assert failed == {"task_id": "task", "index": 2, "reason": reason, "cost_cny": 0.0}
        assert not ledger.find("moa_single_model_choice")
        assert not ledger.find("moa_reference")
        assert not ledger.find("moa_plan")
        return
    result = run()
    model, effort = ("step-model", "low") if named else ("ceo", "high")
    reason = "moa_invalid:" + {
        "missing": "moa_roster_unavailable",
        "exception": "moa_roster_unreadable:OSError",
        "stale_model": "moa_reference_model_not_in_roster:ref-a",
        "second_read": "moa_roster_unreadable:OSError",
    }[mode]
    assert [(c["model_id"], c["effort"], c["role"]) for c in calls] == [(model, effort, "single")]
    assert result["model_id"] == model
    assert result["cost_cny"] == pytest.approx(0.4)
    assert result["moa"]["degraded"]
    assert result["moa"]["reason"] == reason
    assert result["moa"]["cost_cny"] == pytest.approx(0.4)
    choice, = ledger.find("moa_single_model_choice")
    assert choice["model_id"] == model and choice["effort"] == effort
    assert choice["reason"] == ("explicit_step_model" if named
                                else "unnamed_step_ceo_selected")
    assert choice["fallback_reason"] == reason
    degraded = ledger.find("moa_degraded")
    assert [event["reason"] for event in degraded] == [reason, reason]
    assert [event["cost_cny"] for event in degraded] == pytest.approx([0.0, 0.4])
    assert degraded[-1]["prior_cost_cny"] == 0.0
    single, = ledger.find("moa_reference")
    assert single["model_id"] == model and single["ok"]
    assert single["cost_cny"] == pytest.approx(0.4)
    assert not ledger.find("moa_plan")
    assert not ledger.find("moa_aggregate")
    assert not ledger.find("moa_failed")
    assert not ledger.find("moa_call_timeout")


@pytest.mark.parametrize("fallback_fails", [False, True])
def test_runtime_validate_spec_denial_falls_back_without_weakening_validator(harness, monkeypatch, fallback_fails):
    run, calls, ledger, root = harness
    monkeypatch.setattr(moa, "validate_spec", lambda *a, **kw: ["moa_roster_unavailable"])
    if fallback_fails:
        one_call = moa._one_call
        monkeypatch.setattr(moa, "_one_call", lambda *a, **kw: {
            **one_call(*a, **kw), "ok": False, "why": "empty_response"})
        with pytest.raises(moa.MoaFailed) as failure:
            run()
        assert failure.value.cost_cny == pytest.approx(0.4)
        assert ledger.find("moa_failed")[-1]["cost_cny"] == pytest.approx(0.4)
    else:
        assert run()["moa"]["degraded"]
    assert [c["model_id"] for c in calls] == ["ceo"]
    assert ledger.find("moa_degraded")[-1]["reason"] == "moa_invalid:moa_roster_unavailable"


@pytest.mark.parametrize("why", ["moa_coordinator_state_invalid", "moa_coordinator_state_unreadable",
                                "moa_global_parallel_limit"])
def test_real_fanout_pre_call_rejection_is_zero_cost_not_timeout(harness, monkeypatch, why):
    run, calls, ledger, root = harness

    def rejected(*a, **kw):
        raise moa.MoaFailed(why)

    monkeypatch.setattr(moa, "_reserve_slot", rejected)
    result = run()
    assert [(c["model_id"], c["role"]) for c in calls] == [("ceo", "single")]
    assert result["cost_cny"] == pytest.approx(0.4)
    rejected_events = ledger.find("moa_global_slot_rejected")
    assert len(rejected_events) == 3
    assert all(event["cost_cny"] == 0 for event in rejected_events)
    assert not ledger.find("moa_call_timeout")
    assert result["moa"]["reason"] == why


@pytest.mark.parametrize("lane", ["", "moa-ceo-synthesis"])
def test_real_reservation_race_preserves_corrupt_bytes_and_reference_spend(harness, monkeypatch, lane):
    run, calls, ledger, root = harness
    reserve = moa._reserve_slot
    targets = []

    def race(lane_root, *a, **kw):
        is_synthesis = Path(lane_root).name == "moa-ceo-synthesis"
        if is_synthesis == bool(lane):
            targets.append(broken_state(root, lane, b"{race"))
        return reserve(lane_root, *a, **kw)

    monkeypatch.setattr(moa, "_reserve_slot", race)
    result = run()
    expected = 1.0 if lane else 0.4
    assert result["cost_cny"] == pytest.approx(expected)
    assert result["moa"]["reason"] == "moa_coordinator_state_invalid"
    assert calls[-1]["model_id"] == "ceo" and calls[-1]["role"] == "single"
    assert not any(c["role"] == "aggregator" for c in calls)
    assert len([c for c in calls if c["role"] == "reference"]) == (3 if lane else 0)
    assert targets and all(target.read_bytes() == b"{race" for target in targets)
    assert not ledger.find("moa_call_timeout")
