"""Tests for requirement_check (P5 F5.7 / S5.7.1)."""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

import decision_inbox
from item_ledger import ItemLedger
from requirement_check import ASPECTS, GAP_RECALL, RequirementCheck


@pytest.fixture()
def data_root(monkeypatch):
    with tempfile.TemporaryDirectory(prefix="jarvis-acceptance-ts-") as temp:
        base = Path(temp).resolve()
        (base / "t").mkdir(mode=0o700)
        root = base / "t" / "acceptance-ts"
        root.mkdir(mode=0o700)
        monkeypatch.setenv("JARVIS_ACCEPTANCE_BASE", str(base))
        monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
        monkeypatch.setenv("JARVIS_SESSION_MODE", "on")
        yield root


def test_gap_recall_on_20_history(data_root):
    led = ItemLedger(data_root)
    rc = RequirementCheck(data_root, led)
    detected = 0
    for i in range(20):
        omitted = ASPECTS[i % len(ASPECTS)]
        req = {"goal": "做 x", "acceptance": "有验收", "dependencies": "无", "risk": "低",
               "omissions": [omitted]}
        checklist = rc.build_checklist(f"s{i}", req)
        graded = {c["aspect"]: c["level"] for c in checklist}
        if graded.get(omitted) == "必要":
            detected += 1
    assert detected / 20 >= GAP_RECALL


def test_can_not_do_zero_interruption(data_root):
    led = ItemLedger(data_root)
    rc = RequirementCheck(data_root, led)
    req = {"goal": "做 x", "acceptance": "有", "dependencies": "无", "risk": "低",
           "optional": ["锦上添花甲", "锦上添花乙"]}
    checklist = rc.build_checklist("s1", req)
    zero = [c for c in checklist if c["level"] == "可不做"]
    assert len(zero) == 2
    assert decision_inbox.list_open(data_root) == []  # 可不做不产生待决策卡


def test_spend_and_irreversible_go_to_inbox(data_root):
    led = ItemLedger(data_root)
    rc = RequirementCheck(data_root, led)
    req = {"goal": "做 x", "acceptance": "有", "dependencies": "无", "risk": "低",
           "actions": [
               {"kind": "tool_call", "tool": "pay", "args": {}, "risk": "spend", "id": "a1"},
               {"kind": "tool_call", "tool": "rm", "args": {}, "git_tracked": False, "id": "a2"},
           ]}
    rc.build_checklist("s2", req)
    open_items = decision_inbox.list_open(data_root)
    classes = {row["sir_class"] for row in open_items}
    assert "spend" in classes
    assert "irreversible_delete" in classes
