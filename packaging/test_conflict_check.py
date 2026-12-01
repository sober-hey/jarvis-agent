"""Tests for conflict_check (P4 S4.5.2 / S4.5.3)."""

from __future__ import annotations

import json

import pytest

import conflict_check as cc
import coord_ledger as cl
import session_registry as sr


@pytest.fixture()
def ctx(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_COORD_MODE", "on")
    monkeypatch.setenv("JARVIS_SESSION_MODE", "on")
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path))
    ledger = cl.open_ledger(tmp_path)
    return tmp_path, ledger


def _seed_other(root, sid, *, config_keys=None, files=None, results=None, goal="", state="active"):
    reg = sr.open_registry(root)
    reg.create(title=f"S {sid}", kind="project", session_id=sid, goal=goal)
    reg.update(sid, summary_json=json.dumps({
        "config_keys": config_keys or [], "files": files or [], "results": results or []}))
    if state != "active":
        reg.set_state(sid, state)


def test_resource_conflicts_detected_10(ctx):
    root, ledger = ctx
    for i in range(10):
        path = f"/data/file_{i}.txt"
        ledger.acquire_lease(path, "exclusive", owner_ref=f"other{i}", session_id=f"o{i}", ttl_s=999)
        cand = {"ref": ("company_task", f"c{i}"), "session_id": "me", "files": [path]}
        out = cc.detect(root, cand, ledger=ledger)
        assert any(c["kind"] == "resource" for c in out), i


def test_schedule_conflicts_detected_10(ctx):
    root, ledger = ctx
    for i in range(10):
        step = f"t{i}:s{i}"
        ledger.acquire_lease(f"step:{step}", "exclusive", owner_ref=f"o{i}", session_id=f"o{i}", ttl_s=999)
        cand = {"ref": ("company_task", f"c{i}"), "session_id": "me", "steps": [step]}
        out = cc.detect(root, cand, ledger=ledger)
        assert any(c["kind"] == "schedule" for c in out), i


def test_target_conflicts_detected_10(ctx):
    root, ledger = ctx
    for i in range(10):
        _seed_other(root, f"o{i}", config_keys=[f"cfg{i}"], goal="改 A")
        cand = {"ref": ("company_task", f"c{i}"), "session_id": "me",
                "config_keys": [f"cfg{i}"], "goal": "改 B"}
        out = cc.detect(root, cand, ledger=ledger)  # judge None -> 初筛命中即冲突
        assert any(c["kind"] == "target" for c in out), i


def test_result_conflicts_detected_10(ctx):
    root, ledger = ctx
    for i in range(10):
        _seed_other(root, f"o{i}", results=[{"target": f"obj{i}", "hash": "h1", "summary": "yes"}])
        cand = {"ref": ("company_task", f"c{i}"), "session_id": "me",
                "result": "no", "result_target": f"obj{i}", "result_hash": "h2"}
        out = cc.detect(root, cand, ledger=ledger)
        assert any(c["kind"] == "result" for c in out), i


def test_no_conflict_false_positive_bounded(ctx):
    root, ledger = ctx
    fp = 0
    total = 100
    for i in range(total):
        cand = {"ref": ("company_task", f"n{i}"), "session_id": "me",
                "files": [f"/unique/{i}.txt"], "config_keys": [f"u{i}"],
                "resource_keys": [f"resource:email:{i}"], "steps": [f"u{i}:s0"]}
        if cc.detect(root, cand, ledger=ledger):
            fp += 1
    assert fp <= cc.CONFLICT_FP_MAX, f"false positives {fp}"


def test_judge_none_treated_as_conflict(ctx):
    root, ledger = ctx
    _seed_other(root, "oJ", config_keys=["shared"], goal="改 A")
    cand = {"ref": ("company_task", "cj"), "session_id": "me",
            "config_keys": ["shared"], "goal": "改 B"}
    assert cc.detect(root, cand, ledger=ledger, judge=None)
    # judge 明确否定则不冲突
    assert cc.detect(root, cand, ledger=ledger, judge=lambda *a, **k: {"conflict": False}) == []


def test_same_resource_key_detected(ctx):
    root, ledger = ctx
    key = "resource:email:msg-123"
    ledger.acquire_lease(key, "exclusive", owner_ref="other", session_id="o1", ttl_s=999)
    cand = {"ref": ("company_task", "c1"), "session_id": "me", "resource_keys": [key]}
    out = cc.detect(root, cand, ledger=ledger)
    assert any(c["kind"] == "resource" and c["detail"].get("resource_key") == key for c in out)


def test_handle_queued_and_parked(ctx):
    root, ledger = ctx
    calls = []

    def judge(task, system, payload, **kwargs):
        calls.append((task, payload))
        return {"decision": "wait", "reason": "同一文件会互相覆盖"}

    # 资源冲突 -> queued（不升级、不问 CEO）
    ledger.acquire_lease("/data/x.txt", "exclusive", owner_ref="other", session_id="o1", ttl_s=999)
    res = cc.handle(root, [{"kind": "resource", "with": "other", "detail": {}}],
                    candidate={"ref": ("company_task", "c1"), "session_id": "me"},
                    ledger=ledger, judge=judge)
    assert res == "queued"
    assert calls == []
    # 目标冲突 -> 带上下文问 CEO；判 wait -> parked（不再开卡问 Sir）
    res2 = cc.handle(root, [{"kind": "target", "with": "o1", "detail": {}}],
                     candidate={"ref": ("company_task", "c2"), "session_id": "me"},
                     ledger=ledger, judge=judge)
    assert res2 == "parked"
    assert calls and calls[0][0] == "conflict_escalation"


def test_off_detect_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_COORD_MODE", "off")
    ledger = cl.open_ledger(tmp_path)
    assert cc.detect(tmp_path, {"ref": ("x", "y"), "files": ["/a"]}, ledger=ledger) == []
    assert cc.handle(tmp_path, [{"kind": "resource", "with": "z"}],
                     candidate={"ref": ("x", "y")}, ledger=ledger) == "proceed"


def test_self_evaluate_static():
    data = cc.self_evaluate()
    assert data["module"] == "conflict_check"
    assert set(data) == {"module", "domain", "current_version", "known_limitations"}
