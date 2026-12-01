"""开关上线（知识库）：JARVIS_KNOWLEDGE_MODE=on 时真正把知识库命中并入全局召回；自动建库幂等。"""

from __future__ import annotations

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


def _fake_memory_index(monkeypatch, hits=None):
    fake = types.ModuleType("memory_index")
    fake.search = lambda r, query=None, limit=8, **k: list(hits or [])
    monkeypatch.setitem(sys.modules, "memory_index", fake)


def test_recall_includes_knowledge_hits_when_on(root, monkeypatch):
    import session_context as sc
    import knowledge_base as kb

    monkeypatch.setenv("JARVIS_KNOWLEDGE_MODE", "on")
    _fake_memory_index(monkeypatch, [])
    monkeypatch.setattr(kb, "retrieve", lambda r, q, limit=4: [
        {"kb_id": "k1", "category": "工程经验与踩坑", "content": "sqlite 锁：用 WAL", "score": 0.9}])
    # 造一个空 session.db 目录 + 一条消息
    import sqlite3
    d = Path(root) / "engine-home"
    d.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(d / "state.db")
    conn.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, timestamp REAL)")
    conn.execute("INSERT INTO messages(session_id,role,content,timestamp) VALUES('s1','user','hi',0)")
    conn.commit(); conn.close()
    import session_registry
    sid = session_registry.open_registry(root).create(title="A", kind="project")

    out = sc.assemble(Path(root), session_id=sid, message="sqlite 锁怎么处理")
    blob = "\n".join(m["content"] for m in out)
    assert "知识库·工程经验与踩坑" in blob
    assert "sqlite 锁" in blob


def test_recall_skips_knowledge_when_off(root, monkeypatch):
    import session_context as sc
    import knowledge_base as kb

    monkeypatch.setenv("JARVIS_KNOWLEDGE_MODE", "off")
    _fake_memory_index(monkeypatch, [])
    called = {"n": 0}

    def boom(*a, **k):
        called["n"] += 1
        return [{"kb_id": "k1", "category": "x", "content": "不应出现", "score": 1.0}]

    monkeypatch.setattr(kb, "retrieve", boom)
    import session_registry
    sid = session_registry.open_registry(root).create(title="A", kind="project")
    out = sc.assemble(Path(root), session_id=sid, message="随便问")
    blob = "\n".join(m["content"] for m in out)
    assert "不应出现" not in blob
    assert called["n"] == 0


def test_retrieve_scores_by_overlap(root, monkeypatch):
    import knowledge_base as kb

    rows = [
        {"kb_id": "a", "title": "sqlite 锁", "body": "用 WAL 模式", "category": "数据库"},
        {"kb_id": "b", "title": "无关", "body": "天气", "category": "杂"},
    ]
    monkeypatch.setattr(kb, "verified_items", lambda r, include_draft=False, limit=500: rows)
    hits = kb.retrieve(root, "sqlite 锁", limit=4)
    assert hits and hits[0]["kb_id"] == "a"
    assert hits[0]["category"] == "数据库"


def test_ensure_seeded_idempotent_and_off(root, monkeypatch):
    import knowledge_base as kb

    calls = {"cat": 0, "lessons": 0, "research": 0}
    monkeypatch.setattr(kb, "ensure_categories", lambda r: calls.__setitem__("cat", calls["cat"] + 1) or 5)
    monkeypatch.setattr(kb, "import_lessons", lambda **k: calls.__setitem__("lessons", calls["lessons"] + 1) or {"proposed": 1})
    monkeypatch.setattr(kb, "import_research", lambda **k: calls.__setitem__("research", calls["research"] + 1) or {"proposed": 2})

    monkeypatch.setenv("JARVIS_KNOWLEDGE_MODE", "on")
    first = kb.ensure_seeded(root)
    assert first["seeded"] is True
    assert (Path(root) / "state" / "knowledge" / ".seeded").exists()
    # 第二次幂等：不再 import
    second = kb.ensure_seeded(root)
    assert second.get("already") is True
    assert calls == {"cat": 1, "lessons": 1, "research": 1}

    # off 档不建库、不写标记
    base2 = Path(root) / "offroot"
    base2.mkdir()
    monkeypatch.setenv("JARVIS_KNOWLEDGE_MODE", "off")
    r = kb.ensure_seeded(base2)
    assert r["seeded"] is False
    assert not (base2 / "state" / "knowledge" / ".seeded").exists()
