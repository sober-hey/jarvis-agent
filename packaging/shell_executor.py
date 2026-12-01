"""Synchronous argv-based command execution (not a PTY/unified_exec session)."""

from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import NotRequired, TypedDict

import sandbox_backend
import subprocess_env

_MAX_OUTPUT = 65536  # 64 KB per captured stream — prevents OOM from runaway subprocesses
_TRUNCATION_MARKER = "\n[output truncated]\n"


def _cap(text: str) -> str:
    """Bound one captured stream to _MAX_OUTPUT, keeping both ends.

    The head alone is not enough: a failing command prints its summary (and a
    traceback ends) at the tail. Keep half the budget from each end and mark
    the cut, so tool_router's own head/tail cut still has a real tail to keep.
    """
    if len(text) <= _MAX_OUTPUT:
        return text
    budget = _MAX_OUTPUT - len(_TRUNCATION_MARKER)
    head = budget // 2
    tail = budget - head
    return text[:head] + _TRUNCATION_MARKER + text[-tail:]


def _cap_with_size(text: str) -> tuple[str, int]:
    """Return (bounded text, original length) so the loss can be reported."""
    return _cap(text), len(text)


def self_evaluate() -> dict[str, object]:
    """Describe execution boundaries without launching commands or probing hosts."""
    from datetime import UTC, datetime

    return {
        "module": "shell_executor",
        "domain": "synchronous argv execution with optional OS write sandbox and venv pip",
        "current_version": "shell=False subprocess runner with timeout and write restrictions (macOS Seatbelt or Linux bubblewrap)",
        "known_limitations": [
            "allowed_roots constrains cwd only; the argv safety guard cannot authorize arbitrary scripts or interpreters.",
            "Write sandbox requires macOS sandbox-exec or Linux bubblewrap and intentionally permits reads and network access; it is not secret isolation.",
            "Captured output is unbounded and timeout cleanup does not manage an entire descendant process group.",
            "pip_install executes trusted package code with normal user rights outside the write sandbox.",
        ],
        "improvement_directions": [
            "Bound stdout/stderr capture and add process-group-aware deadline cleanup.",
            "Define explicit read/network/resource policies and fail-closed platform backends before extending sandbox guarantees.",
        ],
        "last_evaluated_at": datetime.now(UTC).isoformat(),
    }


class ExecutionResult(TypedDict):
    stdout: str
    stderr: str
    exit_code: int
    duration_ms: float
    launched: bool
    timed_out: NotRequired[bool]
    # Present only when a stream exceeded _MAX_OUTPUT: the length the command
    # actually produced, so the audit can record the true loss.
    stdout_original_bytes: NotRequired[int]
    stderr_original_bytes: NotRequired[int]
    # Set only when check_safety itself rejected the command before anything
    # was launched; distinguishes a real security denial from every other
    # launched=False cause (missing binary, non-executable, bad cwd, ...),
    # which are known failures, not security rejections.
    rejected_by: NotRequired[str]


class SafetyResult(TypedDict):
    safe: bool
    reason: NotRequired[str]


class InstallResult(TypedDict):
    success: bool
    output: str
    launched: bool
    # Present whenever a subprocess for the probe or the install step was
    # actually run; absent only when nothing ran at all (e.g. a bad
    # venv_python path raised before any _run call).
    exit_code: NotRequired[int]


class ShellExecutor:
    """Execute argv without an implicit shell; roots constrain cwd, not file I/O."""

    def __init__(self, allowed_roots: list[Path] | None = None, default_timeout: int = 120) -> None:
        if default_timeout <= 0:
            raise ValueError("default_timeout must be positive")
        self.default_timeout = default_timeout
        self.allowed_roots = (
            None if allowed_roots is None else tuple(self._directory(p) for p in allowed_roots)
        )

    @staticmethod
    def _path(value: str | Path) -> Path:
        """Reject traversal and symlinks before canonicalizing a policy path."""
        raw = os.fspath(value)
        if not raw or "\x00" in raw or ".." in raw.split(os.sep):
            raise ValueError("invalid path")
        path = Path(os.path.abspath(os.path.expanduser(raw)))
        for component in (path, *path.parents):
            if component.is_symlink():
                raise ValueError(f"symlinks are not allowed: {component}")
        return path.resolve(strict=False)

    @classmethod
    def _directory(cls, value: str | Path) -> Path:
        path = cls._path(value)
        if not path.is_dir():
            raise ValueError(f"not a directory: {path}")
        return path

    def _cwd(self, cwd: str = "") -> Path:
        path = self._directory(cwd or os.getcwd())
        if self.allowed_roots is not None and not any(
            path.is_relative_to(root) for root in self.allowed_roots
        ):
            raise ValueError("working directory is outside allowed_roots")
        return path

    @staticmethod
    def _result(
        start: float,
        stdout: str = "",
        stderr: str = "",
        code: int = -1,
        *,
        launched: bool = False,
        timed_out: bool = False,
        rejected_by: str | None = None,
        dropped: dict[str, int] | None = None,
    ) -> ExecutionResult:
        result: ExecutionResult = {
            "stdout": stdout,
            "stderr": stderr,
            "exit_code": code,
            "duration_ms": (time.monotonic() - start) * 1000.0,
            "launched": launched,
        }
        for stream, original in (dropped or {}).items():
            if original > _MAX_OUTPUT:
                # Report the real size of what the command produced, so the
                # audit trail says "9 MB trimmed" instead of "65 KB".
                result[f"{stream}_original_bytes"] = original
        if timed_out:
            result["timed_out"] = True
        if rejected_by is not None:
            result["rejected_by"] = rejected_by
        return result

    def _run(
        self, argv: list[str], cwd: Path, timeout: int, env: dict[str, str] | None, start: float
    ) -> ExecutionResult:
        # start_new_session gives the child its own process group, so a deadline
        # can reclaim descendants too: subprocess.run(timeout=) only SIGKILLs the
        # direct child, and a backgrounded grandchild kept the pipes, the disk and
        # the network after we had already reported "timeout".
        try:
            process = subprocess.Popen(
                argv,
                cwd=cwd,
                env=env,
                shell=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                close_fds=True,
                start_new_session=True,
            )
        except FileNotFoundError as exc:
            # exec never found the target; nothing ran.
            return self._result(start, stderr=str(exc), code=127, launched=False)
        except PermissionError as exc:
            # exec was refused by the OS; nothing ran.
            return self._result(start, stderr=str(exc), code=126, launched=False)
        except OSError as exc:
            # Popen itself failed: the child never started.
            return self._result(start, stderr=str(exc), launched=False)
        except (TypeError, ValueError) as exc:
            return self._result(start, stderr=str(exc), launched=False)
        try:
            try:
                completed_out, completed_err = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                completed_out, completed_err = self._terminate_group(process)
                stdout, stdout_original = _cap_with_size(completed_out)
                stderr, stderr_original = _cap_with_size(completed_err)
                # The child actually started and ran until the deadline: a side
                # effect cannot be ruled out, unlike a rejection below.
                return self._result(
                    start,
                    stdout,
                    stderr or "timeout",
                    launched=True,
                    timed_out=True,
                    dropped={"stdout": stdout_original, "stderr": stderr_original},
                )
            stdout, stdout_original = _cap_with_size(completed_out)
            stderr, stderr_original = _cap_with_size(completed_err)
            return self._result(
                start,
                stdout,
                stderr,
                process.returncode,
                launched=True,
                dropped={"stdout": stdout_original, "stderr": stderr_original},
            )
        except OSError as exc:
            # A post-exec OSError (e.g. a communicate()-stage I/O failure) means
            # Popen already succeeded: the child may have had a side effect.
            return self._result(start, stderr=str(exc), launched=True)

    @staticmethod
    def _terminate_group(process: subprocess.Popen[str]) -> tuple[str, str]:
        """SIGTERM then SIGKILL the whole process group; return what was captured."""
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except OSError:
            pass
        try:
            return process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                return process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                return "", "timeout"

    def execute(
        self, command: str, cwd: str = "", timeout: int = 0, env: dict[str, str] | None = None
    ) -> ExecutionResult:
        """Run a trusted command; operators, pipes and expansions are literal argv.

        This method is not a filesystem sandbox. Use execute_sandboxed for
        kernel-enforced write restrictions. Environment overrides are merged.
        """
        start = time.monotonic()
        try:
            safety = self.check_safety(command)
            if not safety["safe"]:
                return self._result(
                    start,
                    stderr=safety.get("reason", "unsafe command"),
                    rejected_by="check_safety",
                )
            argv = shlex.split(command)
            if not argv:
                raise ValueError("empty command")
            limit = max(1, min(timeout or self.default_timeout, 300))
            directory = self._cwd(cwd)
            # Never inherit the full parent environment: only an allowlisted
            # locale/path/temp-dir base plus the caller's own (itself
            # credential-scrubbed) overrides ever reach the child.
            child_env = subprocess_env.scrubbed_env(env, home="sandbox")
        except (OSError, TypeError, ValueError) as exc:
            return self._result(start, stderr=str(exc))
        return self._run(argv, directory, limit, child_env, start)

    def execute_sandboxed(
        self, command: str, allowed_writes: list[str] | None = None, timeout: int = 60
    ) -> ExecutionResult:
        """Run in a disposable workspace with writable targets symlinked by name.

        Relative allowed_writes resolve against the caller's cwd. Their basename
        is the workspace alias; ambiguous duplicate names are rejected. Existing
        directories allow descendants; files/missing leaves allow that exact path.
        The disposable workspace is writable and discarded afterwards. Only listed
        host paths are writable. Reads/network stay allowed. On macOS Seatbelt and
        on Linux bubblewrap enforce writes (symlinks alone do NOT isolate); a
        host with neither fails closed. On Linux a granted file that does not
        exist yet is created empty for the bind mount and removed again if the
        command left it empty.
        This is not secret isolation, resource isolation or a PTY session.
        """
        start = time.monotonic()
        try:
            safety = self.check_safety(command)
            if not safety["safe"]:
                return self._result(
                    start,
                    stderr=safety.get("reason", "unsafe command"),
                    rejected_by="check_safety",
                )
            argv = shlex.split(command)
            if not argv:
                raise ValueError("empty command")
            limit = max(1, min(timeout or self.default_timeout, 300))
            self._cwd()
            targets: list[Path] = []
            names: set[str] = set()
            for value in allowed_writes or []:
                target = self._path(value)
                self._cwd(str(target if target.is_dir() else target.parent))
                if target.exists() and not (target.is_dir() or target.is_file()):
                    raise ValueError("writable targets must be regular files or directories")
                if target == Path("/") or not target.name or target.name in names:
                    raise ValueError("root target or duplicate sandbox alias")
                names.add(target.name)
                targets.append(target)
            seatbelt = sandbox_backend.available()
            if not seatbelt:
                return self._result(
                    start,
                    stderr=(
                        "sandbox unavailable: no OS sandbox backend on this platform "
                        f"({sandbox_backend.name()} is the only one)"
                    ),
                )
            created: list[Path] = []
            try:
                with tempfile.TemporaryDirectory(prefix="jarvis-shell-") as temporary:
                    workspace = Path(temporary).resolve()
                    for target in targets:
                        (workspace / target.name).symlink_to(
                            target, target_is_directory=target.is_dir()
                        )
                    child_env = subprocess_env.scrubbed_env(
                        {
                            "HOME": str(workspace),
                            "TMPDIR": str(workspace),
                            "PYTHONDONTWRITEBYTECODE": "1",
                        }
                    )
                    if seatbelt:
                        rules = [f"(subpath {json.dumps(str(workspace), ensure_ascii=False)})"]
                        for target in targets:
                            kind = "subpath" if target.is_dir() else "literal"
                            rules.append(
                                f"({kind} {json.dumps(str(target), ensure_ascii=False)})"
                            )
                        profile = "\n".join(
                            [
                                "(version 1)",
                                "(allow default)",
                                "(deny file-write*)",
                                "(allow file-write* " + " ".join(rules) + ")",
                            ]
                        )
                        sandbox_argv = ["/usr/bin/sandbox-exec", "-p", profile, *argv]
                    else:
                        # A bind mount needs an existing target; Seatbelt's literal
                        # grant also allowed creating that one missing leaf.
                        for target in targets:
                            if not target.exists():
                                target.touch(mode=0o600, exist_ok=False)
                                created.append(target)
                        sandbox_argv = sandbox_backend.wrap(
                            argv, writable=[workspace, *targets], network=True, chdir=workspace
                        )
                    return self._run(sandbox_argv, workspace, limit, child_env, start)
            finally:
                for path in created:
                    try:
                        if path.is_file() and not path.is_symlink() and path.stat().st_size == 0:
                            path.unlink()
                    except OSError:
                        pass
        except (OSError, TypeError, ValueError) as exc:
            return self._result(start, stderr=str(exc))

    def pip_install(self, package: str, venv_python: str = "") -> InstallResult:
        """Install one requirement/wheel using a verified venv's pip.

        Installation runs package code with normal user rights, not in the write
        sandbox. Call only for trusted packages. No implicit venv creation or
        ensurepip bootstrapping; an unavailable pip is reported as failure.
        """
        start = time.monotonic()
        try:
            if type(package) is not str or not package.strip() or package.startswith("-"):
                raise ValueError("package must be one requirement, not pip options")
            if "\x00" in package or "\n" in package or "\r" in package:
                raise ValueError("invalid package requirement")
            # Do not resolve the interpreter symlink: venv identity depends on
            # the invoked bin/python path, not on its base interpreter target.
            python = os.path.abspath(os.path.expanduser(venv_python or sys.executable))
            directory = self._cwd()
            # Allowlisted base env only; pip's own PIP_*/PYTHON* redirect
            # flags are never inherited either way, and -I isolates PYTHONPATH.
            child_env = subprocess_env.scrubbed_env({"PIP_CONFIG_FILE": os.devnull}, home="sandbox")
            probe = self._run(
                [python, "-I", "-c", "import sys; print(int(sys.prefix != sys.base_prefix))"],
                directory,
                self.default_timeout,
                child_env,
                start,
            )
            if probe["exit_code"] != 0 or probe["stdout"].strip() != "1":
                return {
                    "success": False,
                    "output": probe["stderr"] or "interpreter is not a venv",
                    "launched": probe["launched"],
                    "exit_code": probe["exit_code"],
                }
            result = self._run(
                [
                    python,
                    "-I",
                    "-m",
                    "pip",
                    "--disable-pip-version-check",
                    "--no-input",
                    "install",
                    "--no-user",
                    "--no-cache-dir",
                    "--",
                    package,
                ],
                directory,
                self.default_timeout,
                child_env,
                start,
            )
            return {
                "success": result["exit_code"] == 0,
                "output": result["stdout"] + result["stderr"],
                "launched": result["launched"],
                "exit_code": result["exit_code"],
            }
        except (OSError, TypeError, ValueError) as exc:
            return {"success": False, "output": str(exc), "launched": False}

    def check_safety(self, command: str) -> SafetyResult:
        """Best-effort destructive-command guard, NOT an authorization boundary.

        Arbitrary interpreters, scripts, aliases and network clients cannot be
        proven safe by inspecting argv. Kernel write policy is independent.
        """
        try:
            return self._check_command(command, 0)
        except (TypeError, ValueError) as exc:
            return {"safe": False, "reason": f"invalid command: {exc}"}

    def _check_command(self, command: str, depth: int) -> SafetyResult:
        if depth > 8:
            return {"safe": False, "reason": "command nesting too deep"}
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|\n")
        lexer.whitespace = " \t\r"
        lexer.whitespace_split = True
        lexer.commenters = ""
        segment: list[str] = []
        for token in [*lexer, ";"]:
            if token and all(char in ";&|\n" for char in token):
                if segment:
                    result = self._check_argv(segment, depth)
                    if not result["safe"]:
                        return result
                    segment = []
            else:
                segment.append(token)
        if not command.strip():
            return {"safe": False, "reason": "empty command"}
        return {"safe": True}

    def _check_argv(self, argv: list[str], depth: int) -> SafetyResult:
        name = Path(argv[0]).name
        args = argv[1:]
        if name in {"sudo", "doas"}:
            return {"safe": False, "reason": "requires sudo"}
        if name in {"env", "command", "exec", "nohup"}:
            while args and (args[0].startswith("-") or "=" in args[0]):
                if args[0] in {"-u", "--unset", "-C", "--chdir"}:
                    args = args[2:]
                else:
                    args = args[1:]
            return self._check_argv(args, depth) if args else {"safe": True}
        if name in {"sh", "bash", "zsh", "dash", "ksh", "fish"}:
            for index, arg in enumerate(args):
                if arg.startswith("-") and "c" in arg[1:] and index + 1 < len(args):
                    return self._check_command(args[index + 1], depth + 1)
        dangerous = {
            "dd",
            "shutdown",
            "reboot",
            "halt",
            "poweroff",
            "init",
            "telinit",
            "mkswap",
            "fdisk",
            "sfdisk",
            "parted",
            "newfs",
            "wipefs",
        }
        if name in dangerous or name.startswith(("mkfs", "newfs_")):
            return {"safe": False, "reason": f"dangerous command: {name}"}
        if name == "diskutil" and any(
            arg.lower().startswith(("erase", "partition", "secureerase", "reset")) for arg in args
        ):
            return {"safe": False, "reason": "destructive disk operation"}
        if name == "rm":
            flags = "".join(
                arg[1:] for arg in args if arg.startswith("-") and not arg.startswith("--")
            )
            recursive = "r" in flags.lower() or "--recursive" in args
            force = "f" in flags or "--force" in args
            targets = [arg for arg in args if not arg.startswith("-")]
            if (recursive and force) or any(os.path.abspath(target) == "/" for target in targets):
                return {"safe": False, "reason": "dangerous recursive removal or root target"}
        return {"safe": True}
