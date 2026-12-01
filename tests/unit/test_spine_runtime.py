"""Spine runtime: off/shadow/on, quiet hours, rule reload."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from spine_runtime import SpineRuntime

from jarvis.spine import Rule, RuleSet, Store


class FakeBackend:
    name = "task"

    def __init__(self) -> None:
        self.calls: list[tuple[dict, object, list]] = []
        self.states: dict[str, object] = {}
        self.counter = 0

    def enqueue(self, run, rule, events=None):
        self.calls.append((dict(run), rule, list(events or [])))
        self.counter += 1
        ref = f"b-{self.counter}"
        self.states[ref] = SimpleNamespace(state="running", summary="", error=None, detail=None)
        return ref

    def poll(self, ref):
        return self.states[ref]


def rule(**changes) -> Rule:
    values = {
        "name": "r",
        "when_source": "github",
        "when_types": ("repo.updated",),
        "backend": "task",
        "to": "worker",
        "cwd": "/tmp",
        "access": "read",
        "prompt": "do",
    }
    values.update(changes)
    return Rule(**values)


def runtime(
    tmp_path: Path, *, mode: str, clock=None, rules=None, backend=None, rules_path=None, card_to=""
):
    store = Store(tmp_path / "spine.db")
    if rules is None:
        rule_set = (rule(),)
    elif isinstance(rules, Rule):
        rule_set = (rules,)
    else:
        rule_set = tuple(rules)
    return SpineRuntime(
        store,
        RuleSet(version=1, rules=rule_set),
        {"task": backend or FakeBackend()},
        mode=mode,
        clock=clock or (lambda: datetime.fromisoformat("2026-11-14T12:00:00+08:00")),
        rules_path=rules_path,
        card_to=card_to,
        root=tmp_path,
    )


def event() -> dict:
    return {"source": "github", "key": "k", "type": "repo.updated", "subject": "a/b"}


def test_shadow_records_event_without_run(tmp_path: Path) -> None:
    backend = FakeBackend()
    rt = runtime(tmp_path, mode="shadow", backend=backend)
    result = rt.ingest_event(event())
    assert result["would_route"] == ["r"]
    assert backend.calls == []
    assert rt.store.view.rows("runs") == []
    assert len(rt.store.view.rows("events")) == 1
    rt.store.close()


def test_on_dispatches_and_finishes(tmp_path: Path) -> None:
    backend = FakeBackend()
    rt = runtime(tmp_path, mode="on", backend=backend)
    rt.ingest_event(event())
    assert len(backend.calls) == 1
    run = rt.store.view.rows("runs")[0]
    assert run["state"] == "running"
    assert run["backend_ref"] == "b-1"
    backend.states["b-1"] = SimpleNamespace(state="done", summary="ok", error=None, detail=None)
    rt.poll()
    done = rt.store.view.get("runs", run["id"])
    assert done["state"] == "done"
    assert rt.store.view.rows("receipts")[0]["outcome"] == "done"
    rt.store.close()


def test_poll_recovers_unknown_run(tmp_path: Path) -> None:
    backend = FakeBackend()
    rt = runtime(tmp_path, mode="on", backend=backend)
    rt.ingest_event(event())
    run = rt.store.view.rows("runs")[0]
    rt.store.view.tables["runs"][str(run["id"])]["state"] = "unknown"
    backend.states["b-1"] = SimpleNamespace(
        state="done", summary="late ok", error=None, detail=None
    )
    assert rt.poll() == 1
    assert rt.store.view.get("runs", run["id"])["state"] == "done"
    rt.store.close()


def test_quiet_hours_defer_dispatch(tmp_path: Path) -> None:
    backend = FakeBackend()
    now = [datetime.fromisoformat("2026-11-14T23:00:00+08:00")]
    rt = runtime(
        tmp_path,
        mode="on",
        backend=backend,
        clock=lambda: now[0],
        rules=rule(quiet_hours="22:00-08:00"),
    )
    rt.ingest_event(event())
    assert backend.calls == []
    assert rt.store.view.rows("runs")[0]["state"] == "queued"
    now[0] = datetime.fromisoformat("2026-11-15T09:00:00+08:00")
    rt.tick()
    assert len(backend.calls) == 1
    rt.store.close()


def test_bad_rules_keep_previous_version(tmp_path: Path) -> None:
    path = tmp_path / "rules.json"
    path.write_text(
        json.dumps(
            {
                "version": 7,
                "rules": [
                    {
                        "name": "r",
                        "when_source": "github",
                        "when_types": ["repo.updated"],
                        "backend": "task",
                        "to": "worker",
                        "cwd": "/tmp",
                        "access": "read",
                        "prompt": "do",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    rt = runtime(tmp_path, mode="on", rules_path=path)
    assert rt.rules.version == 7
    path.write_text("{not-json", encoding="utf-8")
    assert rt.reload_rules() is False
    assert rt.rules.version == 7
    assert "not valid JSON" in (rt.last_rule_error or "")
    rt.store.close()


def test_daily_cap_cancels_extra_run(tmp_path: Path) -> None:
    backend = FakeBackend()
    rt = runtime(tmp_path, mode="on", backend=backend, rules=rule(max_runs_per_day=1))
    rt.ingest_event(event())
    second = dict(event(), key="k2")
    rt.ingest_event(second)
    runs = rt.store.view.rows("runs")
    assert len(runs) == 1
    assert runs[0]["state"] == "running"
    assert len(backend.calls) == 1
    rt.store.close()


def test_waiting_input_without_ask_closes_run(tmp_path: Path) -> None:
    backend = FakeBackend()
    rt = runtime(tmp_path, mode="on", backend=backend)
    rt.ingest_event(event())
    backend.states["b-1"] = SimpleNamespace(
        state="waiting_input", summary="paused", error=None, detail=None
    )
    rt.poll()
    run = rt.store.view.rows("runs")[0]
    assert run["state"] == "failed"
    assert rt.store.view.rows("receipts")[0]["error"] == "backend_waiting_without_ask"
    rt.store.close()


def test_waiting_input_creates_card_and_email(tmp_path: Path) -> None:
    backend = FakeBackend()
    rt = runtime(tmp_path, mode="on", backend=backend, card_to="sir@example.com")
    rt.ingest_event(event())
    backend.states["b-1"] = SimpleNamespace(
        state="waiting_input",
        summary="ask",
        error=None,
        detail={"ask": {"title": "要不要继续？", "text": "K0 成功", "options": ["继续", "暂停"]}},
    )
    rt.poll()
    cards = rt.open_cards()
    assert len(cards) == 1
    assert (tmp_path / "outbox" / f"spine-card-{cards[0].id}.eml").is_file()
    rt.store.close()


def test_off_is_a_noop(tmp_path: Path) -> None:
    backend = FakeBackend()
    rt = runtime(tmp_path, mode="off", backend=backend)
    assert rt.ingest_event(event())["mode"] == "off"
    assert rt.tick()["mode"] == "off"
    assert backend.calls == []
    assert rt.store.view.rows("events") == []
    rt.store.close()
