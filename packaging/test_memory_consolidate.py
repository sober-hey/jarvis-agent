"""Tests for background consolidation and KG category mapping (P3 F3.4)."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

import pytest

import kg_projector
import knowledge_base
import light_judge
import memory_bus
import memory_distiller
import memory_index
from memory_index import MemoryIndex


@pytest.fixture()
def root(tmp_path, monkeypatch):
    base = tmp_path / "data"
    base.mkdir(mode=0o700)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(base))
    return base


def _distiller(root: Path):
    md = memory_distiller.MemoryDistiller.__new__(memory_distiller.MemoryDistiller)
    md.root = root
    md.db_path = root / "mind.db"
    md.log_path = root / "distillation_log.json"
    return md


def _write_state(root: Path, state: dict):
    (root / "distillation_log.json").write_text(json.dumps(state), encoding="utf-8")


def _active_count(root: Path) -> int:
    db = memory_index.open_index(root)
    try:
        return db.execute("SELECT count(*) FROM memory_items WHERE status='active'").fetchone()[0]
    finally:
        db.close()


# --------------------------------------------------------------------------- #
# S3.4.1 trigger threshold
# --------------------------------------------------------------------------- #
def test_trigger_legacy_when_off(root, monkeypatch):
    monkeypatch.setenv("JARVIS_MEMORY_BUS_MODE", "off")
    for i in range(51):
        memory_bus.append_entry("thought", {"phase": "thought", "i": i}, source="daemon", root=root)
    assert _distiller(root).get_trigger_check() is True


def test_trigger_legacy_below_threshold(root, monkeypatch):
    monkeypatch.setenv("JARVIS_MEMORY_BUS_MODE", "off")
    for i in range(50):
        memory_bus.append_entry("thought", {"phase": "thought", "i": i}, source="daemon", root=root)
    assert _distiller(root).get_trigger_check() is False


def test_trigger_interval_when_on(root, monkeypatch):
    monkeypatch.setenv("JARVIS_MEMORY_BUS_MODE", "on")
    memory_bus.remember_simple("decision", "新记忆", scope="global", source="chat",
                               source_kind="chat", source_ref="tl:s-1:1")
    md = _distiller(root)
    _write_state(root, {"last_entry_seq": 0, "last_distilled_at": time.time() - 300})
    assert md.get_trigger_check() is False
    _write_state(root, {"last_entry_seq": 0, "last_distilled_at": time.time() - 660})
    assert md.get_trigger_check() is True


def test_trigger_on_no_new_entries(root, monkeypatch):
    monkeypatch.setenv("JARVIS_MEMORY_BUS_MODE", "on")
    memory_bus.remember_simple("decision", "新记忆", scope="global", source="chat",
                               source_kind="chat", source_ref="tl:s-1:1")
    md = _distiller(root)
    _write_state(root, {"last_entry_seq": 999, "last_distilled_at": time.time() - 3600})
    assert md.get_trigger_check() is False


# --------------------------------------------------------------------------- #
# S3.4.2 consolidate
# --------------------------------------------------------------------------- #
def test_dedup_same_hash_keeps_one(root, monkeypatch):
    monkeypatch.setattr(light_judge, "judge", lambda *a, **k: None)
    for i in range(5):
        memory_bus.remember_simple("decision", "完全相同的内容", scope="global", source="chat",
                                   source_kind="chat", source_ref=f"tl:s-1:{i}",
                                   idem_key=f"dup-{i}")
    idx = MemoryIndex(root)
    idx.sync()
    stats = idx.consolidate()
    assert stats["deduped"] == 4
    assert _active_count(root) == 1


def test_supersede_writes_new_item_and_projects_status(root, monkeypatch):
    a = memory_bus.remember_simple("decision", "使用方案甲", scope="global", source="chat",
                                   source_kind="chat", source_ref="tl:s-1:1")
    b = memory_bus.remember_simple("decision", "使用方案乙", scope="global", source="chat",
                                   source_kind="chat", source_ref="tl:s-1:2")
    idx = MemoryIndex(root)
    idx.sync()
    monkeypatch.setattr(light_judge, "judge", lambda *a, **k: {"decision": "SUPERSEDE"})
    idx.consolidate()
    aid = "m-" + a["id"][:12]
    old = idx.item(aid)
    assert old["status"] == "superseded"
    db = memory_index.open_index(root)
    try:
        row = db.execute(
            "SELECT item_id FROM memory_items WHERE status='active' AND content='使用方案乙' AND supersedes=?",
            (aid,)).fetchone()
    finally:
        db.close()
    assert row is not None


def test_noop_leaves_both(root, monkeypatch):
    memory_bus.remember_simple("decision", "使用方案甲", scope="global", source="chat",
                               source_kind="chat", source_ref="tl:s-1:1")
    memory_bus.remember_simple("decision", "使用方案乙", scope="global", source="chat",
                               source_kind="chat", source_ref="tl:s-1:2")
    idx = MemoryIndex(root)
    idx.sync()
    monkeypatch.setattr(light_judge, "judge", lambda *a, **k: {"decision": "NOOP"})
    idx.consolidate()
    assert _active_count(root) == 2


def test_judge_none_makes_no_change(root, monkeypatch):
    memory_bus.remember_simple("decision", "使用方案甲", scope="global", source="chat",
                               source_kind="chat", source_ref="tl:s-1:1")
    memory_bus.remember_simple("decision", "使用方案乙", scope="global", source="chat",
                               source_kind="chat", source_ref="tl:s-1:2")
    idx = MemoryIndex(root)
    idx.sync()
    before = _active_count(root)
    monkeypatch.setattr(light_judge, "judge", lambda *a, **k: None)
    idx.consolidate()
    assert _active_count(root) == before


def test_update_falls_back_when_guard_fails(root, monkeypatch):
    a = memory_bus.remember_simple("decision", "使用方案甲", scope="global", source="chat",
                                   source_kind="chat", source_ref="tl:s-1:1")
    memory_bus.remember_simple("decision", "使用方案乙", scope="global", source="chat",
                               source_kind="chat", source_ref="tl:s-1:2")
    idx = MemoryIndex(root)
    idx.sync()
    monkeypatch.setattr(light_judge, "judge", lambda *a, **k: {"decision": "UPDATE"})
    idx.consolidate()
    aid = "m-" + a["id"][:12]
    assert idx.item(aid)["status"] == "superseded"
    db = memory_index.open_index(root)
    try:
        row = db.execute("SELECT content FROM memory_items WHERE supersedes=? AND status='active'",
                         (aid,)).fetchone()
    finally:
        db.close()
    assert row is not None and row["content"] == "使用方案乙"


# --------------------------------------------------------------------------- #
# S3.4.3 KG mapping
# --------------------------------------------------------------------------- #
def test_new_categories_are_mapped_or_skipped():
    categories = [f"memory.{k}" for k in memory_bus.KINDS]
    categories += [f"knowledge.{p}" for p in knowledge_base.PARENT_CATEGORIES]
    categories += ["memory.pending", "memory.access", "memory.promotion",
                   "knowledge.verify", "knowledge.deprecate", "knowledge.reuse"]
    for cat in categories:
        assert cat in kg_projector.CATEGORY_MAP or cat in kg_projector.SKIP_CATEGORIES, cat


def test_kg_projector_reports_no_unmapped():
    """要么有映射、要么登记成 skip；两者都没有才会被报 unmapped。

    已申报的语义变化（A-R2-3.3）：memory.* / knowledge.* 共 14 类不再产出图谱节点，
    改登记进 SKIP_CATEGORIES（KG_CATEGORIES 不含它们对应的类别，不往那里加新值）。
    """
    assert "memory.decision" in kg_projector.SKIP_CATEGORIES
    assert "knowledge.技术研究" in kg_projector.SKIP_CATEGORIES
    assert not {"memory.decision", "knowledge.技术研究"} & set(kg_projector.CATEGORY_MAP)
    sample = set(kg_projector.CATEGORY_MAP) | set(kg_projector.SKIP_CATEGORIES)
    for cat in ("memory.risk", "memory.preference", "knowledge.流程方法", "memory.promotion"):
        assert cat in sample
