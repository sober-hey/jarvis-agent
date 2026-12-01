"""Tests for the hot path (S3.3.1 register_turn) and product-fact projection (S3.1.3)."""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

import pytest

import memory_bus
import memory_index
from memory_bus import Draft
from memory_index import MemoryIndex


@pytest.fixture()
def root(tmp_path, monkeypatch):
    base = tmp_path / "data"
    base.mkdir(mode=0o700)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(base))
    monkeypatch.setenv("JARVIS_MEMORY_BUS_MODE", "on")
    return base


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


def _cats(root, category):
    db = sqlite3.connect(str(root / "mind.db"))
    try:
        return db.execute("SELECT count(*) FROM entries WHERE category=?", (category,)).fetchone()[0]
    finally:
        db.close()


# --------------------------------------------------------------------------- #
# S3.3.1 register_turn
# --------------------------------------------------------------------------- #
def test_register_turn_writes_rule_items(root):
    tg = memory_bus.register_turn(root=root, session_id="s-1", history_session="s-1", msg_id=7,
                                  user_text="这个方案定了，用 A。以后都按这个来", reply_text="好的")
    assert tg["items"] >= 2
    assert _cats(root, "memory.decision") >= 1
    assert _cats(root, "memory.requirement") >= 1


def test_register_turn_respects_budget(root, monkeypatch):
    drafts = [Draft(kind="decision", content=f"决定{i}", scope="session:s-1",
                    source_kind="chat", source_ref="tl:s-1:1") for i in range(200)]
    monkeypatch.setattr(memory_bus, "extract_rules", lambda *a, **k: drafts)
    tg = memory_bus.register_turn(root=root, session_id="s-1", history_session="s-1", msg_id=3,
                                  user_text="x", reply_text="y", deadline_ms=1)
    assert tg["budget_exceeded"] == 1
    assert tg["items"] < 200
    assert _cats(root, "memory.pending") == 1


def test_register_turn_swallows_errors(root, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(memory_bus, "remember", boom)
    tg = memory_bus.register_turn(root=root, session_id="s-1", history_session="s-1", msg_id=3,
                                  user_text="这个方案定了", reply_text="y")
    assert tg == {"items": 0, "pending": 0, "budget_exceeded": 0}


def test_source_ref_resolves_to_message(root):
    make_state_db(root, [(5, "s-1", "user", "这个方案定了，用 A")])
    ref = memory_bus.timeline_ref(root, "s-1")
    assert ref == "tl:s-1:5"
    db = sqlite3.connect(str(root / "engine-home" / "state.db"))
    try:
        role = db.execute("SELECT role FROM messages WHERE id=5").fetchone()[0]
    finally:
        db.close()
    assert role == "user"


def test_off_writes_nothing(root, monkeypatch):
    monkeypatch.setenv("JARVIS_MEMORY_BUS_MODE", "off")
    tg = memory_bus.register_turn(root=root, session_id="s-1", history_session="s-1", msg_id=1,
                                  user_text="这个方案定了，用 A", reply_text="y")
    assert tg["items"] == 0
    assert not (root / "mind.db").exists()


# --------------------------------------------------------------------------- #
# S3.1.3 product-fact projection
# --------------------------------------------------------------------------- #
def test_fact_projects_to_memory_db(root):
    entry = memory_bus.remember_simple("fact", "用户喜欢深色主题", scope="session:s-1",
                                       source="chat", source_kind="chat", source_ref="tl:s-1:1")
    memory_index.apply_product_facts(root, items=[memory_index.item_from_entry(entry)])
    db = sqlite3.connect(str(root / "memory.db"))
    try:
        row = db.execute("SELECT id,status FROM facts WHERE content='用户喜欢深色主题'").fetchone()
    finally:
        db.close()
    assert row is not None and row[1] == "active"
    assert row[0] == "m-" + entry["id"][:12]


def test_supersede_marks_corrected(root):
    a = memory_bus.remember_simple("fact", "事实甲", scope="session:s-1", source="chat",
                                   source_kind="chat", source_ref="tl:s-1:1")
    memory_index.apply_product_facts(root, items=[memory_index.item_from_entry(a)])
    aid = "m-" + a["id"][:12]
    b = memory_bus.remember_simple("fact", "事实乙", scope="session:s-1", source="chat",
                                   source_kind="chat", source_ref="tl:s-1:2", supersedes=aid)
    memory_index.apply_product_facts(root, items=[memory_index.item_from_entry(b)])
    db = sqlite3.connect(str(root / "memory.db"))
    try:
        old = db.execute("SELECT status FROM facts WHERE id=?", (aid,)).fetchone()
        new = db.execute("SELECT version,status FROM facts WHERE content='事实乙'").fetchone()
        fts = db.execute("SELECT count(*) FROM fact_search WHERE content='事实甲'").fetchone()[0]
    finally:
        db.close()
    assert old[0] == "corrected"
    assert new[0] == 2 and new[1] == "active"
    assert fts == 0


def test_memory_upkeep_off_mode_is_zero_behavior(tmp_path, monkeypatch):
    """off 档：tick 不调模型、不建目录（上线回归）。"""
    import light_judge
    import memory_index

    monkeypatch.setenv("JARVIS_MEMORY_BUS_MODE", "off")
    monkeypatch.setattr(light_judge, "judge", lambda *a, **k: (_ for _ in ()).throw(AssertionError("called")))
    memory_index.MemoryUpkeep(tmp_path, clock=lambda: 1e9).tick()
    assert not (tmp_path / "state").exists()
