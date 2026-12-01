"""Tests for item_ledger.migrate_legacy (P5 S5.1.2): counts, idempotency, terminal mapping, missing source."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import types
from pathlib import Path

import pytest

import goal_tracker
import think_plan
from item_ledger import ItemLedger, migrate_legacy


@pytest.fixture()
def data_root(monkeypatch):
    with tempfile.TemporaryDirectory(prefix="jarvis-acceptance-ts-") as temp:
        base = Path(temp).resolve()
        (base / "t").mkdir(mode=0o700)
        root = base / "t" / "acceptance-ts"
        root.mkdir(mode=0o700)
        monkeypatch.setenv("JARVIS_ACCEPTANCE_BASE", str(base))
        monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
        yield root


def _make_goals_db(root: Path, n: int = 3, completed_ids: tuple[int, ...] = ()) -> None:
    db = sqlite3.connect(root / "goals.db")
    db.execute(
        "CREATE TABLE goals (goal_id TEXT PRIMARY KEY, goal TEXT NOT NULL, "
        "progress REAL NOT NULL, completed INTEGER NOT NULL, success_criteria TEXT NOT NULL, "
        "notes TEXT NOT NULL, summary TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
    )
    for i in range(n):
        done = 1 if i in completed_ids else 0
        db.execute(
            "INSERT INTO goals VALUES(?,?,?,?,?,?,?,?,?)",
            (f"g{i}", f"目标{i}", 1.0 if done else 0.0, done,
             json.dumps([f"标准{i}"]), json.dumps([]), "", "2026-01-01T00:00:00+00:00",
             "2026-01-01T00:00:00+00:00"),
        )
    db.commit()
    db.close()


def _make_mind_db(root: Path, n: int = 4, done_ids: tuple[int, ...] = ()) -> None:
    db = sqlite3.connect(root / "mind.db")
    db.execute(
        "CREATE TABLE think_todo (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at REAL NOT NULL, "
        "due_at REAL NOT NULL, trigger_text TEXT NOT NULL, topic TEXT, "
        "state TEXT NOT NULL DEFAULT 'open', done_at REAL)"
    )
    for i in range(1, n + 1):
        state = "done" if i in done_ids else "open"
        db.execute(
            "INSERT INTO think_todo(created_at,due_at,trigger_text,topic,state) VALUES(?,?,?,?,?)",
            (1700000000.0 + i, 1700001000.0 + i, f"待办{i}", "topic", state),
        )
    db.commit()
    db.close()


def test_goals_and_todos_counts_match_before_after(data_root, monkeypatch):
    _make_goals_db(data_root, n=3, completed_ids=(0,))
    _make_mind_db(data_root, n=4, done_ids=(1,))
    ledger = ItemLedger(data_root)

    # off: legacy read branches return None (fall back to old paths)
    monkeypatch.setenv("JARVIS_ITEMS_MODE", "off")
    assert goal_tracker.GoalTracker._active_goals_from_items(types.SimpleNamespace(data_root=data_root)) is None
    assert think_plan._due_todos_from_items(types.SimpleNamespace(path=data_root / "mind.db"), 9e18, 16) is None

    result = migrate_legacy(ledger, data_root)
    assert result["goals_total"] == 3 and result["goals_migrated"] == 3
    assert result["todos_total"] == 4 and result["todos_migrated"] == 4
    assert ledger.read("SELECT count(*) AS n FROM items WHERE source_ref LIKE 'goal:%'")[0]["n"] == 3
    assert ledger.read("SELECT count(*) AS n FROM items WHERE source_ref LIKE 'think_todo:%'")[0]["n"] == 4

    # on: the "read new ledger" branches now reflect migrated rows
    monkeypatch.setenv("JARVIS_ITEMS_MODE", "on")
    goals_view = goal_tracker.GoalTracker._active_goals_from_items(types.SimpleNamespace(data_root=data_root))
    assert goals_view is not None and len(goals_view) == 2  # one goal completed -> excluded from active view
    todos_view = think_plan._due_todos_from_items(types.SimpleNamespace(path=data_root / "mind.db"), 9e18, 16)
    assert todos_view is not None and len(todos_view) == 3  # one todo done -> excluded


def test_migrate_idempotent(data_root):
    _make_goals_db(data_root, n=2)
    _make_mind_db(data_root, n=3)
    ledger = ItemLedger(data_root)
    migrate_legacy(ledger, data_root)
    before = ledger.read("SELECT count(*) AS n FROM items")[0]["n"]
    migrate_legacy(ledger, data_root)
    after = ledger.read("SELECT count(*) AS n FROM items")[0]["n"]
    assert before == after == 5


def test_completed_goal_and_done_todo_become_done(data_root):
    _make_goals_db(data_root, n=2, completed_ids=(0,))
    _make_mind_db(data_root, n=3, done_ids=(2,))
    ledger = ItemLedger(data_root)
    migrate_legacy(ledger, data_root)
    done_goal = ledger.read("SELECT status FROM items WHERE source_ref='goal:g0'")[0]["status"]
    open_goal = ledger.read("SELECT status FROM items WHERE source_ref='goal:g1'")[0]["status"]
    done_todo = ledger.read("SELECT status FROM items WHERE source_ref='think_todo:2'")[0]["status"]
    assert done_goal == "done"
    assert open_goal == "active"
    assert done_todo == "done"


def test_migrate_missing_source_is_nonfatal(data_root):
    ledger = ItemLedger(data_root)
    result = migrate_legacy(ledger, data_root)  # neither goals.db nor mind.db exists
    assert result["goals_migrated"] == 0
    assert result["todos_migrated"] == 0
    assert ledger.read("SELECT count(*) AS n FROM items")[0]["n"] == 0
