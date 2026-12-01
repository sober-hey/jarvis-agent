"""Pure decision kernel for K3.1.

`decide(view, input, now, rules)` never reads a clock, environment, file or
network.  It returns facts; `store.commit` appends them and updates the view.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, cast

from .model import (
    ACTIVE,
    CARD_STATES,
    MAX_HOPS,
    TERMINAL,
    Change,
    Conflict,
    EventInput,
    Fact,
    InputError,
    Rule,
    RuleSet,
    SpineError,
)
from .store import View

LEASE_SECONDS = 300
MAX_ATTEMPTS = 3


@dataclass
class _Draft:
    view: View
    now: str
    facts: list[Fact]
    seq: int

    def __init__(self, view: View, now: str) -> None:
        self.view = view
        self.now = now
        self.facts = []
        self.seq = view.seq

    def next_id(self, table: str) -> int:
        values = [int(key) for key in self.view.tables[table] if key.isdigit()]
        for item in self.facts:
            for change in item.changes:
                if change.table == table and change.key.isdigit():
                    values.append(int(change.key))
        return max(values, default=0) + 1

    def emit(self, kind: str, changes: list[Change]) -> None:
        if not changes:
            return
        self.seq += 1
        self.facts.append(Fact(self.seq, self.now, kind, tuple(changes)))

    def pending(self, table: str, key: str) -> dict[str, Any] | None:
        for item in reversed(self.facts):
            for change in reversed(item.changes):
                if change.table == table and change.key == key:
                    return change.row
        return None

    def get(self, table: str, key: str | int) -> dict[str, Any] | None:
        value = self.pending(table, str(key))
        if value is not None:
            return value
        return self.view.get(table, key)

    def rows(self, table: str) -> list[dict[str, Any]]:
        merged = {key: dict(row) for key, row in self.view.tables[table].items()}
        for item in self.facts:
            for change in item.changes:
                if change.table != table:
                    continue
                if change.row is None:
                    merged.pop(change.key, None)
                else:
                    merged[change.key] = dict(change.row)
        return list(merged.values())


def decide(
    view: View, input: object, now: str, rules: RuleSet
) -> tuple[list[Fact], dict[str, Any]]:
    """Dispatch one control-plane input.  Returns ``(facts, value)``."""

    if not isinstance(input, dict):
        raise InputError("input must be an object")
    given = cast(dict[str, Any], input)
    kind = given.get("type")
    if kind == "event":
        draft = _Draft(view, now)
        value = _ingest(draft, given.get("event"), rules)
        return draft.facts, value
    if kind == "claim":
        draft = _Draft(view, now)
        value = _claim(draft, given) or {}
        return draft.facts, value
    if kind == "start":
        draft = _Draft(view, now)
        value = _start(draft, given)
        return draft.facts, value
    if kind == "finish":
        draft = _Draft(view, now)
        value = _finish(draft, given, rules)
        return draft.facts, value
    if kind == "answer":
        draft = _Draft(view, now)
        value = _answer(draft, given)
        return draft.facts, value
    if kind == "open_card":
        draft = _Draft(view, now)
        value = _open_card(draft, given)
        return draft.facts, value
    if kind == "attach":
        draft = _Draft(view, now)
        value = _attach(draft, given)
        return draft.facts, value
    if kind == "cancel":
        draft = _Draft(view, now)
        value = _cancel(draft, given)
        return draft.facts, value
    if kind == "sweep":
        draft = _Draft(view, now)
        value = _sweep(draft)
        return draft.facts, value
    if kind == "tick":
        draft = _Draft(view, now)
        value = _tick(draft, given, rules)
        return draft.facts, value
    raise InputError(f"unknown input type: {kind!r}")


# --------------------------------------------------------------------------- #
# events and rules
# --------------------------------------------------------------------------- #


def _ingest(draft: _Draft, raw: object, rules: RuleSet) -> dict[str, Any]:
    event = EventInput.parse(raw)
    existing = next(
        (
            row
            for row in draft.rows("events")
            if row.get("source") == event.source and row.get("key") == event.key
        ),
        None,
    )
    if existing is not None:
        return {
            "event": int(existing["id"]),
            "duplicate": True,
            "runs": [],
            "routed": [],
        }
    event_id = draft.next_id("events")
    row = {
        "id": event_id,
        "source": event.source,
        "key": event.key,
        "type": event.type,
        "subject": event.subject,
        "summary": event.summary,
        "detail": event.detail,
        "link": event.link,
        "hops": event.hops,
        "state": "pending",
        "received_at": draft.now,
    }
    draft.emit("event.received", [Change("events", str(event_id), row)])
    if event.hops > MAX_HOPS:
        row["state"] = "dead"
        draft.emit("event.dead", [Change("events", str(event_id), row)])
        _notice(
            draft,
            "事件循环已停止",
            f"同一条处理链已超过 {MAX_HOPS} 层，后续事件只记录，不再派发。",
            key=f"hops:{event.source}:{event.key}",
        )
        return {"event": event_id, "duplicate": False, "runs": [], "routed": []}
    matched = rules.match(event.source, event.type)
    runs: list[int] = []
    for rule in matched:
        lane = event.subject if rule.parallel > 1 else ""
        run = _queued_run(draft, rule, lane)
        if run is None:
            run_id = draft.next_id("runs")
            run = {
                "id": run_id,
                "rule": rule.name,
                "rule_version": rules.version,
                "lane": lane,
                "state": "queued",
                "backend": rule.backend,
                "backend_ref": None,
                "session": None,
                "attempts": 0,
                "not_before": None,
                "lease_owner": None,
                "lease_until": None,
                "claim_token": None,
                "hops": event.hops,
                "created_at": draft.now,
                "started_at": None,
                "finished_at": None,
                "summary": "",
                "error": None,
            }
            draft.emit("run.queued", [Change("runs", str(run_id), run)])
        assert run is not None
        link_key = f"{run['id']}:{event_id}"
        draft.emit(
            "run.event",
            [
                Change(
                    "run_events",
                    link_key,
                    {"run_id": run["id"], "event_id": event_id},
                )
            ],
        )
        runs.append(_int(run["id"], "run.id"))
    row["state"] = "routed" if runs else "skipped"
    draft.emit("event.routed", [Change("events", str(event_id), row)])
    return {
        "event": event_id,
        "duplicate": False,
        "runs": runs,
        "routed": [rule.name for rule in matched],
    }


def _queued_run(draft: _Draft, rule: Rule, lane: str) -> dict[str, Any] | None:
    for row in draft.rows("runs"):
        if (
            row.get("rule") == rule.name
            and row.get("lane", "") == lane
            and row.get("state") == "queued"
        ):
            return row
    return None


def _notice(draft: _Draft, title: str, text: str, *, key: str) -> None:
    card_id = draft.next_id("cards")
    draft.emit(
        "card.notice",
        [
            Change(
                "cards",
                str(card_id),
                {
                    "id": card_id,
                    "run_id": None,
                    "rule": "",
                    "lane": "",
                    "kind": "notice",
                    "title": title,
                    "text": text,
                    "options_json": "[]",
                    "recommend": None,
                    "about": "",
                    "state": "closed",
                    "answer_event": None,
                    "answered_by": None,
                    "answered_at": None,
                    "key": key,
                    "created_at": draft.now,
                },
            )
        ],
    )


# --------------------------------------------------------------------------- #
# runs
# --------------------------------------------------------------------------- #


def _claim(draft: _Draft, input: dict[str, Any]) -> dict[str, Any] | None:
    worker = _text(input.get("worker"), "worker")
    token = _text(input.get("token"), "token")
    lease = int(input.get("lease_seconds", LEASE_SECONDS))
    if lease < 1:
        raise InputError("lease_seconds must be positive")
    # An identical claim is idempotent.
    for row in draft.rows("runs"):
        if row.get("claim_token") == token and row.get("lease_owner") == worker:
            if row.get("state") in {"claimed", "running"}:
                return {"run": row, "rule": _rule(draft, row), "events": _events(draft, row)}
    active = {
        (row["rule"], row.get("lane", ""))
        for row in draft.rows("runs")
        if row.get("state") in ACTIVE
    }
    candidates = [
        row
        for row in draft.rows("runs")
        if row.get("state") == "queued"
        and (row["rule"], row.get("lane", "")) not in active
        and _due(row.get("not_before"), draft.now)
        and (input.get("run") is None or int(row["id"]) == int(input["run"]))
    ]
    if not candidates:
        return None
    row = min(candidates, key=lambda item: int(item["id"]))
    row = dict(row)
    row.update(
        {
            "state": "claimed",
            "lease_owner": worker,
            "lease_until": _plus_seconds(draft.now, lease),
            "claim_token": token,
            "attempts": int(row.get("attempts", 0)) + 1,
        }
    )
    draft.emit("run.claimed", [Change("runs", str(row["id"]), row)])
    return {"run": row, "rule": _rule(draft, row), "events": _events(draft, row)}


def _start(draft: _Draft, input: dict[str, Any]) -> dict[str, Any]:
    run = _run_for_token(draft, input)
    if run["state"] not in {"claimed"}:
        raise Conflict("run is not claimed")
    run = dict(run)
    run.update({"state": "running", "started_at": draft.now})
    draft.emit("run.started", [Change("runs", str(run["id"]), run)])
    return run


def _finish(draft: _Draft, input: dict[str, Any], rules: RuleSet) -> dict[str, Any]:
    run = _run_for_token(draft, input)
    attempt = int(input.get("attempt", run.get("attempts", 1)))
    receipt = input.get("receipt")
    if not isinstance(receipt, dict):
        raise InputError("receipt must be an object")
    receipt = cast(dict[str, Any], receipt)
    existing = next(
        (
            row
            for row in draft.rows("receipts")
            if _int(row["run_id"], "run_id") == _int(run["id"], "run.id")
            and _int(row["attempt"], "attempt") == attempt
        ),
        None,
    )
    if existing is not None:
        return {"run": run, "receipt": existing, "duplicate": True}
    outcome = str(receipt.get("outcome", ""))
    if outcome not in {"done", "failed", "unknown", "cancelled"}:
        raise InputError("receipt.outcome must be done/failed/unknown/cancelled")
    receipt_id = draft.next_id("receipts")
    receipt_row = {
        "id": receipt_id,
        "run_id": run["id"],
        "attempt": attempt,
        "outcome": outcome,
        "summary": str(receipt.get("summary", "")),
        "error": receipt.get("error"),
        "ask_json": _json(receipt.get("ask")),
        "notice_json": _json(receipt.get("notice")),
        "resolve_json": _json(receipt.get("resolve")),
        "later_json": _json(receipt.get("later")),
        "events_json": _json(receipt.get("events")),
        "usage_json": _json(receipt.get("usage")),
        "created_at": draft.now,
    }
    draft.emit("receipt", [Change("receipts", str(receipt_id), receipt_row)])
    for item in _list(receipt.get("notice")):
        _notice(
            draft,
            str(item.get("title", "通知")),
            str(item.get("text", "")),
            key=str(item.get("key", f"notice:{run['id']}:{receipt_id}")),
        )
    for item in _list(receipt.get("ask")):
        _create_card(draft, run, item, receipt_id)
    for item in _list(receipt.get("resolve")):
        _resolve_card(draft, item)
    for item in _list(receipt.get("later")):
        _create_timer(draft, run, item)
    for item in _list(receipt.get("events")):
        _ingest(
            draft,
            {
                "source": str(item.get("source", "")),
                "key": str(item.get("key", item.get("id", ""))),
                "type": str(item.get("type", "")),
                "subject": str(item.get("subject", "")),
                "summary": str(item.get("summary", "")),
                "detail": str(item.get("detail", "")),
                "link": str(item.get("link", "")),
                "hops": int(run.get("hops", 0)) + 1,
            },
            rules,
        )
    updated = dict(run)
    updated["finished_at"] = draft.now
    updated["summary"] = str(receipt.get("summary", ""))
    updated["error"] = receipt.get("error")
    if _list(receipt.get("ask")):
        updated["state"] = "waiting_input"
    else:
        updated["state"] = "done" if outcome == "done" else outcome
        if updated["state"] in TERMINAL:
            updated["lease_owner"] = None
            updated["lease_until"] = None
    draft.emit("run.finished", [Change("runs", str(run["id"]), updated)])
    return {"run": updated, "receipt": receipt_row, "duplicate": False}


def _attach(draft: _Draft, input: dict[str, Any]) -> dict[str, Any]:
    run_id = _int(input.get("run"), "run")
    run = draft.get("runs", run_id)
    if run is None:
        raise InputError("run not found")
    ref = _text(input.get("backend_ref"), "backend_ref")
    updated = dict(run)
    updated["backend_ref"] = ref
    state = input.get("state")
    if state is not None:
        if state not in {
            "queued",
            "claimed",
            "running",
            "waiting_input",
            "reviewing",
            "done",
            "failed",
            "cancelled",
            "unknown",
        }:
            raise InputError("invalid run state")
        updated["state"] = state
    draft.emit("run.attached", [Change("runs", str(run_id), updated)])
    return updated


def _open_card(draft: _Draft, input: dict[str, Any]) -> dict[str, Any]:
    run_id = _int(input.get("run"), "run")
    run = draft.get("runs", run_id)
    if run is None:
        raise InputError("run not found")
    if run.get("state") in TERMINAL:
        raise Conflict("cannot open a card on a terminal run")
    ask = input.get("ask")
    if not isinstance(ask, dict):
        raise InputError("ask must be an object")
    _create_card(draft, run, cast(dict[str, Any], ask), 0)
    cards = [row for row in draft.rows("cards") if int(row.get("run_id") or 0) == run_id]
    return {"run": run, "cards": cards[-1:]}


def _answer(draft: _Draft, input: dict[str, Any]) -> dict[str, Any]:
    card_id = _int(input.get("card"), "card")
    answer = _text(input.get("answer"), "answer")
    card = draft.get("cards", card_id)
    if card is None:
        raise InputError("card not found")
    if card.get("state") != "open":
        raise Conflict("card is not open")
    origin = draft.get("runs", int(card["run_id"])) if card.get("run_id") else None
    event_id = draft.next_id("events")
    event = {
        "id": event_id,
        "source": "owner",
        "key": f"card:{card_id}",
        "type": "card.answered",
        "subject": "",
        "summary": answer[:200],
        "detail": answer,
        "link": "",
        "hops": int(origin.get("hops", 0)) if origin else 0,
        "state": "pending",
        "received_at": draft.now,
    }
    draft.emit("event.received", [Change("events", str(event_id), event)])
    updated = dict(card)
    updated.update(
        {
            "state": "decided",
            "answer_event": event_id,
            "answered_by": str(input.get("by", "owner")),
            "answered_at": draft.now,
        }
    )
    draft.emit("card.answered", [Change("cards", str(card_id), updated)])
    runs: list[int] = []
    if origin is not None:
        lane = origin.get("lane", "")
        run_id = draft.next_id("runs")
        run = {
            "id": run_id,
            "rule": origin["rule"],
            "rule_version": origin["rule_version"],
            "lane": lane,
            "state": "queued",
            "backend": origin["backend"],
            "backend_ref": None,
            "session": origin.get("session"),
            "attempts": 0,
            "not_before": None,
            "lease_owner": None,
            "lease_until": None,
            "claim_token": None,
            "hops": int(origin.get("hops", 0)),
            "created_at": draft.now,
            "started_at": None,
            "finished_at": None,
            "summary": "",
            "error": None,
            "answer_to": card_id,
        }
        draft.emit("run.queued", [Change("runs", str(run_id), run)])
        draft.emit(
            "run.event",
            [
                Change(
                    "run_events", f"{run_id}:{event_id}", {"run_id": run_id, "event_id": event_id}
                )
            ],
        )
        runs.append(run_id)
    event["state"] = "routed" if runs else "skipped"
    draft.emit("event.routed", [Change("events", str(event_id), event)])
    return {"card": updated, "runs": runs}


def _cancel(draft: _Draft, input: dict[str, Any]) -> dict[str, Any]:
    run = _run_for_token(draft, input)
    if run["state"] in TERMINAL:
        return run
    run = dict(run)
    run.update(
        {"state": "cancelled", "finished_at": draft.now, "lease_owner": None, "lease_until": None}
    )
    draft.emit("run.cancelled", [Change("runs", str(run["id"]), run)])
    return run


def _sweep(draft: _Draft) -> dict[str, Any]:
    unknown: list[int] = []
    for row in draft.rows("runs"):
        if row.get("state") not in {"claimed", "running"}:
            continue
        until = row.get("lease_until")
        if until and until < draft.now:
            updated = dict(row)
            updated.update({"state": "unknown", "finished_at": draft.now, "error": "lease_expired"})
            draft.emit("run.unknown", [Change("runs", str(row["id"]), updated)])
            unknown.append(int(row["id"]))
    return {"unknown": unknown}


def _tick(draft: _Draft, input: dict[str, Any], rules: RuleSet) -> dict[str, Any]:
    """Turn caller-supplied due schedule slots into events.

    The host owns cron calculation; the kernel only turns a due slot into an
    idempotent event.  ``due`` is a list of {rule, slot, type?}.
    """

    created: list[dict[str, Any]] = []
    for item in _list(input.get("due")):
        name = str(item.get("rule", ""))
        rule = rules.named(name)
        if rule is None or not rule.enabled:
            continue
        slot = str(item.get("slot", ""))
        if not slot:
            raise InputError("due slot required")
        event = {
            "source": "schedule",
            "key": f"{name}@{slot}",
            "type": str(item.get("type", "tick")),
            "summary": f"定时 {name}",
            "hops": 0,
        }
        created.append(_ingest(draft, event, rules))
    return {"created": created}


# --------------------------------------------------------------------------- #
# cards, timers, helpers
# --------------------------------------------------------------------------- #


def _create_card(draft: _Draft, run: dict[str, Any], item: object, receipt_id: int) -> None:
    if not isinstance(item, dict):
        raise InputError("ask item must be an object")
    given = cast(dict[str, Any], item)
    card_id = draft.next_id("cards")
    options: Any = given.get("options")
    if options is None:
        options = []
    if not isinstance(options, list):
        raise InputError("ask.options must be a list")
    card: dict[str, Any] = {
        "id": card_id,
        "run_id": run["id"],
        "backend_ref": run.get("backend_ref"),
        "rule": run["rule"],
        "lane": run.get("lane", ""),
        "kind": "question",
        "title": str(given.get("title", "需要你决定")),
        "text": str(given.get("text", "")),
        "options_json": _json(options),
        "recommend": given.get("recommend"),
        "about": str(given.get("about", "")),
        "state": "open",
        "answer_event": None,
        "answered_by": None,
        "answered_at": None,
        "key": str(given.get("key", f"card:{run['id']}:{receipt_id}")),
        "created_at": draft.now,
    }
    draft.emit("card.opened", [Change("cards", str(card_id), card)])


def _resolve_card(draft: _Draft, item: object) -> None:
    if not isinstance(item, dict):
        raise InputError("resolve item must be an object")
    given = cast(dict[str, Any], item)
    card_id = _int(given.get("card"), "card")
    card = draft.get("cards", card_id)
    if card is None:
        raise InputError("card not found")
    if card.get("state") == "open":
        updated = dict(card)
        updated.update({"state": "closed", "answered_at": draft.now})
        draft.emit("card.closed", [Change("cards", str(card_id), updated)])


def _create_timer(draft: _Draft, run: dict[str, Any], item: object) -> None:
    if not isinstance(item, dict):
        raise InputError("later item must be an object")
    given = cast(dict[str, Any], item)
    timer_id = draft.next_id("timers")
    timer: dict[str, Any] = {
        "id": timer_id,
        "run_id": run["id"],
        "rule": run["rule"],
        "lane": run.get("lane", ""),
        "at": str(given.get("at", "")),
        "about": str(given.get("about", "")),
        "key": str(given.get("key", f"timer:{run['id']}:{timer_id}")),
        "fired": 0,
        "created_at": draft.now,
    }
    if not timer["at"]:
        raise InputError("later.at required")
    draft.emit("timer.created", [Change("timers", str(timer_id), timer)])


def _run_for_token(draft: _Draft, input: dict[str, Any]) -> dict[str, Any]:
    run_id = _int(input.get("run"), "run")
    token = _text(input.get("token"), "token")
    run = draft.get("runs", run_id)
    if run is None:
        raise InputError("run not found")
    if run.get("claim_token") != token:
        raise Conflict("claim token does not match")
    return run


def _rule(draft: _Draft, run: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": run.get("rule"),
        "version": run.get("rule_version"),
        "backend": run.get("backend"),
        "lane": run.get("lane", ""),
    }


def _events(draft: _Draft, run: dict[str, Any]) -> list[dict[str, Any]]:
    ids = [
        _int(row["event_id"], "event_id")
        for row in draft.rows("run_events")
        if _int(row["run_id"], "run_id") == _int(run["id"], "run.id")
    ]
    found: list[dict[str, Any]] = []
    for event_id in ids:
        row = draft.get("events", event_id)
        if row is not None:
            found.append(row)
    return found


def _due(value: Any, now: str) -> bool:
    return not value or str(value) <= now


def _plus_seconds(now: str, seconds: int) -> str:
    return (datetime.fromisoformat(now) + timedelta(seconds=seconds)).isoformat()


def _text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InputError(f"{name} must be non-empty text")
    return value


def _int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise InputError(f"{name} must be an integer")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise InputError(f"{name} must be an integer") from None
    if number < 0:
        raise InputError(f"{name} must be non-negative")
    return number


def _json(value: Any) -> str | None:
    import json

    return None if value is None else json.dumps(value, ensure_ascii=False, sort_keys=True)


def _list(value: Any) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise InputError("expected a list")
    return cast(list[Any], value)


__all__ = ["decide", "LEASE_SECONDS", "MAX_ATTEMPTS", "SpineError", "CARD_STATES"]
