"""Tests for session_context (P2 F2.7)."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

import session_context as sc
import session_registry as reg_mod


@pytest.fixture()
def root(tmp_path, monkeypatch):
    base = tmp_path / "data"
    base.mkdir(mode=0o700)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(base))
    monkeypatch.setenv("JARVIS_SESSION_MODE", "on")
    monkeypatch.setenv("JARVIS_SESSION_ROUTER_MODE", "on")
    return base


def _make_db(root, rows):
    d = Path(root) / "engine-home"
    d.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(d / "state.db")
    conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, "
                 "role TEXT, content TEXT, timestamp REAL)")
    for i, (sid, role, content) in enumerate(rows):
        conn.execute("INSERT INTO messages(session_id,role,content,timestamp) VALUES(?,?,?,?)",
                     (sid, role, content, float(i)))
    conn.commit()
    conn.close()


def test_assemble_only_own_session_messages(root):
    a = reg_mod.open_registry(root).create(title="A", kind="project", goal="Agoal")
    b = reg_mod.open_registry(root).create(title="B", kind="project", goal="Bgoal")
    _make_db(root, [(a, "user", "Amsg-one"), (b, "user", "Bmsg-one"),
                    (a, "assistant", "Amsg-two"), (b, "assistant", "Bmsg-two")])
    out = sc.assemble(Path(root), session_id=a, message="q")
    blob = "\n".join(m["content"] for m in out)
    assert "Amsg-one" in blob
    assert "Bmsg-one" not in blob and "Bmsg-two" not in blob


def test_assemble_includes_global_hits_when_available(root, monkeypatch):
    a = reg_mod.open_registry(root).create(title="A", kind="project")
    _make_db(root, [(a, "user", "hello")])
    import types
    fake = types.ModuleType("memory_index")
    fake.search = lambda r, query=None, limit=8, **k: [{"source_session": "s-X", "text": "跨会话结论XYZ"}]
    monkeypatch.setitem(sys.modules, "memory_index", fake)
    out = sc.assemble(Path(root), session_id=a, message="q")
    assert any("跨会话结论XYZ" in m["content"] for m in out)


def test_assemble_degrades_without_p3(root, monkeypatch):
    a = reg_mod.open_registry(root).create(title="A", kind="project")
    _make_db(root, [(a, "user", "hello")])
    monkeypatch.setitem(sys.modules, "memory_index", None)
    out = sc.assemble(Path(root), session_id=a, message="q")  # 不抛
    assert isinstance(out, list)


def test_assemble_respects_max_chars(root):
    a = reg_mod.open_registry(root).create(title="A", kind="project")
    rows = [(a, "user", "x" * 100) for _ in range(20)]
    _make_db(root, rows)
    out = sc.assemble(Path(root), session_id=a, message="q", max_chars=200)
    total = sum(len(m["content"].encode("utf-8")) for m in out)
    assert total <= 200


# ----------------------------------------------------------------- S2.7.2
def test_cross_session_recall_includes_source(root, monkeypatch):
    a = reg_mod.open_registry(root).create(title="A", kind="project")
    _make_db(root, [(a, "user", "hello")])
    import types
    fake = types.ModuleType("memory_index")
    fake.search = lambda r, query=None, limit=8, **k: [{"source_session": "s-OTHER", "text": "结论D"}]
    monkeypatch.setitem(sys.modules, "memory_index", fake)
    out = sc.assemble(Path(root), session_id=a, message="q")
    assert any("[来自 s-OTHER]" in m["content"] for m in out)


def test_recall_no_raw_text_leak(root, monkeypatch):
    a = reg_mod.open_registry(root).create(title="A", kind="project")
    _make_db(root, [(a, "user", "秘密原话CANARY")])
    import types
    fake = types.ModuleType("memory_index")
    # 记忆条目只回指 id/摘要，不含原话
    fake.search = lambda r, query=None, limit=8, **k: [{"source_session": "s-Z", "text": "m-abc123"}]
    monkeypatch.setitem(sys.modules, "memory_index", fake)
    out = sc.assemble(Path(root), session_id=a, message="q")
    # 全局记忆段不含 CANARY；只有本 Session 自己的消息可能带
    recall_lines = [m["content"] for m in out if m["content"].startswith("[来自")]
    assert all("CANARY" not in line for line in recall_lines)
