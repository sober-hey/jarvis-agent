"""Tests for session_router (P2 F2.1–F2.4)."""

from __future__ import annotations

import json
import os
import stat
import sys
import time
from pathlib import Path

import pytest

import light_judge
import ceo_judge
import mode_flags
import session_registry as reg_mod
import session_router as sr


@pytest.fixture()
def root(tmp_path, monkeypatch):
    base = tmp_path / "data"
    base.mkdir(mode=0o700)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(base))
    monkeypatch.setenv("JARVIS_SESSION_MODE", "on")
    monkeypatch.setenv("JARVIS_SESSION_ROUTER_MODE", "on")
    monkeypatch.setenv("JARVIS_ARCHIVE_MODE", "off")
    return base


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    # 向量绝不作为测试路径；轻判定默认返回 None（具体用例可覆盖）
    monkeypatch.setitem(sys.modules, "semantic_memory", None)
    monkeypatch.setattr(light_judge, "judge", lambda *a, **k: None)
    # 灰区归属问 CEO；默认 CEO 也不可用（走最高分候选兜底），个别用例覆盖。
    monkeypatch.setattr(ceo_judge, "judge", lambda *a, **k: None)


def _mk_session(root, title, kind="project", **kw):
    reg = reg_mod.open_registry(root)
    return reg.create(title=title, kind=kind, **kw)


# ----------------------------------------------------------------- S2.1.1
def test_self_evaluate_contract():
    meta = sr.self_evaluate()
    assert set(meta) >= {"module", "domain", "current_version", "known_limitations"}
    assert meta["domain"] == "session"


def test_module_import_has_no_side_effects(tmp_path, monkeypatch):
    import importlib
    root = tmp_path / "x"
    root.mkdir(mode=0o700)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
    importlib.reload(sr)
    assert list(root.iterdir()) == []


# ----------------------------------------------------------------- S2.1.2
def _ro(root):
    return sr._open_ro(reg_mod.open_registry(root).path)


def test_lexical_scores_rank_relevant_session_higher(root):
    a = _mk_session(root, "漫剧分镜脚本", goal="分镜脚本")
    b = _mk_session(root, "NAS备份脚本", goal="NAS备份")
    conn = _ro(root)
    try:
        scores = sr.lexical_candidates(conn, "分镜脚本")
    finally:
        conn.close()
    assert scores.get(a, 0.0) > scores.get(b, 0.0)


def test_lexical_empty_query_returns_empty_no_raise(root):
    conn = _ro(root)
    try:
        assert sr.lexical_candidates(conn, "  ") == {}
    finally:
        conn.close()


def test_lexical_excludes_archived(root):
    sid = _mk_session(root, "漫剧分镜归档", goal="分镜归档")
    reg_mod.open_registry(root).set_state(sid, "archived")
    conn = _ro(root)
    try:
        scores = sr.lexical_candidates(conn, "分镜归档")
    finally:
        conn.close()
    assert sid not in scores


# ----------------------------------------------------------------- S2.1.3
def test_explicit_task_id_maps_to_session(root):
    sid = _mk_session(root, "办公桌")
    reg_mod.open_registry(root).add_ref(sid, "company_task", "c-abc123")
    cues = sr.explicit_cues("改一下 c-abc123", known_sessions=[], root=Path(root))
    assert ("task_id", "c-abc123") in cues


def test_explicit_project_name_hit():
    cues = sr.explicit_cues("漫剧第三集", known_sessions=[{"session_id": "s-a", "title": "漫剧"}])
    assert ("project_name", "漫剧") in cues


def test_explicit_anaphora_sentinel():
    cues = sr.explicit_cues("接着上次那个", known_sessions=[])
    assert any(k == "anaphora" for k, _ in cues)


# ----------------------------------------------------------------- S2.1.4
def test_judge_candidates_parses_and_clamps(monkeypatch):
    monkeypatch.setattr(light_judge, "judge",
                        lambda *a, **k: {"picks": [{"session_id": "s-a", "p": 1.7},
                                                   {"session_id": "s-z", "p": 0.3}]})
    out = sr.judge_candidates("hi", known_sessions=[{"session_id": "s-a", "title": "A"}], root=None)
    assert out == {"s-a": 1.0}


def test_judge_none_returns_empty(monkeypatch):
    monkeypatch.setattr(light_judge, "judge", lambda *a, **k: None)
    assert sr.judge_candidates("hi", known_sessions=[{"session_id": "s-a", "title": "A"}], root=None) == {}


def test_vector_bonus_unavailable_returns_empty(root):
    assert sr.vector_bonus("hi", ["s-a"], root=Path(root)) == {}


# ----------------------------------------------------------------- S2.1.5
def test_route_assign_high_confidence(root, monkeypatch):
    sid = _mk_session(root, "漫剧")
    rr = sr.route(Path(root), message_key="mk-assign", text="漫剧第三集分镜", channel="web")
    assert rr.decision == "assign"
    assert rr.session_id == sid
    rows = reg_mod.open_registry(root).read("SELECT * FROM route_decisions WHERE message_key='mk-assign'")
    assert rows and rows[0]["mode"] == "on"


def test_route_gray_zone_self_decides_top_candidate(root, monkeypatch):
    # 灰区不问 Sir：CEO 不可用则兜底最高分候选，决策记 self_decided
    a = _mk_session(root, "甲")
    b = _mk_session(root, "乙")
    monkeypatch.setattr(sr, "lexical_candidates", lambda conn, text, **k: {a: 1.0, b: 0.99})
    rr = sr.route(Path(root), message_key="mk-gray", text="随便", channel="web")
    assert rr.decision == "assign" and rr.session_id == a
    assert rr.method == "gray_spot"


def test_route_low_is_new(root):
    rr = sr.route(Path(root), message_key="mk-low", text="", channel="web")
    assert rr.decision == "new"


def test_route_off_writes_nothing(root, monkeypatch):
    monkeypatch.setenv("JARVIS_SESSION_ROUTER_MODE", "off")
    rr = sr.route(Path(root), message_key="mk-off", text="漫剧", channel="web")
    assert rr.method == "fallback"
    rows = reg_mod.open_registry(root).read("SELECT * FROM route_decisions")
    assert rows == []


def test_route_shadow_records_but_result_marked_shadow(root, monkeypatch):
    _mk_session(root, "漫剧")
    monkeypatch.setenv("JARVIS_SESSION_ROUTER_MODE", "shadow")
    sr.route(Path(root), message_key="mk-shadow", text="漫剧", channel="web")
    rows = reg_mod.open_registry(root).read("SELECT * FROM route_decisions WHERE message_key='mk-shadow'")
    assert rows and rows[0]["mode"] == "shadow"


def test_route_idempotent_same_message_key_segment(root):
    _mk_session(root, "漫剧")
    sr.route(Path(root), message_key="mk-idem", text="漫剧", channel="web")
    sr.route(Path(root), message_key="mk-idem", text="漫剧", channel="web")
    rows = reg_mod.open_registry(root).read("SELECT * FROM route_decisions WHERE message_key='mk-idem'")
    assert len(rows) == 1


# ----------------------------------------------------------------- S2.1.6
def test_admit_shadow_does_not_change_behavior(root, monkeypatch):
    import company_runner
    monkeypatch.setenv("JARVIS_SESSION_ROUTER_MODE", "shadow")
    plan = company_runner.attribute_inbound(Path(root), text="漫剧", channel="web", identity="web:x")
    assert plan is None


def test_admit_on_assign_steers_to_correct_task(root, monkeypatch):
    import company_runner
    old = _mk_session(root, "漫剧")
    _mk_session(root, "NAS")
    monkeypatch.setattr(company_runner, "_active_company_task_for_session",
                        lambda r, sid: "c-oldtask" if sid == old else None)
    plan = company_runner.attribute_inbound(Path(root), text="继续漫剧", channel="web", identity="web:1")
    assert plan["session_action"] == "assign"
    assert plan["session_id"] == old
    assert plan["task_id"] == "c-oldtask"


def test_admit_gray_assigns_no_route_ask_card(root, monkeypatch):
    import company_runner
    a = _mk_session(root, "甲")
    b = _mk_session(root, "乙")
    monkeypatch.setattr(sr, "lexical_candidates", lambda conn, text, **k: {a: 1.0, b: 0.99})
    plan = company_runner.attribute_inbound(Path(root), text="随便", channel="web", identity="web:2")
    # 灰区不问 Sir：归给最高分候选，不开 route_ask 卡
    assert plan["session_action"] == "assign"
    assert plan["session_id"] == a
    rows = reg_mod.open_registry(root).read("SELECT * FROM inbox WHERE source_kind='route_ask'")
    assert rows == []


# ----------------------------------------------------------------- S2.2.1
def test_gray_zone_resolves_no_route_ask_card(root):
    a = _mk_session(root, "甲")
    b = _mk_session(root, "乙")
    cands = [sr.Candidate(a, 0.5, {}), sr.Candidate(b, 0.45, {})]
    out = sr.open_clarification(Path(root), message_key="mk-c1", segment=0, channel="web",
                                text="这件事", candidates=cands)
    # 直接归属（CEO 不可用兜底最高分），不开卡、不澄清问 Sir
    assert out["session_action"] in ("assign", "new")
    assert out["session_id"] == a
    assert out["decided_by"] == "self"
    inbox = reg_mod.open_registry(root).read("SELECT * FROM inbox WHERE source_kind='route_ask'")
    assert inbox == []
    # clarify.jsonl 仅作内部留痕，仍有一行
    clarify = (Path(root) / "state/session/clarify.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(clarify) == 1


def test_gray_zone_message_attributed_not_executed(root, monkeypatch):
    a = _mk_session(root, "甲")
    b = _mk_session(root, "乙")
    monkeypatch.setattr(sr, "lexical_candidates", lambda conn, text, **k: {a: 1.0, b: 0.99})
    import company_runner
    plan = company_runner.attribute_inbound(Path(root), text="暧昧", channel="web", identity="web:g")
    # 归属为 assign（只给 directive，不在归属阶段起任务），不开卡
    assert plan["session_action"] == "assign"
    assert reg_mod.open_registry(root).read(
        "SELECT * FROM inbox WHERE source_kind='route_ask'") == []


def test_gray_zone_repeated_opens_no_cards(root):
    reg = reg_mod.open_registry(root)
    a = _mk_session(root, "甲")
    for i in range(5):
        sr.open_clarification(Path(root), message_key=f"mk-cap{i}", segment=0, channel="web",
                              text="x", candidates=[sr.Candidate(a, 0.5, {})])
    inbox = reg.read("SELECT * FROM inbox WHERE source_kind='route_ask'")
    assert len(inbox) == 0


def test_clarify_raw_text_held_with_0600(root):
    a = _mk_session(root, "甲")
    sr.open_clarification(Path(root), message_key="mk-raw", segment=0, channel="web",
                          text="我的私密原话", candidates=[sr.Candidate(a, 0.5, {})])
    path = Path(root) / "state/session/clarify.jsonl"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert "我的私密原话" in path.read_text(encoding="utf-8")


# ----------------------------------------------------------------- S2.2.2 CEO 裁决
def test_gray_ceo_picks_candidate(root, monkeypatch):
    a = _mk_session(root, "甲")
    b = _mk_session(root, "乙")
    monkeypatch.setattr(ceo_judge, "judge",
                        lambda *a_, **k: {"session_id": b, "reason": "更像乙"})
    out = sr.open_clarification(Path(root), message_key="mk-ceo1", segment=0, channel="web",
                                text="那件事", candidates=[sr.Candidate(a, 0.5, {}),
                                                          sr.Candidate(b, 0.4, {})])
    assert out["session_action"] == "assign" and out["session_id"] == b
    assert out["decided_by"] == "ceo"
    # 归属决定进 decisions 记录（kind=attribution, decided_by=ceo）
    import session_lifecycle
    decs = session_lifecycle.load_direction_decisions(Path(root))
    assert any(d.get("kind") == "attribution" and d.get("decided_by") == "ceo" for d in decs), decs
    # 不开卡
    assert reg_mod.open_registry(root).read(
        "SELECT * FROM inbox WHERE source_kind='route_ask'") == []


def test_gray_ceo_picks_new(root, monkeypatch):
    a = _mk_session(root, "甲")
    monkeypatch.setattr(ceo_judge, "judge",
                        lambda *a_, **k: {"session_id": "new", "reason": "是新事"})
    out = sr.open_clarification(Path(root), message_key="mk-ceo2", segment=0, channel="web",
                                text="全新的事", candidates=[sr.Candidate(a, 0.4, {})])
    assert out["session_action"] == "new" and out["session_id"] is None


def test_same_fragment_five_gray_no_cards(root):
    a = _mk_session(root, "甲")
    import session_lifecycle
    for seg in range(5):
        sr.open_clarification(Path(root), message_key="mk-frag", segment=seg, channel="web",
                              text=f"片段{seg}", candidates=[sr.Candidate(a, 0.5, {})])
    inbox = reg_mod.open_registry(root).read("SELECT * FROM inbox WHERE source_kind='route_ask'")
    assert len(inbox) == 0
    decs = session_lifecycle.load_direction_decisions(Path(root))
    assert len([d for d in decs if d.get("kind") == "attribution"]) == 5


# ----------------------------------------------------------------- S2.3.1
def test_segments_split_two_tasks(root):
    s1 = _mk_session(root, "NAS")
    s2 = _mk_session(root, "漫剧")
    results = sr.route_segments(Path(root), message_key="mk-seg", text="",
                                channel="web", segments=["停NAS脚本", "发漫剧分镜"])
    rows = reg_mod.open_registry(root).read("SELECT * FROM route_decisions WHERE message_key='mk-seg' ORDER BY segment")
    assert len(rows) == 2
    assert rows[0]["decision"] == "assign" and rows[1]["decision"] == "assign"


def test_segments_unclean_resolves_no_card(root):
    sr.route_segments(Path(root), message_key="mk-unc", text="两件事混在一起", channel="web",
                      segments=[])
    inbox = reg_mod.open_registry(root).read("SELECT * FROM inbox WHERE source_kind='route_ask'")
    assert len(inbox) == 0


def test_segment_wrong_split_not_executed(root):
    results = sr.route_segments(Path(root), message_key="mk-wrong", text="",
                                channel="web", segments=["模糊甲", "模糊乙"])
    assert all(r.decision != "assign" for r in results)


# ----------------------------------------------------------------- S2.4.1
def test_new_session_created_for_task(root):
    info = sr.decide_new(Path(root), message_key="mk-new", text="写一份年度报告", kind="project",
                         channel="web")
    assert info["created"] is True
    row = reg_mod.open_registry(root).get(info["session_id"])
    assert row["state"] == "active"


def test_chat_routine_not_created(root):
    info = sr.decide_new(Path(root), message_key="mk-chat", text="今天天气怎么样", kind="chat",
                         channel="web")
    assert info["session_id"] == reg_mod.ROUTINE
    assert info["created"] is False
    rows = reg_mod.open_registry(root).read("SELECT * FROM sessions WHERE kind != 'system'")
    assert rows == []


def test_same_system_two_endpoints_one_session(root):
    for i in range(10):
        sr.decide_new(Path(root), message_key=f"m-h1-{i}", text="手机端记录血压", kind="project", channel="web")
    for i in range(10):
        sr.decide_new(Path(root), message_key=f"m-h2-{i}", text="手表端记录心率", kind="project", channel="web")
    rows = reg_mod.open_registry(root).read("SELECT * FROM sessions WHERE kind != 'system'")
    health = [r for r in rows if "health" in (r["keywords"] or "")]
    assert len(health) == 1


def test_different_system_not_merged(root):
    for i in range(10):
        sr.decide_new(Path(root), message_key=f"m-d1-{i}", text="手机端记录血压", kind="project", channel="web")
    for i in range(10):
        sr.decide_new(Path(root), message_key=f"m-d2-{i}", text="NAS备份文件", kind="project", channel="web")
    rows = reg_mod.open_registry(root).read("SELECT * FROM sessions WHERE kind != 'system'")
    health = [r for r in rows if "health" in (r["keywords"] or "")]
    nas = [r for r in rows if (r["keywords"] or "") == "nas"]
    assert len(health) == 1 and len(nas) == 1


def test_new_session_no_timeline_hint():
    import inspect
    assert "append_timeline" not in inspect.getsource(sr.decide_new)
