"""Tests for the memory bus write entry, scope rules and rule extractor (P3).

Covers S3.1.2 (remember/idempotency/hot-path), S3.2.2 (scope), S3.3.2 (extract_rules),
S3.3.4 (code direct-write point).
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

import pytest

import memory_bus
import memory_index
from memory_bus import Draft


@pytest.fixture()
def root(tmp_path, monkeypatch):
    base = tmp_path / "data"
    base.mkdir(mode=0o700)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(base))
    return base


def _rows(root, category=None):
    db = sqlite3.connect(str(root / "mind.db"))
    db.row_factory = sqlite3.Row
    try:
        if category:
            return [dict(r) for r in db.execute("SELECT * FROM entries WHERE category=?", (category,))]
        return [dict(r) for r in db.execute("SELECT * FROM entries")]
    finally:
        db.close()


# --------------------------------------------------------------------------- #
# S3.1.2
# --------------------------------------------------------------------------- #
def test_remember_appends_readable_entry(root):
    row = memory_bus.remember_simple("decision", "这个方案定了，用 A", scope="global",
                                     source="chat", source_kind="chat", source_ref="tl:s-1:1")
    assert row is not None
    stored = _rows(root, "memory.decision")
    payload = json.loads(stored[-1]["payload"])
    assert payload["content"] == "这个方案定了，用 A"
    assert payload["schema"] == "mem-v1"


def test_remember_is_idempotent(root):
    kwargs = dict(scope="global", source="chat", source_kind="chat", source_ref="tl:s-1:1",
                  idem_key="fixed-key")
    memory_bus.remember_simple("decision", "同一决定", **kwargs)
    memory_bus.remember_simple("decision", "同一决定", **kwargs)
    assert len(_rows(root, "memory.decision")) == 1


def test_invalid_scope_rejected(root):
    row = memory_bus.remember_simple("fact", "x", scope="bogus", source="chat",
                                     source_kind="chat", source_ref="r")
    assert row is None
    assert not (root / "mind.db").exists()


def test_empty_source_ref_rejected(root):
    row = memory_bus.remember_simple("fact", "x", scope="global", source="chat",
                                     source_kind="chat", source_ref="")
    assert row is None


def test_hot_path_does_not_block_when_db_locked(root):
    # ensure schema exists first
    memory_bus.remember_simple("fact", "warm", scope="global", source="chat",
                               source_kind="chat", source_ref="r0")
    holder = sqlite3.connect(str(root / "mind.db"), isolation_level=None)
    try:
        holder.execute("BEGIN IMMEDIATE")
        t0 = time.monotonic()
        result = memory_bus.remember_simple("fact", "blocked", scope="global", source="chat",
                                            source_kind="chat", source_ref="r1", deadline_ms=100)
        elapsed = time.monotonic() - t0
        assert result is None
        assert elapsed < 0.3
    finally:
        holder.execute("ROLLBACK")
        holder.close()


def test_append_only_triggers_intact(root):
    memory_bus.remember_simple("fact", "不可改", scope="global", source="chat",
                               source_kind="chat", source_ref="r")
    db = sqlite3.connect(str(root / "mind.db"))
    try:
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE entries SET category='x'")
        db.rollback()
    finally:
        db.close()


def test_remember_knowledge_category(root):
    memory_bus.remember_knowledge(category="工程经验与踩坑", title="t", body="b",
                                  evidence=["e"], root=root)
    cats = [r["category"] for r in _rows(root)]
    assert "knowledge.工程经验与踩坑" in cats


# --------------------------------------------------------------------------- #
# S3.2.2 default scope / downgrade / item
# --------------------------------------------------------------------------- #
def test_default_scope_by_kind():
    for kind in ("requirement", "preference", "commitment", "risk", "direction_change",
                 "cross_session"):
        assert memory_bus.default_scope(kind, "s-1") == "global"
    for kind in ("fact", "decision", "state_change"):
        assert memory_bus.default_scope(kind, "s-1") == "session:s-1"
    assert memory_bus.default_scope("fact", None) == "session:s-unassigned"


def test_item_scope_unknown_rejected(root):
    row = memory_bus.remember_simple("fact", "x", scope="item:m-deadbeef", source="chat",
                                     source_kind="chat", source_ref="r")
    assert row is None


def test_session_scope_downgraded_when_unknown(root):
    row = memory_bus.remember_simple("decision", "降级内容", scope="session:s-nope",
                                     source="chat", source_kind="chat", source_ref="r")
    assert row is not None
    payload = row["payload"]
    assert payload["scope"] == "session:s-unassigned"
    assert payload["scope_downgraded"] is True


# --------------------------------------------------------------------------- #
# S3.3.2 rule extractor
# --------------------------------------------------------------------------- #
def test_extract_decision_keeps_verbatim():
    drafts = memory_bus.extract_rules("这个方案定了，用 A", session_id="s-1", source_ref="r")
    assert len(drafts) == 1 and drafts[0].kind == "decision"
    assert "这个方案定了，用 A" in drafts[0].content


def test_question_not_extracted_as_decision():
    assert memory_bus.extract_rules("这个方案定了吗？", session_id="s-1") == []


def test_rule_kinds_covered():
    samples = {
        "这个方案定了": "decision",
        "记住以后都这样": "requirement",
        "我保证按时交付": "commitment",
        "风险是进度会拖": "risk",
        "改成用 B 方案": "direction_change",
        "已经完成部署": "state_change",
    }
    for text, expected in samples.items():
        drafts = memory_bus.extract_rules(text, session_id="s-1")
        assert drafts and any(d.kind == expected for d in drafts), (text, drafts)


def test_dedup_same_sentence_one_item():
    drafts = memory_bus.extract_rules("这个方案定了以后都按这个来", session_id="s-1")
    assert len(drafts) == 1 and drafts[0].kind == "decision"


def test_max_items_cap():
    text = "。".join(f"记住第{i}条要求" for i in range(50)) + "。"
    drafts = memory_bus.extract_rules(text, session_id="s-1", max_items=8)
    assert len(drafts) == 8


# --------------------------------------------------------------------------- #
# S3.3.4 note_state_change
# --------------------------------------------------------------------------- #
def test_note_state_change_idempotent(root):
    memory_index.note_state_change(root=root, kind="state_change", content="任务完成",
                                   scope="global", source="code", source_ref="task:t1")
    memory_index.note_state_change(root=root, kind="state_change", content="任务完成",
                                   scope="global", source="code", source_ref="task:t1")
    assert len(_rows(root, "memory.state_change")) == 1


def test_note_state_change_swallows_failure(root):
    memory_bus.remember_simple("fact", "warm", scope="global", source="chat",
                               source_kind="chat", source_ref="r0")
    os.chmod(root / "mind.db", 0o400)
    try:
        result = memory_index.note_state_change(root=root, kind="state_change",
                                                content="只读写入", scope="global",
                                                source="code", source_ref="task:t2")
    finally:
        os.chmod(root / "mind.db", 0o600)
    assert result is None
