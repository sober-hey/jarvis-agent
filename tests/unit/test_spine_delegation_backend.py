"""Delegation backend: idempotent start and run.json status mapping."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from spine_delegation_backend import DelegationBackend, DelegationBackendError

from jarvis.spine import Rule


class FakeService:
    def __init__(self, root: Path) -> None:
        self.settings = SimpleNamespace(delegation_root=root)
        self.dispatched: list[tuple[str, int]] = []
        self.counter = 0

    def dispatch(self, objective: str, *, lanes: int = 2):
        self.dispatched.append((objective, lanes))
        self.counter += 1
        run_id = f"run-{self.counter}"
        (self.settings.delegation_root / run_id).mkdir(parents=True)
        return {"dispatched": True, "run_id": run_id}


def rule(**changes):
    values = {
        "name": "research",
        "when_source": "schedule",
        "when_types": ("tick",),
        "backend": "delegation",
        "to": "researcher",
        "cwd": "/tmp",
        "access": "read",
        "prompt": "研究这个问题",
        "parallel": 2,
    }
    values.update(changes)
    return Rule(**values)


def test_enqueue_is_idempotent(tmp_path: Path) -> None:
    service = FakeService(tmp_path)
    backend = DelegationBackend(service)
    first = backend.enqueue({"id": 1}, rule())
    second = backend.enqueue({"id": 1}, rule())
    assert first == second == "run-1"
    assert len(service.dispatched) == 1
    assert service.dispatched[0][1] == 2


def test_poll_running_then_done(tmp_path: Path) -> None:
    service = FakeService(tmp_path)
    backend = DelegationBackend(service)
    run_id = backend.enqueue({"id": 2}, rule())
    assert backend.poll(run_id).state == "running"
    (tmp_path / run_id / "run.json").write_text(
        json.dumps({"status": "done", "summary": "ok", "cost_usd": 0.1}), encoding="utf-8"
    )
    state = backend.poll(run_id)
    assert state.state == "done"
    assert state.summary == "ok"


def test_missing_run_is_an_error(tmp_path: Path) -> None:
    service = FakeService(tmp_path)
    backend = DelegationBackend(service)
    with pytest.raises(DelegationBackendError):
        backend.poll("missing")


def test_cancel_is_explicitly_unsupported(tmp_path: Path) -> None:
    service = FakeService(tmp_path)
    backend = DelegationBackend(service)
    with pytest.raises(DelegationBackendError):
        backend.cancel("run-1")
