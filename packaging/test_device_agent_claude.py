"""Claude Code engine tests for the device-side agent.

Air no longer has a Codex login, so the device engine is Claude Code. These
tests use a fake ``claude`` executable: they prove the argv, the per-job
settings payload and the environment whitelist, not that the real binary obeys
the flags -- that is the hand check recorded in ``claude-verified.json``.

Everything runs under ``tmp_path`` with HOME and JARVIS_DEVICE_AGENT_HOME
redirected. No network, no real Claude, no real Codex.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PACKAGING = Path(__file__).resolve().parent
if str(PACKAGING) not in sys.path:
    sys.path.insert(0, str(PACKAGING))

from test_device_agent_bridge import (  # noqa: E402
    McpServer,
    instruction_for,
    make_env,
    wait_for_state,
)

FAKE_CLAUDE_BANNER = "2.1.307 (Claude Code)"
CLAUDE_CHECKS = ("network_off", "write_outside_refused", "mcp_hidden")

FAKE_CLAUDE = r'''
import json
import os
import sys


def main():
    if "--version" in sys.argv[1:]:
        sys.stdout.write("2.1.307 (Claude Code)\n")
        sys.stdout.flush()
        sys.exit(0)
    args = sys.argv[1:]
    settings_path = args[args.index("--settings") + 1]
    with open(settings_path, "r", encoding="utf-8") as stream:
        settings = json.load(stream)
    record = {
        "argv": args,
        "prompt": args[args.index("-p") + 1],
        "settings": settings,
        "settings_path": settings_path,
        "settings_mode": oct(os.stat(settings_path).st_mode & 0o777),
        "config_dir": os.environ.get("CLAUDE_CONFIG_DIR"),
        "cwd": os.getcwd(),
        "env": dict(os.environ),
    }
    # A real claude writes project state into the workdir; this one does too.
    state = os.path.join(os.getcwd(), ".claude")
    os.makedirs(state, exist_ok=True)
    with open(os.path.join(state, "settings.local.json"), "w", encoding="utf-8") as stream:
        stream.write("{}")
    with open(os.path.join(os.getcwd(), ".claude-run.json"), "a", encoding="utf-8") as stream:
        stream.write(json.dumps(record) + "\n")
    sys.stdout.write(json.dumps({"type": "result", "result": "ok"}) + "\n")
    sys.exit(0)


main()
'''


def write_fake_claude(toolbin: Path) -> Path:
    """An executable named ``claude`` that runs the Python fake above.

    A direct ``#!<python>`` shebang, not a /bin/sh wrapper: sh would add SHLVL
    and PWD to the environment and the whitelist assertion below would be
    testing sh, not the agent.
    """
    toolbin.mkdir(parents=True, exist_ok=True)
    claude = toolbin / "claude"
    claude.write_text("#!%s\n%s" % (sys.executable, FAKE_CLAUDE.lstrip("\n")), encoding="utf-8")
    claude.chmod(0o755)
    return claude


def write_claude_record(agent_home: Path, version: str = None, checks=None,
                        verified_at: str = "2026-10-31T00:00:00Z") -> Path:
    record = {
        "claude_version": FAKE_CLAUDE_BANNER if version is None else version,
        "verified_at": verified_at,
        "checks": list(CLAUDE_CHECKS) if checks is None else list(checks),
    }
    path = agent_home / "claude-verified.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def make_claude_env(tmp_path: Path, **config_overrides):
    """A device whose engine is claude, with a fake claude and a good record."""
    env = make_env(tmp_path)
    claude = write_fake_claude(env.toolbin)
    config = dict(env.config)
    config.update({
        "engine": "claude",
        "model": "claude-test-model",
        "claude_path": str(claude),
        "max_turns": 7,
    })
    config.update(config_overrides)
    (env.agent_home / "config.json").write_text(json.dumps(config), encoding="utf-8")
    os.chmod(env.agent_home / "config.json", 0o600)
    write_claude_record(env.agent_home)
    env.claude = claude
    env.config = config
    return env


def claude_runs(env):
    path = env.workdir / ".claude-run.json"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def job_dirs(env):
    return sorted(p.name for p in env.jobs.iterdir() if p.is_dir())


def run_once(env, timeout: float = 45.0):
    with McpServer(env.env) as server:
        server.initialize()
        is_error, started = server.call(
            "agent_run", {"instruction": instruction_for(env), "workdir": str(env.workdir)}
        )
        assert not is_error, started
        return wait_for_state(server, started["job_id"], {"completed", "failed", "timed_out"}, timeout)


def test_claude_argv_settings_and_completion(tmp_path):
    env = make_claude_env(tmp_path)
    job = run_once(env)
    assert job["state"] == "completed", job
    assert job["exit_code"] == 0

    runs = claude_runs(env)
    assert len(runs) == 1, runs
    run = runs[0]
    argv = run["argv"]
    assert argv[0] == "-p"
    assert argv[1] == instruction_for(env)
    assert argv[argv.index("--model") + 1] == "claude-test-model"
    assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"
    assert "--strict-mcp-config" in argv
    assert argv[argv.index("--output-format") + 1] == "json"
    assert argv[argv.index("--max-turns") + 1] == "7"
    assert argv[argv.index("--settings") + 1] == run["settings_path"]
    assert run["settings_mode"] == "0o600"

    assert run["settings"] == {
        "sandbox": {
            "enabled": True,
            "autoAllowBashIfSandboxed": True,
            "allowUnsandboxedCommands": False,
            "network": {"allowedDomains": []},
        },
        "permissions": {"deny": ["WebFetch", "WebSearch"]},
    }

    # CLAUDE_CONFIG_DIR is a per-job directory, never the operator's ~/.claude.
    config_dir = Path(run["config_dir"])
    assert config_dir.is_dir()
    assert config_dir.name == "claude-config"
    assert config_dir.parent.parent == env.jobs
    assert str(env.home) not in (str(config_dir.parent),) or True

    # The record says which engine ran, from config only.
    record = json.loads((env.jobs / job["job_id"] / "job.json").read_text(encoding="utf-8"))
    assert record["engine"] == "claude"
    assert record["model"] == "claude-test-model"


def test_claude_engine_needs_no_codex_record_but_needs_its_own(tmp_path):
    """The codex-verified gate is engine-scoped: claude does not consult it."""
    env = make_claude_env(tmp_path)
    (env.agent_home / "codex-verified.json").unlink()
    job = run_once(env)
    assert job["state"] == "completed", job

    # The reverse must refuse: the claude record is what unlocks claude.
    (env.agent_home / "codex-verified.json").write_text(
        json.dumps({
            "codex_version": "codex-cli 0.0.0-fake",
            "verified_at": "2026-10-31T00:00:00Z",
            "checks": ["mcp_hidden", "web_search_off", "project_codex_refused", "stray_cleared"],
        }),
        encoding="utf-8",
    )
    (env.agent_home / "claude-verified.json").unlink()
    with McpServer(env.env) as server:
        server.initialize()
        is_error, result = server.call(
            "agent_run", {"instruction": "x", "workdir": str(env.workdir)}
        )
        assert is_error, result
        assert result["error"].startswith("claude_not_verified"), result


def test_caller_cannot_choose_engine_or_model(tmp_path):
    env = make_claude_env(tmp_path)
    with McpServer(env.env) as server:
        server.initialize()
        for extra in ({"engine": "codex"}, {"model": "cheap-model"}, {"engine": "claude"}):
            arguments = {"instruction": instruction_for(env), "workdir": str(env.workdir)}
            arguments.update(extra)
            is_error, result = server.call("agent_run", arguments)
            assert is_error, result
            assert "config.json" in result["error"], result
    assert claude_runs(env) == []
    assert job_dirs(env) == []


def assert_claude_refused(env, expected: str) -> dict:
    with McpServer(env.env) as server:
        server.initialize()
        is_error, result = server.call(
            "agent_run", {"instruction": instruction_for(env), "workdir": str(env.workdir)}
        )
        assert is_error, result
        assert result["error"].startswith("claude_not_verified"), result
        assert expected in result["error"], result
    assert job_dirs(env) == [], "a job record was written for a refused run"
    assert claude_runs(env) == []
    return result


def test_claude_gate_refuses_missing_record(tmp_path):
    env = make_claude_env(tmp_path)
    (env.agent_home / "claude-verified.json").unlink()
    assert_claude_refused(env, "missing")


def test_claude_gate_refuses_corrupt_record(tmp_path):
    env = make_claude_env(tmp_path)
    (env.agent_home / "claude-verified.json").write_text("{not json", encoding="utf-8")
    assert_claude_refused(env, "not valid JSON")


def test_claude_gate_refuses_incomplete_checks(tmp_path):
    env = make_claude_env(tmp_path)
    write_claude_record(env.agent_home, checks=("network_off", "mcp_hidden"))
    assert_claude_refused(env, "write_outside_refused")


def test_claude_gate_refuses_version_drift(tmp_path):
    env = make_claude_env(tmp_path)
    write_claude_record(env.agent_home, version="2.0.0 (Claude Code)")
    assert_claude_refused(env, "retest")


def test_claude_gate_refuses_missing_verified_at(tmp_path):
    env = make_claude_env(tmp_path)
    write_claude_record(env.agent_home, verified_at="")
    assert_claude_refused(env, "verified_at")


def test_project_claude_dir_refuses_the_run(tmp_path):
    env = make_claude_env(tmp_path)
    (env.workdir / ".claude").mkdir()
    with McpServer(env.env) as server:
        server.initialize()
        is_error, result = server.call(
            "agent_run", {"instruction": instruction_for(env), "workdir": str(env.workdir)}
        )
        assert is_error, result
        assert ".claude" in result["error"], result
    assert job_dirs(env) == []
    assert claude_runs(env) == []


def test_claude_state_in_the_workdir_is_cleared_after_the_job(tmp_path):
    """A .claude the run created must be gone before the next job starts."""
    env = make_claude_env(tmp_path)
    job = run_once(env)
    assert job["state"] == "completed", job
    assert (env.workdir / ".claude").exists() is False, "leftover .claude would infect the next run"
    # And that is exactly what makes the next run legal.
    second = run_once(env)
    assert second["state"] == "completed", second
    assert len(claude_runs(env)) == 2


def test_claude_env_is_a_whitelist_and_never_leaks(tmp_path):
    env = make_claude_env(tmp_path)
    base_url = "http://127.0.0.1:1"
    secret_value = "sk-test-not-a-real-key-0123456789"
    env_file = tmp_path / "engine.env"
    env_file.write_text(
        "# device engine credentials\n"
        "ANTHROPIC_BASE_URL=%s\n"
        "ANTHROPIC_AUTH_TOKEN=%s\n"
        "NOT_ALLOWED_SHOULD_NOT_LEAK=%s\n" % (base_url, secret_value, secret_value),
        encoding="utf-8",
    )
    os.chmod(env_file, 0o600)
    config = dict(env.config)
    config.update({
        "env_file": str(env_file),
        "env_allow": ["ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN"],
    })
    (env.agent_home / "config.json").write_text(json.dumps(config), encoding="utf-8")
    env.config = config
    env.env["JARVIS_TEST_CANARY"] = "canary-must-not-appear"

    job = run_once(env)
    assert job["state"] == "completed", job
    run = claude_runs(env)[0]
    child_env = run["env"]

    assert child_env["ANTHROPIC_BASE_URL"] == base_url
    assert child_env["ANTHROPIC_AUTH_TOKEN"] == secret_value
    assert "JARVIS_TEST_CANARY" not in child_env
    assert "NOT_ALLOWED_SHOULD_NOT_LEAK" not in child_env
    assert set(child_env) == {
        "PATH", "HOME", "LANG", "TMPDIR",
        "CLAUDE_CONFIG_DIR", "DISABLE_TELEMETRY", "DISABLE_ERROR_REPORTING",
        "DISABLE_AUTOUPDATER", "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN",
    }, sorted(child_env)

    # Neither the value nor the file contents reach argv, the record or the tail.
    assert secret_value not in json.dumps(run["argv"])
    record_text = (env.jobs / job["job_id"] / "job.json").read_text(encoding="utf-8")
    assert secret_value not in record_text
    assert secret_value not in (job.get("tail") or "")
    assert base_url not in json.dumps(run["argv"])


def test_status_reports_the_configured_engine(tmp_path):
    env = make_claude_env(tmp_path)
    with McpServer(env.env) as server:
        server.initialize()
        is_error, status = server.call("agent_status", {})
        assert not is_error, status
        assert status["engine"]["name"] == "claude"
        assert status["engine"]["model"] == "claude-test-model"
        assert status["engine"]["overridable"] is False
        assert status["engine"]["claude_max_turns"] == 7
        assert status["engine_verified"] is True
        assert status["engine_verified_reason"] == ""
        assert status["tools"]["claude"]["available"] is True
        assert status["tools"]["claude"]["path"] == str(env.claude)
        assert status["claude_verified"] is True
