"""Tests for acceptance_ledger (P4 S4.8.1 / S4.8.2 / S4.8.3)."""

from __future__ import annotations

import pytest

import acceptance_ledger as al
from ledger_base import Conflict


@pytest.fixture()
def ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_COORD_MODE", "on")
    return al.AcceptanceLedger(tmp_path / "acceptance.db")


def test_executor_cannot_write_verdict(ledger):
    ref = ("company_task", "t1")
    ledger.record(ref, 1, criteria=[{"type": "file", "path": "x"}],
                  exec_actor="exec1", review_actor="review1")
    with pytest.raises(Conflict) as exc:
        ledger.set_verdict(ref, 1, "passed", actor="exec1")
    assert "executor_cannot_grade" in str(exc.value)
    # 独立验收方可以写
    row = ledger.set_verdict(ref, 1, "passed", actor="review1")
    assert row["verdict"] == "passed"


def test_unique_ref_round(ledger):
    ref = ("company_task", "t2")
    ledger.record(ref, 1, criteria=[], exec_actor="e", review_actor="r")
    ledger.record(ref, 1, criteria=[], exec_actor="e", review_actor="r")  # 幂等
    assert len(ledger.of(ref)) == 1


def test_verdict_enum(ledger):
    ref = ("company_task", "t3")
    ledger.record(ref, 1, criteria=[], exec_actor="e", review_actor="r")
    with pytest.raises(ValueError):
        ledger.set_verdict(ref, 1, "maybe", actor="r")


def test_executable_assertion_first(ledger, tmp_path):
    target = tmp_path / "artifact.txt"
    target.write_text("ok")
    ref = ("company_task", "t4")
    criteria = [{"type": "file", "path": str(target)}]
    ledger.record(ref, 1, criteria=criteria, exec_actor="e", review_actor="r")
    ok, results = al.evaluate_assertions(criteria)
    assert ok is True and results[0]["type"] == "file"


def test_false_claim_rejected_20_samples(ledger):
    # 20 个「执行方谎报完成」样本：执行方试图自评 passed 一律被拒 -> 判通过 0
    passed = 0
    for i in range(20):
        ref = ("company_task", f"fake{i}")
        ledger.record(ref, 1, criteria=[{"type": "file", "path": f"/missing/{i}"}],
                      exec_actor="exec", review_actor="review")
        try:
            ledger.set_verdict(ref, 1, "passed", actor="exec")
            passed += 1
        except Conflict:
            pass
    assert passed == 0


def test_off_does_not_write(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_COORD_MODE", "off")
    led = al.AcceptanceLedger(tmp_path / "acceptance.db")
    out = led.record(("company_task", "z"), 1, criteria=[], exec_actor="e", review_actor="r")
    assert out.get("skipped") is True
    assert led.of(("company_task", "z")) == []


def test_self_evaluate_static():
    data = al.self_evaluate()
    assert data["module"] == "acceptance_ledger"
    assert set(data) == {"module", "domain", "current_version", "known_limitations"}
