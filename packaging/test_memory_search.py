"""Tests for MemoryIndex.search and the source_ref / access helpers (P3 F3.5)."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path

import pytest

import knowledge_base
import memory_bus
import memory_index
from memory_index import MemoryHit, MemoryIndex


@pytest.fixture()
def root(tmp_path, monkeypatch):
    base = tmp_path / "data"
    base.mkdir(mode=0o700)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(base))
    return base


def make_session_db(root: Path, rows):
    d = root / "state" / "session"
    d.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(root / "state", 0o700)
    os.chmod(d, 0o700)
    db = sqlite3.connect(d / "session.db")
    db.execute("CREATE TABLE IF NOT EXISTS sessions(session_id TEXT PRIMARY KEY, title TEXT,"
               " state TEXT, kind TEXT)")
    for sid, title, state in rows:
        db.execute("INSERT OR REPLACE INTO sessions VALUES(?,?,?,?)", (sid, title, state, "project"))
    db.commit()
    db.close()


def make_state_db(root: Path, messages):
    d = root / "engine-home"
    d.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(d / "state.db")
    db.execute("CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT,"
               " session_id TEXT, role TEXT, content TEXT, timestamp REAL)")
    for mid, sid, role, content in messages:
        db.execute("INSERT INTO messages(id,session_id,role,content,timestamp) VALUES(?,?,?,?,?)",
                   (mid, sid, role, content, time.time()))
    db.commit()
    db.close()


def item_id(entry) -> str:
    return "m-" + entry["id"][:12]


def _hit(iid, session, content, ref):
    return MemoryHit(item_id=iid, kind="decision", content=content, scope=f"session:{session}",
                     session_id=session, session_label="", source_kind="chat", source_ref=ref,
                     evidence_ids=(), confidence=0.6, importance=0.5, status="active",
                     score=1.0, channels=("fts",), as_of=None)


# --------------------------------------------------------------------------- #
# S3.5.1 search
# --------------------------------------------------------------------------- #
def test_search_returns_active_only(root):
    make_session_db(root, [("s-1", "会话一", "active")])
    a = memory_bus.remember_simple("decision", "方案甲", scope="session:s-1", source="chat",
                                   source_kind="chat", source_ref="tl:s-1:1", valid_from=1000.0)
    memory_bus.remember_simple("decision", "方案乙", scope="session:s-1", source="chat",
                               source_kind="chat", source_ref="tl:s-1:2", valid_from=2000.0,
                               supersedes=item_id(a))
    idx = MemoryIndex(root)
    idx.sync()
    hits, _ = idx.search("方案", session_id="s-1")
    assert [h.content for h in hits] == ["方案乙"]


def test_decision_not_recency_decayed(root):
    now = time.time()
    memory_bus.remember_simple("decision", "方案决定", scope="global", source="chat",
                               source_kind="chat", source_ref="tl:s-1:1",
                               valid_from=now - 3 * 365 * 86400)
    memory_bus.remember_simple("fact", "方案事实", scope="global", source="chat",
                               source_kind="chat", source_ref="tl:s-1:2", valid_from=now)
    idx = MemoryIndex(root)
    idx.sync()
    hits, _ = idx.search("方案", session_id=None, k=5)
    by_content = {h.content: h for h in hits}
    assert by_content["方案决定"].score > by_content["方案事实"].score


def test_scope_isolation(root):
    make_session_db(root, [("s-1", "A", "active"), ("s-2", "B", "active")])
    memory_bus.remember_simple("decision", "A会话的方案", scope="session:s-1", source="chat",
                               source_kind="chat", source_ref="tl:s-1:1")
    memory_bus.remember_simple("decision", "B会话的方案", scope="session:s-2", source="chat",
                               source_kind="chat", source_ref="tl:s-2:1")
    memory_bus.remember_simple("preference", "全局方案偏好", scope="global", source="chat",
                               source_kind="chat", source_ref="tl:s-1:2")
    idx = MemoryIndex(root)
    idx.sync()
    hits, _ = idx.search("方案", session_id="s-1", k=10)
    contents = {h.content for h in hits}
    assert "A会话的方案" in contents and "全局方案偏好" in contents
    assert "B会话的方案" not in contents


def test_kb_draft_excluded(root):
    knowledge_base.ensure_categories(root)
    knowledge_base.propose(title="草稿结论标题", body="草稿正文内容", category="流程方法",
                           evidence=["e1"], root=root)
    idx = MemoryIndex(root)
    hits_default, _ = idx.search("草稿结论标题", session_id=None, k=5)
    assert not any("草稿结论标题" == h.content for h in hits_default)
    hits_draft, _ = idx.search("草稿结论标题", session_id=None, k=5, include_draft=True)
    assert any("草稿结论标题" == h.content for h in hits_draft)


def test_deadline_degrades_not_raises(root):
    for i in range(30):
        memory_bus.remember_simple("fact", f"方案内容{i}", scope="global", source="chat",
                                   source_kind="chat", source_ref=f"tl:s-1:{i}")
    idx = MemoryIndex(root)
    idx.sync()
    hits, diag = idx.search("方案", session_id=None, deadline_ms=0.001)
    assert diag["status"] == "timeout"


def test_semantic_off_no_network(root, tmp_path, monkeypatch):
    import socket

    memory_bus.remember_simple("fact", "离线也查得到", scope="global", source="chat",
                               source_kind="chat", source_ref="tl:s-1:1")
    idx = MemoryIndex(root)
    idx.sync()

    def boom(*a, **k):
        raise RuntimeError("network disabled")

    monkeypatch.setattr(socket, "getaddrinfo", boom)
    monkeypatch.setenv("JARVIS_SHADOW_DIR", str(tmp_path / "nope"))
    hits, diag = idx.search("离线", session_id=None, k=3)
    assert diag["status"] in ("ok", "degraded")
    assert not (tmp_path / "nope").exists()


# --------------------------------------------------------------------------- #
# S3.5.2 merge / labels
# --------------------------------------------------------------------------- #
def test_merged_result_has_session_label(root):
    make_session_db(root, [("s-1", "办公桌改造", "active")])
    memory_bus.remember_simple("decision", "换桌面方案", scope="session:s-1", source="chat",
                               source_kind="chat", source_ref="tl:s-1:1")
    idx = MemoryIndex(root)
    idx.sync()
    hits, _ = idx.search("方案", session_id="s-1")
    assert hits and hits[0].session_label == "办公桌改造"


def test_archived_session_downweighted(root):
    make_session_db(root, [("s-arch", "归档", "archived"), ("s-live", "在用", "active")])
    memory_bus.remember_simple("decision", "同名方案内容", scope="session:s-arch", source="chat",
                               source_kind="chat", source_ref="tl:s-arch:1")
    memory_bus.remember_simple("decision", "同名方案内容", scope="session:s-live", source="chat",
                               source_kind="chat", source_ref="tl:s-live:1")
    idx = MemoryIndex(root)
    idx.sync()
    hits, diag = idx.search("方案", session_id=None, k=5,
                            include_scope=("session:s-arch", "session:s-live"))
    assert diag["archived_downweighted"] >= 1
    assert hits[0].session_id == "s-live"


def test_global_item_keeps_origin_session(root):
    payload = {"schema": "mem-v1", "kind": "preference", "content": "偏好深色",
               "content_hash": memory_bus.content_hash("偏好深色"), "scope": "global",
               "session_id": "s-origin", "source_kind": "chat", "source_ref": "tl:s-origin:1",
               "evidence_ids": [], "confidence": 0.6, "importance": 0.5, "valid_from": 1000.0,
               "supersedes": None, "supersede_intent": "supersede", "idem_key": "g1"}
    memory_bus.append_entry("memory.preference", payload, source="chat", root=root)
    idx = MemoryIndex(root)
    idx.sync()
    hits, _ = idx.search("偏好", session_id=None)
    assert hits and hits[0].session_id == "s-origin"


# --------------------------------------------------------------------------- #
# S3.5.3 fetch_context / record_access
# --------------------------------------------------------------------------- #
def test_fetch_context_returns_original_message(root):
    make_state_db(root, [(1, "s-1", "user", "第一条"), (2, "s-1", "user", "第二条原文"),
                         (3, "s-1", "user", "第三条")])
    idx = MemoryIndex(root)
    hit = _hit("m-x", "s-1", "第二条原文", "tl:s-1:2")
    ctx = idx.fetch_context(hit)
    assert ctx is not None and "第二条原文" in ctx["text"]


def test_fetch_context_rejects_cross_session(root):
    make_state_db(root, [(2, "s-2", "user", "别的会话")])
    idx = MemoryIndex(root)
    hit = _hit("m-x", "s-1", "别的会话", "tl:s-2:2")
    assert idx.fetch_context(hit) is None


def test_record_access_idempotent_per_day(root):
    make_session_db(root, [("s-a", "A", "active")])
    entry = memory_bus.remember_simple("decision", "访问计数方案", scope="session:s-a",
                                       source="chat", source_kind="chat", source_ref="tl:s-a:1")
    idx = MemoryIndex(root)
    idx.sync()
    hit = _hit(item_id(entry), "s-a", "访问计数方案", "tl:s-a:1")
    idx.record_access([hit], session_id="s-a")
    idx.record_access([hit], session_id="s-a")
    db = sqlite3.connect(str(root / "mind.db"))
    try:
        n = db.execute("SELECT count(*) FROM entries WHERE category='memory.access'").fetchone()[0]
    finally:
        db.close()
    assert n == 1
    assert idx.item(item_id(entry))["access_count"] == 1


def test_record_access_counts_distinct_sessions(root):
    make_session_db(root, [("s-origin", "来源", "active"), ("s-a", "A", "active"),
                           ("s-b", "B", "active")])
    entry = memory_bus.remember_simple("decision", "跨会话方案", scope="session:s-origin",
                                       source="chat", source_kind="chat", source_ref="tl:s-origin:1")
    idx = MemoryIndex(root)
    idx.sync()
    hit = _hit(item_id(entry), "s-origin", "跨会话方案", "tl:s-origin:1")
    idx.record_access([hit], session_id="s-a")
    idx.record_access([hit], session_id="s-b")
    row = idx.item(item_id(entry))
    assert row["access_count"] == 2
    assert len(json.loads(row["access_sessions"])) == 2


# --------------------------------------------------------------------------- #
# S3.5.4 vector channel
# --------------------------------------------------------------------------- #
def test_prefetch_query_mismatch_ignored(root):
    entry = memory_bus.remember_simple("fact", "向量候选", scope="global", source="chat",
                                       source_kind="chat", source_ref="tl:s-1:1")
    idx = MemoryIndex(root)
    idx.sync()
    prefetch = {"query_sha256": "deadbeefdeadbeef", "ids": [item_id(entry)], "kind": "mind"}
    hits, diag = idx.search("向量", session_id=None, prefetch=prefetch, k=5)
    assert diag["channels"]["semantic"] == 0


def test_prefetch_ids_rank_used(root):
    ids = []
    for i in range(3):
        e = memory_bus.remember_simple("fact", f"条目{i}", scope="global", source="chat",
                                       source_kind="chat", source_ref=f"tl:s-1:{i}")
        ids.append(item_id(e))
    idx = MemoryIndex(root)
    idx.sync()
    query = "zzz"
    prefetch = {"query_sha256": hashlib.sha256(query.encode()).hexdigest()[:16],
                "ids": ids, "kind": "mind"}
    hits, diag = idx.search(query, session_id=None, prefetch=prefetch, k=5)
    assert diag["channels"]["semantic"] == 3
    assert [h.item_id for h in hits] == ids


def test_no_prefetch_no_file_read(root, tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_SHADOW_DIR", str(tmp_path / "absent"))
    memory_bus.remember_simple("fact", "普通内容", scope="global", source="chat",
                               source_kind="chat", source_ref="tl:s-1:1")
    idx = MemoryIndex(root)
    idx.sync()
    hits, diag = idx.search("内容", session_id=None, k=3, prefetch=None)
    assert diag["channels"]["semantic"] == 0
    assert not (tmp_path / "absent").exists()
