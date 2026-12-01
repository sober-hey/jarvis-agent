"""D3: append_timeline must record the real origin channel, not hardcoded "web"."""

from __future__ import annotations

import json
import sqlite3

import pytest

import task_workers as tw


@pytest.fixture()
def env(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    return root


def _metadata(root, count=1):
    path = root / "engine-home" / "state.db"
    with sqlite3.connect(path) as db:
        rows = db.execute("SELECT display_metadata FROM messages ORDER BY rowid").fetchall()
    assert len(rows) == count
    return [json.loads(row[0]) for row in rows]


def test_source_channel_from_origin(env):
    tw.append_timeline(env, "t1", "hi", source_channel="email")
    assert _metadata(env)[0]["source_channel"] == "email"


def test_unknown_channel_falls_back_to_web(env):
    tw.append_timeline(env, "t1", "hi", source_channel="carrier-pigeon")
    assert _metadata(env)[0]["source_channel"] == "web"


def test_session_id_defaults_to_unassigned(env):
    """P1 起默认归属是 s-unassigned（已申报的语义变化：P0 默认 None）。"""
    tw.append_timeline(env, "t1", "hi")
    assert _metadata(env)[0]["session_id"] == "s-unassigned"
    assert _metadata(env)[0]["source_device_id"] == ""


def test_budget_notice_uses_origin_channel(env, monkeypatch):
    captured = {}

    def fake_append(root, tid, text, *, role="assistant", key=None, source_channel="web",
                    session_id="s-unassigned", source_device_id=""):
        captured["source_channel"] = source_channel

    monkeypatch.setattr(tw, "append_timeline", fake_append)
    task = type("T", (), {"task_id": "t1", "origin_channel": "web", "revision": 1})()
    monkeypatch.setattr(tw, "reserve_notice", lambda *a, **k: "k1")
    monkeypatch.setattr(tw, "finish_effect", lambda *a, **k: None)
    tw.budget_notice(object(), env, task, "2026-11-22")
    assert captured["source_channel"] == "web"
