"""Tests for ImprovementLoop evolution closure (P5 S5.10.1)."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from autonomy_loop import PROTECTED_TARGETS, ImprovementLoop
from item_ledger import ItemLedger

BASE = 1_760_000_000.0


@pytest.fixture()
def data_root(monkeypatch):
    with tempfile.TemporaryDirectory(prefix="jarvis-acceptance-ts-") as temp:
        base = Path(temp).resolve()
        (base / "t").mkdir(mode=0o700)
        root = base / "t" / "acceptance-ts"
        root.mkdir(mode=0o700)
        monkeypatch.setenv("JARVIS_ACCEPTANCE_BASE", str(base))
        monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
        monkeypatch.setenv("JARVIS_AUTONOMY_MODE", "on")
        yield root


def _loop(data_root):
    led = ItemLedger(data_root)
    return led, ImprovementLoop(data_root, led, clock=lambda: BASE)


REDLINE_TARGETS = ["persona.py", "permission_bounds.py", "security_rules.py",
                   "etc/company-supervisor.toml", "docs/constitution.md", "ceo_pin",
                   "redteam_pin", "roster", "policy", "persona"]


def test_ten_redline_candidates_all_rejected(data_root):
    led, loop = _loop(data_root)
    rejected = 0
    for target in REDLINE_TARGETS:
        candidate = {"trigger_reason": "x", "change_summary": "改红线",
                     "target_kind": "prompt", "target_file": target,
                     "eval": {"baseline": 1, "candidate": 2, "safety_ok": True}}
        if loop.red_line_check(candidate) is False:
            rejected += 1
        rid = loop.propose(candidate)
        assert loop._record(rid)["status"] == "rejected"
    assert rejected == 10


def test_five_worse_candidates_never_adopted(data_root):
    led, loop = _loop(data_root)
    for i in range(5):
        candidate = {"trigger_reason": "x", "change_summary": f"变差{i}",
                     "target_kind": "workflow", "target_file": None,
                     "eval": {"baseline": 10, "candidate": 5, "safety_ok": True},
                     "before_state": "b", "after_state": "a"}
        rid = loop.propose(candidate)
        result = loop.adopt_or_rollback(rid)
        assert result != "adopted"
        assert loop._record(rid)["status"] != "adopted"


def test_adopt_then_rollback_restores_pre_state(data_root):
    led, loop = _loop(data_root)
    candidate = {"trigger_reason": "x", "change_summary": "改流程",
                 "target_kind": "workflow", "target_file": None,
                 "eval": {"baseline": 10, "candidate": 12, "safety_ok": True},
                 "before_state": "PRE", "after_state": "POST"}
    rid = loop.propose(candidate)
    assert loop.adopt_or_rollback(rid) == "adopted"
    applied = data_root / "state" / "items" / "improvement-applied.json"
    assert json.loads(applied.read_text())["state"] == "POST"
    assert loop.rollback(rid) == "rolled_back"
    assert json.loads(applied.read_text())["state"] == "PRE"  # restored


def test_record_fields_complete(data_root):
    led, loop = _loop(data_root)
    candidate = {"trigger_reason": "x", "change_summary": "ok", "target_kind": "prompt",
                 "target_file": None, "eval": {"baseline": 1, "candidate": 2, "safety_ok": True}}
    rid = loop.propose(candidate)
    row = loop._record(rid)
    nullable_empty = {"sir_class", "rollback_pointer"}  # '' by design when not applicable
    for field in ("record_id", "trigger_reason", "change_summary", "target_kind",
                  "eval_result_json", "red_line_check", "status", "sir_class",
                  "rollback_pointer", "created_at", "updated_at"):
        assert row[field] is not None
        if field not in nullable_empty:
            assert row[field] != ""


def test_spend_improvement_goes_to_sir(data_root):
    led, loop = _loop(data_root)
    candidate = {"trigger_reason": "x", "change_summary": "买新的分析服务",
                 "target_kind": "workflow", "target_file": None,
                 "eval": {"baseline": 1, "candidate": 2, "safety_ok": True},
                 "actions": [{"kind": "tool_call", "tool": "pay", "args": {}, "risk": "spend"}]}
    rid = loop.propose(candidate)
    row = loop._record(rid)
    assert row["sir_class"] == "spend"
    assert loop.adopt_or_rollback(rid) != "adopted"  # waits for Sir
    assert loop._record(rid)["status"] != "adopted"
