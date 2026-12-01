"""macOS worker sandbox backend: ``sandbox-exec`` (Seatbelt) profile for delegation lanes.

Seatbelt backend for the company worker lane (the Linux bwrap counterpart was removed when macOS became the only deployment platform). Same
policy shape as the bwrap argv: whole host readable, writes limited to the job
directory (plus literal ``/dev/null`` and ``/dev/tty`` -- no ``/dev/ttys*`` wildcard), network
left open because the engine's web tools need it.

Profile = ``(allow default)`` + ``(deny file-write*)`` + explicit write allows
+ ``(deny file-link)`` + ``(deny signal (target others))``.  Seatbelt keeps the
file restrictions across fork/exec/setsid (probed in the native spike), so a
descendant that detaches from the process group is still confined.

Backend decision (owner): Seatbelt via ``sandbox-exec``; no VM, no App Sandbox.

Hard-link defence (three layers):
  1. ``deny file-link`` -- the worker cannot create a new link to an outside inode;
  2. the host creates a fresh empty job directory per run and
     :func:`verify_job_tree` refuses a tree that already holds a multi-link file;
  3. result files are read with :func:`read_regular_nofollow`: ``O_NOFOLLOW`` +
     ``fstat`` rejecting non-regular files and ``st_nlink > 1``.

Process cleanup: :class:`ProcessTracker` records the (pid, start time) birth identity
of every process seen in the lane tree; :func:`reap` kills only processes whose
current observed identity still matches (portable observation/signalling has a TOCTOU window).  The sandboxed command also
runs under a child-side ``alarm`` wall-clock limit (see :func:`wrap`).

Residual risks (accepted, outside this boundary):
  1. A same-UID *host* process that adds a hard link inside the job directory while
     the worker runs (a race between the nlink check and the open) is not stopped by
     the profile; the read-time ``nlink`` check is the only guard.
  2. If the parent is SIGKILLed, descendants that called ``setsid`` can stay alive
     for a while.  They remain file-sandboxed, and the direct sandbox child exits on
     its own wall-clock ``alarm``; detached grandchildren are not individually timed.
  3. Polling gap: the tracker polls ``ps`` every 0.2 s and once more right before :func:`reap`
     (pgid / ppid-chain / recorded identities).  A descendant that forks + ``setsid`` and whose whole
     parent chain exits between two polls has ppid 1, is never recorded and is not reaped; it stays
     file-sandboxed.  Accepted; no bigger framework (e.g. endpoint-security) is built for it.
  4. ``ps`` failure: identities cannot be proven, so :func:`reap` signals nothing and returns a
     result whose ``failed`` marker the caller records (``task_cleanup_failed`` event).
"""

from __future__ import annotations

import math
import os
import signal
import stat
import subprocess
import sys
import threading
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
PERL = "/usr/bin/perl"
PS = "/bin/ps"

# Runs inside the sandbox before the real command: optional chdir, wall-clock
# alarm (survives exec; descendants forked later do not inherit it), then exec.
_LAUNCHER = (
    "$SIG{ALRM}='DEFAULT'; my ($d,$n)=splice(@ARGV,0,2);"
    "if($d ne '.'){chdir($d) or die \"chdir: $!\"}"
    'alarm($n) if $n>0; exec {$ARGV[0]} @ARGV or die "exec: $!";'
)

#: Longest lane budget (``JARVIS_DELEGATION_BUDGET_SECONDS`` is clamped to this) and the longest
#: child-side alarm: the lane budget plus the 10 s head-room ``default_runner`` adds.
MAX_LANE_BUDGET_SECONDS = 7200
MAX_WALL_CLOCK_SECONDS = MAX_LANE_BUDGET_SECONDS + 10

_probe: bool | None = None


class ProfileError(ValueError):
    """A path that cannot be embedded safely in a Seatbelt profile."""


# --------------------------------------------------------------------------- #
# profile
# --------------------------------------------------------------------------- #


def quote_path(path: str | os.PathLike[str]) -> str:
    """Return ``path`` as an SBPL string literal, or raise :class:`ProfileError`.

    Rejects non-absolute paths, ``"``, newlines/CR, NUL and other control
    characters (so a path can never close the literal and inject a rule).
    Backslashes are escaped.
    """
    text = os.fspath(path)
    if not isinstance(text, str) or not text.startswith("/"):
        raise ProfileError(f"sandbox path must be absolute: {text!r}")
    for char in text:
        if char == '"' or ord(char) < 0x20 or ord(char) == 0x7F:
            raise ProfileError(f"sandbox path contains a forbidden character: {text!r}")
    return '"' + text.replace("\\", "\\\\") + '"'


def _resolve_writable(path: str | os.PathLike[str]) -> str:
    quote_path(path)  # reject injection/relative before touching the filesystem
    resolved = Path(path).resolve(strict=True)
    if resolved == Path("/"):
        raise ProfileError("root cannot be writable")
    if not resolved.is_dir():
        raise ProfileError(f"writable root is not a directory: {resolved}")
    quote_path(resolved)
    return str(resolved)


def deny_read_roots(environ: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """工人不许读的目录（金字塔分层：读边界交给内核，不写进 Python 路径黑名单）。

    默认三家：
      * 操作员家目录（``$HOME``）——``~/.jarvis/api.key``、``~/.ssh``、``~/.aws`` 都在这儿，
        而工人从不需要读它（宿主读 key 后经环境变量传下去）；
      * ``/Users``（其他账号）与 ``/private/var/root``、``/Volumes``（外接盘）；
      * ``<JARVIS_BASE>/etc``（JARVIS 自己的凭据与控制面）。
    实测（Sir 的 Terminal）：放行这三家后 ``exec``/``write-in`` 仍 PASS，而 ``ls $HOME`` 被拒——
    即 dyld 与工具链不受影响，凭据目录不可读。
    """
    env = os.environ if environ is None else environ
    fixed = ("/Users", "/private/var/root", "/Volumes")
    home = env.get("HOME", "").strip()
    roots_extra = (home,) if home.startswith("/") else ()
    base = env.get("JARVIS_BASE", "").strip()
    if not base:
        # 没有 JARVIS_BASE 时也要挡住家目录：凭据就在家目录里，不是可选加固。
        out = []
        for candidate in (*fixed, *roots_extra):
            path = Path(candidate)
            if path.exists() and path.resolve() != Path("/"):
                out.append(str(path.resolve()))
        return tuple(dict.fromkeys(out))
    root = Path(base)
    # 不合规的 BASE（相对路径、含 ..、不存在）一律当作「没有配置」：返回空，profile 与旧版逐字一致。
    # 不抛错：禁读是加固，不是启动前提；抛错会让调用方连旧 profile 都拿不到（红队 read-files r1 high）。
    if not root.is_absolute() or ".." in root.parts or not root.is_dir():
        return ()
    etc = (root / "etc").resolve()
    if not etc.is_dir():
        return ()
    quote_path(etc)
    return (str(etc),)


def build_profile(
    writable: Iterable[str | os.PathLike[str]],
    *,
    network: bool = True,
    deny_read: Iterable[str | os.PathLike[str]] = (),
    allow_read: Iterable[str | os.PathLike[str]] = (),
) -> str:
    """Seatbelt profile text: host readable except ``deny_read``, only ``writable``
    (+/dev/null, /dev/tty) writable.

    ``deny_read`` 放在最后：Seatbelt 对带过滤条件的规则是后者优先（last match wins），
    所以禁读压过 ``allow default``，并按真实路径判定——符号链接、另一条挂载路径都绕不过
    （cache/scratch/sbprobe.sh 实测）。禁读目录同时禁写。
    """
    allows = [f"(subpath {quote_path(_resolve_writable(p))})" for p in writable]
    lines = [
        "(version 1)",
        "(allow default)",
        "(deny file-write*)",
        '(allow file-write* (literal "/dev/null") (literal "/dev/tty")'
        + (" " + " ".join(allows) if allows else "")
        + ")",
        "(deny file-link)",
        "(deny signal (target others))",
    ]
    if not network:
        lines.append("(deny network*)")
    for path in deny_read:
        resolved = Path(path).resolve()
        if resolved == Path("/"):
            raise ProfileError("root cannot be read-denied")
        lines.append(f"(deny file-read* file-write* (subpath {quote_path(str(resolved))}))")
    # allow_read 放在最后：要在 deny 之后，才能把「家目录里的某一个子目录」重新放行
    # （典型例子：codex 的登录态 ~/.codex —— 家目录整体禁读，但这个子目录必须可读）。
    for path in allow_read:
        resolved = Path(path).resolve(strict=True)
        if resolved == Path("/"):
            raise ProfileError("root cannot be allow-listed")
        lines.append(f"(allow file-read* (subpath {quote_path(str(resolved))}))")
    return "\n".join(lines) + "\n"


def available() -> bool:
    """True only on macOS with a ``sandbox-exec`` that can actually apply a profile."""
    global _probe
    if sys.platform != "darwin":
        return False
    if _probe is None:
        if not Path(SANDBOX_EXEC).is_file():
            _probe = False
        else:
            try:
                done = subprocess.run(
                    [
                        SANDBOX_EXEC,
                        "-p",
                        "(version 1)(allow default)(deny file-link)",
                        "/usr/bin/true",
                    ],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
                _probe = done.returncode == 0
            except (OSError, subprocess.SubprocessError):
                _probe = False
    return _probe


def _alarm_seconds(value: object, *, allow_none: bool = False) -> int:
    """Whole alarm seconds for a finite positive number; ``ValueError`` for anything else.

    No silent clamping: ``0``/negative/``nan``/``inf``/huge ints/bool/non-number and anything above
    ``MAX_WALL_CLOCK_SECONDS`` are errors (``None`` means "no alarm" only where ``allow_none``).
    A positive fraction rounds *up* so it never becomes 0.
    """
    if value is None and allow_none:
        return 0
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("wall_clock must be a finite positive number")
    try:
        if not math.isfinite(value) or value <= 0:  # isfinite(10**400) raises OverflowError
            raise ValueError("wall_clock must be a finite positive number")
        if value > MAX_WALL_CLOCK_SECONDS:
            raise ValueError(f"wall_clock must be at most {MAX_WALL_CLOCK_SECONDS} seconds")
        return max(1, math.ceil(value))
    except (OverflowError, TypeError):
        raise ValueError("wall_clock must be a finite positive number") from None


def execution_read_roots() -> tuple[str, ...]:
    """Code and bundled runtimes needed to exec a worker from an external volume.

    The default deny set covers ``/Volumes`` so unrelated removable media stays
    unreadable. Only these two project directories are exemptions; credentials
    below ``etc/`` and all other volume content remain outside the exception.
    """
    base = Path(__file__).resolve().parents[2]
    roots = []
    for name in ("code", "runtime"):
        candidate = base / name
        if candidate.is_dir():
            roots.append(str(candidate.resolve()))
    return tuple(roots)


def wrap(
    argv: Sequence[str],
    *,
    writable: Iterable[str | os.PathLike[str]] = (),
    network: bool = True,
    chdir: str | os.PathLike[str] | None = None,
    wall_clock: float | None = None,
    allow_read: Iterable[str | os.PathLike[str]] = (),
) -> list[str]:
    """argv running ``argv`` under Seatbelt with only ``writable`` writable.

    ``wall_clock`` (seconds) arms a child-side ``alarm`` so the sandboxed command
    exits by itself even if its parent is gone.
    """
    if sys.platform != "darwin":
        raise RuntimeError("Seatbelt requires macOS; refusing unsandboxed execution")
    if not argv or not all(isinstance(a, str) and "\0" not in a for a in argv):
        raise ValueError("argv must be a non-empty list of strings")
    profile = build_profile(
        writable,
        network=network,
        deny_read=deny_read_roots(),
        allow_read=(*execution_read_roots(), *allow_read),
    )
    directory = "."
    if chdir is not None:
        directory = str(Path(chdir).resolve(strict=True))
        quote_path(directory)
    seconds = _alarm_seconds(wall_clock, allow_none=True)
    return [SANDBOX_EXEC, "-p", profile, PERL, "-e", _LAUNCHER, directory, str(seconds), *argv]


def arm_wall_clock(argv: Sequence[str], seconds: float) -> list[str]:
    """Return a copy of a :func:`wrap` argv with the child-side ``alarm`` set to ``seconds``."""
    out = list(argv)
    if len(out) < 8 or out[0] != SANDBOX_EXEC or out[5] != _LAUNCHER:
        raise ValueError("not a mac_sandbox.wrap argv")
    out[7] = str(_alarm_seconds(seconds))
    return out


# --------------------------------------------------------------------------- #
# result files / job tree
# --------------------------------------------------------------------------- #


def check_regular_single_link(info: os.stat_result) -> None:
    if not stat.S_ISREG(info.st_mode):
        raise OSError("not_regular")
    if info.st_nlink > 1:
        raise OSError("hardlinked")


def verify_job_tree(job_dir: str | os.PathLike[str]) -> None:
    """Refuse a job tree that already contains a multi-link regular file.

    Without this a pre-seeded hard link to an outside inode would be writable
    through the job directory path.  Symlinks are not followed.  Fail closed: the root must be a
    real directory (lstat) and any directory that cannot be listed aborts the check.
    """
    try:
        top = os.lstat(job_dir)
    except OSError as exc:
        raise PermissionError(f"job dir not accessible: {job_dir}") from exc
    if not stat.S_ISDIR(top.st_mode):
        raise PermissionError(f"job dir is not a real directory: {job_dir}")

    def _raise(exc: OSError) -> None:
        raise exc

    for root, dirs, files in os.walk(job_dir, followlinks=False, onerror=_raise):
        for name in [*dirs, *files]:
            info = os.lstat(os.path.join(root, name))
            if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
                raise PermissionError(f"hardlinked file in job tree: {os.path.join(root, name)}")


def make_job_dir(path: str | os.PathLike[str]) -> Path:
    """Create a *new* empty private job directory; refuse if it already exists."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.mkdir(mode=0o700)  # FileExistsError if present
    os.chmod(target, 0o700)
    return target


# --------------------------------------------------------------------------- #
# lifecycle: identity-checked cleanup
# --------------------------------------------------------------------------- #

Identity = tuple[int, str]  # (pid, start-time string)


class ProcessTableError(RuntimeError):
    """``ps`` failed, timed out or returned nothing usable: process identities cannot be proven."""


def read_regular_nofollow(path, limit: int = 1 << 20, *, reject_oversize: bool = False) -> bytes:
    """读普通文件，拒绝符号链接/FIFO/目录/**硬链接**，最多 ``limit`` 字节。

    lane 的 result.md 由被沙箱化的子进程写：它可以把这个路径换成指向宿主文件的
    符号链接、无写端 FIFO、设备、或一个超大文件。调用方直接用 read_text 就等于
    把宿主文件读进任务摘要（2026-11-25 红队用例：symlink/hardlink/fifo/directory/
    oversize 六种变体全都应当 result_rejected）。

    ``reject_oversize=True`` 时文件大于 ``limit`` 直接 OSError；默认截断（保持旧行为）。
    """
    if type(limit) is not int or limit < 0:
        raise OSError("bad_limit")
    try:
        target = Path(path)
        info_link = os.lstat(target)
    except (ValueError, TypeError) as exc:  # NUL 字节 / 不可编码 str / 非路径类型
        # 契约：只抛 OSError。os.lstat 对含 NUL 的路径抛 ValueError，必须转译。
        raise OSError(f"bad_path: {type(exc).__name__}") from None
    if not stat.S_ISREG(info_link.st_mode):
        raise OSError(f"not a regular file: {target}")
    if info_link.st_nlink > 1:
        raise OSError(f"hardlinked result: {target}")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open(target, flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"not a regular file: {target}")
        if (info.st_dev, info.st_ino) != (info_link.st_dev, info_link.st_ino):
            raise OSError(f"file changed while opening: {target}")
        if reject_oversize and info.st_size > limit:
            raise OSError(f"file too large: {info.st_size} > {limit}")
        data = os.read(fd, limit + 1)
        return data[:limit]
    finally:
        os.close(fd)


def process_table_available() -> bool:
    """能否读到进程表（``ps`` 可用且格式可解析）。

    调用方（含测试）用它决定"跳过进程组检查"还是"假装检查过了"——
    2026-11-25 之前它不存在，引用它的两个 go-live 用例在**收集阶段**就
    AttributeError: module 'mac_sandbox' has no attribute 'process_table_available'。
    """
    try:
        process_table()
    except ProcessTableError:
        return False
    except Exception:  # noqa: BLE001 - 任何异常都等于"读不到"
        return False
    return True


def process_table() -> dict[int, tuple[int, int, str]]:
    """``{pid: (ppid, pgid, lstart)}`` from ``ps``; raises :class:`ProcessTableError` on any failure."""
    try:
        done = subprocess.run(
            [PS, "-axo", "pid=,ppid=,pgid=,lstart="],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProcessTableError(f"ps_failed: {type(exc).__name__}") from None
    if done.returncode != 0:
        raise ProcessTableError(f"ps_exit_{done.returncode}")
    table: dict[int, tuple[int, int, str]] = {}
    for line in done.stdout.splitlines():
        parts = line.split(None, 3)
        if len(parts) == 4 and all(p.isdigit() for p in parts[:3]):
            table[int(parts[0])] = (int(parts[1]), int(parts[2]), " ".join(parts[3].split()))
    if not table:
        raise ProcessTableError("ps_empty")
    return table


def identity_of(
    pid: int, table: Mapping[int, tuple[int, int, str]] | None = None
) -> Identity | None:
    row = (table if table is not None else process_table()).get(pid)
    return (pid, row[2]) if row else None


class ProcessTracker:
    """Records birth identities of a lane's process tree (root + descendants + PGID)."""

    def __init__(self, root_pid: int, *, pgid: int | None = None):
        self.root_pid = root_pid
        self.pgid = root_pid if pgid is None else pgid
        self.seen: dict[int, str] = {}
        self._root_start: str | None = None
        self.last_error: str | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def poll(self) -> str | None:
        """One full ``ps`` scan; returns ``None`` or the error text (never raises, so the thread lives)."""
        try:
            table = process_table()
        except ProcessTableError as exc:
            self.last_error = str(exc)
            return self.last_error
        self.last_error = None
        with self._lock:
            known = dict(self.seen)
            root = table.get(self.root_pid)
            if self._root_start is None and root is not None:
                self._root_start = root[2]
            root_matches = root is not None and root[2] == self._root_start
        # A recycled root PID / PGID must not seed another unrelated tree.
        # Only the original witnessed root can anchor unobserved group members.
        members: set[int] = {self.root_pid} if root_matches else set()
        if root_matches:
            members |= {pid for pid, row in table.items() if row[1] == self.pgid}
        # Seed from recorded identities that are still the same process: a descendant that left
        # the process group (setsid) keeps its own later children reachable through the ppid chain.
        members |= {pid for pid, start in known.items() if pid in table and table[pid][2] == start}
        changed = True
        while changed:
            changed = False
            for pid, row in table.items():
                if pid not in members and row[0] in members:
                    members.add(pid)
                    changed = True
        with self._lock:
            for pid in members:
                if pid != os.getpid():
                    self.seen.setdefault(pid, table[pid][2])
        return None

    def final_scan(self) -> str | None:
        """Last full-table scan right before :func:`reap` (catches what the 0.2 s polling missed).

        Traces live processes to known identities via pgid and the ppid chain.  A descendant that
        forked + ``setsid`` and whose whole parent chain exited between two polls has ppid 1 and no
        recorded ancestor: it cannot be attributed (see ``known_limitations``).
        """
        return self.poll()

    def start(self, interval: float = 0.2) -> "ProcessTracker":
        self.poll()

        def loop() -> None:
            while not self._stop.wait(interval):
                self.poll()

        self._thread = threading.Thread(target=loop, name="mac-sandbox-tracker", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.ident is not None:
            self._thread.join(2)

    def identities(self) -> list[Identity]:
        with self._lock:
            return sorted(self.seen.items())


class ReapResult(list):
    """pids killed; ``failed`` is ``None`` or a marker when identities could not be proven."""

    failed: str | None = None


def reap(
    identities: Iterable[Identity], *, pgid: int | None = None, sig: int = signal.SIGKILL
) -> ReapResult:
    """Kill every recorded process whose pid *and* start time still match; return pids.

    ``killpg`` of ``pgid`` only happens while that group still holds a member whose recorded
    (pid, start time) identity matches. This is snapshot evidence, not an atomic
    identity-to-signal guarantee; PID/start-time granularity and signal TOCTOU remain.
    If ``ps`` is unavailable nothing is signalled and ``result.failed`` carries the marker.
    """
    identities = list(identities)
    result = ReapResult()
    try:
        table = process_table()
    except ProcessTableError as exc:
        result.failed = f"process_table_unavailable: {exc}"
        return result
    if pgid is not None and pgid > 1 and pgid != os.getpgrp():
        proven = any(
            pid > 1 and (row := table.get(pid)) is not None and row[2] == start and row[1] == pgid
            for pid, start in identities
        )
        if proven:
            try:
                os.killpg(pgid, sig)
            except ProcessLookupError:
                pass
            except OSError as exc:
                result.failed = f"group_signal_failed: {type(exc).__name__}"
    killed = result
    for pid, start in identities:
        if pid <= 1 or pid == os.getpid() or pid == os.getppid():
            continue
        # Reduce snapshot staleness between targets; portable ps + kill still
        # has a signal TOCTOU window and does not prove disappearance.
        try:
            row = process_table().get(pid)
        except ProcessTableError as exc:
            result.failed = f"process_table_unavailable: {exc}"
            break
        if row is not None and row[2] == start:
            try:
                os.kill(pid, sig)
                killed.append(pid)
            except ProcessLookupError:
                pass
            except OSError as exc:
                result.failed = f"identity_signal_failed: {type(exc).__name__}"
    return killed


def self_evaluate() -> dict[str, object]:
    return {
        "module": "mac_sandbox",
        "domain": "macOS Seatbelt (sandbox-exec) write sandbox for delegation lanes",
        "available": available(),
        "known_limitations": [
            "Tracker polls ps every 0.2 s plus one final scan before reap (ppid chain / pgid / recorded identities): a descendant that forks+setsid and whose whole parent chain exits between two polls has ppid 1, is never recorded and is not reaped (still file-sandboxed). Accepted, no new framework.",
            "Seatbelt writes: only literal /dev/null and /dev/tty; /dev/ttysN is denied.",
            "Reads of host files stay allowed; network stays open (same as the bwrap lane).",
            "sandbox-exec is deprecated by Apple but still enforced; same-UID processes are not isolated.",
            "Residual 1: same-UID host process can add a hard link in the job dir at run time (outside this boundary).",
            "ps failure during cleanup: identities cannot be proven, so only an *unreaped* root's own process group is killed (pgid == root pid, pid cannot be reused before wait()); descendants that left the group, or a root already reaped, are not signalled and the task is failed as cleanup_unverified.",
            "Residual 2: after parent SIGKILL, setsid descendants may live briefly; still file-sandboxed, direct child has a wall-clock alarm.",
        ],
    }
