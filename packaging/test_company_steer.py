"""Durable company steering contracts."""
from __future__ import annotations

import os

import company_ledger as cl
import company_steer


def _plan(goal1="a", goal2="b"):
    step = lambda goal: {"role": "worker", "goal": goal, "model_id": "m", "provider": "p",
                         "effort": "low", "moa": False, "parallel_group": 0,
                         "needs_redteam": True, "side_effect": False}
    return {"steps": [step(goal1), step(goal2)]}


def test_receive_is_durable_and_msg_idempotent(tmp_path):
    ledger = cl.CompanyLedger(tmp_path / "company.db")
    task = ledger.create_task("web", "原始要求", summary="原始要求")
    first = company_steer.observe(ledger, task, "改第二步", msg_id="m-1")
    again = company_steer.observe(ledger, task, "改第二步", msg_id="m-1")
    assert first["status"] == "queued"
    assert again["duplicate"] is True
    assert [row["msg_id"] for row in company_steer.pending(ledger, task)] == ["m-1"]


def test_before_step_rolls_back_at_earliest_conflict(tmp_path):
    ledger = cl.CompanyLedger(tmp_path / "company.db")
    task = ledger.create_task("web", "原始要求", summary="原始要求")
    company_steer.observe(ledger, task, "第二步要换", msg_id="m-2")
    calls = []
    new = _plan("a", "new")

    def replan(prompt, old):
        calls.append(prompt)
        return new

    completed = {0: {"index": 0, "output": "done-1", "side_effect": False}}
    result, changed = company_steer.before_step(ledger, task, _plan(), "原始要求", completed, replan)
    assert changed is True
    assert len(calls) == 1
    assert result["_steer_conflict_index"] == 1
    assert result["_steer_required_steps"] == [1]
    assert company_steer.pending(ledger, task) == []
    assert company_steer.status(ledger, task)["revision"] == 1


def test_existing_side_effect_is_blocked_from_automatic_redo(tmp_path):
    ledger = cl.CompanyLedger(tmp_path / "company.db")
    task = ledger.create_task("web", "原始要求", summary="原始要求")
    company_steer.observe(ledger, task, "改第一步", msg_id="m-3")
    old = _plan()
    new = _plan("changed", "b")
    new["steps"][0]["side_effect"] = True
    result, changed = company_steer.before_step(
        ledger, task, old, "原始要求",
        {0: {"index": 0, "output": "already sent", "side_effect": True}},
        lambda prompt, plan: new,
    )
    assert changed is True
    assert result["_steer_blocked_side_effect_steps"] == [0]
    assert result["_steer_required_steps"] == [1]


def test_off_mode_does_not_persist_inbox(tmp_path, monkeypatch):
    ledger = cl.CompanyLedger(tmp_path / "company.db")
    task = ledger.create_task("web", "原始要求", summary="原始要求")
    monkeypatch.setenv("JARVIS_COMPANY_STEER", "off")
    assert company_steer.observe(ledger, task, "改口", msg_id="m-off")["status"] == "audit_only"
    assert company_steer.pending(ledger, task) == []
