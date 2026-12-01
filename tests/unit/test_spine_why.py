"""`why` joins a spine run with its execution ledger."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from spine_why import WhyError, collect, format_text

from jarvis.spine import Rule, RuleSet, Store, decide

NOW = "2026-11-14T15:40:00+08:00"


def make_run(tmp_path: Path) -> tuple[Store, int]:
    store = Store(tmp_path / "spine.db")
    rule = Rule(
        name="watch",
        when_source="github",
        when_types=("repo.*",),
        backend="task",
        to="worker",
        cwd="/tmp",
        access="read",
        prompt="检查",
    )
    facts, value = decide(
        store.view,
        {
            "type": "event",
            "event": {"source": "github", "key": "k", "type": "repo.updated", "subject": "a/b"},
        },
        NOW,
        RuleSet(version=1, rules=(rule,)),
    )
    store.commit(lambda _view: facts, at=NOW)
    run_id = int(value["runs"][0])
    facts, _ = decide(
        store.view,
        {"type": "attach", "run": run_id, "backend_ref": "t-0123456789ab"},
        NOW,
        RuleSet(version=1, rules=(rule,)),
    )
    store.commit(lambda _view: facts, at=NOW)
    return store, run_id


def test_collect_and_format(tmp_path: Path) -> None:
    store, run_id = make_run(tmp_path)
    try:
        ledger = SimpleNamespace(
            get=lambda task_id: SimpleNamespace(
                state="waiting_sir",
                revision=2,
                error="waiting_input",
                agent_session="session-1",
                waiting_kind="question",
                task_id=task_id,
            )
        )
        data = collect(store, run_id, task_ledger=ledger)
        assert data["run"]["id"] == run_id
        assert data["events"][0]["subject"] == "a/b"
        assert data["backend"]["task_id"] == "t-0123456789ab"
        text = format_text(data)
        assert f"第 {run_id} 轮" in text
        assert "t-0123456789ab" in text
    finally:
        store.close()


def test_missing_run_is_an_error(tmp_path: Path) -> None:
    store = Store(tmp_path / "spine.db")
    try:
        with pytest.raises(WhyError):
            collect(store, 999)
    finally:
        store.close()
