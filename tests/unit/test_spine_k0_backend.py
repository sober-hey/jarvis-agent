"""K0 backend: fixed rule params, state mapping, real Seatbelt execution."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from seatbelt_sandbox import SeatbeltBackend
from spine_k0_backend import K0Backend, K0BackendError

from jarvis.k0.tasks.runner import TaskRunner
from jarvis.spine import Rule


def rule(**params: object) -> Rule:
    return Rule(
        name="disk-check",
        when_source="schedule",
        when_types=("tick",),
        backend="k0",
        to="k0",
        cwd="/tmp",
        access="read",
        params={"kind": "sandbox.exec", "params": {"argv": ["/bin/echo", "k0-ok"]}},
    )


@pytest.fixture
def backend(tmp_path: Path) -> K0Backend:
    return K0Backend(TaskRunner(tmp_path / "k0", sandbox=SeatbeltBackend()))


def test_enqueue_and_poll_queued(backend: K0Backend) -> None:
    job_id = backend.enqueue({"id": 1}, rule())
    assert job_id == "spine-0001"
    assert backend.poll(job_id).state == "queued"


def test_real_seatbelt_job_succeeds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVIS_REDTEAM_MODE", "off")
    backend = K0Backend(TaskRunner(tmp_path / "k0", sandbox=SeatbeltBackend()))
    job_id = backend.enqueue({"id": 2}, rule())
    backend.runner.run(job_id)
    state = backend.poll(job_id)
    assert state.state == "done"
    assert state.detail is not None
    assert state.detail["kind"] == "sandbox.exec"


def test_unknown_kind_is_rejected(backend: K0Backend) -> None:
    bad = replace(rule(), params={"kind": "nope", "params": {}})
    with pytest.raises(ValueError):
        backend.enqueue({"id": 3}, bad)


def test_missing_job_is_an_error(backend: K0Backend) -> None:
    with pytest.raises(K0BackendError):
        backend.poll("spine-9999")
