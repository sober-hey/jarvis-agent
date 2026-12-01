"""internal_bus：只追加、topic 校验、body 截断、游标幂等。"""
from __future__ import annotations

import sqlite3

import pytest

import internal_bus


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_INTERNAL_BUS_DB", str(tmp_path / "bus.db"))
    return tmp_path


def test_publish_read_ack(root):
    mid = internal_bus.publish(root, topic="internal.task.done", sender="x",
                               kind="report", body={"a": 1})
    assert mid.startswith("m-") and len(mid) == 18
    msgs = internal_bus.read(root, consumer="c1")
    assert len(msgs) == 1
    assert msgs[0]["body"] == {"a": 1}
    internal_bus.ack(root, "c1", msgs[0]["rowid"])
    assert internal_bus.read(root, consumer="c1") == []


def test_unknown_topic_rejected(root):
    with pytest.raises(ValueError):
        internal_bus.publish(root, topic="internal.nope", sender="x", kind="note", body={})
    with pytest.raises(ValueError):
        internal_bus.publish(root, topic="internal.task.done", sender="x", kind="nope", body={})


def test_body_truncation(root):
    big = "x" * (20 * 1024)
    internal_bus.publish(root, topic="internal.escalation", sender="x", kind="note", body=big)
    body = internal_bus.read(root, consumer="c")[0]["body"]
    assert body.get("truncated") is True
    assert "preview" in body


def test_append_only(root):
    internal_bus.publish(root, topic="internal.task.done", sender="x", kind="report", body={})
    conn = sqlite3.connect(internal_bus._db_path(root))
    try:
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute("UPDATE bus_messages SET sender='y'")
        conn.rollback()
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute("DELETE FROM bus_messages")
        conn.rollback()
    finally:
        conn.close()


def test_ack_cursor_monotonic_and_idempotent(root):
    for i in range(3):
        internal_bus.publish(root, topic="internal.task.done", sender="x", kind="report",
                             body={"i": i})
    first = internal_bus.read(root, consumer="c", limit=2)
    assert len(first) == 2
    internal_bus.ack(root, "c", first[-1]["rowid"])
    rest = internal_bus.read(root, consumer="c")
    assert len(rest) == 1
    internal_bus.ack(root, "c", rest[-1]["rowid"])
    # ack 不回退
    assert internal_bus.ack(root, "c", 0) >= rest[-1]["rowid"]
    assert internal_bus.read(root, consumer="c") == []


def test_self_evaluate():
    assert internal_bus.self_evaluate()["module"] == "internal_bus"
