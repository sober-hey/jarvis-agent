"""Tests for the Session summary card (P1 F1.4)."""

from __future__ import annotations

import json
import time

import pytest

import session_registry as sr
import session_summary as ss


@pytest.fixture()
def root(tmp_path, monkeypatch):
    base = tmp_path / "data"
    base.mkdir(mode=0o700)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(base))
    monkeypatch.setenv("JARVIS_SESSION_MODE", "on")
    sr.ensure_system_sessions(base)
    return base


def _judge(payload=None):
    card = {
        "goal": "换桌面", "deliverable": "桌子", "key_decisions": [{"text": "买实木", "ref": ""}],
        "open_items": [{"text": "量尺寸", "ref": ""}], "files": ["docs/a.md"],
        "recent": "刚下单", "risks": [], "keywords": "桌面 实木",
    }
    card.update(payload or {})
    return lambda *a, **k: dict(card)


def test_build_card_fields(root):
    reg = sr.open_registry(root)
    sid = reg.create(title="办公桌", kind="project")
    card = ss.build_card(root, sid, judge=_judge())
    for field in ss.CARD_FIELDS:
        assert field in card
    assert card["keywords"]


def test_judge_none_keeps_previous_card(root):
    reg = sr.open_registry(root)
    sid = reg.create(title="办公桌", kind="project")
    reg.update(sid, summary_json=json.dumps({"goal": "旧卡"}), summary_stale=1)
    assert ss.build_card(root, sid, judge=lambda *a, **k: None) is None
    row = reg.get(sid)
    assert json.loads(row["summary_json"])["goal"] == "旧卡"
    assert row["summary_stale"] == 1


def test_validate_refs_drops_unresolvable(root):
    card = {"key_decisions": [{"text": "ok", "ref": ""},
                              {"text": "bad", "ref": "timeline_msg:不存在"}],
            "open_items": []}
    dropped = ss.validate_refs(root, card)
    assert dropped == ["timeline_msg:不存在"]
    assert [item["text"] for item in card["key_decisions"]] == ["ok"]


def test_validate_refs_keeps_resolvable(root):
    reg = sr.open_registry(root)
    sid = reg.create(title="A", kind="project")
    reg.add_ref(sid, "company_task", "t-9")
    card = {"key_decisions": [{"text": "ok", "ref": "company_task:t-9"}], "open_items": []}
    assert ss.validate_refs(root, card) == []
    assert len(card["key_decisions"]) == 1


def test_recompute_stale_updates_and_clears(root):
    reg = sr.open_registry(root)
    sids = [reg.create(title=f"S{i}", kind="project") for i in range(2)]
    # 两个系统 Session 也是 stale=1，故一次最多重算 4 个
    assert ss.recompute_stale(root, judge=_judge()) >= 2
    for sid in sids:
        row = reg.get(sid)
        assert row["summary_stale"] == 0
        assert row["summary_seq"] >= 1
        assert json.loads(row["summary_json"])["goal"] == "换桌面"


def test_add_ref_marks_stale(root):
    reg = sr.open_registry(root)
    sid = reg.create(title="A", kind="project")
    reg.update(sid, summary_json="{}", summary_stale=0)
    reg.add_ref(sid, "bg_task", "t-1")
    assert reg.get(sid)["summary_stale"] == 1


def test_upkeep_tick_fast_and_idempotent(root):
    upkeep = ss.SessionUpkeep(root, clock=lambda: 1000.0)
    started = time.monotonic()
    upkeep.tick()
    assert time.monotonic() - started < 1.0
    first_due = upkeep._next_due
    upkeep.tick()  # same clock: no second thread scheduled
    assert upkeep._next_due == first_due


def test_self_evaluate_static():
    data = ss.self_evaluate()
    assert data["module"] == "session_summary"
    assert set(data) == {"module", "domain", "current_version", "known_limitations"}
