"""TaskPool backend behaviour for the K3.1 control plane."""

from __future__ import annotations

from pathlib import Path

import pytest
from spine_task_backend import TaskBackendError, TaskPoolBackend

from jarvis.spine import Rule


def rule() -> Rule:
    return Rule(
        name="watch-repo",
        when_source="github",
        when_types=("repo.*",),
        backend="task",
        to="worker",
        cwd="/tmp/work",
        access="read",
        prompt="检查这条更新",
    )


@pytest.fixture
def backend(tmp_path: Path) -> TaskPoolBackend:
    return TaskPoolBackend(root=tmp_path)


def test_enqueue_is_idempotent_for_one_run(backend: TaskPoolBackend) -> None:
    run = {"id": 7, "answer_to": None}
    first = backend.enqueue(
        run, rule(), [{"source": "github", "type": "repo.updated", "subject": "a/b"}]
    )
    second = backend.enqueue(
        run, rule(), [{"source": "github", "type": "repo.updated", "subject": "a/b"}]
    )
    assert first == second
    assert backend.poll(first).state == "queued"


def test_state_mapping(backend: TaskPoolBackend) -> None:
    task_id = backend.enqueue({"id": 8}, rule())
    assert backend.poll(task_id).state == "queued"
    backend.ledger.transition(task_id, "running")
    assert backend.poll(task_id).state == "running"
    backend.ledger.transition(task_id, "waiting_sir")
    assert backend.poll(task_id).state == "waiting_input"
    backend.ledger.transition(task_id, "done")
    assert backend.poll(task_id).state == "done"


def test_failed_mapping(backend: TaskPoolBackend) -> None:
    task_id = backend.enqueue({"id": 9}, rule())
    backend.ledger.transition(task_id, "running")
    backend.ledger.transition(task_id, "failed")
    state = backend.poll(task_id)
    assert state.state == "failed"


def test_cancel_mapping(backend: TaskPoolBackend) -> None:
    task_id = backend.enqueue({"id": 10}, rule())
    backend.cancel(task_id)
    assert backend.poll(task_id).state == "cancelled"


def test_missing_task_is_an_error(backend: TaskPoolBackend) -> None:
    with pytest.raises(TaskBackendError):
        backend.poll("t-does-not-exist")
