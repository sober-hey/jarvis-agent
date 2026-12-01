"""Tests for knowledge_base (P3 F3.7)."""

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
from memory_index import MemoryIndex


@pytest.fixture()
def root(tmp_path, monkeypatch):
    base = tmp_path / "data"
    base.mkdir(mode=0o700)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(base))
    return base


def kb_rows(root):
    db = memory_index.open_index(root)
    db.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in db.execute("SELECT * FROM knowledge_items")]
    finally:
        db.close()


# --------------------------------------------------------------------------- #
# S3.7.1 propose / categories
# --------------------------------------------------------------------------- #
def test_propose_requires_source(root):
    knowledge_base.ensure_categories(root)
    row = knowledge_base.propose(title="无来源", body="正文", category="流程方法", root=root)
    assert row is None


def test_propose_unknown_category_rejected(root):
    knowledge_base.ensure_categories(root)
    row = knowledge_base.propose(title="标题", body="正文", category="不存在的类",
                                 evidence=["e"], root=root)
    assert row is None


def test_propose_creates_draft_row(root):
    knowledge_base.ensure_categories(root)
    knowledge_base.propose(title="工程结论", body="正文内容", category="工程经验与踩坑",
                           subcategory="数据库", evidence=["e1"], root=root)
    rows = kb_rows(root)
    assert len(rows) == 1 and rows[0]["status"] == "draft"


def test_categories_seeded(root):
    knowledge_base.ensure_categories(root)
    db = memory_index.open_index(root)
    try:
        n = db.execute("SELECT count(*) FROM knowledge_categories").fetchone()[0]
    finally:
        db.close()
    expected = sum(1 + len(children) for _, children in knowledge_base.CATEGORIES)
    assert n == expected


# --------------------------------------------------------------------------- #
# S3.7.2 verify / deprecate
# --------------------------------------------------------------------------- #
def _propose(root, source_session="s-origin"):
    knowledge_base.ensure_categories(root)
    knowledge_base.propose(title="可验证结论", body="正文", category="流程方法",
                           evidence=["e"], source_session_id=source_session, root=root)
    return kb_rows(root)[0]["kb_id"]


def test_verify_requires_evidence(root):
    kbid = _propose(root)
    assert knowledge_base.verify(kbid, kind="test_log", evidence=[], verified_by="v", root=root) is None


def test_verify_promotes_to_verified(root):
    kbid = _propose(root)
    knowledge_base.verify(kbid, kind="test_log", evidence=["e1"], verified_by="v", root=root)
    row = [r for r in kb_rows(root) if r["kb_id"] == kbid][0]
    assert row["status"] == "verified"
    assert row["verified_at"] is not None


def test_independent_review_must_differ(root):
    kbid = _propose(root, source_session="s-origin")
    assert knowledge_base.verify(kbid, kind="independent_model_review", evidence=["e"],
                                 verified_by="s-origin", root=root) is None


def test_deprecate_keeps_body(root):
    kbid = _propose(root)
    before = [r for r in kb_rows(root) if r["kb_id"] == kbid][0]["body"]
    knowledge_base.deprecate(kbid, reason="过时", root=root)
    row = [r for r in kb_rows(root) if r["kb_id"] == kbid][0]
    assert row["status"] == "deprecated"
    assert row["body"] == before


# --------------------------------------------------------------------------- #
# S3.7.3 reuse
# --------------------------------------------------------------------------- #
def test_reuse_increments_and_records_user(root):
    kbid = _propose(root)
    knowledge_base.record_reuse(kbid, session_id="s-a", root=root)
    knowledge_base.record_reuse(kbid, session_id="s-b", root=root)
    row = [r for r in kb_rows(root) if r["kb_id"] == kbid][0]
    assert row["reuse_count"] == 2
    assert len(json.loads(row["reused_by"])) == 2


def test_reuse_keeps_source_session(root):
    kbid = _propose(root, source_session="s-origin")
    knowledge_base.record_reuse(kbid, session_id="s-a", root=root)
    row = [r for r in kb_rows(root) if r["kb_id"] == kbid][0]
    assert row["source_session_id"] == "s-origin"


def test_verified_excluded_after_deprecate(root):
    kbid = _propose(root)
    knowledge_base.verify(kbid, kind="test_log", evidence=["e1"], verified_by="v", root=root)
    idx = MemoryIndex(root)
    hits, _ = idx.search("可验证结论", session_id=None, k=5)
    assert any(h.content == "可验证结论" for h in hits)
    knowledge_base.deprecate(kbid, reason="作废", root=root)
    hits2, _ = idx.search("可验证结论", session_id=None, k=5)
    assert not any(h.content == "可验证结论" for h in hits2)


# --------------------------------------------------------------------------- #
# S3.7.4 migration
# --------------------------------------------------------------------------- #
def make_reflection_db(root: Path, n: int = 5):
    db = sqlite3.connect(str(root / "reflection.db"))
    db.execute("CREATE TABLE IF NOT EXISTS lessons(lesson_key TEXT PRIMARY KEY, trigger TEXT,"
               " action TEXT, self_knowledge TEXT, count INTEGER, sources TEXT, updated_at TEXT)")
    for i in range(n):
        db.execute("INSERT INTO lessons VALUES(?,?,?,?,?,?,?)",
                   (f"k{i}", f"sqlite 锁经验{i}", f"动作{i}", f"认知{i}", 1,
                    json.dumps([{"day": "2026-11-01", "evidence_ids": [f"e{i}"]}]),
                    "2026-11-01T00:00:00+00:00"))
    db.commit()
    db.close()


def test_import_lessons_all_have_source(root):
    make_reflection_db(root, 5)
    result = knowledge_base.import_lessons(root=root)
    assert result["proposed"] == 5
    rows = kb_rows(root)
    assert len(rows) == 5
    assert all(r["source_uri"] for r in rows)
    assert all(r["status"] == "draft" for r in rows)


def test_import_lessons_idempotent(root):
    make_reflection_db(root, 5)
    knowledge_base.import_lessons(root=root)
    first = len(kb_rows(root))
    knowledge_base.import_lessons(root=root)
    assert len(kb_rows(root)) == first


def test_import_lessons_readonly_source(root):
    make_reflection_db(root, 3)
    before = hashlib.sha256((root / "reflection.db").read_bytes()).hexdigest()
    knowledge_base.import_lessons(root=root)
    after = hashlib.sha256((root / "reflection.db").read_bytes()).hexdigest()
    assert before == after


def test_import_research_filters_window(root):
    now = time.time()
    memory_bus.append_entry("evolution_research_session", {
        "topics": ["近期研究"], "summary": "近摘要", "created_at": now - 5 * 86400,
    }, source="daemon", root=root)
    memory_bus.append_entry("evolution_research_session", {
        "topics": ["远期研究"], "summary": "远摘要", "created_at": now - 400 * 86400,
    }, source="daemon", root=root)
    result = knowledge_base.import_research(root=root, since_days=30)
    assert result["proposed"] == 1
    rows = kb_rows(root)
    assert len(rows) == 1
    assert rows[0]["title"] == "近期研究"
