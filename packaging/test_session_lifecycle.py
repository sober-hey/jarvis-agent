"""Tests for session_lifecycle (P2 F2.5/F2.6/F2.8/F2.9/F2.10) and task_workers revision."""

from __future__ import annotations

import inspect
import sys
import types
from pathlib import Path

import pytest

import light_judge
import ceo_judge
import session_lifecycle as lc
import session_registry as reg_mod
import session_router as sr


@pytest.fixture()
def root(tmp_path, monkeypatch):
    base = tmp_path / "data"
    base.mkdir(mode=0o700)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(base))
    monkeypatch.setenv("JARVIS_SESSION_MODE", "on")
    monkeypatch.setenv("JARVIS_SESSION_ROUTER_MODE", "on")
    monkeypatch.setenv("JARVIS_SESSION_ARCHIVE_MODE", "on")
    monkeypatch.setenv("JARVIS_CONFIRM_POLICY_MODE", "on")
    return base


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    monkeypatch.setattr(light_judge, "judge", lambda *a, **k: None)
    # 轻判定失败会带上下文问 CEO；测试里 CEO 也默认不可用，避免联网/读模型配置。
    monkeypatch.setattr(ceo_judge, "judge", lambda *a, **k: None)
    monkeypatch.setitem(sys.modules, "memory_bus", None)


def _mk(root, title, kind="project", **kw):
    return reg_mod.open_registry(root).create(title=title, kind=kind, **kw)


# ----------------------------------------------------------------- S2.5.1
def test_research_links_multiple_dev_sessions(root):
    r = _mk(root, "研究", kind="research")
    devs = [_mk(root, f"开发{i}") for i in range(3)]
    lc.link_research(Path(root), research_session_id=r, dev_session_ids=devs)
    rows = reg_mod.open_registry(root).read(
        "SELECT * FROM session_links WHERE from_id=? AND rel='research_for'", (r,))
    assert len(rows) == 3


# ----------------------------------------------------------------- S2.5.2
def test_push_ceo_approved_writes_all(root, monkeypatch):
    import ceo_judge
    r = _mk(root, "研究", kind="research")
    devs = [_mk(root, f"开发{i}") for i in range(3)]
    lc.link_research(Path(root), research_session_id=r, dev_session_ids=devs)
    monkeypatch.setattr(ceo_judge, "judge", lambda *a, **k: {"apply": True, "reason": "相关"})
    applied = lc.push_research(Path(root), research_session_id=r, conclusion={"x": 1})
    assert set(applied) == set(devs)
    # 不再开 research_push 卡
    rows = reg_mod.open_registry(root).read("SELECT * FROM inbox WHERE source_kind='research_push'")
    assert rows == []
    # 写入后 confirmed_by 置位（走原 Sir-yes 逻辑，CEO 代裁）
    links = reg_mod.open_registry(root).read(
        "SELECT * FROM session_links WHERE from_id=? AND rel='research_for'", (r,))
    assert len(links) == 3 and all(l["confirmed_by"] == "sir" for l in links)


def test_unconfirmed_not_retrievable(root):
    r = _mk(root, "研究", kind="research")
    dev = _mk(root, "开发")
    lc.link_research(Path(root), research_session_id=r, dev_session_ids=[dev])
    # 未确认前无记忆引用
    assert reg_mod.open_registry(root).resolve_ref("memory", f"research:{r}") is None


def test_push_ceo_declined_not_written(root, monkeypatch):
    import ceo_judge
    r = _mk(root, "研究", kind="research")
    dev = _mk(root, "开发")
    lc.link_research(Path(root), research_session_id=r, dev_session_ids=[dev])
    monkeypatch.setattr(ceo_judge, "judge", lambda *a, **k: {"apply": False, "reason": "不相关"})
    applied = lc.push_research(Path(root), research_session_id=r, conclusion={"x": 1})
    assert applied == []
    assert reg_mod.open_registry(root).resolve_ref("memory", f"research:{r}") is None


# ----------------------------------------------------------------- S2.6.1
def test_assess_direction_detects_deliverable_change(root, monkeypatch):
    sid = _mk(root, "漫剧", goal="拍第三集")
    monkeypatch.setattr(light_judge, "judge", lambda *a, **k: {
        "goals_kept": True, "deliverable_kept": False, "arch_kept": True,
        "deps_kept": True, "reason": "换题材"})
    out = lc.assess_direction(Path(root), session_id=sid, new_text="换个题材")
    assert out["continuity"]["交付物"] is False
    assert out["changed"] == 1


def test_assess_direction_judge_none_conservative(root, monkeypatch):
    sid = _mk(root, "漫剧")
    monkeypatch.setattr(light_judge, "judge", lambda *a, **k: None)
    out = lc.assess_direction(Path(root), session_id=sid, new_text="随便")
    assert out["changed"] == 0 and out["judge_ok"] is False


# ----------------------------------------------------------------- S2.6.2
def test_snapshot_preserves_refs_count(root):
    sid = _mk(root, "项目")
    reg = reg_mod.open_registry(root)
    reg.add_ref(sid, "file", "/tmp/a.txt")
    reg.add_ref(sid, "company_task", "c-1")
    before = len(reg.refs_of(sid))
    lc.snapshot_direction(Path(root), session_id=sid, reason="test")
    assert len(reg_mod.open_registry(root).refs_of(sid)) == before


def test_snapshot_written_before_branch(root):
    sid = _mk(root, "项目")
    lc.snapshot_direction(Path(root), session_id=sid, reason="test")
    import json
    row = reg_mod.open_registry(root).get(sid)
    card = json.loads(row["summary_json"])
    assert "last_snapshot" in card


# ----------------------------------------------------------------- S2.6.3
def test_fork_creates_child_and_keeps_parent_dormant(root):
    sid = _mk(root, "漫剧")
    assert lc.apply_direction(Path(root), session_id=sid,
                              assessment={"continuity": {"目标": False, "交付物": False,
                                                         "架构": True, "依赖": True},
                                          "changed": 2})["decision"] == "fork"
    reg = reg_mod.open_registry(root)
    assert reg.get(sid)["state"] == "dormant"
    kids = reg.read("SELECT * FROM sessions WHERE parent_session_id=?", (sid,))
    assert len(kids) == 1


def test_continue_increments_version(root):
    sid = _mk(root, "漫剧")
    n0 = len(reg_mod.open_registry(root).read("SELECT * FROM sessions"))
    res = lc.apply_direction(Path(root), session_id=sid,
                             assessment={"continuity": {"目标": True, "交付物": True,
                                                        "架构": True, "依赖": True}, "changed": 0})
    assert res["decision"] == "continue"
    assert len(reg_mod.open_registry(root).read("SELECT * FROM sessions")) == n0
    import json
    card = json.loads(reg_mod.open_registry(root).get(sid)["summary_json"])
    assert int(card.get("goal_version", 1)) >= 2


def test_fork_executes_directly_no_card(root, monkeypatch):
    # direction_change 一律不问 Sir：即使有在办任务，分叉也直接执行、不开卡。
    sid = _mk(root, "漫剧")
    import company_runner
    monkeypatch.setattr(company_runner, "_active_company_task_for_session",
                        lambda r, s: "c-live" if s == sid else None)
    n0 = len(reg_mod.open_registry(root).read("SELECT * FROM sessions"))
    res = lc.apply_direction(Path(root), session_id=sid,
                             assessment={"continuity": {"目标": False, "交付物": False,
                                                        "架构": True, "依赖": True}, "changed": 2})
    assert res["decision"] == "fork" and res["confirm_needed"] is False
    assert res["new_session_id"]
    # 原 Session dormant、生成子 Session、无 direction_change 卡
    reg = reg_mod.open_registry(root)
    assert reg.get(sid)["state"] == "dormant"
    assert len(reg.read("SELECT * FROM sessions")) == n0 + 1
    assert reg.read("SELECT * FROM inbox WHERE source_kind='direction_change'") == []


def test_refs_and_hashes_unchanged_across_direction(root):
    sid = _mk(root, "项目")
    reg = reg_mod.open_registry(root)
    reg.add_ref(sid, "file", "/tmp/x")
    before = len(reg.refs_of(sid))
    lc.apply_direction(Path(root), session_id=sid,
                       assessment={"continuity": {"目标": True, "交付物": True,
                                                  "架构": True, "依赖": True}, "changed": 0})
    assert len(reg_mod.open_registry(root).refs_of(sid)) == before


def test_fork_traceback_via_parent(root):
    sid = _mk(root, "漫剧", goal="旧目标")
    res = lc.apply_direction(Path(root), session_id=sid,
                             assessment={"continuity": {"目标": False, "交付物": False,
                                                        "架构": True, "依赖": True}, "changed": 2})
    new = res["new_session_id"]
    child = reg_mod.open_registry(root).get(new)
    assert child["parent_session_id"] == sid
    parent = reg_mod.open_registry(root).get(child["parent_session_id"])
    assert parent["goal"] == "旧目标"


# ----------------------------------------------------------------- S2.6.4 (task_workers)
def _task(revision):
    return types.SimpleNamespace(revision=revision)


def _prev_attempt(base, content="上一轮对话"):
    import sqlite3
    prev = base / "a1" / "hermes-home"
    prev.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(prev / "state.db")
    conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, role TEXT, content TEXT, timestamp REAL)")
    conn.execute("INSERT INTO messages(role,content,timestamp) VALUES('user',?,0)", (content,))
    conn.execute("INSERT INTO messages(role,content,timestamp) VALUES('assistant',?,1)", ("reply",))
    conn.commit()
    conn.close()
    return prev / "state.db"


def test_revision_exports_prior_transcript_file(tmp_path):
    import task_workers as tw
    base = tmp_path / "jobs"
    base.mkdir(mode=0o700)
    _prev_attempt(base)
    cur = base / "a2"
    cur.mkdir()
    payload = {}
    tw._maybe_add_prior_transcript(payload, cur, _task(1))
    assert payload.get("prior_transcript_file") == "prior-transcript.md"
    assert (cur / "prior-transcript.md").exists()


def test_no_resume_still_empty(tmp_path):
    import task_workers as tw
    base = tmp_path / "jobs"
    base.mkdir(mode=0o700)
    cur = base / "a2"
    cur.mkdir()
    payload = {}
    tw._maybe_add_prior_transcript(payload, cur, _task(0))
    assert "resume" not in payload
    tw._maybe_add_prior_transcript(payload, cur, _task(1))
    assert "resume" not in payload


def test_transcript_file_inside_sandbox_only(tmp_path):
    import task_workers as tw
    base = tmp_path / "jobs"
    base.mkdir(mode=0o700)
    _prev_attempt(base)
    cur = base / "a2"
    cur.mkdir()
    payload = {}
    tw._maybe_add_prior_transcript(payload, cur, _task(1))
    target = (cur / payload["prior_transcript_file"]).resolve()
    assert str(target).startswith(str(cur.resolve()))


# ----------------------------------------------------------------- S2.8.1
def test_archive_score_has_explanation(root):
    sid = _mk(root, "老项目", goal="g")
    row = reg_mod.open_registry(root).get(sid)
    score, parts = lc.archive_score(Path(root), row, now=row["last_activity_at"] + 999 * 86400,
                                    history={"project": 100.0})
    assert parts["explanation"]


def test_boundary_unfinished_not_archived(root):
    import json
    reg = reg_mod.open_registry(root)
    now = 10_000_000.0
    for i in range(5):
        sid = reg.create(title=f"未完成{i}", kind="project")
        reg.update(sid, summary_json=json.dumps({"open_items": [{"text": "还有事"}]}))
    for i in range(5):
        dep = reg.create(title=f"依赖{i}", kind="project")
        reg.create(title=f"依赖者{i}", kind="project")
        reg.link(f"x{i}", dep, "depends_on")
    for i in range(5):
        reg.create(title=f"重要{i}", kind="project", importance=4)
    for i in range(5):
        sid = reg.create(title=f"阻塞{i}", kind="project")
        reg.set_state(sid, "blocked")
    for row in reg.read("SELECT * FROM sessions WHERE kind != 'system'"):
        score, parts = lc.archive_score(Path(root), row, now=now, history={})
        assert score <= lc.ARCHIVE_SCORE_THRESHOLD


def test_archive_score_type_adaptive_not_fixed_days(root):
    row = {"session_id": "s-x", "kind": "project", "last_activity_at": 1000.0,
           "summary_json": "{}", "importance": 2, "urgency": 2, "state": "active"}
    now = 1000.0 + 300.0
    score_proj, _ = lc.archive_score(Path(root), dict(row), now=now, history={"project": 100.0})
    score_res, _ = lc.archive_score(Path(root), {**row, "kind": "research"}, now=now,
                                    history={"research": 2000.0})
    assert score_proj > score_res


# ----------------------------------------------------------------- S2.9.1
def test_archive_keeps_eight_content_types(root):
    sid = _mk(root, "归档对象")
    reg = reg_mod.open_registry(root)
    reg.add_ref(sid, "file", "/tmp/f")
    reg.add_ref(sid, "company_task", "c-9")
    reg.create(title="别的", kind="project")
    reg.link(sid, "s-routine", "related")
    refs_before = len(reg.refs_of(sid))
    links_before = len(reg.read("SELECT * FROM session_links WHERE from_id=?", (sid,)))
    lc.archive_session(Path(root), session_id=sid, reason_parts={"idle_ratio": 5})
    reg2 = reg_mod.open_registry(root)
    assert reg2.get(sid)["state"] == "archived"
    assert len(reg2.refs_of(sid)) == refs_before
    assert len(reg2.read("SELECT * FROM session_links WHERE from_id=?", (sid,))) == links_before


def test_archive_not_in_regular_routing(root):
    sid = _mk(root, "漫剧分镜脚本", goal="分镜脚本")
    lc.archive_session(Path(root), session_id=sid, reason_parts={"x": 1})
    conn = sr._open_ro(reg_mod.open_registry(root).path)
    try:
        scores = sr.lexical_candidates(conn, "分镜脚本")
    finally:
        conn.close()
    assert sid not in scores


def test_archived_memory_still_retrievable_downweighted(root):
    sid = _mk(root, "漫剧分镜脚本", goal="分镜脚本")
    lc.archive_session(Path(root), session_id=sid, reason_parts={"x": 1})
    # 常规打分排除了它，但归档索引仍能找回（降权只在常规排序，归档召回单独通道）
    hit = lc.restore_identify(Path(root), message_key="mk", text="分镜脚本")
    assert hit and hit["session_id"] == sid


# ----------------------------------------------------------------- S2.10.1
def test_restore_identify_hits_archived(root):
    sid = _mk(root, "漫剧分镜脚本", goal="分镜脚本")
    lc.archive_session(Path(root), session_id=sid, reason_parts={"x": 1})
    hit = lc.restore_identify(Path(root), message_key="m", text="分镜脚本")
    assert hit["session_id"] == sid and "score" in hit


def test_restore_identify_none_when_no_match(root):
    assert lc.restore_identify(Path(root), message_key="m", text="完全无关zzz") is None


def test_restore_load_reads_snapshot_and_refs(root):
    sid = _mk(root, "项目")
    reg = reg_mod.open_registry(root)
    reg.add_ref(sid, "company_task", "c-1")
    lc.snapshot_direction(Path(root), session_id=sid, reason="r")
    load = lc.restore_load(Path(root), session_id=sid)
    assert load["snapshot"] is not None
    assert load["refs"]


# ----------------------------------------------------------------- S2.10.2
def test_restore_verify_uses_true_state_not_cache(root, monkeypatch):
    import company_runner
    monkeypatch.setattr(company_runner, "_company_task_state", lambda r, tid: "done")
    out = lc.restore_verify(Path(root), refs=[{"ref_id": "c-1", "summary_claims": "进行中"}])
    assert out[0]["true_state"] == "done"


def test_restore_sync_degrades_without_p3(root):
    sid = _mk(root, "项目")
    lc.restore_sync_memory(Path(root), session_id=sid, verify=[])  # 不抛
    refs = reg_mod.open_registry(root).read(
        "SELECT * FROM session_refs WHERE ref_kind='memory' AND session_id=?", (sid,))
    assert len(refs) == 1


# ----------------------------------------------------------------- S2.10.3
def _report(root, sid):
    load = lc.restore_load(Path(root), session_id=sid)
    verify = lc.restore_verify(Path(root), refs=load["refs"])
    return lc.restore_report(Path(root), session_id=sid, load=load, verify=verify)


def test_restore_report_three_sections(root):
    sid = _mk(root, "项目")
    res = _report(root, sid)
    assert "之前做到哪" in res["briefing"]
    assert "现在状态" in res["briefing"]
    assert "还有什么没做" in res["briefing"]


def test_restore_sets_hold_and_no_task(root):
    sid = _mk(root, "项目")
    _report(root, sid)
    row = reg_mod.open_registry(root).get(sid)
    import json
    assert json.loads(row["summary_json"]).get("restore_hold") is True


def test_restore_hold_blocks_new_task_before_answer(root):
    import company_runner
    sid = _mk(root, "项目")
    _report(root, sid)  # 设 restore_hold
    rr = sr.RouteResult(decision="assign", session_id=sid, confidence=1.0, margin=1.0,
                        method="explicit")
    plan = company_runner.attribute_inbound(Path(root), text="那个项目怎么样了", channel="web",
                                            identity="web:r", attribution=rr)
    assert plan["session_action"] == "restore_hold"


def test_restore_confirm_clears_hold(root):
    sid = _mk(root, "项目")
    _report(root, sid)
    lc.restore_confirm(Path(root), session_id=sid, proceeds=True)
    assert lc.is_restore_hold(Path(root), sid) is False


def test_restore_confirm_later_keeps_hold(root):
    sid = _mk(root, "项目")
    _report(root, sid)
    lc.restore_confirm(Path(root), session_id=sid, proceeds=False)
    assert lc.is_restore_hold(Path(root), sid) is True


# ----------------------------------------------------------------- S2.8.2
def test_session_upkeep_wired_in_background():
    # 只读源码判定（避免拉起整个守护进程依赖）：background 名字元组必须含 session_upkeep
    src = (Path(__file__).parent / "daemon_wiring.py").read_text(encoding="utf-8")
    idx = src.index("def background(self)")
    tail = src[idx: idx + 800]
    assert "session_upkeep" in tail
