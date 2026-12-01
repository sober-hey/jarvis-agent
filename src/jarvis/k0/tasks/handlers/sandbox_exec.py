"""``sandbox.exec``: run one argv inside the OS isolation backend.

There is exactly one execution path in this module and it goes through an
isolation backend that must answer ``available() == True``. When no backend is
available the job is refused with ``isolation_unavailable`` — the handler never
falls back to ``subprocess`` on the host. That is the whole point of the kind:
a command that cannot be isolated is not run at all.

Backend contract (duck-typed, injected via ``JobContext.sandbox``):

    available() -> bool
    command(argv, *, bind_dir, workdir, network, cpu_s, memory_mb, procs,
            fsize_bytes, run_as_uid=None, run_as_gid=None) -> list[str]
    privilege_mode(run_as_uid) -> "setpriv" | "already-nonroot"

``run_as_uid`` is not advisory. A job that asks for it is refused with
``isolation_unavailable`` unless the backend *declares* that parameter (a bare
``**kwargs`` does not count: it can swallow the value and change nothing) **and**
reports through ``privilege_mode()`` how the drop really happens. The executed
uid and the drop mode are recorded in ``result["isolation"]``, so "non-root" is
evidence, not a comment.

The default :class:`BwrapBackend` builds a bubblewrap sandbox that:

- mounts the host read-only, so the command cannot modify anything outside the
  job directory;
- bind-mounts the job directory writable and makes it the working directory;
- drops the network namespace unless the task explicitly declared ``network``;
- clears the environment and re-adds only ``PATH``/``HOME``/``LANG``/``TZ``;
- caps CPU seconds, address space, process count, file size and fd count with
  ``prlimit`` *inside* the sandbox.

stdout/stderr are captured to temporary files, truncated to the job's output
ceiling, then copied into the job directory as ``logs/stdout.txt`` and
``logs/stderr.txt`` so the next thinking round can read them.
"""

from __future__ import annotations

import inspect
import os
import pwd
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from typing import Any

from ..contract import unknown_param_detail
from ..errors import Canceled, TaskFailure, TaskRejected
from ..outcome import Outcome

KIND = "sandbox.exec"

#: 「外壳还没来得及 fork 就被进程表挤爆」的特征串（macOS kern.maxprocperuid）。
#: 这类失败不是命令本身的问题，可以等一会儿让位重试，别当成 exec_failed 上报。
_FORK_EXHAUSTED = b"fork: Resource temporarily unavailable"
_FORK_ATTEMPTS = 3
_FORK_RETRY_SLEEP_S = 1.0
#: 交付里附带的正文摘录上限：复核方要能看见真实输出，而不是只有文件路径。
STDOUT_EXCERPT_CHARS = 4000
STDERR_EXCERPT_CHARS = 2000

PARAM_KEYS = frozenset(
    {
        "argv",
        "cwd",
        "stdin",
        "cpu_s",
        "memory_mb",
        "procs",
        "note",
        "run_as_uid",
        "run_as_gid",
    }
)

MAX_ARGV = 64
MAX_ARG_CHARS = 4096
MAX_STDIN_BYTES = 64 * 1024
MIN_MEMORY_MB = 32
MAX_MEMORY_MB = 1024
MIN_PROCS = 1
MAX_PROCS = 64
MAX_CPU_S = 300
MIN_FSIZE_BYTES = 1024 * 1024
MAX_FSIZE_BYTES = 64 * 1024 * 1024
POLL_S = 0.02
KILL_GRACE_S = 5.0
#: 后端能证明的两种「非 root」：root 时 setpriv 真降权；本来就是这个 uid。
PRIVILEGE_MODES = frozenset({"setpriv", "already-nonroot"})
#: 允许的降权目标账号：**专用无特权沙箱账号白名单**（按名字解析，不按数字放行）。
#: 和 upstream_watch.VENDOR_SANDBOX_ACCOUNT 是同一个账号，两处都校验：
#: 「非 root」不只要求 uid≠0，还要求 gid≠0、且不是某个已有服务账号。
SANDBOX_ACCOUNT_NAMES = ("jarvisvendor",)
STDOUT_REL = "logs/stdout.txt"
STDERR_REL = "logs/stderr.txt"

_ENV = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "LANG": "C.UTF-8",
    "TZ": "UTC",
}


def _uid_processes(uid: int) -> int:
    """How many processes the kernel already attributes to ``uid``."""

    total = 0
    try:
        entries = os.listdir("/proc")
    except OSError:
        return 0
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            if os.stat(f"/proc/{entry}").st_uid == uid:
                total += 1
        except OSError:
            continue
    return total


class PrivilegeDropError(RuntimeError):
    """The backend cannot really run as the requested uid; the handler must refuse."""


def default_gid_for_uid(uid: int) -> int:
    """The gid that belongs to ``uid`` (primary group), falling back to ``uid``.

    ``gid = uid`` is only correct when the account's primary group happens to
    have the same number; on a real host ``jarvisdev`` is ``992:989``, and
    asking ``setpriv --regid=992`` for that uid would either fail or hand the
    job an unrelated group.
    """

    try:
        return int(pwd.getpwuid(int(uid)).pw_gid)
    except (KeyError, OverflowError, ValueError):
        return int(uid)


def sandbox_identity_problem(uid: int, gid: int) -> str:
    """Return why ``(uid, gid)`` is not an acceptable sandbox identity ("" = acceptable).

    A non-root uid is not enough. The sandbox must run as an unprivileged
    *dedicated* account with a non-root group, otherwise:

    * ``gid=0`` (``setpriv --regid=0``) gives the job the root group, and the
      host's ``0640 root:root`` secrets/config are readable under
      ``--ro-bind / /``;
    * any existing account (``jarvisdev``, ``jarvis``, ...) owns host files, so
      the job could read or write that account's private data.

    When the handler itself is root the target must be one of
    :data:`SANDBOX_ACCOUNT_NAMES`; when the handler is already unprivileged the
    only honest answer is "the same uid/gid I already have" (a non-root process
    cannot change either), so that is what is accepted.
    """

    if uid <= 0:
        return f"run_as_uid {uid} must be a non-root uid"
    if gid <= 0:
        return f"run_as_gid {gid} must be a non-root gid (gid 0 is the root group)"
    euid = os.geteuid()
    if euid == 0:
        try:
            entry = pwd.getpwuid(uid)
        except KeyError:
            return (
                f"run_as_uid {uid} does not resolve to an account; the sandbox must be the "
                f"dedicated account {SANDBOX_ACCOUNT_NAMES[0]!r} (create it, or refuse to run)"
            )
        if entry.pw_name not in SANDBOX_ACCOUNT_NAMES:
            return (
                f"run_as_uid {uid} ({entry.pw_name}) is not a dedicated sandbox account; "
                f"allowed: {', '.join(SANDBOX_ACCOUNT_NAMES)}"
            )
        groups = os.getgrouplist(entry.pw_name, entry.pw_gid)
        if gid != entry.pw_gid and gid not in groups:
            return f"run_as_gid {gid} is not a group of {entry.pw_name!r}"
        return ""
    if uid != euid:
        return f"running as uid {euid} cannot drop to uid {uid}"
    if gid != os.getegid() and gid not in os.getgroups():
        return f"running as gid {os.getegid()} cannot switch to gid {gid}"
    return ""


def _supports_kwarg(func: Any, name: str) -> bool:
    """Whether ``func`` **declares** a keyword parameter ``name``.

    ``**kwargs`` deliberately does not count: a backend that swallows the
    keyword and ignores it would let the handler believe a privilege drop
    happened when nothing was dropped. Only an explicitly declared parameter
    (positional-or-keyword / keyword-only) proves the backend sees the value.
    """

    try:
        parameters = inspect.signature(func).parameters
    except (TypeError, ValueError):  # pragma: no cover - C callables without signature
        return False
    parameter = parameters.get(name)
    if parameter is None:
        return False
    return parameter.kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    )


class BwrapBackend:
    """bubblewrap + prlimit backend (the only production backend).

    ``run_as_uid`` is not advisory: when the caller asks for it the command is
    prefixed with ``setpriv`` so the sandbox process really runs as that uid
    (root cannot be inherited into the sandbox). If the drop cannot be done the
    backend raises :class:`PrivilegeDropError` and the handler refuses the job.
    """

    name = "bwrap"

    def __init__(
        self,
        bwrap: str = "/usr/bin/bwrap",
        prlimit: str = "/usr/bin/prlimit",
        setpriv: str = "/usr/bin/setpriv",
    ) -> None:
        self.bwrap = bwrap
        self.prlimit = prlimit
        self.setpriv = setpriv

    def available(self) -> bool:
        # bwrap/prlimit/setpriv 是 Linux 专属；macOS 上哪怕 PATH 里有同名二进制也
        # 不能宣称"沙箱可用"（2026-11-25 实测：装了工具的 macOS 会让 available() 为 True）。
        if not sys.platform.startswith("linux"):
            return False
        return (
            sys.platform.startswith("linux")
            and os.access(self.bwrap, os.X_OK)
            and os.access(self.prlimit, os.X_OK)
            # root 调用时降权靠 setpriv；没有它就不能承诺「非 root」，只能拒跑。
            and (os.geteuid() != 0 or os.access(self.setpriv, os.X_OK))
            and os.path.isdir("/proc")
            and shutil.which("sh") is not None
        )

    def privilege_prefix(self, run_as_uid: int | None, run_as_gid: int | None) -> list[str]:
        """argv prefix that really drops to ``run_as_uid`` (empty when already there)."""

        if run_as_uid is None:
            return []
        uid = int(run_as_uid)
        gid = default_gid_for_uid(uid) if run_as_gid is None else int(run_as_gid)
        if uid <= 0:
            raise PrivilegeDropError(f"refusing to run as uid {uid}: the sandbox must be non-root")
        if gid <= 0:
            # gid=0 就是 root 组：--regid=0 之下宿主的 root:root 0640 文件全部可读。
            raise PrivilegeDropError(
                f"refusing to run as gid {gid}: the sandbox must not use the root group"
            )
        euid = os.geteuid()
        if euid == 0:
            if not os.access(self.setpriv, os.X_OK):
                raise PrivilegeDropError(
                    f"{self.setpriv} is missing; cannot drop root to uid {uid}"
                )
            # setpriv 在 bwrap 之前：沙箱进程在**宿主**上就是这个 uid，
            # 不是 bwrap 在 namespace 里假装的 uid。
            return [
                self.setpriv,
                f"--reuid={uid}",
                f"--regid={gid}",
                "--clear-groups",
                "--inh-caps=-all",
                "--ambient-caps=-all",
                "--",
            ]
        if euid != uid:
            raise PrivilegeDropError(f"running as uid {euid} cannot drop to uid {uid}")
        if gid != os.getegid() and gid not in os.getgroups():
            raise PrivilegeDropError(f"running as gid {os.getegid()} cannot switch to gid {gid}")
        return []

    def privilege_mode(self, run_as_uid: int | None) -> str | None:
        if run_as_uid is None:
            return None
        return "setpriv" if os.geteuid() == 0 else "already-nonroot"

    def _nproc_limit(self, procs: int, run_as_uid: int | None = None) -> int:
        """``RLIMIT_NPROC`` is per-UID, not per-namespace.

        A literal ``--nproc=32`` would make every fork fail on a host that
        already runs more than 32 processes as that user, so the ceiling is
        expressed as "what exists now plus what this job may add".
        """

        # RLIMIT_NPROC is per-UID, so this is only a backstop: it must never
        # trip on unrelated processes of the same UID. The per-job ceiling is
        # enforced by the descendant watcher in the poll loop.
        # Headroom is deliberately large: a fork burst must be caught by the
        # descendant watcher (which reports proc_limit_exceeded) rather than by
        # an EAGAIN storm that looks like a plain command failure.
        return _uid_processes(os.getuid() if run_as_uid is None else run_as_uid) + procs + 512

    def command(
        self,
        argv: Sequence[str],
        *,
        bind_dir: str,
        workdir: str,
        network: bool,
        cpu_s: int,
        memory_mb: int,
        procs: int,
        fsize_bytes: int,
        run_as_uid: int | None = None,
        run_as_gid: int | None = None,
    ) -> list[str]:
        if not sys.platform.startswith("linux"):
            # 不能在非 Linux 上"拼一条看起来能跑的 argv"：调用方会以为隔离成立。
            raise PrivilegeDropError(f"bubblewrap sandbox requires Linux (found {sys.platform})")
        prefix = self.privilege_prefix(run_as_uid, run_as_gid)
        command = [
            *prefix,
            self.bwrap,
            "--ro-bind",
            "/",
            "/",
            "--dev",
            "/dev",
            "--proc",
            "/proc",
            "--tmpfs",
            "/tmp",
            "--unshare-pid",
            "--die-with-parent",
            "--new-session",
        ]
        if not network:
            command.append("--unshare-net")
        command += [
            # Only the job's own directory is bind-mounted read-write; every
            # other host path stays read-only through the `--ro-bind / /` above.
            # Binding the whole K0 workspace read-write would let one job
            # overwrite another job's artefacts, logs and ledger rows (the
            # ledger sits next to the shadow/release trees), so a job gets write
            # access to nothing but itself, and `cwd` is constrained to that
            # same tree below.
            "--bind",
            bind_dir,
            bind_dir,
            "--chdir",
            workdir,
            # bubblewrap 0.4 (EPEL/AL4) has no --clearenv; the environment is
            # already reduced to _ENV by the Popen call, and every variable the
            # command may see is set explicitly here.
            "--setenv",
            "PATH",
            _ENV["PATH"],
            "--setenv",
            "HOME",
            workdir,
            "--setenv",
            "LANG",
            _ENV["LANG"],
            "--setenv",
            "TZ",
            _ENV["TZ"],
            self.prlimit,
            f"--cpu={cpu_s}",
            f"--as={memory_mb * 1024 * 1024}",
            f"--nproc={self._nproc_limit(procs, run_as_uid)}",
            f"--fsize={fsize_bytes}",
            "--nofile=256",
            "--",
        ]
        command.extend(argv)
        return command


_default_backend_cache: BwrapBackend | None = None


def default_backend() -> BwrapBackend:
    global _default_backend_cache
    if _default_backend_cache is None:
        _default_backend_cache = BwrapBackend()
    return _default_backend_cache


def validate(params: Mapping[str, Any], *, max_output_bytes: int) -> None:
    unknown = sorted(set(params) - PARAM_KEYS)
    if unknown:
        raise TaskRejected(
            "unknown_param",
            unknown_param_detail(unknown, KIND),
        )

    argv = params.get("argv")
    if not isinstance(argv, list) or not argv:
        raise TaskRejected("invalid_argv", "argv must be a non-empty list of strings")
    if len(argv) > MAX_ARGV:
        raise TaskRejected("invalid_argv", f"argv has {len(argv)} entries, limit {MAX_ARGV}")
    for index, item in enumerate(argv):
        if not isinstance(item, str) or not item:
            raise TaskRejected("invalid_argv", f"argv[{index}] must be a non-empty string")
        if "\x00" in item:
            raise TaskRejected("invalid_argv", f"argv[{index}] contains a NUL byte")
        if len(item) > MAX_ARG_CHARS:
            raise TaskRejected(
                "invalid_argv", f"argv[{index}] is {len(item)} chars, limit {MAX_ARG_CHARS}"
            )

    cwd = params.get("cwd", "")
    if not isinstance(cwd, str):
        raise TaskRejected("invalid_cwd", "cwd must be a string")
    if cwd.startswith("/") or ".." in cwd.split("/"):
        raise TaskRejected("invalid_cwd", "cwd must be a workspace-relative path")

    stdin = params.get("stdin", "")
    if not isinstance(stdin, str):
        raise TaskRejected("invalid_stdin", "stdin must be a string")
    if len(stdin.encode("utf-8")) > MAX_STDIN_BYTES:
        raise TaskRejected("invalid_stdin", f"stdin exceeds {MAX_STDIN_BYTES} bytes")

    for key, low, high in (
        ("cpu_s", 1, MAX_CPU_S),
        ("memory_mb", MIN_MEMORY_MB, MAX_MEMORY_MB),
        ("procs", MIN_PROCS, MAX_PROCS),
    ):
        if key not in params or params[key] is None:
            continue
        value = params[key]
        if not isinstance(value, int) or isinstance(value, bool):
            raise TaskRejected("invalid_limit", f"{key} must be an integer")
        if not low <= value <= high:
            raise TaskRejected("invalid_limit", f"{key}={value} outside [{low}, {high}]")

    note = params.get("note", "")
    if not isinstance(note, str) or len(note) > 512:
        raise TaskRejected("invalid_note", "note must be a string of at most 512 chars")

    for key, low, high in (("run_as_uid", 1, 2**32 - 2), ("run_as_gid", 1, 2**32 - 2)):
        if key not in params or params[key] is None:
            continue
        value = params[key]
        if not isinstance(value, int) or isinstance(value, bool):
            raise TaskRejected("invalid_limit", f"{key} must be an integer")
        if not low <= value <= high:
            raise TaskRejected("invalid_limit", f"{key}={value} outside [{low}, {high}]")

    # 「非 root」不止 uid≠0：gid 也不许是 0，而且只能是专用沙箱账号（不是某个已有服务账号）。
    uid = params.get("run_as_uid")
    gid = params.get("run_as_gid")
    if gid is not None and uid is None:
        raise TaskRejected("invalid_limit", "run_as_gid requires run_as_uid")
    if uid is not None:
        problem = sandbox_identity_problem(
            int(uid), default_gid_for_uid(int(uid)) if gid is None else int(gid)
        )
        if problem:
            raise TaskRejected("invalid_limit", problem)


def run(context: Any) -> Outcome:
    params = context.params
    argv = list(params["argv"])
    # "." 与 "./x" 是合法的「就在自己目录里」写法：结果里回显的 "cwd": "." 会被下一轮
    # 原样带回来，于是 11-14→11-17 有 48 条命令卡在 path guard 的 dot-segment 上。
    cwd = str(params.get("cwd") or "").strip()
    while cwd.startswith("./"):
        cwd = cwd[2:]
    if cwd in (".", "./"):
        cwd = ""
    stdin_bytes = (params.get("stdin") or "").encode("utf-8")

    backend = context.sandbox or default_backend()
    if not getattr(backend, "available", lambda: False)():
        raise TaskRejected(
            "isolation_unavailable",
            f"backend {getattr(backend, 'name', type(backend).__name__)} is not usable; refusing to run without isolation",
        )

    job_dir = str(context.job_dir)
    if cwd:
        # cwd is relative to the job's own directory: only that directory is
        # bound read-write, so a cwd elsewhere in the workspace would be
        # read-only and file writes would silently vanish.
        if not context.private.exists(cwd):
            raise TaskRejected(
                "cwd_missing", f"working directory {cwd!r} does not exist in the job directory"
            )
        workdir = str(context.private.path_of(cwd))
    else:
        workdir = job_dir
    if not os.path.isdir(workdir):
        raise TaskRejected("cwd_not_a_directory", workdir)
    bound_root = os.path.realpath(job_dir)
    if os.path.commonpath([os.path.realpath(workdir), bound_root]) != bound_root:
        # Only the job directory is bind-mounted read-write; a cwd elsewhere in
        # the workspace would be read-only and would silently drop its writes.
        raise TaskRejected("cwd_outside_job_dir", f"{workdir} is not under {bound_root}")

    timeout_s = context.remaining()
    if timeout_s <= 0:
        raise TaskFailure(
            "timeout_exceeded", "no time budget left before execution", effect_applied=False
        )

    cpu_s = int(params.get("cpu_s") or max(1, min(MAX_CPU_S, int(timeout_s + 0.999))))
    memory_mb = int(params.get("memory_mb") or 512)
    procs = int(params.get("procs") or 32)
    run_as_uid = params.get("run_as_uid")
    run_as_gid = params.get("run_as_gid")
    privilege_drop: str | None = None
    if run_as_uid is not None:
        # validate 已经判过一次；run 再判一次（调用方可能绕过 validate 直接进来）。
        problem = sandbox_identity_problem(
            int(run_as_uid),
            default_gid_for_uid(int(run_as_uid)) if run_as_gid is None else int(run_as_gid),
        )
        if problem:
            raise TaskRejected("invalid_limit", problem)
        # 后端拿不到这个参数就不可能真降权；宁可拒跑，也不许「写了限制但没生效」。
        # **kwargs 也不算：吞掉关键字却不动权限的后端，会让我们以为降权了。
        if not _supports_kwarg(backend.command, "run_as_uid"):
            raise TaskRejected(
                "isolation_unavailable",
                f"backend {getattr(backend, 'name', type(backend).__name__)} does not declare "
                "run_as_uid; cannot prove the sandbox is non-root",
            )
        if not callable(getattr(backend, "privilege_mode", None)):
            raise TaskRejected(
                "isolation_unavailable",
                f"backend {getattr(backend, 'name', type(backend).__name__)} cannot report how it "
                "drops privileges; refusing to claim a non-root sandbox",
            )
    if cpu_s > max(1, int(timeout_s + 0.999)):
        raise TaskRejected(
            "invalid_limit",
            f"cpu_s={cpu_s} exceeds the job wall-clock budget {timeout_s:.3f}s",
        )

    stdout_budget = max(1, context.max_output_bytes // 2)
    stderr_budget = max(1, context.max_output_bytes - stdout_budget)
    fsize_bytes = min(MAX_FSIZE_BYTES, max(MIN_FSIZE_BYTES, context.max_output_bytes * 2))

    command_kwargs: dict[str, Any] = {
        "bind_dir": bound_root,
        "workdir": workdir,
        "network": bool(context.network),
        "cpu_s": cpu_s,
        "memory_mb": memory_mb,
        "procs": procs,
        "fsize_bytes": fsize_bytes,
    }
    if run_as_uid is not None:
        # 旧后端（没有这个关键字）在上面的 _supports_kwarg 里已经被拒了；
        # 不降权的作业不传这两个键，签名保持向后兼容。
        command_kwargs["run_as_uid"] = run_as_uid
        command_kwargs["run_as_gid"] = run_as_gid
    try:
        command = backend.command(argv, **command_kwargs)
        if run_as_uid is not None:
            # 后端自己报告它到底怎么降的权；报了别的（或静默没降）就拒跑。
            privilege_drop = backend.privilege_mode(run_as_uid)
            if privilege_drop not in PRIVILEGE_MODES:
                raise PrivilegeDropError(
                    f"backend reported privilege_drop={privilege_drop!r}; refusing a sandbox that may still be root"
                )
    except PrivilegeDropError as exc:
        raise TaskRejected("isolation_unavailable", str(exc)) from exc
    except RuntimeError as exc:
        # A backend that cannot honour the requested ceilings signals it by
        # raising (e.g. Seatbelt refuses memory/process limits). That must reach
        # the caller as a clean isolation_unavailable rejection, not as an
        # unhandled exception from inside the handler.
        raise TaskRejected(
            "isolation_unavailable",
            f"backend {getattr(backend, 'name', type(backend).__name__)} cannot run this job: {exc}",
        ) from exc

    fork_attempts = _FORK_ATTEMPTS
    exit_code: int | None = None
    signalled: int | None = None
    stop_reason = "not_started"
    duration = 0.0
    stdout_data = stderr_data = b""
    stdout_truncated = stderr_truncated = False
    for attempt in range(1, fork_attempts + 1):
        started = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="k0exec-") as scratch:
            stdout_path = os.path.join(scratch, "stdout.bin")
            stderr_path = os.path.join(scratch, "stderr.bin")
            stdin_path = os.path.join(scratch, "stdin.bin")
            with open(stdin_path, "wb") as handle:
                handle.write(stdin_bytes)
            stop_reason = ""
            exit_code: int | None = None
            signalled: int | None = None
            with (
                open(stdin_path, "rb") as stdin_handle,
                open(stdout_path, "wb") as stdout_handle,
                open(stderr_path, "wb") as stderr_handle,
            ):
                try:
                    process = subprocess.Popen(
                        command,
                        stdin=stdin_handle,
                        stdout=stdout_handle,
                        stderr=stderr_handle,
                        cwd=workdir,
                        env=dict(_ENV),
                        start_new_session=True,
                        close_fds=True,
                    )
                except OSError as exc:
                    raise TaskFailure(
                        "spawn_failed",
                        f"{type(exc).__name__}: {exc.strerror or exc}",
                        effect_applied=False,
                    ) from exc
                context.mark_effect()
                deadline = started + timeout_s
                while True:
                    polled = process.poll()
                    if polled is not None:
                        exit_code = polled
                        break
                    if context.check_cancel():
                        stop_reason = "canceled"
                        break
                    if time.monotonic() >= deadline:
                        stop_reason = "timeout"
                        break
                    if _descendants(process.pid) > procs:
                        # RLIMIT_NPROC counts every process of the UID, so it cannot
                        # express a per-job ceiling; this watcher is the real limit.
                        stop_reason = "proc_limit"
                        break
                    time.sleep(POLL_S)
                if stop_reason:
                    exit_code, signalled = _terminate(process)

            duration = time.monotonic() - started
            stdout_data, stdout_truncated = _take(stdout_path, stdout_budget)
            stderr_data, stderr_truncated = _take(stderr_path, stderr_budget)

        # 「fork: Resource temporarily unavailable」是这台机器 uid 进程表被挤爆
        # （kern.maxprocperuid），不是命令本身失败：等一会儿让位再跑一次。
        if (
            _fork_exhausted(exit_code, stop_reason, stdout_data, stderr_data)
            and attempt < fork_attempts
            and context.remaining() > _FORK_RETRY_SLEEP_S + 1.0
        ):
            time.sleep(_FORK_RETRY_SLEEP_S)
            continue
        break

    if exit_code is not None and exit_code < 0:
        signalled = -exit_code
        exit_code = None

    logs = context.private
    logs.ensure_dir("logs")
    logs.write(STDOUT_REL, stdout_data, mode="upsert")
    logs.write(STDERR_REL, stderr_data, mode="upsert")
    stdout_rel = logs.full(STDOUT_REL)
    stderr_rel = logs.full(STDERR_REL)

    result: dict[str, Any] = {
        "argv": argv,
        "cwd": cwd or ".",
        "exit_code": exit_code,
        "signal": signalled,
        "stop_reason": stop_reason or "exited",
        "duration_s": round(duration, 3),
        "stdout": {
            "rel": stdout_rel,
            "bytes": len(stdout_data),
            "truncated": stdout_truncated,
            # 复核方与思考层要有正文，不能只有路径：11-14→11-17 有 110 条命令
            # 因为「只给了 stdout 路径和字节数」被红队判为无法验证。
            "text": _excerpt(stdout_data, STDOUT_EXCERPT_CHARS),
        },
        "stderr": {
            "rel": stderr_rel,
            "bytes": len(stderr_data),
            "truncated": stderr_truncated,
            "text": _excerpt(stderr_data, STDERR_EXCERPT_CHARS),
        },
        "limits": {
            "cpu_s": cpu_s,
            "memory_mb": memory_mb,
            "procs": procs,
            "fsize_bytes": fsize_bytes,
            "wall_clock_s": round(timeout_s, 3),
            "backend": getattr(backend, "name", type(backend).__name__),
            "unenforced": list(getattr(backend, "unenforced_limits", ())),
        },
        "isolation": {
            "backend": getattr(backend, "name", type(backend).__name__),
            "network": bool(context.network),
            "writable_root": job_dir,
            # 降权不是「参数写上了」：这两项是后端实际执行的 uid 与降权方式，
            # 没要求降权时是 None（handler 不假装做过）。
            "run_as_uid": run_as_uid,
            "run_as_gid": run_as_gid,
            "privilege_drop": privilege_drop,
        },
    }

    output_bytes = len(stdout_data) + len(stderr_data)

    if stop_reason == "canceled":
        raise Canceled("canceled while the command was running; process group killed")
    if stop_reason == "timeout":
        raise TaskFailure(
            "timeout_exceeded",
            f"command still running after {timeout_s:.3f}s; process group killed",
            effect_applied=True,
            result=result,
        )
    if stop_reason == "proc_limit":
        raise TaskFailure(
            "proc_limit_exceeded",
            f"process tree grew beyond {procs} processes; process group killed",
            effect_applied=True,
            result=result,
        )
    if stdout_truncated or stderr_truncated:
        raise TaskFailure(
            "output_too_large",
            f"captured output exceeded the {context.max_output_bytes} byte ceiling; tail dropped",
            effect_applied=True,
            result=result,
        )
    if exit_code != 0:
        raise TaskFailure(
            "exec_failed",
            f"exit code {exit_code}",
            effect_applied=True,
            result=result,
        )
    return Outcome(result=result, output_bytes=output_bytes, effect_applied=True)


def _descendants(pid: int) -> int:
    """Count live descendants of ``pid`` via /proc, capped at a small bound.

    The sandbox gets its own PID namespace, so every process it starts is a
    host-visible descendant of the bwrap process. Counting stops early once the
    answer is clearly above any sane ceiling to keep the poll loop cheap.
    """

    children: dict[int, list[int]] = {}
    try:
        entries = os.listdir("/proc")
    except OSError:
        return 0
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat", "rb") as handle:
                fields = handle.read().rsplit(b")", 1)[1].split()
            parent = int(fields[1])
        except (OSError, IndexError, ValueError):
            continue
        children.setdefault(parent, []).append(int(entry))
    total = 0
    stack = [pid]
    while stack and total <= 4096:
        for child in children.get(stack.pop(), ()):
            total += 1
            stack.append(child)
    return total


def _terminate(process: subprocess.Popen[bytes]) -> tuple[int | None, int | None]:
    """Kill the whole process group; returns ``(exit_code, signal)``."""

    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError:
        process.kill()
    try:
        code = process.wait(timeout=KILL_GRACE_S)
    except subprocess.TimeoutExpired:  # pragma: no cover - SIGKILL is not refusable
        return None, signal.SIGKILL
    if code < 0:
        return None, -code
    return code, signal.SIGKILL


def _excerpt(data: bytes, limit: int) -> str:
    """正文摘录：只留前 ``limit`` 字节，按 UTF-8 边界解码（坏字节替换，不抛）。"""
    if not data:
        return ""
    return data[:limit].decode("utf-8", errors="replace")


def _fork_exhausted(
    exit_code: int | None, stop_reason: str, stdout_data: bytes, stderr_data: bytes
) -> bool:
    """外壳进程还没跑起来就被 uid 进程表挤爆：可重试的瞬时状态，不是命令失败。"""
    return (
        not stop_reason
        and exit_code not in (0, None)
        and not stdout_data
        and _FORK_EXHAUSTED in (stderr_data or b"")
    )


def _take(path: str, budget: int) -> tuple[bytes, bool]:
    """Read at most ``budget`` bytes; report whether the file was longer."""

    try:
        size = os.stat(path).st_size
    except OSError:
        return b"", False
    with open(path, "rb") as handle:
        data = handle.read(budget)
    return data, size > len(data)
