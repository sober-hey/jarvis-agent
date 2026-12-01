"""Tests for blackboard (P4 S4.9.2)."""

from __future__ import annotations

import pytest

import blackboard as bb
import coord_ledger as cl
from ledger_base import Conflict


@pytest.fixture()
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_COORD_MODE", "on")
    ledger = cl.CoordLedger(tmp_path / "coord.db")
    return bb.Blackboard(ledger), ledger


def test_cross_session_read_refused(board):
    b, _ = board
    b.publish("s1", kind="artifact", artifact_path="/a.txt", sha256="abc",
              summary="done", publisher="agent1")
    assert len(b.read("s1")) == 1
    assert b.read("s2") == []  # 跨 Session 读被拒


def test_hops_above_eight_rejected(board):
    b, _ = board
    with pytest.raises(Conflict) as exc:
        b.publish("s1", kind="artifact", artifact_path="/a.txt", sha256="",
                  summary="x", publisher="a", hops=9)
    assert "hops" in str(exc.value)


def test_plan_change_not_applied_until_brain(board):
    b, ledger = board
    b.publish("s1", kind="plan_change", artifact_path="/p.txt", sha256="",
              summary="need replan", publisher="agent1")
    types = [e["type"] for e in ledger.events()]
    assert "board.posted" in types and "board.plan_change_requested" in types
    # 计划未被改动：仅黑板有该条，无其它投影变更
    assert len(b.read("s1")) == 1


def test_two_agents_contract_handoff(board):
    b, _ = board
    for i in range(10):
        # 上游发布约定
        b.publish("s1", kind="contract", artifact_path=f"/contract_{i}.json", sha256=f"h{i}",
                  summary=f"contract {i}", publisher="upstream")
        # 下游读上游约定并据此完成
        posts = b.read("s1")
        assert posts[-1]["artifact_path"] == f"/contract_{i}.json"
        b.publish("s1", kind="artifact", artifact_path=f"/out_{i}.txt", sha256=f"o{i}",
                  summary=f"done using contract {i}", publisher="downstream")
    assert len(b.read("s1")) == 20


def test_off_returns_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_COORD_MODE", "off")
    ledger = cl.CoordLedger(tmp_path / "coord.db")
    b = bb.Blackboard(ledger)
    assert b.publish("s1", kind="artifact", artifact_path="/a", sha256="", summary="", publisher="a").get("skipped")
    assert b.read("s1") == []


def test_self_evaluate_static():
    data = bb.self_evaluate()
    assert data["module"] == "blackboard"
    assert set(data) == {"module", "domain", "current_version", "known_limitations"}
