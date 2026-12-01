"""开关上线（SESSION）：方向变化命中只记决策、不发消息、不开卡；会话恢复不开 Sir 卡。"""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest


@pytest.fixture()
def root(tmp_path, monkeypatch):
    base = tmp_path / "data"
    base.mkdir(mode=0o700)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(base))
    monkeypatch.setenv("JARVIS_SESSION_MODE", "on")
    return base


def _mk(root, title="漫剧"):
    import session_registry
    return session_registry.open_registry(root).create(title=title, kind="project", goal="拍第三集")


FORK = {"continuity": {"目标": False, "交付物": False, "架构": True, "依赖": True}, "changed": 2}


def test_direction_change_sends_no_outreach_and_records_decision(root, monkeypatch):
    import session_lifecycle

    sent = {"n": 0}

    class _Outreach:
        def __init__(self, *a, **k):
            pass

        def enqueue_once(self, *a, **k):
            sent["n"] += 1

        def enqueue(self, *a, **k):
            sent["n"] += 1

    fake = types.ModuleType("outreach")
    fake.Outreach = _Outreach
    monkeypatch.setitem(sys.modules, "outreach", fake)

    sid = _mk(root)
    res = session_lifecycle.apply_direction(root, session_id=sid, assessment=FORK)
    assert res["decision"] == "fork"
    # 不发消息（Sir 规则：只在日报告知）
    assert sent["n"] == 0
    # 记了决策（进日报计数）
    decs = session_lifecycle.load_direction_decisions(root)
    assert any(d.get("kind") == "direction" and d.get("decision") == "fork" for d in decs), decs


def test_restore_report_opens_no_sir_card(root):
    import session_lifecycle
    import session_registry
    import sqlite3

    sid = _mk(root)
    load = session_lifecycle.restore_load(root, session_id=sid)
    verify = session_lifecycle.restore_verify(root, refs=load["refs"])
    res = session_lifecycle.restore_report(root, session_id=sid, load=load, verify=verify)
    assert res["inbox_id"] is None
    db = Path(root) / "state" / "session" / "session.db"
    if db.exists():
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            assert conn.execute("SELECT count(*) FROM inbox").fetchone()[0] == 0
        finally:
            conn.close()


def test_direction_digest_counts_change(root, monkeypatch):
    import session_lifecycle
    from reminder_engine import ReminderEngine
    from item_ledger import ItemLedger

    sid = _mk(root)
    now = 1_700_000_000.0
    import time as _t
    monkeypatch.setattr(_t, "time", lambda: now)
    session_lifecycle.apply_direction(root, session_id=sid, assessment=FORK)
    led = ItemLedger(root)
    eng = ReminderEngine(root, led, clock=lambda: now)
    text, _ = eng.compose_digest(now)
    assert "方向变化 1 项" in text
