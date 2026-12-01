"""Wiring tests: mode switch, daemon thread and socket k0_submit/k0_status.

These exercise the real packaging entry points (not a replica) to prove that
``JARVIS_K0_MODE`` is fail-closed, that the executor never runs on the caller's
thread, and that the socket accepts only a workspace-relative directory.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest

from jarvis import mode as mode_module


def _env(**values: str) -> None:
    for key, value in values.items():
        os.environ[key] = value


@pytest.mark.parametrize("value", [None, "", "bogus", "ON", " off", "1"])
def test_mode_default_and_invalid_values_fail_closed(value: str | None) -> None:
    key = "JARVIS_K0_MODE"
    old = os.environ.pop(key, None)
    try:
        if value is not None:
            os.environ[key] = value
        assert mode_module.mode() == "off"
    finally:
        os.environ.pop(key, None)
        if old is not None:
            os.environ[key] = old


@pytest.mark.parametrize("value", ["off", "shadow", "on"])
def test_mode_accepts_only_documented_values(value: str) -> None:
    key = "JARVIS_K0_MODE"
    old = os.environ.pop(key, None)
    try:
        os.environ[key] = value
        assert mode_module.mode() == value
    finally:
        os.environ.pop(key, None)
        if old is not None:
            os.environ[key] = old


def test_daemon_starts_executor_off_the_calling_thread() -> None:
    from daemon_wiring import Wiring

    class Dummy:
        # Bind the real polling loop so the spawned thread has a body to run;
        # without this ``target=self._k0_loop`` raises AttributeError.
        _k0_loop = Wiring._k0_loop

        def __init__(self) -> None:
            self.k0_service = None
            self._k0_stop = threading.Event()
            self._k0_thread = None
            self.entries: list[dict[str, object]] = []

        def log(self, event: str, **fields: object) -> None:
            self.entries.append({"event": event, **fields})

    class SlowService:
        def __init__(self) -> None:
            self.calls = 0
            self.release = threading.Event()

        def run(self) -> None:
            self.calls += 1
            self.release.wait(2.0)

    dummy = Dummy()
    old_mode = os.environ.get("JARVIS_K0_MODE")
    old_service = __import__("jarvis.k0.service", fromlist=["K0Service"]).K0Service
    try:
        os.environ["JARVIS_K0_MODE"] = "shadow"
        __import__("jarvis.k0.service", fromlist=["K0Service"]).K0Service = SlowService
        started = time.monotonic()
        Wiring._start_k0_executor(dummy)  # type: ignore[arg-type]
        elapsed = time.monotonic() - started
    finally:
        if old_mode is None:
            os.environ.pop("JARVIS_K0_MODE", None)
        else:
            os.environ["JARVIS_K0_MODE"] = old_mode
        __import__("jarvis.k0.service", fromlist=["K0Service"]).K0Service = old_service

    assert elapsed < 0.5, f"executor startup blocked the daemon for {elapsed:.3f}s"
    assert dummy._k0_thread is not None and dummy._k0_thread.is_alive()
    assert dummy.k0_service is not None
    dummy._k0_stop.set()
    dummy._k0_thread.join(3)
    assert not dummy._k0_thread.is_alive()
    assert {"event": "k0_executor", "state": "shadow"} in dummy.entries


def test_daemon_mode_off_starts_nothing() -> None:
    from daemon_wiring import Wiring

    class Dummy:
        def __init__(self) -> None:
            self.k0_service = None
            self._k0_stop = threading.Event()
            self._k0_thread = None
            self.entries: list[dict[str, object]] = []

        def log(self, event: str, **fields: object) -> None:
            self.entries.append({"event": event, **fields})

    old = os.environ.pop("JARVIS_K0_MODE", None)
    try:
        dummy = Dummy()
        Wiring._start_k0_executor(dummy)  # type: ignore[arg-type]
    finally:
        if old is not None:
            os.environ["JARVIS_K0_MODE"] = old
    assert dummy.k0_service is None
    assert dummy._k0_thread is None
    assert {"event": "k0_executor", "state": "off"} in dummy.entries


class _FakeService:
    def __init__(self) -> None:
        self.specs: list[dict[str, object]] = []

    def submit(self, spec: dict[str, object]) -> dict[str, object]:
        self.specs.append(spec)
        return {"task_id": "t1", "target_path": "/x"}

    def status(self, task_id: str | None = None) -> dict[str, object]:
        return {"task_id": task_id, "state": "RUNNING"}


def _server(service: object):
    from jarvis_socket import JarvisSocketServer

    return JarvisSocketServer(
        db_path="/tmp/k0-wiring-unused.db",
        inbox_path="/tmp/k0-wiring-inbox.db",
        socket_path="/tmp/k0-wiring.sock",
        k0_service=service,
    )


def test_socket_submit_accepts_relative_directory(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "root"
    target = root / "notes"
    target.mkdir(parents=True)
    monkeypatch.setenv("JARVIS_K0_ROOT", str(root))
    service = _FakeService()

    response = _server(service).handle_request({"type": "k0_submit", "directory": "notes"})

    assert response == {"task": {"task_id": "t1", "target_path": "/x"}}
    assert len(service.specs) == 1
    spec = service.specs[0]
    assert spec["input"] == {"root": str(target.resolve())}
    assert spec["task_kind"] == "inventory.generate"


@pytest.mark.parametrize("directory", ["/etc", "../escape", "a/../../b", "", "a\x00b"])
def test_socket_submit_rejects_absolute_escape_and_nul(
    directory: str, tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setenv("JARVIS_K0_ROOT", str(root))
    service = _FakeService()

    response = _server(service).handle_request({"type": "k0_submit", "directory": directory})

    assert response == {"error": "invalid_directory"}
    assert service.specs == []


def test_socket_submit_disabled_without_service(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "root"
    (root / "notes").mkdir(parents=True)
    monkeypatch.setenv("JARVIS_K0_ROOT", str(root))

    assert _server(None).handle_request({"type": "k0_submit", "directory": "notes"}) == {
        "error": "k0_disabled"
    }


def test_socket_status_delegates_to_service() -> None:
    service = _FakeService()
    assert _server(service).handle_request({"type": "k0_status", "task_id": "t1"}) == {
        "task_id": "t1",
        "state": "RUNNING",
    }
    assert _server(None).handle_request({"type": "k0_status"}) == {"error": "k0_disabled"}
