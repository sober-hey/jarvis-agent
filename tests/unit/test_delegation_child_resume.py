"""Prove the delegation child forwards `resume` into run_oneshot."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import delegation_child


def test_run_oneshot_gets_resume(tmp_path: Path, monkeypatch) -> None:
    calls: dict[str, object] = {}

    home = tmp_path / "hermes-home"
    home.mkdir()
    (home / "SOUL.md").write_bytes(delegation_child.WORKER_SOUL_PATH.read_bytes())
    monkeypatch.setenv("HERMES_HOME", str(home))

    def run_oneshot(prompt, **kwargs):
        calls.update(kwargs)
        calls["prompt"] = prompt
        Path(kwargs["usage_file"]).write_text('{"session_id": "session-2"}\n', encoding="utf-8")
        print("child result")
        return 0

    hermes_cli = types.ModuleType("hermes_cli")
    oneshot = types.ModuleType("hermes_cli.oneshot")
    oneshot.run_oneshot = run_oneshot
    monkeypatch.setitem(sys.modules, "hermes_cli", hermes_cli)
    monkeypatch.setitem(sys.modules, "hermes_cli.oneshot", oneshot)

    task = tmp_path / "task.json"
    task.write_text(
        json.dumps({"id": "t1", "objective": "test", "prompt": "do it", "resume": "session-1"}),
        encoding="utf-8",
    )
    out = tmp_path / "result.md"
    usage = tmp_path / "usage.json"
    code = delegation_child.main(
        [
            "--task",
            str(task),
            "--out",
            str(out),
            "--usage",
            str(usage),
            "--engine-root",
            str(tmp_path),
        ]
    )
    assert code == 0
    assert calls["resume"] == "session-1"
    assert calls["prompt"] == "do it"
    assert "child result" in out.read_text(encoding="utf-8")
