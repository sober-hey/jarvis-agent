"""Card parsing/answering and TaskLedger input-pause behaviour."""

from __future__ import annotations

from pathlib import Path

import pytest
from spine_cards import CardError, CardService, OpenCard, answer_task, parse_ask
from task_ledger import InvalidTransition, TaskLedger

from jarvis.spine import Conflict, Rule, RuleSet, Store, decide

NOW = "2026-11-14T13:30:00+08:00"
ASK = """
结论：需要你选一个方向。

```jarvis-ask
{"title":"选方向","text":"接下来做 A 还是 B？","options":["A","B"],"recommend":0,"about":"A 快，B 稳"}
```
"""


def test_parse_ask_accepts_a_fenced_block() -> None:
    parsed = parse_ask(ASK)
    assert parsed is not None
    assert parsed["title"] == "选方向"
    assert parsed["options"] == ["A", "B"]
    assert parsed["recommend"] == 0


def test_parse_ask_rejects_bad_json() -> None:
    with pytest.raises(CardError):
        parse_ask("```jarvis-ask\n{nope}\n```")


def _store_with_run(tmp_path: Path) -> tuple[Store, int]:
    store = Store(tmp_path / "spine.db")
    rule = Rule(
        name="watch",
        when_source="github",
        when_types=("repo.*",),
        backend="task",
        to="worker",
        cwd="/tmp/work",
        access="read",
        prompt="检查",
    )
    facts, value = decide(
        store.view,
        {"type": "event", "event": {"source": "github", "key": "k1", "type": "repo.updated"}},
        NOW,
        RuleSet(version=1, rules=(rule,)),
    )
    store.commit(lambda _view: facts, at=NOW)
    return store, int(value["runs"][0])


def test_card_open_answer_and_single_answer(tmp_path: Path) -> None:
    store, run_id = _store_with_run(tmp_path)
    try:
        cards = CardService(store)
        card = cards.open_for_run(run_id, parse_ask(ASK) or {}, now=NOW)
        assert card["state"] == "open"
        assert [item.id for item in cards.open_cards()] == [card["id"]]

        answer = cards.answer(card["id"], "A", by="sir", now=NOW)
        assert answer["runs"]
        new_run = store.view.get("runs", answer["runs"][0])
        assert new_run is not None and new_run["state"] == "queued"
        assert new_run["answer_to"] == card["id"]
        with pytest.raises(Conflict):
            cards.answer(card["id"], "B", by="sir", now=NOW)
    finally:
        store.close()


def test_answer_task_uses_backend_ref() -> None:
    class Ledger:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str]] = []

        def release_waiting_input(self, task_id: str, answer: str) -> int:
            self.calls.append((task_id, answer))
            return 2

    ledger = Ledger()
    card = OpenCard(
        id=1, run_id=2, backend_ref="t-0123456789ab", title="q", text="", options=(), state="open"
    )
    assert answer_task(ledger, card, "A") == "t-0123456789ab"
    assert ledger.calls == [("t-0123456789ab", "A")]


def test_task_ledger_wait_and_release_input(tmp_path: Path) -> None:
    ledger = TaskLedger(tmp_path / "task-ledger.db")
    task_id = ledger.create_task("msg-1", "do work", "system", lane="background")
    ledger.transition(task_id, "running")
    ledger.set_agent_session(task_id, "session-abc")
    ledger.wait_for_input(task_id, {"title": "q", "text": "which?"}, {"text": "partial"})
    task = ledger.get(task_id)
    assert task.state == "waiting_sir"
    assert task.waiting_kind == "question"
    assert task.agent_session == "session-abc"
    rev = ledger.release_waiting_input(task_id, "A")
    assert rev == 2
    task = ledger.get(task_id)
    assert task.state == "queued"
    assert task.waiting_kind == ""
    with pytest.raises(InvalidTransition):
        ledger.release_waiting_input(task_id, "B")
