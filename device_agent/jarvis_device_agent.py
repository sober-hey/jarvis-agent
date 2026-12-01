#!/usr/bin/env python3
"""Device-side MCP stdio agent: run one Codex job at a time on this Mac.

Standard library only, Python 3.9 compatible (macOS system python3).

Transport
    Line-delimited JSON-RPC 2.0 on stdin/stdout, MCP protocol 2024-11-05.
    Only stdio is supported. The process is meant to be started by an SSH
    forced command (``restrict,command="..."``), so its PATH is narrow; tool
    lookup therefore searches the config file's ``extra_path`` entries first
    and then supplements PATH with /usr/local/bin and /opt/homebrew/bin.

Tools
    agent_status  machine name, tool paths/availability, current job.
    agent_run     validate workdir, take the cross-process lock, spawn a
                  detached supervisor, return a job id immediately.
    agent_job     state, exit code, output tail and changed files.

Durability
    The MCP process never waits for the job: a supervisor process in its own
    session owns the child, the timeout, the result file and the lock fd, so
    a dropped SSH connection (or; a killed MCP server) does not interrupt the
    job. A job record whose supervisor pid no longer matches its recorded
    start time is reported as ``unknown`` -- never as success.

Isolation
    workdir is realpath'd and must sit inside a realpath'd allowlist entry,
    which defeats ``..`` and symlink escapes. The Codex model is hard-coded
    and cannot be overridden by the caller; the instruction is written to the
    child's stdin, never to argv, and argv is a list (no shell).

    Codex itself is launched with ``--ignore-user-config`` so it does not read
    the operator's config.toml -- and therefore their MCP servers, plugins and
    browser/computer tools. The hosted web search tool is not governed by the
    sandbox's network_access flag, so it is disabled explicitly.

Timeout
    The supervisor kills the whole process tree, not just the process group:
    a descendant that called setsid() escapes killpg(), so the supervisor
    snapshots descendants before SIGTERM and again before SIGKILL. If the
    supervisor itself is killed -9, the orphaned Codex keeps the lock; any
    later tool call reclaims it once the job is past max_job_seconds.
"""

from __future__ import annotations

import ctypes
import errno
import fcntl
import json
import os
import re
import signal
import shutil
import socket
import subprocess
import sys
import time
import uuid

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "jarvis-device-agent"
SERVER_VERSION = "1.0"

# Engine and model come from the device's own config.json. A caller (the
# model at the other end of the bridge) must not be able to pick a different
# or weaker engine: agent_run rejects "engine" and "model" outright.
ENGINES = ("claude", "codex")
DEFAULT_ENGINE = "codex"
CODEX_SANDBOX = "workspace-write"

# Claude argv hardening. --settings is written per job; the sandbox is on,
# unsandboxed escapes are off, network is closed and the web tools are denied.
CLAUDE_PERMISSION_MODE = "acceptEdits"
CLAUDE_DENY_TOOLS = ("WebFetch", "WebSearch")
DEFAULT_MAX_TURNS = 40
HARD_MAX_TURNS = 200
CLAUDE_VERSION_TIMEOUT = 20
CLAUDE_SETTINGS_NAME = "claude-settings.json"
CLAUDE_CONFIG_SUBDIR = "claude-config"

DEFAULT_MAX_JOB_SECONDS = 1800
HARD_MAX_JOB_SECONDS = 1800  # 30 minutes: config may lower, never raise.
DEFAULT_MAX_TAIL_CHARS = 4000
HARD_MAX_TAIL_CHARS = 20000
DEFAULT_MAX_LOG_BYTES = 8 * 1024 * 1024
HARD_MAX_LOG_BYTES = 64 * 1024 * 1024
MAX_INSTRUCTION_CHARS = 20000

# A job is allowed max_job_seconds to finish; once that deadline has passed
# and its supervisor is gone, the record is an orphan. No extra grace: the
# supervisor writes started_at before spawning Codex, so the clock is shared.
ORPHAN_RECLAIM_GRACE_SECONDS = 0

# Codex argv hardening. The spelling comes from codex-cli 0.162.0's
# `codex exec --help` on this Mac. The tests below use a fake codex, so this
# does NOT prove the real CLI accepts them: recheck `codex --version` and
# `codex exec --help` on the device before relying on these flags.
CODEX_IGNORE_USER_CONFIG_FLAG = "--ignore-user-config"
CODEX_WEB_SEARCH_DISABLED = 'web_search="disabled"'
CODEX_CONFIG_FLAGS = ("-c", CODEX_WEB_SEARCH_DISABLED)

DEFAULT_ALLOWED_WORKDIRS = ["~/我的包装库"]
EXTRA_PATH_DEFAULTS = ["/usr/local/bin", "/opt/homebrew/bin", "/usr/bin", "/bin"]

# Codex jobs are the only reason to walk the workdir; VCS internals and
# dependency caches would swamp the changed-file list.
SKIP_DIR_NAMES = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", "dist", "build",
}
SNAPSHOT_LIMIT = 100000
CHANGED_FILES_LIMIT = 500

JOB_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

LOG_TRUNCATED_MARKER = b"\n[.. log truncated by jarvis-device-agent ..]\n"


class ConfigError(RuntimeError):
    """The on-disk configuration exists but cannot be trusted."""


class ToolError(RuntimeError):
    """A tool call failed in a way the caller should see as isError."""


# --------------------------------------------------------------------------
# Paths, config, environment
# --------------------------------------------------------------------------


def agent_home() -> str:
    override = os.environ.get("JARVIS_DEVICE_AGENT_HOME")
    if override:
        return os.path.abspath(os.path.expanduser(override))
    return os.path.join(os.path.expanduser("~"), ".jarvis-device-agent")


def jobs_dir() -> str:
    return os.path.join(agent_home(), "jobs")


def ensure_private_dir(path: str) -> str:
    os.makedirs(path, mode=0o700, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _as_int(value, name, low, high):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError("%s must be an integer" % name)
    if value < low:
        raise ConfigError("%s must be >= %d" % (name, low))
    return min(value, high)


def load_config():
    """Load and validate config.json; fail closed on malformed content."""
    path = os.path.join(agent_home(), "config.json")
    data = {}
    try:
        with open(path, "r", encoding="utf-8") as stream:
            data = json.load(stream)
    except FileNotFoundError:
        data = {}
    except (ValueError, UnicodeError) as exc:
        raise ConfigError("invalid config %s: %s" % (path, exc)) from exc
    except OSError as exc:
        raise ConfigError("cannot read config %s: %s" % (path, exc)) from exc
    if not isinstance(data, dict):
        raise ConfigError("config %s must be a JSON object" % path)

    allowed = data.get("allowed_workdirs", DEFAULT_ALLOWED_WORKDIRS)
    if not isinstance(allowed, list) or not allowed or any(
        not isinstance(item, str) or not item.strip() or "\x00" in item
        for item in allowed
    ):
        raise ConfigError("allowed_workdirs must be a non-empty list of paths")

    extra_path = data.get("extra_path", [])
    if not isinstance(extra_path, list) or any(
        not isinstance(item, str) or "\x00" in item for item in extra_path
    ):
        raise ConfigError("extra_path must be a list of paths")

    codex_path = data.get("codex_path")
    if codex_path is not None and (not isinstance(codex_path, str) or not codex_path):
        raise ConfigError("codex_path must be a non-empty string or null")

    # Which engine runs jobs is the device operator's decision, recorded here.
    # No caller-supplied value ever reaches these two fields.
    engine = data.get("engine", DEFAULT_ENGINE)
    if not isinstance(engine, str) or engine.strip().lower() not in ENGINES:
        raise ConfigError("engine must be one of: %s" % ", ".join(ENGINES))
    engine = engine.strip().lower()

    model = data.get("model")
    if model is not None and (not isinstance(model, str) or not model.strip()):
        raise ConfigError("model must be a non-empty string or null")
    if model is not None:
        model = model.strip()

    claude_path = data.get("claude_path")
    if claude_path is not None and (not isinstance(claude_path, str) or not claude_path):
        raise ConfigError("claude_path must be a non-empty string or null")

    max_turns = _as_int(
        data.get("max_turns", DEFAULT_MAX_TURNS), "max_turns", 1, HARD_MAX_TURNS,
    )

    # Base address and token live in a separate file; only the names listed in
    # env_allow are copied into the child environment, and values are never
    # written to a job record, a log or a status reply.
    env_file = data.get("env_file")
    if env_file is not None and (not isinstance(env_file, str) or not env_file.strip()):
        raise ConfigError("env_file must be a non-empty string or null")
    env_allow = data.get("env_allow", [])
    if not isinstance(env_allow, list) or any(
        not isinstance(name, str) or not name.strip() or "=" in name or "\x00" in name
        for name in env_allow
    ):
        raise ConfigError("env_allow must be a list of variable names")
    if env_allow and env_file is None:
        raise ConfigError("env_allow needs env_file")

    max_job_seconds = _as_int(
        data.get("max_job_seconds", DEFAULT_MAX_JOB_SECONDS),
        "max_job_seconds", 1, HARD_MAX_JOB_SECONDS,
    )
    max_tail_chars = _as_int(
        data.get("max_tail_chars", DEFAULT_MAX_TAIL_CHARS),
        "max_tail_chars", 100, HARD_MAX_TAIL_CHARS,
    )
    max_log_bytes = _as_int(
        data.get("max_log_bytes", DEFAULT_MAX_LOG_BYTES),
        "max_log_bytes", 65536, HARD_MAX_LOG_BYTES,
    )

    roots = []
    for item in allowed:
        roots.append(os.path.realpath(os.path.expanduser(item)))
    return {
        "path": path,
        "allowed_workdirs": roots,
        "extra_path": [os.path.expanduser(p) for p in extra_path],
        "codex_path": os.path.expanduser(codex_path) if codex_path else None,
        "claude_path": os.path.expanduser(claude_path) if claude_path else None,
        "engine": engine,
        "model": model,
        "max_turns": max_turns,
        "env_file": os.path.expanduser(env_file) if env_file else None,
        "env_allow": [name.strip() for name in env_allow],
        "max_job_seconds": max_job_seconds,
        "max_tail_chars": max_tail_chars,
        "max_log_bytes": max_log_bytes,
    }


def search_path(config) -> str:
    """PATH for tool lookup and for the child.

    Operator-declared ``extra_path`` comes first: under an SSH forced command
    PATH is a narrow system PATH, and a host binary must not shadow the tool
    the operator pinned for this device.
    """
    parts = []
    parts.extend(config["extra_path"])
    parts.extend(os.environ.get("PATH", "").split(os.pathsep))
    parts.extend(EXTRA_PATH_DEFAULTS)
    seen = []
    for part in parts:
        if part and part not in seen:
            seen.append(part)
    return os.pathsep.join(seen)


def child_env(config) -> dict:
    env = {
        "PATH": search_path(config),
        "HOME": os.path.expanduser("~"),
        "LANG": os.environ.get("LANG", "en_US.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", ""),
        "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
    }
    if not env["LC_ALL"]:
        env.pop("LC_ALL")
    return {key: value for key, value in env.items() if value}


def find_tool(name, config):
    for directory in search_path(config).split(os.pathsep):
        candidate = os.path.join(directory, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


CHROME_CANDIDATES = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "~/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
]


def find_chrome():
    for candidate in CHROME_CANDIDATES:
        path = os.path.expanduser(candidate)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def resolve_codex(config):
    """Return (path, error). config.codex_path wins; otherwise PATH lookup."""
    if config["codex_path"]:
        path = config["codex_path"]
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path, ""
        return None, "codex_path is not an executable file: %s" % path
    path = find_tool("codex", config)
    if path is None:
        return None, "codex not found in PATH"
    return path, ""


def resolve_claude(config):
    """Return (path, error). config.claude_path wins; otherwise PATH lookup."""
    if config["claude_path"]:
        path = config["claude_path"]
        if not os.path.isfile(path):
            return None, "configured claude_path does not exist: %s" % path
        if not os.access(path, os.X_OK):
            return None, "configured claude_path is not executable: %s" % path
        return path, ""
    path = find_tool("claude", config)
    if path is None:
        return None, "claude not found on PATH; set claude_path in config.json"
    return path, ""


def resolve_engine(engine, config):
    """(executable, error) for the engine named in config."""
    if engine == "claude":
        return resolve_claude(config)
    return resolve_codex(config)


# --------------------------------------------------------------------------
# Real-codex verification gate (rda4)
# --------------------------------------------------------------------------

# A fake codex only proves that the flags reach argv. Whether the real binary
# obeys them was checked by hand on the Air, and this record is the evidence:
# without it -- or against a different codex -- no job runs at all.
CODEX_VERIFY_FILE = "codex-verified.json"
CODEX_VERIFY_CHECKS = (
    "mcp_hidden",
    "web_search_off",
    "project_codex_refused",
    "stray_cleared",
)
CODEX_VERSION_TIMEOUT = 10


def codex_verified_path():
    return os.path.join(agent_home(), CODEX_VERIFY_FILE)


def codex_version(codex_path):
    """(version, error) from ``codex --version``, trimmed; times out in 10s."""
    try:
        completed = subprocess.run(
            [codex_path, "--version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=CODEX_VERSION_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return None, "codex --version timed out after %d seconds" % CODEX_VERSION_TIMEOUT
    except (OSError, subprocess.SubprocessError) as exc:
        return None, "cannot run codex --version: %s" % exc
    if completed.returncode != 0:
        return None, "codex --version exited %d" % completed.returncode
    version = completed.stdout.decode("utf-8", "replace").strip()
    if not version:
        return None, "codex --version printed nothing"
    return version, ""


def codex_verification(codex_path):
    """(ok, reason). Missing/incomplete record, bad JSON or version drift refuse."""
    path = codex_verified_path()
    try:
        record = read_json(path)
    except OSError:
        return False, "codex_not_verified: %s is missing; run the real-codex checks" % path
    except ValueError:
        return False, "codex_not_verified: %s is not valid JSON" % path
    if not isinstance(record, dict):
        return False, "codex_not_verified: %s must hold a JSON object" % path
    checks = record.get("checks")
    if not isinstance(checks, list):
        return False, "codex_not_verified: checks is missing in %s" % path
    missing = [name for name in CODEX_VERIFY_CHECKS if name not in checks]
    if missing:
        return False, "codex_not_verified: checks missing %s" % ", ".join(missing)
    recorded = record.get("codex_version")
    if not isinstance(recorded, str) or not recorded.strip():
        return False, "codex_not_verified: codex_version is missing in %s" % path
    version, error = codex_version(codex_path)
    if version is None:
        return False, "codex_not_verified: %s" % error
    if version != recorded.strip():
        return False, (
            "codex_not_verified: codex reports %r but the record says %r; retest"
            % (version, recorded.strip())
        )
    return True, ""


# --------------------------------------------------------------------------
# Real-claude verification gate
# --------------------------------------------------------------------------

# A fake claude only proves the flags reach argv. The three checks below were
# performed by hand on the Air against the real binary; the record is the
# evidence. Missing, corrupt, incomplete or version-drifted records refuse the
# run before any job record is written. install_mac.sh never creates this file.
CLAUDE_VERIFY_FILE = "claude-verified.json"
CLAUDE_VERIFY_CHECKS = ("network_off", "write_outside_refused", "mcp_hidden")


def claude_verified_path():
    return os.path.join(agent_home(), CLAUDE_VERIFY_FILE)


def claude_version(claude_path):
    """(banner, error) from ``claude --version``; the banner is compared verbatim."""
    try:
        completed = subprocess.run(
            [claude_path, "--version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=CLAUDE_VERSION_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return None, "claude --version timed out after %d seconds" % CLAUDE_VERSION_TIMEOUT
    except (OSError, subprocess.SubprocessError) as exc:
        return None, "cannot run claude --version: %s" % exc
    if completed.returncode != 0:
        return None, "claude --version exited %d" % completed.returncode
    banner = completed.stdout.decode("utf-8", "replace").strip()
    if not banner:
        return None, "claude --version printed nothing"
    return banner, ""


def claude_verification(claude_path):
    """(ok, reason) for claude-verified.json; any gap is a refusal."""
    path = claude_verified_path()
    prefix = "claude_not_verified: "
    try:
        record = read_json(path)
    except OSError:
        return False, prefix + "%s is missing; run the real-claude checks" % path
    except ValueError:
        return False, prefix + "%s is not valid JSON" % path
    if not isinstance(record, dict):
        return False, prefix + "%s must hold a JSON object" % path
    checks = record.get("checks")
    if not isinstance(checks, list):
        return False, prefix + "checks is missing in %s" % path
    missing = [name for name in CLAUDE_VERIFY_CHECKS if name not in checks]
    if missing:
        return False, prefix + "checks missing %s" % ", ".join(missing)
    recorded = record.get("claude_version")
    if not isinstance(recorded, str) or not recorded.strip():
        return False, prefix + "claude_version is missing in %s" % path
    verified_at = record.get("verified_at")
    if not isinstance(verified_at, str) or not verified_at.strip():
        return False, prefix + "verified_at is missing in %s" % path
    banner, error = claude_version(claude_path)
    if banner is None:
        return False, prefix + error
    if banner != recorded.strip():
        return False, prefix + (
            "claude reports %r but the record says %r; retest"
            % (banner, recorded.strip())
        )
    return True, ""


def claude_settings():
    """The per-job --settings payload: sandbox on, no escape, no network, no web."""
    return {
        "sandbox": {
            "enabled": True,
            "autoAllowBashIfSandboxed": True,
            "allowUnsandboxedCommands": False,
            "network": {"allowedDomains": []},
        },
        "permissions": {"deny": list(CLAUDE_DENY_TOOLS)},
    }


def read_env_file(path, names):
    """Values for ``names`` parsed from a KEY=VALUE file; never logged."""
    wanted = set(names)
    values = {}
    try:
        with open(path, "r", encoding="utf-8") as stream:
            lines = stream.read().splitlines()
    except OSError as exc:
        raise ConfigError("cannot read env_file %s: %s" % (path, exc.strerror or exc))
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        if key in wanted:
            values[key] = value.strip().strip('"').strip("'")
    missing = sorted(wanted - set(values))
    if missing:
        raise ConfigError("env_file %s is missing %s" % (path, ", ".join(missing)))
    return values


def claude_child_env(config, runtime_dir):
    """Whitelist-only environment for the claude child.

    Nothing from the operator's environment is inherited except the handful of
    base variables child_env() already allows; the base address and token are
    copied in from env_file by name and never appear in argv, logs or replies.
    """
    env = child_env(config)
    env["CLAUDE_CONFIG_DIR"] = runtime_dir
    env["DISABLE_TELEMETRY"] = "1"
    env["DISABLE_ERROR_REPORTING"] = "1"
    env["DISABLE_AUTOUPDATER"] = "1"
    if config["env_allow"]:
        env.update(read_env_file(config["env_file"], config["env_allow"]))
    return env


# --------------------------------------------------------------------------
# Job records
# --------------------------------------------------------------------------


def job_dir(job_id: str) -> str:
    if not isinstance(job_id, str) or not JOB_ID_RE.match(job_id):
        raise ToolError("invalid job_id")
    return os.path.join(jobs_dir(), job_id)


def job_record_path(job_id: str) -> str:
    return os.path.join(job_dir(job_id), "job.json")


def read_json(path):
    with open(path, "r", encoding="utf-8") as stream:
        return json.load(stream)


def write_json(path, payload):
    """Atomic 0600 JSON write (tmp name carries the pid: two writers possible)."""
    directory = os.path.dirname(path)
    tmp = os.path.join(directory, ".%s.tmp.%d" % (os.path.basename(path), os.getpid()))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def update_job_record(job_id: str, **fields):
    path = job_record_path(job_id)
    try:
        record = read_json(path)
    except (OSError, ValueError):
        record = {}
    record.update(fields)
    record["updated_at"] = time.time()
    write_json(path, record)
    return record


# --------------------------------------------------------------------------
# Process identity: pid plus start time, so a recycled pid is not "alive"
# --------------------------------------------------------------------------


def process_start(pid):
    """Return (alive, start_token). start_token is comparable across calls."""
    try:
        completed = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None, None
    text = completed.stdout.decode("utf-8", "replace").strip()
    if not text:
        return False, None
    try:
        return True, str(int(time.mktime(time.strptime(" ".join(text.split()), "%a %b %d %H:%M:%S %Y"))))
    except (ValueError, OverflowError):
        return True, " ".join(text.split())


def process_alive(pid):
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError as exc:
        if exc.errno == errno.EPERM:
            return True
        return False
    return True


# --------------------------------------------------------------------------
# Locking: one job at a time, across MCP connections
# --------------------------------------------------------------------------


def lock_path() -> str:
    return os.path.join(agent_home(), "run.lock")


def try_acquire_lock(config):
    """Non-blocking exclusive lock; returns fd or None when busy."""
    ensure_private_dir(agent_home())
    path = lock_path()
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    try:
        os.fchmod(fd, 0o600)
        os.ftruncate(fd, 0)
        os.write(fd, ("%d\n" % os.getpid()).encode("ascii"))
    except OSError:
        pass
    return fd


def _lock_holders():
    """PIDs (other than this one) with the lock file open; None if unknowable."""
    target = os.path.realpath(lock_path())
    me = os.getpid()
    holders = set()
    if os.path.isdir("/proc/self/fd"):
        for entry in os.listdir("/proc"):
            if not entry.isdigit() or int(entry) == me:
                continue
            fd_dir = os.path.join("/proc", entry, "fd")
            try:
                names = os.listdir(fd_dir)
            except OSError:
                continue
            for name in names:
                try:
                    if os.readlink(os.path.join(fd_dir, name)) == target:
                        holders.add(int(entry))
                        break
                except OSError:
                    continue
        return holders
    try:
        completed = subprocess.run(
            ["lsof", "-t", target],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    for line in completed.stdout.decode("ascii", "replace").split():
        if line.isdigit() and int(line) != me:
            holders.add(int(line))
    return holders


def _process_args(pid):
    try:
        completed = subprocess.run(
            ["ps", "-o", "args=", "-p", str(pid)],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return completed.stdout.decode("utf-8", "replace").strip()


_LIBPROC = None
_LIBPROC_LOADED = False


def _libproc():
    """libproc on macOS (proc_pidpath), loaded once; None if unavailable."""
    global _LIBPROC, _LIBPROC_LOADED
    if not _LIBPROC_LOADED:
        _LIBPROC_LOADED = True
        try:
            lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
            lib.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
            lib.proc_pidpath.restype = ctypes.c_int
        except (OSError, AttributeError):
            lib = None
        _LIBPROC = lib
    return _LIBPROC


def _process_exe(pid):
    """Real path of the program image behind a pid, or None if unknowable.

    This is the only unforgeable half of a process's identity: argv belongs to
    the caller. Linux answers from /proc. On macOS ``ps -o comm=`` is *not* the
    image -- a framework python reports the framework directory -- so the
    answer comes from libproc's proc_pidpath(3) instead.
    """
    try:
        image = os.readlink("/proc/%d/exe" % pid)
    except OSError:
        image = None
    if not image:
        if sys.platform != "darwin" or _libproc() is None:
            return None
        buffer = ctypes.create_string_buffer(4096)
        if _libproc().proc_pidpath(int(pid), buffer, 4096) <= 0:
            return None
        image = buffer.value.decode("utf-8", "replace")
    if not image:
        return None
    return os.path.realpath(image)


def _self_image():
    """This process's own image: what a sibling agent process must match."""
    return _process_exe(os.getpid()) or os.path.realpath(sys.executable)


def _agent_script():
    return os.path.realpath(os.path.abspath(__file__))


def _process_argv(pid):
    """argv of a pid split into elements, or None if unknowable.

    Only Linux /proc keeps the elements apart (NUL). The macOS fallback is
    ``ps -o args=``, which joins argv with single spaces, so a path that
    contains a space cannot be split back apart: callers must treat a near
    miss there as unknown, never as "not ours".
    """
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as stream:
            raw = stream.read()
    except OSError:
        raw = None
    if raw:
        return [part.decode("utf-8", "replace") for part in raw.split(b"\x00") if part]
    args = _process_args(pid)
    if not args:
        return None
    return args.split()


def _is_agent_process(pid):
    """True = this agent's own process, False = not ours, None = unknowable.

    A substring search over argv is forgeable (``exec -a``/``bash -c``), so the
    verdict needs two independent facts: the program image must be this one
    (compared image to image -- ``sys.executable`` can name a symlink the
    kernel never exec'd), and the script argument must be this file.
    """
    if pid == os.getpid():
        return True
    image = _process_exe(pid)
    if image is None:
        return None
    if image != _self_image():
        return False
    script = _agent_script()
    argv = _process_argv(pid)
    if not argv or len(argv) < 2:
        return None
    if os.path.realpath(argv[1]) == script:
        return True
    if " " in script and script in " ".join(argv):
        # ``ps`` joined argv with spaces, so our own path cannot be split
        # back out; a match that cannot be ruled out is not a licence to kill.
        return None
    return False


_STRAY_REPORT = {"killed": [], "unknown_holders": []}


def last_stray_report():
    """Outcome of the most recent stray sweep (surfaced by agent_status)."""
    return {
        "killed": list(_STRAY_REPORT["killed"]),
        "unknown_holders": list(_STRAY_REPORT["unknown_holders"]),
    }


def release_stray_lock_holders(config):
    """Kill leftovers that keep the lock after every job has ended (rda3/rda4).

    A tool command that double-forks or nohups itself is re-parented away from
    Codex, so no process-tree walk finds it, yet it inherited the lock fd and
    would keep the device busy forever. Only runs when no job record is
    starting or running; this agent's own processes (MCP server, supervisor)
    are never touched, so a job that is just being set up is safe.

    A holder whose identity cannot be read is left alone and reported under
    ``unknown_holders`` -- guessing there could kill the operator's shell.
    """
    report = {"killed": [], "unknown_holders": []}
    if lock_is_held(config) and latest_active_job() is None:
        holders = _lock_holders()

        for pid in sorted(holders or ()):
            verdict = _is_agent_process(pid)
            if verdict is None:
                report["unknown_holders"].append(pid)
                continue
            if verdict:
                continue
            try:
                os.kill(pid, signal.SIGKILL)
                report["killed"].append(pid)
            except OSError:
                continue
    _STRAY_REPORT["killed"] = report["killed"]
    _STRAY_REPORT["unknown_holders"] = report["unknown_holders"]
    return report


def _project_agent_config(workdir):
    """``workdir`` 自己里面的 ``.claude`` / ``.codex``，没有就 None。

    --ignore-user-config only skips $CODEX_HOME/config.toml, and Claude reads
    .claude from the project. Either one can be written by an earlier run
    **inside the workdir** and would feed the next one, so its presence refuses
    the run. The check happens before anything is created.

    只查 workdir 自己：原来一路往上走到 $HOME，于是 Sir 机器上本来就存在的
    /Users/sober/.claude 会让任何一次 run 都被拒
    （实测：refusing to run: /Users/sober/.claude would configure the engine）。
    用户自己的 ~/.claude 是**有意配置**，不是上次跑出来的残留。
    """
    current = os.path.realpath(workdir)
    for name in (".claude", ".codex"):
        candidate = os.path.join(current, name)
        if os.path.lexists(candidate):
            return candidate
    return None


def clear_workdir_claude_state(workdir):
    """Remove a .claude a finished run created, so the next job starts clean."""
    target = os.path.join(workdir, ".claude")
    if not os.path.lexists(target):
        return
    real_workdir = os.path.realpath(workdir)
    real_target = os.path.realpath(target)
    if os.path.dirname(real_target) != real_workdir:
        return  # a symlink pointing elsewhere: never delete through it
    try:
        if os.path.islink(target) or not os.path.isdir(real_target):
            os.unlink(target)
        else:
            shutil.rmtree(real_target, ignore_errors=True)
    except OSError:
        pass


def lock_is_held(config) -> bool:
    """Probe the lock from another fd without disturbing a holder."""
    path = lock_path()
    try:
        fd = os.open(path, os.O_RDWR)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


# --------------------------------------------------------------------------
# Workdir policy
# --------------------------------------------------------------------------


def resolve_workdir(raw, config):
    if not isinstance(raw, str) or not raw.strip():
        raise ToolError("workdir must be a non-empty string")
    if "\x00" in raw:
        raise ToolError("workdir contains NUL")
    expanded = os.path.expanduser(raw.strip())
    if not os.path.isabs(expanded):
        raise ToolError("workdir must be an absolute path")
    real = os.path.realpath(expanded)  # resolves '..' and every symlink
    if not os.path.isdir(real):
        raise ToolError("workdir is not a directory: %s" % real)
    for root in config["allowed_workdirs"]:
        if real == root or real.startswith(root.rstrip(os.sep) + os.sep):
            return real
    raise ToolError(
        "workdir is outside the allowed roots: %s (allowed: %s)"
        % (real, ", ".join(config["allowed_workdirs"]))
    )


# --------------------------------------------------------------------------
# Snapshot / changed files
# --------------------------------------------------------------------------


def snapshot_workdir(root):
    """Set of relative paths, bounded; returns (paths, truncated)."""
    paths = set()
    truncated = False
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [name for name in dirnames if name not in SKIP_DIR_NAMES]
        for name in filenames:
            if len(paths) >= SNAPSHOT_LIMIT:
                return paths, True
            try:
                paths.add(os.path.relpath(os.path.join(dirpath, name), root))
            except (OSError, ValueError):
                continue
    return paths, truncated


def changed_files(root, baseline_path, started):
    """Compare the tree against the start-of-job baseline (paths) and mtime."""
    try:
        with open(baseline_path, "r", encoding="utf-8") as stream:
            baseline = set(line.rstrip("\n") for line in stream if line)
    except OSError:
        baseline = set()
    added = []
    modified = []
    truncated = False
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        if truncated:
            break
        dirnames[:] = [name for name in dirnames if name not in SKIP_DIR_NAMES]
        for name in filenames:
            if len(added) + len(modified) >= CHANGED_FILES_LIMIT:
                truncated = True
                break
            absolute = os.path.join(dirpath, name)
            try:
                rel = os.path.relpath(absolute, root)
                stat_result = os.lstat(absolute)
            except (OSError, ValueError):
                continue
            if rel in baseline and stat_result.st_mtime < started:
                continue
            entry = {"path": rel, "size": stat_result.st_size, "mtime": int(stat_result.st_mtime)}
            (modified if rel in baseline else added).append(entry)
    changed = sorted(added + modified, key=lambda item: (-item["mtime"], item["path"]))
    return {
        "files": changed,
        "added_count": len(added),
        "modified_count": len(modified),
        "truncated": truncated,
    }


# --------------------------------------------------------------------------
# Supervisor: owns the child, the timeout, the lock fd and the result
# --------------------------------------------------------------------------


def _kill_group(pid, sig):
    if not pid:
        return False
    try:
        os.killpg(pid, sig)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        try:
            os.kill(pid, sig)
            return True
        except OSError:
            return False
    except OSError:
        return False


def process_table():
    """Mapping pid -> ppid, from a single bounded ps call."""
    try:
        completed = subprocess.run(
            ["ps", "-axo", "pid=,ppid="],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    table = {}
    for line in completed.stdout.decode("ascii", "replace").splitlines():
        fields = line.split()
        if len(fields) != 2:
            continue
        try:
            table[int(fields[0])] = int(fields[1])
        except ValueError:
            continue
    return table


def descendant_pids(root_pid, table=None):
    """Every pid below root_pid, breadth first. ps failure yields []."""
    if not isinstance(root_pid, int) or isinstance(root_pid, bool) or root_pid <= 0:
        return []
    table = process_table() if table is None else table
    children = {}
    for pid, ppid in table.items():
        children.setdefault(ppid, []).append(pid)
    found = []
    queue = [root_pid]
    while queue:
        parent = queue.pop(0)
        for child in children.get(parent, ()):
            if child in found:
                continue
            found.append(child)
            queue.append(child)
    return found


def _signal_pids(pids, sig):
    """Signal exact pids; never let one dead pid abort the rest."""
    for pid in sorted(set(pids), reverse=True):
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            continue
        try:
            os.kill(pid, sig)
        except OSError:
            pass


def kill_process_tree(pid, sig, known=None):
    """killpg plus every descendant, including ones that escaped via setsid().

    The snapshot must happen before the leader dies: after that an escaped
    grandchild is reparented to launchd and can no longer be attributed to us.
    ``known`` carries earlier snapshots across the SIGTERM -> SIGKILL gap.
    """
    victims = set(known or ())
    victims.update(descendant_pids(pid))
    _kill_group(pid, sig)
    _signal_pids(victims, sig)
    return victims


REDACTED_MARK = "[已脱敏]"

_REDACT_PATTERNS = (
    re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
        re.DOTALL,
    ),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"\bghp_[A-Za-z0-9]{8,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{8,}"),
    re.compile(r"\bxox[abposr]-[A-Za-z0-9\-]{8,}"),
    re.compile(r"\bAKIA[0-9A-Z]{12,}"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-+/=]{8,}"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"),
)
_HIGH_ENTROPY = re.compile(r"[A-Za-z0-9+/=_\-]{40,}")


def _looks_secret(run):
    """A long run is treated as secret only when it mixes letters and digits."""
    return bool(re.search(r"[A-Za-z]", run)) and bool(re.search(r"[0-9]", run))


def redact(text):
    """Scrub credential-shaped substrings. Returns (clean_text, redacted_count)."""
    if not isinstance(text, str) or not text:
        return text, 0
    count = 0
    clean = text
    for pattern in _REDACT_PATTERNS:
        clean, hits = pattern.subn(REDACTED_MARK, clean)
        count += hits

    def _sub(match):
        nonlocal count
        if _looks_secret(match.group(0)):
            count += 1
            return REDACTED_MARK
        return match.group(0)

    clean = _HIGH_ENTROPY.sub(_sub, clean)
    return clean, count


def read_tail(path, limit_chars):
    try:
        size = os.path.getsize(path)
    except OSError:
        return "", False
    window = max(limit_chars * 4, 4096)
    try:
        with open(path, "rb") as stream:
            if size > window:
                stream.seek(size - window)
            data = stream.read()
    except OSError:
        return "", False
    text = data.decode("utf-8", "replace")
    truncated = size > window or len(text) > limit_chars
    return text[-limit_chars:], truncated


def trim_log(path, max_bytes):
    try:
        size = os.path.getsize(path)
    except OSError:
        return
    if size <= max_bytes:
        return
    keep = max(max_bytes - len(LOG_TRUNCATED_MARKER), 1024)
    try:
        with open(path, "rb") as stream:
            stream.seek(size - keep)
            tail = stream.read()
        with open(path, "wb") as stream:
            stream.write(LOG_TRUNCATED_MARKER)
            stream.write(tail)
        os.chmod(path, 0o600)
    except OSError:
        return


def codex_command(executable, workdir, config):
    """argv for ``codex exec``: fixed sandbox, no user config, model from config."""
    argv = [
        executable, "exec",
        # Never read the operator's config.toml: it can add MCP servers,
        # plugins and browser/computer tools that run outside the sandbox.
        CODEX_IGNORE_USER_CONFIG_FLAG,
    ]
    if config["model"]:
        argv += ["-m", config["model"]]
    argv += [
        "-s", CODEX_SANDBOX,
        "-c", "sandbox_workspace_write.network_access=false",
        # Sandbox network access does not cover Codex's hosted web search.
        *CODEX_CONFIG_FLAGS,
        "-C", workdir,
        "--skip-git-repo-check",
    ]
    return argv


def claude_command(job_id, executable, workdir, instruction, config):
    """(argv, env, stdin_text) for ``claude -p``.

    The settings file and CLAUDE_CONFIG_DIR live in the job directory, so no
    state carries over to the next job and the operator's own ~/.claude is
    never read or written. The prompt rides in argv, so stdin stays empty.
    """
    directory = ensure_private_dir(job_dir(job_id))
    runtime_dir = ensure_private_dir(os.path.join(directory, CLAUDE_CONFIG_SUBDIR))
    settings_path = os.path.join(directory, CLAUDE_SETTINGS_NAME)
    write_json(settings_path, claude_settings())
    os.chmod(settings_path, 0o600)
    argv = [executable, "-p", instruction]
    if config["model"]:
        argv += ["--model", config["model"]]
    argv += [
        "--settings", settings_path,
        "--permission-mode", CLAUDE_PERMISSION_MODE,
        # No MCP servers at all: no user scope, no project scope.
        "--strict-mcp-config",
        "--output-format", "json",
        "--max-turns", str(config["max_turns"]),
    ]
    return argv, claude_child_env(config, runtime_dir), ""


def supervise(job_id, record, config, lock_fd):
    """Run one Codex job to completion. Executed in a detached process."""
    directory = job_dir(job_id)
    log_path = os.path.join(directory, "log.txt")
    baseline_path = os.path.join(directory, "baseline.txt")
    workdir = record["workdir"]
    started = time.time()

    try:
        with open(os.path.join(directory, "instruction.txt"), "r", encoding="utf-8") as stream:
            instruction = stream.read()
    except OSError as exc:
        update_job_record(
            job_id, state="unknown", finished_at=time.time(),
            error="cannot read instruction: %s" % exc,
        )
        return

    paths, snapshot_truncated = snapshot_workdir(workdir)
    try:
        fd = os.open(baseline_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            for rel in sorted(paths):
                stream.write(rel + "\n")
    except OSError:
        snapshot_truncated = True

    engine = config["engine"]
    executable, resolve_error = resolve_engine(engine, config)
    if executable is None:
        update_job_record(
            job_id, state="failed", exit_code=None, started_at=started,
            finished_at=time.time(), error=resolve_error, pid=os.getpid(),
        )
        return

    if engine == "claude":
        try:
            argv, child_environment, stdin_text = claude_command(
                job_id, executable, workdir, instruction, config,
            )
        except (ConfigError, OSError) as exc:
            # A broken env_file or settings write fails this job, not the agent.
            update_job_record(
                job_id, state="failed", exit_code=None, started_at=started,
                finished_at=time.time(), error=str(exc), pid=os.getpid(),
            )
            return
    else:
        argv = codex_command(executable, workdir, config)
        child_environment = child_env(config)
        stdin_text = instruction
    log_fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    log_stream = os.fdopen(log_fd, "wb")
    process = None
    timed_out = False
    exit_code = None
    error = ""
    victims = set()
    try:
        process = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=log_stream,
            stderr=subprocess.STDOUT,
            cwd=workdir,
            env=child_environment,
            start_new_session=True,  # own process group: group kill is exact
            close_fds=True,
            # The lock rides along into codex: if this supervisor is killed -9,
            # the child keeps the flock alive, so a second job still sees busy.
            pass_fds=(lock_fd,),
        )
        update_job_record(
            job_id, state="running", pid=os.getpid(),
            pid_start=process_start(os.getpid())[1],
            codex_pid=process.pid, codex_start=process_start(process.pid)[1],
            started_at=started,
        )
        try:
            process.stdin.write(stdin_text.encode("utf-8"))
            process.stdin.close()
        except (BrokenPipeError, OSError):
            pass
        try:
            exit_code = process.wait(timeout=config["max_job_seconds"])
        except subprocess.TimeoutExpired:
            timed_out = True
            # Snapshot descendants before killing the leader: a grandchild
            # that called setsid() is no longer in our process group, and once
            # codex dies it reparents to launchd and we lose the link.
            victims = kill_process_tree(process.pid, signal.SIGTERM)
            try:
                exit_code = process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass
            # Always escalate: a descendant that ignores SIGTERM must die too.
            victims = kill_process_tree(process.pid, signal.SIGKILL, victims)
            try:
                exit_code = process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                exit_code = None
        finally:
            if victims or (process is not None and process.poll() is None):
                kill_process_tree(process.pid, signal.SIGKILL, victims)
    except OSError as exc:
        error = "cannot start %s: %s" % (engine, exc)
    finally:
        try:
            log_stream.close()
        except OSError:
            pass

    if engine == "claude":
        # The run is over (finished or killed): a .claude it wrote in the
        # workdir must not be read by the next job, so it is removed here.
        clear_workdir_claude_state(workdir)

    trim_log(log_path, config["max_log_bytes"])
    report = changed_files(workdir, baseline_path, started)
    if timed_out:
        state = "timed_out"
    elif error:
        state = "failed"
    elif exit_code == 0:
        state = "completed"
    else:
        state = "failed"
    update_job_record(
        job_id,
        state=state,
        exit_code=exit_code,
        finished_at=time.time(),
        duration_seconds=round(time.time() - started, 3),
        timed_out=timed_out,
        error=error,
        files=report["files"],
        added_count=report["added_count"],
        modified_count=report["modified_count"],
        files_truncated=report["truncated"] or snapshot_truncated,
        log_bytes=os.path.getsize(log_path) if os.path.exists(log_path) else 0,
    )


def supervisor_main(job_id, lock_fd):
    """Entry point for --supervise. Holds lock_fd until the job is recorded."""
    try:
        config = load_config()
    except ConfigError as exc:
        update_job_record(job_id, state="unknown", error=str(exc), finished_at=time.time())
        return 2
    try:
        record = read_json(job_record_path(job_id))
    except (OSError, ValueError) as exc:
        update_job_record(job_id, state="unknown", error="cannot read record: %s" % exc)
        return 2
    try:
        supervise(job_id, record, config, lock_fd)
    except BaseException as exc:  # never leave "running" behind silently
        try:
            update_job_record(
                job_id, state="unknown", finished_at=time.time(),
                error="supervisor crashed: %s: %s" % (type(exc).__name__, exc),
            )
        except Exception:
            pass
        raise
    finally:
        # Releasing the lock is the last act: exit closes any descriptor.
        try:
            os.close(lock_fd)
        except OSError:
            pass
    return 0


# --------------------------------------------------------------------------
# Tool implementations
# --------------------------------------------------------------------------


def running_jobs(config):
    """Records whose supervisor still holds a matching pid/start time."""
    result = []
    directory = jobs_dir()
    try:
        names = os.listdir(directory)
    except OSError:
        return result
    names.sort(reverse=True)
    for name in names[:50]:
        if not JOB_ID_RE.match(name):
            continue
        try:
            record = read_json(os.path.join(directory, name, "job.json"))
        except (OSError, ValueError):
            continue
        if record.get("state") not in ("starting", "running"):
            continue
        pid = record.get("pid")
        alive, start = process_start(pid) if isinstance(pid, int) else (False, None)
        if alive and start and record.get("pid_start") and start == record["pid_start"]:
            result.append({
                "job_id": name,
                "state": record.get("state"),
                "started_at": record.get("started_at"),
                "workdir": record.get("workdir"),
                "codex_pid": record.get("codex_pid"),
            })
    return result


def latest_active_job():
    """Newest record that still claims starting/running (pid check aside)."""
    directory = jobs_dir()
    try:
        names = sorted(os.listdir(directory), reverse=True)
    except OSError:
        return None
    for name in names[:20]:
        if not JOB_ID_RE.match(name):
            continue
        try:
            record = read_json(os.path.join(directory, name, "job.json"))
        except (OSError, ValueError):
            continue
        if record.get("state") in ("starting", "running"):
            return name
    return None


def _record_supervisor_alive(record):
    pid = record.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool):
        return False
    alive, start = process_start(pid)
    expected = record.get("pid_start")
    return bool(alive and start and expected and start == expected)


def _record_codex_alive(record):
    pid = record.get("codex_pid")
    if not isinstance(pid, int) or isinstance(pid, bool):
        return False
    alive, start = process_start(pid)
    if not alive:
        return False
    expected = record.get("codex_start")
    if expected and start and start != expected:
        return False
    return bool(expected)


def reap_expired_orphans(config):
    """Reclaim Codex trees whose supervisor died before the timeout could fire.

    A supervisor killed -9 cannot enforce max_job_seconds; its Codex child keeps
    running and holds the inherited lock fd forever. On any later status/run
    call we observe that the record is past the deadline, verify the supervisor
    is really gone, kill the recorded Codex tree and turn the record into
    timed_out so the lock can be acquired again.
    """
    reaped = []
    now = time.time()
    deadline = float(config["max_job_seconds"]) + ORPHAN_RECLAIM_GRACE_SECONDS
    directory = jobs_dir()
    try:
        names = sorted(os.listdir(directory), reverse=True)
    except OSError:
        return reaped
    for name in names[:50]:
        if not JOB_ID_RE.match(name):
            continue
        try:
            record = read_json(os.path.join(directory, name, "job.json"))
        except (OSError, ValueError):
            continue
        if record.get("state") not in ("starting", "running"):
            continue
        started = record.get("started_at") or record.get("created_at") or record.get("updated_at")
        if not isinstance(started, (int, float)) or isinstance(started, bool):
            continue
        if now - started <= deadline:
            continue
        # ps failing is not evidence that anything died: leave the record for
        # the next call instead of turning it into a state nobody revisits.
        for key in ("pid", "codex_pid"):
            value = record.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                if process_start(value)[0] is None:
                    break
        else:
            value = None
        if value is not None and process_start(value)[0] is None:
            continue
        if _record_supervisor_alive(record):
            continue  # the supervisor is alive and owns its own timeout
        # The supervisor records its result before exiting. It may have done
        # so during the process checks above; never overwrite that final result
        # using the running snapshot we read before checking its identity.
        try:
            record = read_json(os.path.join(directory, name, "job.json"))
        except (OSError, ValueError):
            continue
        if record.get("state") not in ("starting", "running"):
            continue
        codex_pid = record.get("codex_pid")
        codex_alive = _record_codex_alive(record)
        if codex_alive:
            victims = kill_process_tree(codex_pid, signal.SIGTERM)
            time.sleep(0.2)
            kill_process_tree(codex_pid, signal.SIGKILL, victims)
            # Give launchd a moment to reap a killed child before we decide
            # whether the record may claim timed_out.
            for _ in range(50):
                if not _record_codex_alive(record):
                    break
                time.sleep(0.05)
            state = "timed_out"
            error = "orphaned job exceeded max_job_seconds; process tree reclaimed"
        else:
            state = "unknown"
            error = "supervisor disappeared after max_job_seconds; no live codex to reclaim"
        # A live codex can briefly survive SIGTERM; only claim timed_out once
        # it is really gone, otherwise the lock may still be held.
        if codex_alive and _record_codex_alive(record):
            state = "unknown"
            error = "orphaned codex survived SIGKILL; process tree may still be alive"
        finished = time.time()
        update_job_record(
            name,
            state=state,
            exit_code=None,
            finished_at=finished,
            duration_seconds=round(finished - started, 3),
            timed_out=state == "timed_out",
            reclaimed=state == "timed_out",
            error=error,
        )
        reaped.append(name)
    release_stray_lock_holders(config)
    return reaped


def tool_agent_status(arguments):
    if arguments:
        raise ToolError("agent_status takes no arguments")
    config = load_config()
    reap_expired_orphans(config)
    codex_path, codex_error = resolve_codex(config)
    if codex_path is None:
        codex_ok, codex_reason = False, codex_error
    else:
        codex_ok, codex_reason = codex_verification(codex_path)
    claude_path, claude_error = resolve_claude(config)
    if claude_path is None:
        claude_ok, claude_reason = False, claude_error
    else:
        claude_ok, claude_reason = claude_verification(claude_path)
    engine = config["engine"]
    if engine == "claude":
        engine_verified, engine_reason = claude_ok, claude_reason
    else:
        engine_verified, engine_reason = codex_ok, codex_reason
    stray = last_stray_report()
    tools = {
        "node": {"available": find_tool("node", config) is not None, "path": find_tool("node", config)},
        "ffmpeg": {"available": find_tool("ffmpeg", config) is not None, "path": find_tool("ffmpeg", config)},
        "chrome": {"available": find_chrome() is not None, "path": find_chrome()},
        "codex": {"available": codex_path is not None, "path": codex_path, "error": codex_error},
        "claude": {
            "available": claude_path is not None, "path": claude_path,
            "error": claude_error, "permission_mode": CLAUDE_PERMISSION_MODE,
            "max_turns": config["max_turns"],
        },
    }
    active = running_jobs(config)
    held = lock_is_held(config)
    if not active and held:
        # The lock is authoritative: a record that merely *claims* to run but
        # whose pid cannot be verified is not shown as this agent's job.
        fallback = latest_active_job()
        if fallback:
            active = [{"job_id": fallback, "state": "starting", "started_at": None,
                       "workdir": None, "codex_pid": None}]
    return {
        "hostname": socket.gethostname(),
        "platform": sys.platform,
        "python": sys.version.split()[0],
        "agent": {"name": SERVER_NAME, "version": SERVER_VERSION, "pid": os.getpid(),
                  "protocol": PROTOCOL_VERSION},
        "tools": tools,
        "current_job": active[0] if active else None,
        "busy": bool(active) or held,
        "limits": {
            "max_job_seconds": config["max_job_seconds"],
            "max_tail_chars": config["max_tail_chars"],
            "max_log_bytes": config["max_log_bytes"],
        },
        "allowed_workdirs": config["allowed_workdirs"],
        "config_path": config["path"],
        "engine": {
            "name": engine,
            "model": config["model"],
            "overridable": False,
            "claude_permission_mode": CLAUDE_PERMISSION_MODE,
            "claude_max_turns": config["max_turns"],
        },
        "engine_verified": engine_verified,
        "engine_verified_reason": engine_reason,
        "codex": {"model": config["model"], "sandbox": CODEX_SANDBOX, "overridable": False},
        "codex_verified": codex_ok,
        "codex_verified_reason": codex_reason,
        "claude_verified": claude_ok,
        "claude_verified_reason": claude_reason,
        "unknown_holders": stray["unknown_holders"],
        "stray_killed": stray["killed"],
    }


def tool_agent_run(arguments):
    if not isinstance(arguments, dict):
        raise ToolError("arguments must be an object")
    unknown = sorted(set(arguments) - {"instruction", "workdir"})
    if unknown:
        # "engine" and "model" land here: only the device's config.json decides.
        raise ToolError(
            "unsupported argument(s): %s (engine and model are set in config.json)"
            % ", ".join(unknown)
        )
    instruction = arguments.get("instruction")
    if not isinstance(instruction, str) or not instruction.strip():
        raise ToolError("instruction must be a non-empty string")
    if "\x00" in instruction:
        raise ToolError("instruction contains NUL")
    if len(instruction) > MAX_INSTRUCTION_CHARS:
        raise ToolError("instruction exceeds %d characters" % MAX_INSTRUCTION_CHARS)

    config = load_config()
    reap_expired_orphans(config)
    workdir = resolve_workdir(arguments.get("workdir"), config)
    project_config = _project_agent_config(workdir)
    if project_config is not None:
        raise ToolError(
            "refusing to run: %s would configure the engine; remove it first"
            % project_config
        )
    engine = config["engine"]
    executable, resolve_error = resolve_engine(engine, config)
    if executable is None:
        raise ToolError(resolve_error)
    if engine == "claude":
        verified, verify_reason = claude_verification(executable)
    else:
        verified, verify_reason = codex_verification(executable)
    if not verified:
        # Refused before the lock and before any record: nothing to clean up.
        raise ToolError(verify_reason)

    if engine == "claude" and config["env_allow"]:
        try:
            # Fail before any record or lock: values are read and discarded.
            read_env_file(config["env_file"], config["env_allow"])
        except ConfigError as exc:
            raise ToolError(str(exc)) from exc

    ensure_private_dir(agent_home())
    ensure_private_dir(jobs_dir())
    lock_fd = try_acquire_lock(config)
    if lock_fd is None:
        active = running_jobs(config)
        detail = active[0]["job_id"] if active else (latest_active_job() or "unknown")
        raise ToolError("busy: another job is running (%s)" % detail)

    job_id = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + uuid.uuid4().hex[:8]
    directory = ensure_private_dir(job_dir(job_id))
    created = time.time()
    write_json(job_record_path(job_id), {
        "job_id": job_id,
        "state": "starting",
        "workdir": workdir,
        "created_at": created,
        "updated_at": created,
        "engine": engine,
        "model": config["model"],
        "instruction_chars": len(instruction),
    })
    instruction_path = os.path.join(directory, "instruction.txt")
    instruction_fd = os.open(instruction_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(instruction_fd, "w", encoding="utf-8") as stream:
        stream.write(instruction)

    supervisor_argv = [
        sys.executable, os.path.abspath(__file__),
        "--supervise", job_id, "--lock-fd", str(lock_fd),
    ]
    try:
        subprocess.Popen(
            supervisor_argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=child_env(config),
            start_new_session=True,  # survives MCP disconnect and server death
            close_fds=True,
            pass_fds=(lock_fd,),  # the child holds the only remaining lock ref
        )
    except OSError as exc:
        os.close(lock_fd)
        update_job_record(job_id, state="unknown", finished_at=time.time(),
                          error="cannot start supervisor: %s" % exc)
        raise ToolError("cannot start supervisor: %s" % exc) from exc
    finally:
        # Closing our copy does not release the flock: the supervisor still
        # holds the same open file description.
        try:
            os.close(lock_fd)
        except OSError:
            pass

    return {
        "job_id": job_id,
        "state": "starting",
        "workdir": workdir,
        "poll_with": "agent_job",
        "note": "job continues if this connection closes",
    }


def _reconcile(record):
    """Return (state, note). Never upgrades a dead record to success."""
    state = record.get("state")
    if state not in ("starting", "running"):
        return state, ""
    pid = record.get("pid")
    recorded_start = record.get("pid_start")
    alive, start = process_start(pid) if isinstance(pid, int) else (False, None)
    if alive and recorded_start and start and start == recorded_start:
        return state, ""
    if alive and recorded_start and start and start != recorded_start:
        return "unknown", "supervisor pid was reused by another process (start time differs)"
    if alive and not recorded_start:
        return "unknown", "supervisor start time was never recorded"
    if state == "starting" and not recorded_start:
        created = record.get("updated_at") or record.get("created_at") or 0
        if isinstance(created, (int, float)) and time.time() - created < 30:
            return "starting", "supervisor has not written its pid yet"
    return "unknown", "supervisor exited without recording a result"


def tool_agent_job(arguments):
    if not isinstance(arguments, dict):
        raise ToolError("arguments must be an object")
    unknown = sorted(set(arguments) - {"job_id"})
    if unknown:
        raise ToolError("unsupported argument(s): %s" % ", ".join(unknown))
    job_id = arguments.get("job_id")
    if not isinstance(job_id, str) or not JOB_ID_RE.match(job_id):
        raise ToolError("invalid job_id")
    config = load_config()
    reap_expired_orphans(config)
    directory = job_dir(job_id)
    path = job_record_path(job_id)
    try:
        record = read_json(path)
    except FileNotFoundError:
        raise ToolError("unknown job: %s" % job_id) from None
    except (OSError, ValueError) as exc:
        raise ToolError("cannot read job %s: %s" % (job_id, exc)) from exc

    state, note = _reconcile(record)
    if state != record.get("state"):
        # Report the reconciled view; the on-disk record is left untouched.
        pass
    log_path = os.path.join(directory, "log.txt")
    tail, tail_truncated = read_tail(log_path, config["max_tail_chars"])
    # Nothing leaves the device unscrubbed: the tail and the error text both
    # carry whatever the child printed, including anything it echoed.
    tail, tail_hits = redact(tail)
    error_text, error_hits = redact(record.get("error", "") or "")
    redacted_count = tail_hits + error_hits
    started = record.get("started_at")
    finished = record.get("finished_at")
    elapsed = None
    if isinstance(started, (int, float)):
        elapsed = round((finished if isinstance(finished, (int, float)) else time.time()) - started, 3)
    return {
        "job_id": job_id,
        "state": state,
        "note": note,
        "workdir": record.get("workdir"),
        "exit_code": record.get("exit_code"),
        "timed_out": bool(record.get("timed_out")),
        "reclaimed": bool(record.get("reclaimed")),
        "started_at": started,
        "finished_at": finished,
        "elapsed_seconds": elapsed,
        "error": error_text,
        "output_tail": tail,
        "output_truncated": tail_truncated,
        "redacted_count": redacted_count,
        "files": record.get("files", []),
        "added_count": record.get("added_count", 0),
        "modified_count": record.get("modified_count", 0),
        "files_truncated": bool(record.get("files_truncated")),
        "supervisor_pid": record.get("pid"),
        "codex_pid": record.get("codex_pid"),
    }


TOOLS = [
    {
        "name": "agent_status",
        "description": (
            "Report this device's hostname, whether node/ffmpeg/Chrome/codex are "
            "available and their absolute paths, the configured limits, and the "
            "currently running job (if any)."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "agent_run",
        "description": (
            "Start one background Codex job in an allowed workdir and return a "
            "job id immediately. The model is fixed server-side. Only one job "
            "runs at a time; a second call returns busy."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "instruction": {"type": "string", "minLength": 1, "maxLength": MAX_INSTRUCTION_CHARS},
                "workdir": {"type": "string", "minLength": 1},
            },
            "required": ["instruction", "workdir"],
            "additionalProperties": False,
        },
    },
    {
        "name": "agent_job",
        "description": (
            "Report a job's state, exit code, output tail and the files this job "
            "added or modified in its workdir. States: starting, running, "
            "completed, failed, timed_out, unknown."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "pattern": "^[A-Za-z0-9._-]{1,64}$"},
            },
            "required": ["job_id"],
            "additionalProperties": False,
        },
    },
]

HANDLERS = {
    "agent_status": tool_agent_status,
    "agent_run": tool_agent_run,
    "agent_job": tool_agent_job,
}


# --------------------------------------------------------------------------
# MCP stdio server
# --------------------------------------------------------------------------


def _tool_result(payload, is_error=False):
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
        "isError": bool(is_error),
    }


def _write(message):
    data = json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n"
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()


def _error(request_id, code, message):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def handle(message):
    """Return a response dict, or None for notifications."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _error(None, -32600, "Invalid Request")
    method = message.get("method")
    request_id = message.get("id")
    if not isinstance(method, str):
        return _error(request_id, -32600, "Invalid Request")
    if request_id is None:
        return None  # notification: initialized, cancelled, ...
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = message.get("params")
        if not isinstance(params, dict):
            return _error(request_id, -32602, "Invalid params")
        name = params.get("name")
        arguments = params.get("arguments", {})
        if name not in HANDLERS:
            return _error(request_id, -32602, "Unknown tool: %s" % name)
        if not isinstance(arguments, dict):
            return _error(request_id, -32602, "arguments must be an object")
        try:
            payload = HANDLERS[name](arguments)
            return {"jsonrpc": "2.0", "id": request_id, "result": _tool_result(payload)}
        except (ToolError, ConfigError) as exc:
            return {"jsonrpc": "2.0", "id": request_id, "result": _tool_result({"error": str(exc)}, True)}
        except Exception as exc:  # a bug must not kill the connection
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": _tool_result(
                    {"error": "internal error: %s: %s" % (type(exc).__name__, exc)}, True
                ),
            }
    return _error(request_id, -32601, "Method not found: %s" % method)


def serve():
    while True:
        try:
            line = sys.stdin.buffer.readline()
        except (KeyboardInterrupt, ValueError):
            break
        if not line:
            break
        if not line.strip():
            continue
        try:
            message = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            try:
                _write(_error(None, -32700, "Parse error"))
            except (BrokenPipeError, OSError):
                break
            continue
        try:
            response = handle(message)
            if response is not None:
                _write(response)
        except (BrokenPipeError, OSError):
            break
    return 0


def main(argv):
    if "--supervise" in argv:
        index = argv.index("--supervise")
        try:
            job_id = argv[index + 1]
            lock_fd = int(argv[argv.index("--lock-fd") + 1])
        except (IndexError, ValueError):
            return 2
        return supervisor_main(job_id, lock_fd)
    try:
        config = load_config()  # fail early with a clear message instead of per call
        reap_expired_orphans(config)
    except ConfigError as exc:
        sys.stderr.write("%s\n" % exc)
        return 2
    return serve()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
