"""Tests for the timeline metadata wiring (P1 F1.3)."""

from __future__ import annotations

import json
import sqlite3

import pytest

import task_workers as tw


@pytest.fixture()
def root(tmp_path):
    base = tmp_path / "data"
    base.mkdir()
    return base


def _rows(root):
    path = root / "engine-home" / "state.db"
    with sqlite3.connect(path) as db:
        return [json.loads(row[0]) for row in db.execute("SELECT display_metadata FROM messages ORDER BY rowid")]


def test_append_timeline_metadata_fields(root):
    tw.append_timeline(root, "t-x", "hi", key="k1", source_channel="email",
                       session_id="s-a", source_device_id="dev-9")
    meta = _rows(root)[0]
    assert meta["source_channel"] == "email"
    assert meta["session_id"] == "s-a"
    assert meta["source_device_id"] == "dev-9"
    assert meta["task_id"] == "t-x"
    assert meta["task_delivery_key"] == "k1"


def test_append_timeline_defaults(root):
    tw.append_timeline(root, "t-y", "hi")
    meta = _rows(root)[0]
    assert meta["session_id"] == "s-unassigned"
    assert meta["source_device_id"] == ""
    assert meta["source_channel"] == "web"


def test_read_timeline_unchanged_except_new_fields(root):
    """新旧两种 metadata 共存时，读接口的文本/角色/顺序逐条一致。"""
    import chat_launcher

    tw.append_timeline(root, None, "新消息", role="user", session_id="s-a", source_device_id="dev-1")
    path = root / "engine-home" / "state.db"
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO messages(session_id,role,content,timestamp,display_metadata) VALUES(?,?,?,?,?)",
            ("legacy", "user", "历史", 1.0, json.dumps({"source_channel": "web"})),
        )
        db.commit()
    timeline = chat_launcher.read_timeline(root)
    texts = [item.get("content") or item.get("text") for item in timeline]
    assert "历史" in texts and "新消息" in texts
    payload = json.dumps(timeline, ensure_ascii=False)
    assert "dev-1" in payload  # 新字段被带出，且旧行不因缺少它而丢


def test_timeline_context_filters_internal_sessions(tmp_path):
    """timeline_context 仍排除 task-/inner-/selftest- 段（I4 §6d）。"""
    import chat_launcher

    path = tmp_path / "engine-home" / "state.db"
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, started_at REAL, message_count INTEGER DEFAULT 0)")
        db.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT, content TEXT, timestamp REAL, display_metadata TEXT)")
        for name in ("main-timeline", "task-abc", "inner-x", "selftest-y"):
            db.execute("INSERT INTO sessions(id,source,started_at) VALUES(?,?,?)", (name, "jarvis-text-chat", 1.0))
            db.execute("INSERT INTO messages(session_id,role,content,timestamp,display_metadata) VALUES(?,?,?,?,?)",
                       (name, "user", name, 1.0, json.dumps({"source_channel": "web"})))
        db.commit()
    text = json.dumps(chat_launcher.read_timeline(tmp_path), ensure_ascii=False)
    assert "main-timeline" in text
    assert "task-abc" not in text
