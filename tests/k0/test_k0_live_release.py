"""Live-release gates and negative filesystem controls (all paths are temporary)."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from redteam_gate import RedteamGate

from jarvis.k0.tasks.runner import TaskRunner


@pytest.fixture
def reviewing_runner(tmp_path: Path) -> Iterator[tuple[TaskRunner, threading.Event]]:
    release = threading.Event()

    def reviewer(**_kwargs: Any) -> str:
        assert release.wait(10), "test did not release the reviewer"
        return json.dumps({"verdict": "pass", "severity": "none", "findings": []})

    gate = RedteamGate(
        mode="on",
        policy={
            "redteam": {
                "model_id": "deepseek-v4-pro",
                "provider": "dashscope",
                "effort": "high",
                "max_rounds": 1,
                "fallback": [],
            },
            "guardrails": {"redteam_differs_from_executor": True},
        },
        reviewer=reviewer,
        recorder=lambda _report: None,
        source="test",
    )
    runner = TaskRunner(tmp_path, redteam=gate, executor_model="gpt-5.1")
    try:
        yield runner, release
    finally:
        release.set()
        assert runner.wait_redteam(10), "review workers did not drain"


def finish_review(runner: TaskRunner, release: threading.Event, job_id: str) -> dict[str, Any]:
    pending = runner.run(job_id)
    assert pending["state"] == "REVIEWING"
    assert pending["result"] is None
    assert pending["review_pending"] is True
    assert pending["approved"] is False
    assert not any(event["event"] == "live.audit" for event in runner.journal.events(job_id))
    release.set()
    assert runner.wait_redteam(10), "review workers did not drain"
    done = runner.status(job_id)
    assert done is not None
    assert done["state"] == "SUCCEEDED"
    assert done["result"]["redteam"]["verdict"] == "pass"
    receipts = [event for event in runner.journal.events(job_id) if event["event"] == "live.audit"]
    assert len(receipts) == 1
    # Terminal reruns do not repeat execution or append another live receipt.
    assert runner.run(job_id)["state"] == "SUCCEEDED"
    assert (
        len([event for event in runner.journal.events(job_id) if event["event"] == "live.audit"])
        == 1
    )
    return done


def request(kind: str, params: dict[str, object], suffix: str = "a") -> dict[str, object]:
    return {"job_id": "k0live-" + suffix * 24, "kind": kind, "params": params}


def enable(monkeypatch: pytest.MonkeyPatch, root: Path, *kinds: str) -> Path:
    live = root / "LIVE"
    live.write_text("\n".join(kinds) + "\n", encoding="utf-8")
    protected = root / "protected.txt"
    protected.write_text("# temporary test list\n", encoding="utf-8")
    monkeypatch.setenv("JARVIS_K0_LIVE_FILE", str(live))
    monkeypatch.setenv("JARVIS_K0_PROTECTED_ROOTS_FILE", str(protected))
    return protected


def test_live_workspace_write_records_active_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reviewing_runner: tuple[TaskRunner, threading.Event],
) -> None:
    enable(monkeypatch, tmp_path, "workspace.write")
    runner, release = reviewing_runner
    queued = runner.submit(
        request("workspace.write", {"path": "note.txt", "mode": "create", "content": "ok"})
    )
    assert queued["release"] == "active"
    done = finish_review(runner, release, queued["job_id"])
    assert done["state"] == "SUCCEEDED"
    assert (tmp_path / "workspace" / "note.txt").read_text() == "ok"
    assert any(event["event"] == "live.audit" for event in runner.journal.events(queued["job_id"]))


def test_missing_live_file_returns_to_shadow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    enable(monkeypatch, tmp_path, "workspace.write")
    (tmp_path / "LIVE").unlink()
    queued = TaskRunner(tmp_path).submit(
        request("workspace.write", {"path": "note.txt", "mode": "create", "content": "ok"})
    )
    assert queued["release"] == "shadow"


def test_live_rejects_missing_protected_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    live = tmp_path / "LIVE"
    live.write_text("workspace.write\n", encoding="utf-8")
    monkeypatch.setenv("JARVIS_K0_LIVE_FILE", str(live))
    monkeypatch.setenv("JARVIS_K0_PROTECTED_ROOTS_FILE", str(tmp_path / "absent.txt"))
    runner = TaskRunner(tmp_path)
    queued = runner.submit(
        request("workspace.write", {"path": "note.txt", "mode": "create", "content": "ok"})
    )
    assert runner.run(queued["job_id"])["error_code"] == "protected_roots_unavailable"


def test_live_rejects_protected_absolute_command_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    protected = enable(monkeypatch, tmp_path, "sandbox.exec")
    denied = tmp_path / "denied"
    denied.mkdir()
    protected.write_text(str(denied) + "\n", encoding="utf-8")
    runner = TaskRunner(tmp_path)
    queued = runner.submit(
        request("sandbox.exec", {"argv": ["/bin/cat", str(denied / "secret")]}, "b")
    )
    assert runner.run(queued["job_id"])["error_code"] == "protected_path"


def test_live_rejects_opt_jarvis_command_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    enable(monkeypatch, tmp_path, "sandbox.exec")
    runner = TaskRunner(tmp_path)
    queued = runner.submit(
        request("sandbox.exec", {"argv": ["/bin/cat", "/opt/jarvis/source.py"]}, "c")
    )
    assert runner.run(queued["job_id"])["error_code"] == "selfdev_tree_forbidden"


def _broker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer=None) -> tuple[Path, Path]:
    """Fake root broker: a thread that answers every queued request once."""
    import sys
    import threading
    import time

    # Transport fixture only: simulate Linux capability, never execute a privileged helper.
    monkeypatch.setattr(sys, "platform", "linux")
    queue, results = tmp_path / "bq", tmp_path / "br"
    queue.mkdir()
    results.mkdir()
    monkeypatch.setenv("JARVIS_SYSMAINT_QUEUE", str(queue))
    monkeypatch.setenv("JARVIS_SYSMAINT_RESULTS", str(results))
    if answer is not None:

        def serve() -> None:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                for req in queue.glob("*.json"):
                    body = json.loads(req.read_text())
                    req.unlink()
                    (results / req.name).write_text(json.dumps(answer(body)))
                    return
                time.sleep(0.05)

        threading.Thread(target=serve, daemon=True).start()
    return queue, results


def test_system_maintain_via_broker_returns_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reviewing_runner: tuple[TaskRunner, threading.Event],
) -> None:
    seen: list[dict[str, object]] = []

    def answer(body: dict[str, object]) -> dict[str, object]:
        seen.append(body)
        return {"ok": True, "rc": 0, "duration_s": 0.1, "json": {"status": "ok"}}

    _broker(tmp_path, monkeypatch, answer)
    enable(monkeypatch, tmp_path, "system.maintain")
    runner, release = reviewing_runner
    queued = runner.submit(request("system.maintain", {"command": "check"}, "d"))
    assert queued["release"] == "active"
    done = finish_review(runner, release, queued["job_id"])
    assert done["state"] == "SUCCEEDED"
    assert done["result"]["json"] == {"status": "ok"}
    assert seen and seen[0]["command"] == "check" and "unit" not in seen[0]
    assert len(seen) == 1


def test_system_maintain_restart_unit_carries_unit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reviewing_runner: tuple[TaskRunner, threading.Event],
) -> None:
    seen: list[dict[str, object]] = []

    def answer(body: dict[str, object]) -> dict[str, object]:
        seen.append(body)
        return {"ok": True, "rc": 0, "json": {"unit": body["unit"]}}

    _broker(tmp_path, monkeypatch, answer)
    enable(monkeypatch, tmp_path, "system.maintain")
    runner, release = reviewing_runner
    queued = runner.submit(
        request("system.maintain", {"command": "restart-unit", "unit": "nginx"}, "e")
    )
    assert finish_review(runner, release, queued["job_id"])["state"] == "SUCCEEDED"
    assert seen[0]["unit"] == "nginx"
    assert len(seen) == 1


def test_system_maintain_broker_failure_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _broker(
        tmp_path, monkeypatch, lambda body: {"ok": False, "error": "rejected:unit_not_whitelisted"}
    )
    enable(monkeypatch, tmp_path, "system.maintain")
    runner = TaskRunner(tmp_path)
    queued = runner.submit(request("system.maintain", {"command": "check"}, "f"))
    done = runner.run(queued["job_id"])
    assert done["state"] != "SUCCEEDED"
    assert done["error_code"] == "sysmaint_failed"


@pytest.mark.parametrize(
    "params",
    [
        {"command": "rm"},
        {"command": "restart-unit"},
        {"command": "restart-unit", "unit": "x;reboot"},
        {"command": "check", "unit": "nginx"},
    ],
)
def test_system_maintain_rejects_bad_params(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, params: dict[str, object]
) -> None:
    from jarvis.k0.tasks.errors import TaskRejected
    from jarvis.k0.tasks.handlers import system_maintain

    with pytest.raises(TaskRejected):
        system_maintain.validate(params, max_output_bytes=1024)


def test_system_maintain_not_live_without_broker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvis.k0.tasks.live import is_live

    monkeypatch.setenv("JARVIS_SYSMAINT_QUEUE", str(tmp_path / "missing-queue"))
    enable(monkeypatch, tmp_path, "system.maintain")
    assert not is_live(tmp_path, "system.maintain")


def test_device_categories_remain_shadow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from jarvis.k0.tasks.live import is_live

    enable(monkeypatch, tmp_path, "device.command")
    assert not is_live(tmp_path, "device.command")
