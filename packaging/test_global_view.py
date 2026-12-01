"""Tests for global_view (P4 S4.1.1 / S4.1.2)."""

from __future__ import annotations

import json

import pytest

import coord_ledger as cl
import decision_inbox as di
import global_view as gv
import session_registry as sr


@pytest.fixture()
def seeded(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_COORD_MODE", "on")
    monkeypatch.setenv("JARVIS_SESSION_MODE", "on")
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path))
    root = tmp_path
    reg = sr.open_registry(root)
    ledger = cl.open_ledger(root)
    sessions = []
    for i in range(5):
        sid = reg.create(title=f"S{i}", kind="project", goal=f"goal{i}", session_id=f"s{i}")
        sessions.append(sid)
        reg.update(sid, summary_json=json.dumps({"recent": f"progress {sid}", "self_started": True}))
        # 8 exec refs each -> running_tasks 8
        for r in range(8):
            reg.add_ref(sid, "company_task", f"{sid}-t{r}")
        # 3 deps where ref is a session ref -> waiting_deps 3
        for r in range(3):
            ledger.add_dep(("company_task", f"{sid}-t{r}"), ("company_task", f"up-{sid}-{r}"))
        # 3 queued conflicts -> blocked_tasks 3
        for r in range(3):
            ledger.log_conflict("resource", f"{sid}-a{r}", f"{sid}-b{r}", detail={}, state="queued", session_id=sid)
        # 3 open inbox -> pending_decisions 3
        for r in range(3):
            di.open_item(root, source_kind="task_waiting_sir", source_ref=f"{sid}-q{r}",
                         title="t", question="q", session_id=sid)
    return root, sessions, ledger


def test_ten_fields_match_each_ledger(seeded):
    root, sessions, ledger = seeded
    view = gv.build_view(root)
    assert view["sources"]["session"] == "ok"
    assert view["sources"]["coord"] == "ok"
    rows = {r["session_id"]: r for r in view["sessions"]}
    assert set(sessions) <= set(rows)
    for sid in sessions:
        r = rows[sid]
        assert r["running_tasks"] == 8
        assert r["blocked_tasks"] == 3
        assert r["waiting_deps"] == 3
        assert r["pending_decisions"] == 3
        assert r["risk"] == "高"
        assert r["self_started"] == "是"
        assert r["last_progress"] == f"progress {sid}"
        # 十项字段齐全
        assert set(r) == set(gv._FIELDS)
    # totals 一致
    assert view["totals"]["running_tasks"] == 40
    assert view["totals"]["pending_decisions"] == 15


def test_missing_source_shows_dash_and_others_ok(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_COORD_MODE", "on")
    monkeypatch.setenv("JARVIS_SESSION_MODE", "on")
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path))
    reg = sr.open_registry(tmp_path)
    reg.create(title="Only", kind="project", session_id="s1")
    view = gv.build_view(tmp_path)
    assert view["sources"]["coord"] == "unavailable"  # 未建 coord.db
    assert view["sources"]["company"] == "unavailable"
    # coord 缺失时 blocked_tasks 显示 —，但其他字段正常
    row = [r for r in view["sessions"] if r["session_id"] == "s1"][0]
    assert row["blocked_tasks"] == "—"
    assert row["state"] == "active"
    assert row["title"] == "Only"


def test_pagination_slices(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_COORD_MODE", "on")
    monkeypatch.setenv("JARVIS_SESSION_MODE", "on")
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path))
    reg = sr.open_registry(tmp_path)
    for i in range(7):
        reg.create(title=f"S{i}", kind="project", session_id=f"s{i}")
    p0 = gv.build_view(tmp_path, page=0, page_size=3)
    assert len(p0["sessions"]) == 3 and p0["has_more"] is True
    p2 = gv.build_view(tmp_path, page=2, page_size=3)
    assert len(p2["sessions"]) == 1 and p2["has_more"] is False


def test_off_returns_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_COORD_MODE", "off")
    view = gv.build_view(tmp_path)
    assert view.get("disabled") is True and view["sessions"] == []


def test_cli_status_prints_json(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("JARVIS_COORD_MODE", "on")
    monkeypatch.setenv("JARVIS_SESSION_MODE", "on")
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path))
    reg = sr.open_registry(tmp_path)
    reg.create(title="Cli", kind="project", session_id="s1")
    assert gv.main(["--root", str(tmp_path), "--json"]) == 0
    out = capsys.readouterr().out
    parsed = json.loads(out)
    assert parsed["sessions"][0]["session_id"] == "s1"


def test_self_evaluate_static():
    data = gv.self_evaluate()
    assert data["module"] == "global_view"
    assert set(data) == {"module", "domain", "current_version", "known_limitations"}
