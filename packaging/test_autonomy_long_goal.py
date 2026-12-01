"""Tests for long-term planning (P5 S5.8.1): cross-link candidates and weekly goal review."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

import memory_index
import session_registry
from autonomy_loop import LongTermPlanner
from item_ledger import ItemLedger

NOW = 1_760_000_000.0


@pytest.fixture()
def data_root(monkeypatch):
    with tempfile.TemporaryDirectory(prefix="jarvis-acceptance-ts-") as temp:
        base = Path(temp).resolve()
        (base / "t").mkdir(mode=0o700)
        root = base / "t" / "acceptance-ts"
        root.mkdir(mode=0o700)
        monkeypatch.setenv("JARVIS_ACCEPTANCE_BASE", str(base))
        monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
        yield root


def _add_knowledge(root: Path, i: int) -> None:
    db = memory_index.open_index(root)
    try:
        db.execute(
            "INSERT INTO knowledge_items(kb_id,mind_entry_id,mind_seq,idem_key,title,body,category,status,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (f"k{i}", f"m{i}", i, f"idem{i}", f"note{i}", f"ZK{i}QX{i}LM{i}", "技术研究", "verified", NOW),
        )
        db.commit()
    finally:
        db.close()


def _add_session(root: Path, i: int) -> None:
    reg = session_registry.open_registry(root)
    with reg.connection() as db:
        db.execute(
            "INSERT INTO sessions(session_id,title,kind,state,created_at,last_activity_at,summary_json) "
            "VALUES(?,?,?,?,?,?,?)",
            (f"s-{i}", f"sess{i}", "project", "active", NOW, NOW,
             json.dumps({"need": f"ZK{i}QX{i}LM{i}"})),
        )


def test_cross_link_detects_7_of_10(data_root):
    led = ItemLedger(data_root)
    planner = LongTermPlanner(data_root, led)
    for i in range(10):
        _add_knowledge(data_root, i)
        _add_session(data_root, i)
    candidates = planner.cross_link_candidates(NOW)
    # each knowledge should link to its matching session
    matched = {c["to_id"] for c in candidates}
    detected = sum(1 for i in range(10) if f"s-{i}" in matched)
    assert detected >= 7


def test_candidates_not_in_target_before_sir_confirm(data_root):
    led = ItemLedger(data_root)
    planner = LongTermPlanner(data_root, led)
    _add_knowledge(data_root, 0)
    _add_session(data_root, 0)
    planner.cross_link_candidates(NOW)
    # not confirmed -> not pushable into the target session
    assert planner.pushable_links("s-0") == []
    # simulate Sir confirmation
    reg = session_registry.open_registry(data_root)
    with reg.connection() as db:
        db.execute("UPDATE session_links SET confirmed_by='sir' WHERE to_id='s-0'")
    assert len(planner.pushable_links("s-0")) == 1


def test_long_goal_review_weekly(data_root):
    led = ItemLedger(data_root)
    planner = LongTermPlanner(data_root, led)
    goal = led.create_item(type="long_goal", title="长期目标A", confidence=1.0)
    led.create_item(type="plan", title="子项晚点", parent_id=goal,
                    due_at=NOW - 86400, confidence=1.0)
    first = planner.long_goal_review(NOW)
    assert any(f["item_id"] == goal for f in first)
    second = planner.long_goal_review(NOW + 3600)  # within a week -> skipped
    assert second == []
