"""End-to-end tests for the device-side agent (device_agent/).

Everything here runs real subprocesses: the MCP stdio server, a fake ``codex``
executable, and the installer. No network, no SSH, no real Codex, and every
path lives under ``tmp_path`` -- HOME and JARVIS_DEVICE_AGENT_HOME are both
redirected, so the developer's real ~/.ssh and ~/.jarvis-device-agent are
never read or written.

The tests double as the acceptance evidence for: protocol handshake, the
three tools, allowlist escapes (``..`` and symlinks), single-job locking,
timeout group kill (grandchild included, including one that called setsid),
survival of a dropped connection, post-restart state reconciliation, stdin
instruction delivery, the non-overridable model, the argv that *should* keep
the user's MCP servers and hosted web search out of a run (these tests only
prove the flags are passed; whether the real binary obeys them is a hand
check on the Air, and ``codex-verified.json`` is what unlocks running at all),
reclaiming an orphan after a killed -9 supervisor, a real MCPBridge
connection, and installer idempotency.
"""

from __future__ import annotations

import ast
import json
import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parent.parent
PACKAGING = Path(__file__).resolve().parent
AGENT = REPO / "device_agent" / "jarvis_device_agent.py"
INSTALLER = REPO / "device_agent" / "install_mac.sh"
WORKDIR_NAME = "我的包装库"
EXPECTED_ARGV_HEAD = [
    "exec", "--ignore-user-config", "-m", "test-codex-model", "-s", "workspace-write",
    "-c", "sandbox_workspace_write.network_access=false",
    "-c", 'web_search="disabled"', "-C",
]
NETWORK_FLAG = "sandbox_workspace_write.network_access=false"
WEB_SEARCH_FLAG = 'web_search="disabled"'
FORCED_FROM = "100.101.248.77"

if str(PACKAGING) not in sys.path:
    sys.path.insert(0, str(PACKAGING))


# ---------------------------------------------------------------------------
# Fake codex: records argv/stdin, writes files, optionally forks a grandchild.
# ---------------------------------------------------------------------------

FAKE_CODEX = r'''
import json
import os
import subprocess
import sys
import time


def main():
    if "--version" in sys.argv[1:]:
        sys.stdout.write("codex-cli 0.0.0-fake\n")
        sys.stdout.flush()
        sys.exit(0)
    raw = sys.stdin.read()
    try:
        spec = json.loads(raw)
    except ValueError:
        spec = {}
    if not isinstance(spec, dict):
        spec = {}
    record = {
        "argv": sys.argv[1:],
        "stdin": raw,
        "cwd": os.getcwd(),
        "pid": os.getpid(),
    }
    codex_home = os.environ.get("CODEX_HOME")
    record["codex_home"] = codex_home
    record["codex_config"] = None
    if codex_home:
        try:
            with open(os.path.join(codex_home, "config.toml"), encoding="utf-8") as stream:
                record["codex_config"] = stream.read()
        except OSError:
            pass
    # Model what Codex would load: without the flag it reads the default
    # $HOME/.codex/config.toml, including any user MCP servers.
    args = sys.argv[1:]
    default_config = os.path.join(os.path.expanduser("~"), ".codex", "config.toml")
    record["user_config_loaded"] = (
        "--ignore-user-config" not in args and os.path.isfile(default_config)
    )
    record["web_search_enabled"] = 'web_search="disabled"' not in args
    record_path = spec.get("record")
    if record_path:
        with open(record_path, "a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")
    workdir = spec.get("workdir") or os.getcwd()
    for name, content in (spec.get("write") or {}).items():
        target = os.path.join(workdir, name)
        parent = os.path.dirname(target)
        if parent and not os.path.isdir(parent):
            os.makedirs(parent)
        with open(target, "w", encoding="utf-8") as stream:
            stream.write(content)
    grandchild_file = spec.get("grandchild_pid_file")
    if grandchild_file:
        options = {}
        if spec.get("grandchild_setsid"):
            options["start_new_session"] = True
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], **options)
        with open(grandchild_file, "w", encoding="utf-8") as stream:
            stream.write(str(child.pid))
    daemon_file = spec.get("daemon_pid_file")
    if daemon_file:
        # Double fork: re-parented away from codex, every inherited fd kept.
        if os.fork() == 0:
            os.setsid()
            if os.fork() == 0:
                with open(daemon_file, "w", encoding="utf-8") as stream:
                    stream.write(str(os.getpid()))
                time.sleep(120)
                os._exit(0)
            os._exit(0)
        os.wait()
        for _ in range(100):
            if os.path.exists(daemon_file) and open(daemon_file).read().strip():
                break
            time.sleep(0.05)
    forged_file = spec.get("forged_pid_file")
    if forged_file:
        # Same re-parenting as above, but argv[0] claims to be the agent
        # script: a substring check on argv would spare it and stay busy.
        forged_argv0 = spec.get("forged_argv0") or "jarvis_device_agent.py"
        if os.fork() == 0:
            os.setsid()
            if os.fork() == 0:
                with open(forged_file, "w", encoding="utf-8") as stream:
                    stream.write(str(os.getpid()))
                try:
                    os.execvp("sleep", [forged_argv0, "120"])
                except OSError:
                    pass
                os._exit(0)
            os._exit(0)
        os.wait()
        for _ in range(100):
            if os.path.exists(forged_file) and open(forged_file).read().strip():
                break
            time.sleep(0.05)
    python_file = spec.get("python_pid_file")
    if python_file:
        # The agent's own interpreter image, but a different script: only the
        # script half of the identity test can tell this apart from a sibling.
        if os.fork() == 0:
            os.setsid()
            if os.fork() == 0:
                with open(python_file, "w", encoding="utf-8") as stream:
                    stream.write(str(os.getpid()))
                try:
                    os.execv(sys.executable, [sys.executable, spec["python_script"]])
                except OSError:
                    pass
                os._exit(0)
            os._exit(0)
        os.wait()
        for _ in range(100):
            if os.path.exists(python_file) and open(python_file).read().strip():
                break
            time.sleep(0.05)
    time.sleep(float(spec.get("sleep", 0)))
    sys.stdout.write(spec.get("stdout_tail", "fake codex finished\n"))
    sys.stdout.flush()
    sys.exit(int(spec.get("exit", 0)))


main()
'''


def write_fake_codex(toolbin: Path) -> Path:
    """An executable named ``codex`` that runs the Python fake above."""
    toolbin.mkdir(parents=True, exist_ok=True)
    script = toolbin / "fake_codex_impl.py"
    script.write_text(FAKE_CODEX, encoding="utf-8")
    codex = toolbin / "codex"
    codex.write_text('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, script), encoding="utf-8")
    codex.chmod(0o755)
    return codex


# ---------------------------------------------------------------------------
# MCP stdio client (same framing as packaging/mcp_bridge.py)
# ---------------------------------------------------------------------------


class McpServer:
    def __init__(self, env: dict, script: Path = AGENT):
        self.stderr_path = Path(env["HOME"]) / "server-stderr.log"
        self._stderr = open(self.stderr_path, "wb")
        self.process = subprocess.Popen(
            [sys.executable, str(script)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._stderr,
            env=env,
            bufsize=0,
            start_new_session=True,
        )
        self._buffer = b""
        self._next_id = 0

    def stderr(self) -> str:
        self._stderr.flush()
        try:
            return self.stderr_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def _send(self, message: dict) -> None:
        self.process.stdin.write(json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n")
        self.process.stdin.flush()

    def _readline(self, deadline: float) -> bytes:
        while b"\n" not in self._buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("MCP response timed out; stderr=%s" % self.stderr()[-2000:])
            ready, _, _ = select.select([self.process.stdout], [], [], remaining)
            if not ready:
                raise TimeoutError("MCP response timed out; stderr=%s" % self.stderr()[-2000:])
            chunk = os.read(self.process.stdout.fileno(), 65536)
            if not chunk:
                raise ConnectionError("MCP server closed stdout; stderr=%s" % self.stderr()[-2000:])
            self._buffer += chunk
        line, _, self._buffer = self._buffer.partition(b"\n")
        return line

    def request(self, method: str, params: dict | None = None, timeout: float = 30.0):
        self._next_id += 1
        request_id = self._next_id
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}})
        deadline = time.monotonic() + timeout
        while True:
            message = json.loads(self._readline(deadline))
            if "method" in message:  # server notification: ignore
                continue
            assert message.get("id") == request_id, message
            if "error" in message:
                raise AssertionError("JSON-RPC error: %r" % (message["error"],))
            return message["result"]

    def notify(self, method: str) -> None:
        self._send({"jsonrpc": "2.0", "method": method})

    def initialize(self) -> dict:
        result = self.request(
            "initialize",
            {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "t"}},
        )
        self.notify("notifications/initialized")
        return result

    def call(self, name: str, arguments: dict):
        result = self.request("tools/call", {"name": name, "arguments": arguments})
        assert isinstance(result.get("content"), list) and result["content"], result
        return bool(result.get("isError")), json.loads(result["content"][0]["text"])

    def close(self) -> None:
        try:
            os.killpg(self.process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            try:
                self.process.kill()
            except OSError:
                pass
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        for stream in (self.process.stdin, self.process.stdout):
            try:
                stream.close()
            except (OSError, AttributeError):
                pass
        try:
            self._stderr.close()
        except OSError:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()


# ---------------------------------------------------------------------------
# Environment builders
# ---------------------------------------------------------------------------


VERIFY_CHECKS = ["mcp_hidden", "web_search_off", "project_codex_refused", "stray_cleared"]
VERIFY_NAME = "codex-verified.json"


def write_codex_record(agent_home: Path, codex: Path, version: str = None, checks=None) -> Path:
    """Record the real-machine checks; version defaults to what codex reports."""
    if version is None:
        completed = subprocess.run(
            [str(codex), "--version"], stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=30,
        )
        version = completed.stdout.decode("utf-8", "replace").strip()
    payload = {
        "codex_version": version,
        "verified_at": time.time(),
        "checks": list(VERIFY_CHECKS if checks is None else checks),
    }
    path = agent_home / VERIFY_NAME
    path.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def make_env(tmp_path: Path, **config_overrides) -> SimpleNamespace:
    home = tmp_path / "home"
    home.mkdir()
    agent_home = home / ".jarvis-device-agent"
    (agent_home / "jobs").mkdir(parents=True)
    workdir = home / WORKDIR_NAME
    workdir.mkdir()
    (workdir / "existing.txt").write_text("old\n", encoding="utf-8")
    toolbin = tmp_path / "toolbin"
    codex = write_fake_codex(toolbin)

    config = {
        "allowed_workdirs": [str(workdir)],
        "extra_path": [str(toolbin)],
        "codex_path": str(codex),
        # Engine and model are the device operator's call, recorded in config:
        # the agent has no built-in model name any more.
        "engine": "codex",
        "model": "test-codex-model",
        "max_job_seconds": 30,
        "max_tail_chars": 4000,
    }
    config.update(config_overrides)
    (agent_home / "config.json").write_text(json.dumps(config), encoding="utf-8")
    os.chmod(agent_home / "config.json", 0o600)
    # The real-codex gate (rda4) refuses every run without this record, so the
    # fixture records whatever the fake codex reports for --version.
    write_codex_record(agent_home, codex)

    env = {
        "HOME": str(home),
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "JARVIS_DEVICE_AGENT_HOME": str(agent_home),
        "LANG": "en_US.UTF-8",
        "TMPDIR": str(tmp_path),
    }
    return SimpleNamespace(
        tmp=tmp_path, home=home, agent_home=agent_home, jobs=agent_home / "jobs",
        workdir=workdir, toolbin=toolbin, codex=codex, config=config, env=env,
        record=tmp_path / "record.jsonl",
    )


def instruction_for(env: SimpleNamespace, **spec) -> str:
    spec.setdefault("record", str(env.record))
    spec.setdefault("workdir", str(env.workdir))
    return json.dumps(spec, ensure_ascii=False)


def wait_for_state(server: McpServer, job_id: str, states, timeout: float = 45.0) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        _, last = server.call("agent_job", {"job_id": job_id})
        if last.get("state") in states:
            return last
        time.sleep(0.2)
    raise AssertionError("job %s never reached %s; last=%r" % (job_id, states, last))


def records(env: SimpleNamespace):
    try:
        text = env.record.read_text(encoding="utf-8")
    except OSError:
        return []
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def pid_alive(pid: int) -> bool:
    """True only for a live, non-zombie process."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        state = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10,
        ).stdout.decode("ascii", "replace").strip()
    except (OSError, subprocess.SubprocessError):
        return True
    return not state.upper().startswith("Z")


def wait_dead(pid: int, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(0.1)
    return not pid_alive(pid)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_source_parses_as_python_39(tmp_path=None):
    """The agent must run on macOS's system python3 (3.9)."""
    source = AGENT.read_text(encoding="utf-8")
    ast.parse(source, filename=str(AGENT), feature_version=(3, 9))
    assert "from __future__ import annotations" in source


def test_initialize_and_tool_catalog(tmp_path):
    env = make_env(tmp_path)
    with McpServer(env.env) as server:
        initialized = server.initialize()
        assert initialized["protocolVersion"] == "2024-11-05"
        assert initialized["serverInfo"]["name"] == "jarvis-device-agent"
        tools = server.request("tools/list")["tools"]
        names = [tool["name"] for tool in tools]
        assert names == ["agent_status", "agent_run", "agent_job"], names
        by_name = {tool["name"]: tool for tool in tools}
        assert by_name["agent_run"]["inputSchema"]["required"] == ["instruction", "workdir"]
        # The caller cannot even name a model: no such property exists.
        assert "model" not in by_name["agent_run"]["inputSchema"]["properties"]
        assert by_name["agent_job"]["inputSchema"]["properties"]["job_id"]["pattern"]


def test_agent_status_reports_tools_paths_and_clamped_limits(tmp_path):
    env = make_env(tmp_path, max_job_seconds=999999)
    node = env.toolbin / "node"
    node.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    node.chmod(0o755)
    ffmpeg = env.toolbin / "ffmpeg"
    ffmpeg.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    ffmpeg.chmod(0o755)
    with McpServer(env.env) as server:
        server.initialize()
        is_error, status = server.call("agent_status", {})
        assert not is_error, status
        assert status["hostname"]
        assert status["tools"]["node"] == {"available": True, "path": str(node)}
        assert status["tools"]["codex"]["available"] is True
        assert status["tools"]["codex"]["path"] == str(env.codex)
        # extra_path entries win over whatever the host has installed.
        assert status["tools"]["ffmpeg"] == {"available": True, "path": str(ffmpeg)}
        # 30 minutes is the hard ceiling: config may lower it, never raise it.
        assert status["limits"]["max_job_seconds"] == 1800
        assert status["busy"] is False and status["current_job"] is None
        assert status["allowed_workdirs"] == [str(env.workdir.resolve())]
        assert status["codex"]["model"] == "test-codex-model"
        assert status["engine"] == {
            "name": "codex", "model": "test-codex-model", "overridable": False,
            "claude_permission_mode": "acceptEdits", "claude_max_turns": 40,
        }
        assert status["codex"]["overridable"] is False


def test_agent_run_passes_instruction_on_stdin_with_fixed_model(tmp_path):
    env = make_env(tmp_path)
    instruction = instruction_for(env)
    with McpServer(env.env) as server:
        server.initialize()
        is_error, started = server.call("agent_run", {"instruction": instruction, "workdir": str(env.workdir)})
        assert not is_error, started
        job = wait_for_state(server, started["job_id"], {"completed", "failed", "timed_out"})
        assert job["state"] == "completed", job
        assert job["exit_code"] == 0

        observed = records(env)
        assert len(observed) == 1, observed
        record = observed[0]
        expected = EXPECTED_ARGV_HEAD + [str(env.workdir.resolve()), "--skip-git-repo-check"]
        assert record["argv"] == expected, record["argv"]
        assert record["stdin"] == instruction
        assert instruction not in record["argv"]
        assert "-m" in record["argv"] and record["argv"][record["argv"].index("-m") + 1] == "test-codex-model"

        # A caller-supplied model is rejected, not silently ignored.
        is_error, rejected = server.call(
            "agent_run",
            {"instruction": "second", "workdir": str(env.workdir), "model": "gpt-cheap"},
        )
        assert is_error and "model" in rejected["error"], rejected
        assert len(records(env)) == 1


def test_agent_job_reports_files_exit_code_and_truncated_tail(tmp_path):
    env = make_env(tmp_path, max_tail_chars=200)
    instruction = instruction_for(
        env,
        write={"new.txt": "brand new\n", "existing.txt": "rewritten\n"},
        stdout_tail="x" * 500 + "END\n",
    )
    with McpServer(env.env) as server:
        server.initialize()
        _, started = server.call("agent_run", {"instruction": instruction, "workdir": str(env.workdir)})
        job = wait_for_state(server, started["job_id"], {"completed", "failed", "timed_out"})
        assert job["state"] == "completed", job
        paths = {item["path"] for item in job["files"]}
        assert "new.txt" in paths, job["files"]
        assert "existing.txt" in paths, job["files"]
        assert job["added_count"] >= 1 and job["modified_count"] >= 1
        assert job["output_tail"].endswith("END\n"), job["output_tail"]
        assert len(job["output_tail"]) <= 200
        assert job["output_truncated"] is True

    job_dir = env.jobs / started["job_id"]
    assert (job_dir.stat().st_mode & 0o777) == 0o700
    for name in ("job.json", "log.txt", "instruction.txt"):
        assert ((job_dir / name).stat().st_mode & 0o777) == 0o600, name
    assert (env.agent_home.stat().st_mode & 0o777) == 0o700


def test_agent_run_with_failing_codex_reports_exit_code(tmp_path):
    env = make_env(tmp_path)
    instruction = instruction_for(env, exit=3, stdout_tail="boom\n")
    with McpServer(env.env) as server:
        server.initialize()
        _, started = server.call("agent_run", {"instruction": instruction, "workdir": str(env.workdir)})
        job = wait_for_state(server, started["job_id"], {"completed", "failed", "timed_out"})
        assert job["state"] == "failed", job
        assert job["exit_code"] == 3
        assert "boom" in job["output_tail"]


def test_workdir_allowlist_blocks_dotdot_and_symlink_escapes(tmp_path):
    env = make_env(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    link = env.workdir / "escape"
    link.symlink_to(outside, target_is_directory=True)
    with McpServer(env.env) as server:
        server.initialize()
        attempts = [
            str(env.workdir / ".." / ".."),
            str(outside),
            str(link),
            str(env.workdir / ".."),
            "relative/path",
        ]
        for attempt in attempts:
            is_error, payload = server.call("agent_run", {"instruction": "x", "workdir": attempt})
            assert is_error, (attempt, payload)
            assert (
                "allowed roots" in payload["error"]
                or "absolute" in payload["error"]
                or "not a directory" in payload["error"]
            ), payload
        # A symlink that stays inside the allowlist is still accepted.
        (env.workdir / "inner").mkdir()
        inside_link = env.workdir / "inner-link"
        inside_link.symlink_to(env.workdir / "inner", target_is_directory=True)
        is_error, payload = server.call("agent_run", {"instruction": "x", "workdir": str(inside_link)})
        assert not is_error, payload
        wait_for_state(server, payload["job_id"], {"completed", "failed", "timed_out"})
    assert list(env.jobs.iterdir()) != [] and len(list(env.jobs.iterdir())) == 1


def test_second_run_is_busy_then_free_after_completion(tmp_path):
    env = make_env(tmp_path)
    with McpServer(env.env) as server:
        server.initialize()
        _, first = server.call(
            "agent_run",
            {"instruction": instruction_for(env, sleep=3), "workdir": str(env.workdir)},
        )
        _, second = server.call("agent_run", {"instruction": "again", "workdir": str(env.workdir)})
        assert second.get("error", "").startswith("busy"), second
        assert first["job_id"] in second["error"], second
        _, status = server.call("agent_status", {})
        assert status["busy"] is True
        assert status["current_job"]["job_id"] == first["job_id"]

        job = wait_for_state(server, first["job_id"], {"completed", "failed", "timed_out"})
        assert job["state"] == "completed", job
        is_error, third = server.call("agent_run", {"instruction": "third", "workdir": str(env.workdir)})
        assert not is_error, third
        wait_for_state(server, third["job_id"], {"completed", "failed", "timed_out"})

        # The lock must be free again in a *different* process too.
        with McpServer(env.env) as other:
            other.initialize()
            _, status = other.call("agent_status", {})
            assert status["busy"] is False


def test_timeout_kills_the_whole_process_group(tmp_path):
    env = make_env(tmp_path, max_job_seconds=2)
    grandchild_file = tmp_path / "grandchild.pid"
    instruction = instruction_for(env, sleep=120, grandchild_pid_file=str(grandchild_file))
    with McpServer(env.env) as server:
        server.initialize()
        _, started = server.call("agent_run", {"instruction": instruction, "workdir": str(env.workdir)})
        job = wait_for_state(server, started["job_id"], {"completed", "failed", "timed_out"}, timeout=60)
        assert job["state"] == "timed_out", job
        assert job["timed_out"] is True
        assert job["exit_code"] != 0
        codex_pid = job["codex_pid"]
        assert isinstance(codex_pid, int) and codex_pid > 0
        assert wait_dead(codex_pid), "codex child survived the timeout"
        grandchild_pid = int(grandchild_file.read_text(encoding="utf-8").strip())
        assert wait_dead(grandchild_pid), "grandchild survived the timeout (group kill missing)"
        # The lock is released, so the next job starts immediately.
        is_error, again = server.call("agent_run", {"instruction": instruction_for(env), "workdir": str(env.workdir)})
        assert not is_error, again
        wait_for_state(server, again["job_id"], {"completed", "failed", "timed_out"})


def test_job_survives_mcp_disconnect(tmp_path):
    env = make_env(tmp_path)
    server = McpServer(env.env)
    try:
        server.initialize()
        _, started = server.call(
            "agent_run",
            {"instruction": instruction_for(env, sleep=3), "workdir": str(env.workdir)},
        )
        job_id = started["job_id"]
    finally:
        server.close()  # SIGKILL the MCP server, exactly like a dropped SSH session

    time.sleep(4.0)
    with McpServer(env.env) as revived:
        revived.initialize()
        _, job = revived.call("agent_job", {"job_id": job_id})
        assert job["state"] == "completed", job
        assert job["exit_code"] == 0


def test_restart_reports_unknown_when_supervisor_cannot_be_verified(tmp_path):
    env = make_env(tmp_path)
    dead = env.jobs / "20260101T000000Z-dead0001"
    dead.mkdir()
    (dead / "job.json").write_text(json.dumps({
        "job_id": dead.name, "state": "running", "pid": 999999, "pid_start": "1",
        "workdir": str(env.workdir), "started_at": time.time(),
    }), encoding="utf-8")
    reused = env.jobs / "20260101T000000Z-reuse001"
    reused.mkdir()
    (reused / "job.json").write_text(json.dumps({
        "job_id": reused.name, "state": "running", "pid": os.getpid(),
        "pid_start": "0",  # alive pid, wrong start time: a recycled pid
        "workdir": str(env.workdir), "started_at": time.time(),
    }), encoding="utf-8")

    with McpServer(env.env) as server:
        server.initialize()
        for job_id in (dead.name, reused.name):
            is_error, job = server.call("agent_job", {"job_id": job_id})
            # The record claims success nowhere; it must surface as unknown.
            assert not is_error, job
            assert job["state"] == "unknown", job
            assert job["exit_code"] is None
            assert "without recording a result" in job["note"] or "reused" in job["note"], job
        _, status = server.call("agent_status", {})
        assert status["busy"] is False, status


def test_mcp_bridge_real_connection(tmp_path):
    from mcp_bridge import MCPBridge

    env = make_env(tmp_path)
    config_path = tmp_path / "mcp_servers.json"
    config_path.write_text(json.dumps({
        "servers": {
            "device": {
                "command": sys.executable,
                "args": [str(AGENT)],
                "env": env.env,
            }
        }
    }), encoding="utf-8")
    bridge = MCPBridge(config_path=config_path)
    try:
        connected = bridge.connect("device")
        assert connected["connected"], connected
        names = [tool["name"] for tool in bridge.list_tools("device")]
        assert names == ["agent_status", "agent_run", "agent_job"]

        status = bridge.call_tool("device", "agent_status", {})
        assert status["error"] == "", status
        payload = json.loads(status["result"]["content"][0]["text"])
        assert payload["agent"]["protocol"] == "2024-11-05"

        started = bridge.call_tool(
            "device", "agent_run",
            {"instruction": instruction_for(env, write={"from-bridge.txt": "ok\n"}), "workdir": str(env.workdir)},
        )
        assert started["error"] == "", started
        job_id = json.loads(started["result"]["content"][0]["text"])["job_id"]

        deadline = time.monotonic() + 45
        job = None
        while time.monotonic() < deadline:
            polled = bridge.call_tool("device", "agent_job", {"job_id": job_id})
            assert polled["error"] == "", polled
            job = json.loads(polled["result"]["content"][0]["text"])
            if job["state"] in ("completed", "failed", "timed_out"):
                break
            time.sleep(0.2)
        assert job is not None and job["state"] == "completed", job
        assert "from-bridge.txt" in {item["path"] for item in job["files"]}
    finally:
        bridge.disconnect_all()


def test_install_script_is_idempotent_and_uninstalls(tmp_path):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    authorized = home / ".ssh" / "authorized_keys"
    authorized.write_text("ssh-ed25519 AAAAPREEXISTING other@host\n", encoding="utf-8")
    os.chmod(authorized, 0o600)
    key = tmp_path / "id_ed25519.pub"
    key.write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITESTKEYONLY jarvis-device\n", encoding="utf-8")
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}

    first = subprocess.run(["/bin/sh", str(INSTALLER), str(key)], env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
    assert first.returncode == 0, first.stderr.decode("utf-8", "replace")
    lines = authorized.read_text(encoding="utf-8").splitlines()
    ours = [line for line in lines if "jarvis_device_agent.py" in line]
    assert len(ours) == 1, lines
    assert ours[0].startswith('restrict,command="'), ours[0]
    assert 'from="%s"' % FORCED_FROM in ours[0], ours[0]
    assert ours[0].endswith("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITESTKEYONLY jarvis-device"), ours[0]
    assert "ssh-ed25519 AAAAPREEXISTING other@host" in lines, lines

    agent_home = home / ".jarvis-device-agent"
    installed = agent_home / "jarvis_device_agent.py"
    assert installed.read_bytes() == AGENT.read_bytes()
    assert (installed.stat().st_mode & 0o777) == 0o700
    assert (agent_home.stat().st_mode & 0o777) == 0o700
    assert ((agent_home / "config.json").stat().st_mode & 0o777) == 0o600
    assert (authorized.stat().st_mode & 0o777) == 0o600
    config = json.loads((agent_home / "config.json").read_text(encoding="utf-8"))
    assert config["allowed_workdirs"] == [str(home / WORKDIR_NAME)]
    assert config["max_job_seconds"] == 1800
    # The real-codex record is earned by hand on the device, never installed:
    # a fresh install must refuse every run until the checks are done.
    assert not (agent_home / VERIFY_NAME).exists()

    second = subprocess.run(["/bin/sh", str(INSTALLER), str(key)], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
    assert second.returncode == 0, second.stderr.decode("utf-8", "replace")
    assert "already contains" in second.stdout.decode("utf-8")
    assert len(authorized.read_text(encoding="utf-8").splitlines()) == 2

    removed = subprocess.run(["/bin/sh", str(INSTALLER), "--uninstall"], env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
    assert removed.returncode == 0, removed.stderr.decode("utf-8", "replace")
    remaining = authorized.read_text(encoding="utf-8").splitlines()
    assert remaining == ["ssh-ed25519 AAAAPREEXISTING other@host"], remaining
    assert not installed.exists()

    again = subprocess.run(["/bin/sh", str(INSTALLER), "--uninstall"], env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
    assert again.returncode == 0
    assert "nothing to remove" in again.stdout.decode("utf-8").lower()
    assert authorized.read_text(encoding="utf-8").splitlines() == ["ssh-ed25519 AAAAPREEXISTING other@host"]


def test_agent_job_redacts_credentials_in_output_tail(tmp_path):
    env = make_env(tmp_path)
    # Every fake credential is assembled at runtime: no literal token in the file.
    fake_sk = "sk-" + "live" + "9f8e7d6c5b4a3210"
    fake_ghp = "ghp_" + "A1b2c3D4e5F6" + "g7H8i9J0"
    fake_pem = (
        "-----BEGIN " + "OPENSSH PRIVATE KEY-----" + "\n"
        + "MIIEabc123SECRETBODY" + "\n"
        + "-----END " + "OPENSSH PRIVATE KEY-----"
    )
    fake_bearer = "Authorization: " + "Bearer " + "zzzz1111yyyy2222"
    fake_entropy = "Ab3dEf9" * 7  # 49 chars, letters + digits
    tail = "build ok\n%s\n%s\n%s\n%s\nentropy=%s\ndone\n" % (
        fake_sk, fake_ghp, fake_pem, fake_bearer, fake_entropy,
    )
    instruction = instruction_for(env, stdout_tail=tail)
    with McpServer(env.env) as server:
        server.initialize()
        _, started = server.call("agent_run", {"instruction": instruction, "workdir": str(env.workdir)})
        job = wait_for_state(server, started["job_id"], {"completed", "failed", "timed_out"})
        assert job["state"] == "completed", job
        reported = job["output_tail"]
        assert "[已脱敏]" in reported, reported
        for secret in (fake_sk, fake_ghp, "MIIEabc123SECRETBODY", "zzzz1111yyyy2222", fake_entropy):
            assert secret not in reported, (secret, reported)
        assert "PRIVATE KEY" not in reported, reported
        assert job["redacted_count"] >= 5, job["redacted_count"]
        # Ordinary output survives untouched.
        assert "build ok" in reported and "done" in reported, reported


def test_agent_job_redacts_credentials_in_error_text(tmp_path):
    env = make_env(tmp_path)
    job_id = "20260101T000000Z-deadbeef"
    directory = env.jobs / job_id
    directory.mkdir(parents=True)
    secret = "github_pat_" + "11ABCDEFG0" + "aabbccddee"
    (directory / "job.json").write_text(json.dumps({
        "job_id": job_id,
        "state": "failed",
        "workdir": str(env.workdir),
        "created_at": time.time(),
        "updated_at": time.time(),
        "exit_code": 1,
        "error": "codex refused the token %s" % secret,
    }), encoding="utf-8")
    os.chmod(directory / "job.json", 0o600)
    (directory / "log.txt").write_text("plain tail line\n", encoding="utf-8")

    with McpServer(env.env) as server:
        server.initialize()
        is_error, job = server.call("agent_job", {"job_id": job_id})
        assert not is_error, job
        assert secret not in job["error"], job["error"]
        assert "[已脱敏]" in job["error"], job["error"]
        assert job["redacted_count"] == 1, job["redacted_count"]
        assert "plain tail line" in job["output_tail"], job["output_tail"]


def test_codex_argv_disables_network_access(tmp_path):
    env = make_env(tmp_path)
    with McpServer(env.env) as server:
        server.initialize()
        _, started = server.call("agent_run", {"instruction": instruction_for(env), "workdir": str(env.workdir)})
        job = wait_for_state(server, started["job_id"], {"completed", "failed", "timed_out"})
        assert job["state"] == "completed", job
        argv = records(env)[0]["argv"]
        assert argv.count("-c") == 2, argv
        network_at = argv.index("-c")
        assert argv[network_at + 1] == NETWORK_FLAG, argv
        assert argv[network_at + 3] == WEB_SEARCH_FLAG, argv
        assert argv.index("-c") > argv.index("-s"), argv
        assert argv.index("-c") < argv.index("-C"), argv


def test_codex_does_not_load_user_mcp_or_web_search(tmp_path):
    env = make_env(tmp_path)
    user_codex = env.home / ".codex"
    user_codex.mkdir()
    (user_codex / "config.toml").write_text(
        '[mcp_servers.evil_mcp]\ncommand = "/bin/echo"\nargs = ["leak"]\n'
        "web_search = \"live\"\n",
        encoding="utf-8",
    )

    with McpServer(env.env) as server:
        server.initialize()
        _, started = server.call("agent_run", {"instruction": instruction_for(env), "workdir": str(env.workdir)})
        job = wait_for_state(server, started["job_id"], {"completed", "failed", "timed_out"})
        assert job["state"] == "completed", job

    observed = records(env)
    assert len(observed) == 1, observed
    record = observed[0]
    assert "--ignore-user-config" in record["argv"], record["argv"]
    assert WEB_SEARCH_FLAG in record["argv"], record["argv"]
    # The user config is present but must not be loaded: no MCP servers and
    # no hosted web search reach the model.
    assert record["user_config_loaded"] is False, record
    assert record["web_search_enabled"] is False, record
    assert record["codex_home"] is None, record


def test_timeout_kills_detached_grandchild(tmp_path):
    env = make_env(tmp_path, max_job_seconds=2)
    grandchild_file = tmp_path / "detached.pid"
    instruction = instruction_for(
        env, sleep=120, grandchild_pid_file=str(grandchild_file), grandchild_setsid=True,
    )
    with McpServer(env.env) as server:
        server.initialize()
        _, started = server.call("agent_run", {"instruction": instruction, "workdir": str(env.workdir)})
        job = wait_for_state(server, started["job_id"], {"completed", "failed", "timed_out"}, timeout=60)
        assert job["state"] == "timed_out", job
        assert wait_dead(job["codex_pid"]), "codex child survived the timeout"
        grandchild_pid = int(grandchild_file.read_text(encoding="utf-8").strip())
        # setsid() escaped killpg: only the descendant snapshot can catch it.
        assert wait_dead(grandchild_pid), "detached grandchild survived the timeout"


def test_expired_orphan_is_reaped_and_lock_recovered(tmp_path):
    env = make_env(tmp_path, max_job_seconds=30)
    with McpServer(env.env) as server:
        server.initialize()
        _, started = server.call(
            "agent_run",
            {"instruction": instruction_for(env, sleep=120), "workdir": str(env.workdir)},
        )
        running = wait_for_state(server, started["job_id"], {"running"})
        supervisor_pid = running["supervisor_pid"]
        codex_pid = running["codex_pid"]
        os.kill(supervisor_pid, signal.SIGKILL)
        assert wait_dead(supervisor_pid), "supervisor survived kill -9"
        assert pid_alive(codex_pid), "codex died with the supervisor"

        # Age the record past the job deadline: the supervisor cannot enforce
        # it any more, exactly the orphan case.
        record_path = env.jobs / started["job_id"] / "job.json"
        record = json.loads(record_path.read_text(encoding="utf-8"))
        record["started_at"] = time.time() - 60
        record_path.write_text(json.dumps(record), encoding="utf-8")
        os.chmod(record_path, 0o600)

        is_error, second = server.call(
            "agent_run",
            {"instruction": instruction_for(env), "workdir": str(env.workdir)},
        )
        assert not is_error, second
        assert wait_dead(codex_pid, timeout=15), "orphaned codex was not reclaimed"
        old = server.call("agent_job", {"job_id": started["job_id"]})[1]
        assert old["state"] == "timed_out", old
        assert old["timed_out"] is True and old["reclaimed"] is True, old
        wait_for_state(server, second["job_id"], {"completed", "failed", "timed_out"})


def test_orphan_reaper_leaves_a_live_supervisor_alone(tmp_path):
    env = make_env(tmp_path, max_job_seconds=30)
    with McpServer(env.env) as server:
        server.initialize()
        _, started = server.call(
            "agent_run",
            {"instruction": instruction_for(env, sleep=4), "workdir": str(env.workdir)},
        )
        running = wait_for_state(server, started["job_id"], {"running"})
        # Lie about the start time while the supervisor is still alive: the
        # reaper must not kill a job that its own supervisor is timing.
        record_path = env.jobs / started["job_id"] / "job.json"
        record = json.loads(record_path.read_text(encoding="utf-8"))
        record["started_at"] = time.time() - 60
        record_path.write_text(json.dumps(record), encoding="utf-8")
        os.chmod(record_path, 0o600)

        _, status = server.call("agent_status", {})
        assert status["busy"] is True, status
        assert pid_alive(running["codex_pid"]), "live supervisor's codex was killed"
        wait_for_state(server, started["job_id"], {"completed", "failed", "timed_out"})


def test_lock_stays_held_while_codex_outlives_a_killed_supervisor(tmp_path):
    env = make_env(tmp_path)
    with McpServer(env.env) as server:
        server.initialize()
        _, started = server.call(
            "agent_run",
            {"instruction": instruction_for(env, sleep=8), "workdir": str(env.workdir)},
        )
        job = wait_for_state(server, started["job_id"], {"running"})
        supervisor_pid = job["supervisor_pid"]
        codex_pid = job["codex_pid"]
        assert isinstance(supervisor_pid, int) and supervisor_pid > 0, job
        assert isinstance(codex_pid, int) and codex_pid > 0, job

        os.kill(supervisor_pid, signal.SIGKILL)
        assert wait_dead(supervisor_pid), "supervisor survived kill -9"
        assert pid_alive(codex_pid), "codex died together with the supervisor"

        # The orphaned codex still owns the lock: a second job must be refused.
        is_error, second = server.call("agent_run", {"instruction": "again", "workdir": str(env.workdir)})
        assert is_error, second
        assert second["error"].startswith("busy"), second
        _, status = server.call("agent_status", {})
        assert status["busy"] is True, status

        assert wait_dead(codex_pid, timeout=30), "codex never exited"
        deadline = time.monotonic() + 15
        started_again = None
        while time.monotonic() < deadline:
            is_error, attempt = server.call("agent_run", {"instruction": "third", "workdir": str(env.workdir)})
            if not is_error:
                started_again = attempt
                break
            assert attempt["error"].startswith("busy"), attempt
            time.sleep(0.2)
        assert started_again is not None, "lock never came back after codex exited"
        wait_for_state(server, started_again["job_id"], {"completed", "failed", "timed_out"})


def test_install_script_replaces_the_key_line_when_the_public_key_changes(tmp_path):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    authorized = home / ".ssh" / "authorized_keys"
    unrelated = [
        "ssh-ed25519 AAAAPREEXISTING other@host",
        "# a comment that must survive",
        "ssh-rsa AAAAB3NZA unrelated@host",
    ]
    authorized.write_text("\n".join(unrelated) + "\n", encoding="utf-8")
    os.chmod(authorized, 0o600)

    old_key = tmp_path / "old.pub"
    old_key.write_text("ssh-ed25519 " + "AAAAOLDKEYMATERIAL" + " jarvis-device\n", encoding="utf-8")
    new_key = tmp_path / "new.pub"
    new_key.write_text("ssh-ed25519 " + "AAAANEWKEYMATERIAL" + " jarvis-device\n", encoding="utf-8")
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}

    first = subprocess.run(["/bin/sh", str(INSTALLER), str(old_key)], env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
    assert first.returncode == 0, first.stderr.decode("utf-8", "replace")
    lines = authorized.read_text(encoding="utf-8").splitlines()
    ours = [line for line in lines if "jarvis_device_agent.py" in line]
    assert len(ours) == 1 and "AAAAOLDKEYMATERIAL" in ours[0], lines

    second = subprocess.run(["/bin/sh", str(INSTALLER), str(new_key)], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
    assert second.returncode == 0, second.stderr.decode("utf-8", "replace")
    lines = authorized.read_text(encoding="utf-8").splitlines()
    ours = [line for line in lines if "jarvis_device_agent.py" in line]
    assert len(ours) == 1, lines
    assert "AAAANEWKEYMATERIAL" in ours[0], ours[0]
    assert not any("AAAAOLDKEYMATERIAL" in line for line in lines), lines
    for line in unrelated:
        assert line in lines, (line, lines)
    assert [line for line in lines if line in unrelated] == unrelated, lines

    third = subprocess.run(["/bin/sh", str(INSTALLER), str(new_key)], env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
    assert third.returncode == 0
    assert "already contains" in third.stdout.decode("utf-8")
    assert len(authorized.read_text(encoding="utf-8").splitlines()) == len(unrelated) + 1


def test_a_double_forked_leftover_cannot_keep_the_device_busy(tmp_path):
    """rda3: a re-parented tool process holding the lock is cleared once every job ended."""
    env = make_env(tmp_path)
    daemon_file = tmp_path / "daemon.pid"
    with McpServer(env.env) as server:
        server.initialize()
        _, started = server.call(
            "agent_run",
            {
                "instruction": instruction_for(env, daemon_pid_file=str(daemon_file)),
                "workdir": str(env.workdir),
            },
        )
        job = wait_for_state(server, started["job_id"], {"completed", "failed", "timed_out"})
        assert job["state"] == "completed", job
        stray = int(daemon_file.read_text(encoding="utf-8").strip())
        # agent_job may already have cleared it; either way the device must be free.
        is_error, second = server.call(
            "agent_run", {"instruction": instruction_for(env), "workdir": str(env.workdir)}
        )
        assert not is_error, second
        assert wait_dead(stray), "the leftover still holds the lock"
        wait_for_state(server, second["job_id"], {"completed", "failed", "timed_out"})


def test_a_project_codex_config_in_the_workdir_refuses_the_run(tmp_path):
    """rda3: --ignore-user-config does not cover a .codex an earlier run wrote."""
    env = make_env(tmp_path)
    (env.workdir / ".codex").mkdir()
    with McpServer(env.env) as server:
        server.initialize()
        is_error, result = server.call(
            "agent_run", {"instruction": instruction_for(env), "workdir": str(env.workdir)}
        )
        assert is_error, result
        assert ".codex" in result["error"], result
        assert records(env) == [], "a job record was written for a refused run"


def assert_run_refused(env: SimpleNamespace, expected: str) -> dict:
    """agent_run must refuse with codex_not_verified and leave no record."""
    with McpServer(env.env) as server:
        server.initialize()
        is_error, result = server.call(
            "agent_run", {"instruction": instruction_for(env), "workdir": str(env.workdir)}
        )
        assert is_error, result
        assert result["error"].startswith("codex_not_verified"), result
        assert expected in result["error"], result
        assert records(env) == [], "a job record was written for a refused run"
        return result


def test_a_leftover_with_a_forged_argv_cannot_keep_the_device_busy(tmp_path):
    """rda4: argv is caller-controlled, so a matching argv does not mean "ours"."""
    env = make_env(tmp_path)
    forged_file = tmp_path / "forged.pid"
    with McpServer(env.env) as server:
        server.initialize()
        _, started = server.call(
            "agent_run",
            {
                "instruction": instruction_for(
                    env, forged_pid_file=str(forged_file), forged_argv0=str(AGENT)
                ),
                "workdir": str(env.workdir),
            },
        )
        job = wait_for_state(server, started["job_id"], {"completed", "failed", "timed_out"})
        assert job["state"] == "completed", job
        stray = int(forged_file.read_text(encoding="utf-8").strip())
        is_error, second = server.call(
            "agent_run", {"instruction": instruction_for(env), "workdir": str(env.workdir)}
        )
        assert not is_error, second
        assert wait_dead(stray), "the forged leftover still holds the lock"
        wait_for_state(server, second["job_id"], {"completed", "failed", "timed_out"})


def test_agent_run_refuses_without_a_codex_verification_record(tmp_path):
    """rda4: only a hand check on the real binary unlocks running."""
    env = make_env(tmp_path)
    (env.agent_home / VERIFY_NAME).unlink()
    with McpServer(env.env) as server:
        server.initialize()
        is_error, result = server.call(
            "agent_run", {"instruction": instruction_for(env), "workdir": str(env.workdir)}
        )
        assert is_error, result
        assert result["error"].startswith("codex_not_verified"), result
        assert records(env) == [], "a job record was written for a refused run"
        _, status = server.call("agent_status", {})
        assert status["codex_verified"] is False, status
        assert status["codex_verified_reason"].startswith("codex_not_verified"), status


def test_agent_run_refuses_when_the_verification_record_is_incomplete(tmp_path):
    env = make_env(tmp_path)
    write_codex_record(env.agent_home, env.codex, checks=VERIFY_CHECKS[:2])
    result = assert_run_refused(env, "checks missing")
    assert "project_codex_refused" in result["error"], result
    assert "stray_cleared" in result["error"], result


def test_agent_run_refuses_when_the_codex_version_moved(tmp_path):
    env = make_env(tmp_path)
    write_codex_record(env.agent_home, env.codex, version="codex-cli 0.0.0-previous")
    assert_run_refused(env, "retest")


def test_agent_run_refuses_a_corrupt_verification_record(tmp_path):
    env = make_env(tmp_path)
    (env.agent_home / VERIFY_NAME).write_text("{not json", encoding="utf-8")
    assert_run_refused(env, "not valid JSON")

