"""Behaviour tests for the K3.1 event/run control plane core."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest

from jarvis.spine import (
    Conflict,
    EventInput,
    InputError,
    Rule,
    RuleSet,
    Store,
    decide,
)

NOW = "2026-11-14T10:00:00+08:00"
LATER = "2026-11-14T10:06:00+08:00"


def rules(*items: Rule) -> RuleSet:
    return RuleSet(version=1, rules=items)


def rule(**changes: Any) -> Rule:
    values: dict[str, Any] = {
        "name": "watch-repo",
        "when_source": "github",
        "when_types": ("repo.*",),
        "backend": "task",
        "to": "worker",
        "cwd": "/tmp/work",
        "access": "read",
        "skill": "review",
    }
    values.update(changes)
    return Rule(**values)


def call(
    store: Store, payload: dict[str, Any], rule_set: RuleSet, now: str = NOW
) -> dict[str, Any]:
    facts, value = decide(store.view, payload, now, rule_set)
    store.commit(lambda _view: facts, at=now)
    return value


def event(**changes: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "source": "github",
        "key": "issue-1",
        "type": "repo.updated",
        "subject": "acme/repo",
        "summary": "new commit",
        "detail": "details",
        "link": "https://example.test/1",
    }
    values.update(changes)
    return values


@pytest.fixture
def store(tmp_path: Path) -> Generator[Store, None, None]:
    value = Store(tmp_path / "spine.db")
    try:
        yield value
    finally:
        value.close()


def test_same_source_and_key_is_received_once(store: Store) -> None:
    rule_set = rules(rule())
    first = call(store, {"type": "event", "event": event()}, rule_set)
    second = call(store, {"type": "event", "event": event()}, rule_set)
    assert first["duplicate"] is False
    assert len(first["runs"]) == 1
    assert second["duplicate"] is True
    assert second["runs"] == []
    assert len(store.view.tables["events"]) == 1
    assert len(store.view.tables["runs"]) == 1


def test_unmatched_event_is_recorded_but_not_routed(store: Store) -> None:
    result = call(
        store,
        {"type": "event", "event": event(source="other", key="x", type="unknown")},
        rules(rule()),
    )
    assert result["runs"] == []
    row = next(iter(store.view.tables["events"].values()))
    assert row["state"] == "skipped"


def test_two_events_for_one_rule_and_lane_share_a_queued_run(store: Store) -> None:
    rule_set = rules(rule())
    call(store, {"type": "event", "event": event(key="a")}, rule_set)
    call(store, {"type": "event", "event": event(key="b")}, rule_set)
    assert len(store.view.tables["runs"]) == 1
    assert len(store.view.tables["run_events"]) == 2


def test_parallel_rule_uses_subject_as_lane(store: Store) -> None:
    rule_set = rules(rule(parallel=2))
    call(store, {"type": "event", "event": event(key="a", subject="acme/one")}, rule_set)
    call(store, {"type": "event", "event": event(key="b", subject="acme/two")}, rule_set)
    assert len(store.view.tables["runs"]) == 2
    assert {row["lane"] for row in store.view.tables["runs"].values()} == {
        "acme/one",
        "acme/two",
    }


def test_claim_is_idempotent_and_prevents_double_claim(store: Store) -> None:
    rule_set = rules(rule())
    call(store, {"type": "event", "event": event()}, rule_set)
    first = call(store, {"type": "claim", "worker": "w1", "token": "token-1"}, rule_set)
    again = call(store, {"type": "claim", "worker": "w1", "token": "token-1"}, rule_set)
    other = call(store, {"type": "claim", "worker": "w2", "token": "token-2"}, rule_set)
    assert first["run"]["id"] == again["run"]["id"]
    assert other == {}
    assert first["run"]["attempts"] == 1


def test_start_and_ask_create_an_open_card(store: Store) -> None:
    rule_set = rules(rule())
    call(store, {"type": "event", "event": event()}, rule_set)
    claimed = call(store, {"type": "claim", "worker": "w1", "token": "t1"}, rule_set)
    run_id = claimed["run"]["id"]
    call(store, {"type": "start", "run": run_id, "token": "t1"}, rule_set)
    result = call(
        store,
        {
            "type": "finish",
            "run": run_id,
            "token": "t1",
            "attempt": 1,
            "receipt": {
                "outcome": "done",
                "summary": "need a decision",
                "ask": [
                    {
                        "title": "选一个",
                        "text": "选哪个？",
                        "options": ["A", "B"],
                        "recommend": 0,
                        "key": "choose",
                    }
                ],
            },
        },
        rule_set,
    )
    run = store.view.get("runs", run_id)
    assert run is not None and run["state"] == "waiting_input"
    assert result["run"]["state"] == "waiting_input"
    cards = list(store.view.tables["cards"].values())
    assert len(cards) == 1
    assert cards[0]["state"] == "open"
    assert cards[0]["options_json"] == '["A", "B"]'


def test_answer_wakes_the_same_lane_and_card_can_only_be_answered_once(store: Store) -> None:
    rule_set = rules(rule())
    call(store, {"type": "event", "event": event()}, rule_set)
    claimed = call(store, {"type": "claim", "worker": "w1", "token": "t1"}, rule_set)
    run_id = claimed["run"]["id"]
    call(store, {"type": "start", "run": run_id, "token": "t1"}, rule_set)
    call(
        store,
        {
            "type": "finish",
            "run": run_id,
            "token": "t1",
            "attempt": 1,
            "receipt": {"outcome": "done", "ask": [{"title": "q", "text": "q"}]},
        },
        rule_set,
    )
    card_id = next(iter(store.view.tables["cards"]))  # type: ignore[arg-type]
    answer = call(store, {"type": "answer", "card": int(card_id), "answer": "A"}, rule_set)
    assert len(answer["runs"]) == 1
    new_run = store.view.get("runs", answer["runs"][0])
    assert new_run is not None
    assert new_run["state"] == "queued"
    assert new_run["answer_to"] == int(card_id)
    with pytest.raises(Conflict):
        call(store, {"type": "answer", "card": int(card_id), "answer": "B"}, rule_set)


def test_hops_above_eight_are_recorded_but_not_dispatched(store: Store) -> None:
    result = call(store, {"type": "event", "event": event(hops=9)}, rules(rule()))
    assert result["runs"] == []
    row = next(iter(store.view.tables["events"].values()))
    assert row["state"] == "dead"
    assert any(card["kind"] == "notice" for card in store.view.tables["cards"].values())


def test_receipt_events_inherit_one_more_hop_and_can_start_the_next_run(store: Store) -> None:
    rule_set = rules(rule())
    call(store, {"type": "event", "event": event(hops=2)}, rule_set)
    claimed = call(store, {"type": "claim", "worker": "w1", "token": "t1"}, rule_set)
    run_id = claimed["run"]["id"]
    call(store, {"type": "start", "run": run_id, "token": "t1"}, rule_set)
    call(
        store,
        {
            "type": "finish",
            "run": run_id,
            "token": "t1",
            "attempt": 1,
            "receipt": {
                "outcome": "done",
                "events": [
                    {
                        "source": "github",
                        "key": "child",
                        "type": "repo.updated",
                        "subject": "acme/repo",
                    }
                ],
            },
        },
        rule_set,
    )
    child = next(row for row in store.view.tables["events"].values() if row["key"] == "child")
    assert child["hops"] == 3
    assert len(store.view.tables["runs"]) == 2


def test_same_receipt_is_idempotent(store: Store) -> None:
    rule_set = rules(rule())
    call(store, {"type": "event", "event": event()}, rule_set)
    claimed = call(store, {"type": "claim", "worker": "w1", "token": "t1"}, rule_set)
    run_id = claimed["run"]["id"]
    call(store, {"type": "start", "run": run_id, "token": "t1"}, rule_set)
    payload = {
        "type": "finish",
        "run": run_id,
        "token": "t1",
        "attempt": 1,
        "receipt": {"outcome": "done", "summary": "ok"},
    }
    first = call(store, payload, rule_set)
    second = call(store, payload, rule_set)
    assert first["duplicate"] is False
    assert second["duplicate"] is True
    assert len(store.view.tables["receipts"]) == 1


def test_reopen_replays_the_fact_log(tmp_path: Path) -> None:
    path = tmp_path / "spine.db"
    first = Store(path)
    try:
        call(first, {"type": "event", "event": event()}, rules(rule()))
        before = first.view.snapshot()
    finally:
        first.close()
    second = Store(path)
    try:
        assert second.view.snapshot() == before
        assert second.integrity()
    finally:
        second.close()


def test_event_input_rejects_extra_control_fields() -> None:
    with pytest.raises(InputError):
        EventInput.parse(
            {
                "source": "github",
                "key": "x",
                "type": "repo.updated",
                "cwd": "/etc",
            }
        )
