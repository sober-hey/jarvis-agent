"""Candidate 23 acceptance assertions for automatic prior-art completion."""
import json
from pathlib import Path

import ceo
import company_model_selection
import pytest


def _plan():
    from test_ceo import valid_plan
    plan = valid_plan()
    plan["steps"][0]["task_category"] = "dev_design"
    return plan


def test_candidate23_prior_art_recommendation_is_used(monkeypatch):
    plan = _plan()
    recommendation = {"status": "ok", "table": {"categories": [
        {"key": "dev_design", "prior_art_kind": "development"},
        {"key": "rs_search", "primary": "deepseek-flash", "secondary": []},
    ]}}
    candidates = [{"id": "deepseek-flash", "line": "deepseek", "capabilities": ["chat"],
                   "benchmark": None, "price": None, "task_types": ["chat"], "benchmarks": []}]
    monkeypatch.setattr(company_model_selection, "candidates", lambda root=None: candidates)
    audit = ceo.complete_missing_prior_art(plan, recommendation)
    assert audit["action"] == "insert"
    assert plan["steps"][0]["model_id"] == "deepseek-flash"
    assert plan["steps"][0]["provider"] == "deepseek"
    assert plan["steps"][0]["toolsets"] == ["web"]


def test_candidate23_single_text_skip_reason_is_auditable():
    plan = _plan()
    plan["steps"] = [dict(plan["steps"][0], effort="low", pure_text=True)]
    recommendation = {"status": "ok", "table": {"categories": [
        {"key": "dev_design", "prior_art_kind": "development"}
    ]}}
    audit = ceo.complete_missing_prior_art(plan, recommendation)
    assert audit == {"action": "skip", "reason": "系统判定：单步低难度纯文本任务"}
    assert plan["prior_art_skip_reason"] == audit["reason"]
    assert "prior_art_required" not in ceo.prior_art_errors(plan, recommendation)
