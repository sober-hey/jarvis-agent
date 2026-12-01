"""Unit checks for the stray-holder identity test (rda4).

``release_stray_lock_holders`` SIGKILLs whatever holds run.lock while no job is
running, so ``_is_agent_process`` is the only thing between a sweep and a live
MCP server (or the operator's own process). Each verdict is pinned against a
real process here; the same predicate is exercised end to end in
test_device_agent_bridge.py.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
AGENT = REPO / "device_agent" / "jarvis_device_agent.py"


def load_agent():
    spec = importlib.util.spec_from_file_location("device_agent_under_test", AGENT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def agent():
    return load_agent()


def agent_env(tmp_path: Path) -> dict:
    """Enough environment for the real script to reach its stdio loop."""
    home = tmp_path / "home"
    agent_home = home / ".jarvis-device-agent"
    (agent_home / "jobs").mkdir(parents=True, exist_ok=True)
    config = {
        "allowed_workdirs": [str(tmp_path)],
        "extra_path": [],
        "codex_path": None,
        "max_job_seconds": 30,
        "max_tail_chars": 4000,
    }
    (agent_home / "config.json").write_text(json.dumps(config), encoding="utf-8")
    return {
        "HOME": str(home),
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "JARVIS_DEVICE_AGENT_HOME": str(agent_home),
        "LANG": "en_US.UTF-8",
    }


def wait_for_image(agent, pid: int, timeout: float = 10.0) -> None:
    """Popen returns before the child is guaranteed to have exec'd."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if agent._process_exe(pid) is not None:
            return
        time.sleep(0.05)
    raise AssertionError("pid %d never became readable as a process" % pid)


def spawn(argv, executable=None, env=None, stdin=None):
    return subprocess.Popen(
        argv,
        executable=executable,
        env=env,
        stdin=subprocess.PIPE if stdin == "pipe" else subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def stop(process) -> None:
    try:
        process.kill()
    except OSError:
        pass
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def test_this_process_is_ours(agent):
    assert agent._is_agent_process(os.getpid()) is True


def test_a_sibling_agent_process_is_ours(agent, tmp_path):
    """Negative control: a sweep must never kill another MCP server of this agent.

    A second connection holding the lock in the window between flock() and its
    job record looks exactly like this.
    """
    process = spawn([sys.executable, str(AGENT)], env=agent_env(tmp_path), stdin="pipe")
    try:
        wait_for_image(agent, process.pid)
        assert agent._is_agent_process(process.pid) is True
    finally:
        stop(process)


def test_the_same_interpreter_on_another_script_is_not_ours(agent, tmp_path):
    """A job's own python inherits the lock fd; its image alone must not spare it."""
    decoy = tmp_path / "decoy.py"
    decoy.write_text("import time\ntime.sleep(120)\n", encoding="utf-8")
    process = spawn([sys.executable, str(decoy)])
    try:
        wait_for_image(agent, process.pid)
        assert agent._is_agent_process(process.pid) is False
    finally:
        stop(process)


def test_a_foreign_binary_wearing_our_argv_is_not_ours(agent):
    """argv[0] is caller-controlled: a substring match would spare this."""
    process = spawn([str(AGENT), "60"], executable="/bin/sleep")
    try:
        wait_for_image(agent, process.pid)
        assert agent._is_agent_process(process.pid) is False
    finally:
        stop(process)


def test_an_unreadable_image_is_unknown_not_ours(agent, monkeypatch):
    monkeypatch.setattr(agent, "_process_exe", lambda pid: None)
    assert agent._is_agent_process(12345) is None


def test_a_script_path_that_cannot_be_split_is_unknown(agent, monkeypatch):
    """macOS ``ps`` joins argv with spaces, so a spaced path never matches exactly.

    The only safe verdict there is "unknown": killing on it would take down the
    agent's own supervisor the moment the install path contains a space.
    """
    monkeypatch.setattr(agent, "_process_exe", lambda pid: "/usr/bin/python3")
    monkeypatch.setattr(agent, "_self_image", lambda: "/usr/bin/python3")
    monkeypatch.setattr(agent, "_agent_script", lambda: "/tmp/a b/agent.py")
    monkeypatch.setattr(
        agent, "_process_argv", lambda pid: ["/usr/bin/python3", "/tmp/a", "b/agent.py"]
    )
    assert agent._is_agent_process(4242) is None


@pytest.mark.parametrize("terminal", ["completed", "failed", "timed_out", "unknown"])
def test_orphan_reaper_preserves_result_written_during_process_check(
    agent, tmp_path, monkeypatch, terminal
):
    directory = tmp_path / "jobs"
    job_id = "finishing-race"
    path = directory / job_id / "job.json"
    path.parent.mkdir(parents=True)
    agent.write_json(path, {
        "state": "running", "started_at": time.time() - 60,
        "pid": 12345, "pid_start": "supervisor-start",
        "codex_pid": 12346, "codex_start": "child-start",
    })
    monkeypatch.setattr(agent, "jobs_dir", lambda: str(directory))
    monkeypatch.setattr(agent, "job_record_path", lambda job: str(path))
    monkeypatch.setattr(agent, "process_start", lambda pid: (False, None))
    monkeypatch.setattr(agent, "release_stray_lock_holders", lambda config: None)
    final = {}

    def finished_while_checking(record):
        final.update(agent.update_job_record(
            job_id, state=terminal, exit_code=-15 if terminal == "timed_out" else 0,
            finished_at=time.time(), timed_out=terminal == "timed_out",
            error="supervisor final result",
        ))
        return False

    monkeypatch.setattr(agent, "_record_supervisor_alive", finished_while_checking)
    assert agent.reap_expired_orphans({"max_job_seconds": 2}) == []
    assert agent.read_json(path) == final
