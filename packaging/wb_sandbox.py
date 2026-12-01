"""WorkBuddy CLI 的 bwrap 牢笼：空根文件系统 + 显式白名单，默认拒绝访问宿主凭据。

为什么不用最朴素的「整个宿主只读 + 指定目录可写」策略
（``--ro-bind / /``），对引擎子进程合适，但对第三方 CLI 不够 —— 只读的
``/etc/jarvis``、``/var/lib/jarvis``、``/root`` 仍然看得见。这里从空根目录
(tmpfs) 起，只挂 CLI 真正需要的东西：

- 只读：``/usr``、``/bin``、``/sbin``、``/lib*``、``/etc`` 里最小的一组
  （resolv.conf、hosts、nsswitch、passwd、group、ssl 证书、ld.so.cache），
  以及 CLI 自己的安装根 ``/opt/jarvis-cbc``。
- 可写：任务工作目录（``allow_write=True`` 才 RW，否则 RO）与该次尝试私有的
  HOME/配置目录（在任务 tmp 下）。
- 绝不挂：``/etc/jarvis``（账号库）、``/var/lib/jarvis``（生产数据）、
  ``/opt/jarvis``（生产代码）、``/root``、``/home``。
- 网络保留（``--share-net``）：CLI 必须能连官方接口。
- ``--unshare-pid``：CLI 看不到宿主上别的进程，也就读不到别的账号 CLI 的
  ``/proc/<pid>/environ``。

**挂载参数本身也要过闸**：``wrap()`` 不信任调用方给的 ``workdir`` / ``writable`` /
``read_only``。工作目录必须是「预先存在的任务根目录」realpath 之下的子目录，且到
目标的每一段都不是符号链接、属主就是运行用户；可写挂载只允许任务根内或本次尝试的
私有 scratch 目录；只读挂载不许指向凭据/生产目录。不满足就抛 ``WorkdirRefused``，
调用方（``wb_pool.run``）返回 ``error_class="workdir_refused"``，一次 CLI 都不跑。
否则「空根牢笼」就成了摆设：传一个 /etc/jarvis 当 workdir 就能把账号库原样挂进来。

令牌仍然只经环境变量传入（``CODEBUDDY_AUTH_TOKEN``），这是 CLI 认的唯一通道；
本模块解决的是「文件系统与进程可见性」，不是环境变量本身。CLI 同时握有本号令牌和
共享网络 —— 见 docs/workbuddy-pool.md「已接受的残余风险」第 3 条。

fail closed：``available()`` 为假时调用方必须拒绝执行，不允许退回无沙箱运行。
"""

from __future__ import annotations

try:
    from site_paths import site_path as _site_path
except ImportError:
    from packaging.site_paths import site_path as _site_path

import os
import subprocess
import tempfile
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path

import sandbox_backend

# CLI 的安装根（bin/ lib/ node/ 都在里面）；测试替身不在这个前缀下，按实际目录绑。
CLI_ROOT = Path(_site_path("/opt/jarvis-cbc"))

# /etc 下只放行这些：DNS、主机名、用户库、CA 证书与动态链接器缓存。
# 故意不含 /etc/jarvis、/etc/shadow、/etc/ssh、/etc/environment。
READ_ONLY_DIRS = (
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/lib32",
    "/lib64",
    "/libx32",
    "/etc/ssl",
    "/etc/pki",
    "/etc/ca-certificates",
    "/etc/ca-certificates.conf",
    "/etc/ld.so.conf.d",
    "/usr/share/zoneinfo",
)
READ_ONLY_FILES = (
    "/etc/resolv.conf",
    "/etc/hosts",
    "/etc/host.conf",
    "/etc/nsswitch.conf",
    "/etc/gai.conf",
    "/etc/passwd",
    "/etc/group",
    "/etc/ld.so.cache",
    "/etc/ld.so.conf",
    "/etc/localtime",
)
# 明确禁止出现在 bwrap 参数里的宿主路径（结构性负控用）。
FORBIDDEN = (_site_path("/etc/jarvis"), _site_path("/var/lib/jarvis"), _site_path("/opt/jarvis"), "/root", "/home")
# 工作目录/可写挂载一律不许落在这些目录里（配置的任务根本身除外）。
# 说人话：任务只能在 <task_root>/<任务目录>/... 里跑，绝不能拿账号库、生产代码、
# 生产数据、别人的 home 当工作目录 —— 否则空根牢笼会把它们原样挂进来。
SENSITIVE_ROOTS = ("/etc", _site_path("/var/lib/jarvis"), "/opt", "/root", "/home")
# 只读挂载（CLI 安装根）也不许指向这些：账号库、生产数据、生产代码、别人的 home。
READ_ONLY_FORBIDDEN = ("/etc", _site_path("/var/lib/jarvis"), _site_path("/opt/jarvis"), "/root", "/home")
# 任务根默认值：task_workers.task_root() 用的就是 <data_root>/tasks。
DEFAULT_TASK_ROOT = _site_path("/var/lib/jarvis/loop-data/tasks")

_probe: tuple[bool, str] | None = None


class WorkdirRefused(ValueError):
    """挂载参数越界：调用方必须拒绝运行，不许把目录绑进笼子。

    ``reason`` 是稳定的短码（进 ``error_class=workdir_refused`` 的返回值），
    ``path`` 只进日志，不进对外结果。
    """

    def __init__(self, reason: str, path: str | os.PathLike[str] = "") -> None:
        self.reason = str(reason)
        self.path = str(path)
        super().__init__(f"{self.reason}: {self.path}" if self.path else self.reason)


def task_root_path(task_root: str | os.PathLike[str] | None = None) -> Path:
    """任务根：显式参数 → ``JARVIS_WB_TASK_ROOT`` → ``DEFAULT_TASK_ROOT``。"""
    return Path(task_root or os.environ.get("JARVIS_WB_TASK_ROOT") or DEFAULT_TASK_ROOT)


def scratch_root() -> Path:
    """本次尝试私有目录（HOME/配置）的父目录；默认就是系统临时目录。"""
    return Path(os.environ.get("JARVIS_WB_SCRATCH_ROOT") or tempfile.gettempdir())


def _raw(path: str | os.PathLike[str]) -> Path:
    """绝对化但不解析符号链接（``..`` 归一化，软链原样留着好查）。"""
    return Path(os.path.abspath(os.fspath(path)))


def _within(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _check_root(task_root: Path, euid: int) -> Path:
    """任务根本身也要可信：存在、真目录、不是软链、属主是运行用户、不落在敏感目录。"""
    raw = _raw(task_root)
    if raw.is_symlink():
        raise WorkdirRefused("task_root_is_symlink", raw)
    try:
        real = raw.resolve(strict=True)
    except OSError:
        raise WorkdirRefused("task_root_missing", raw) from None
    if not real.is_dir():
        raise WorkdirRefused("task_root_not_dir", real)
    for name in SENSITIVE_ROOTS:
        if real == Path(name).resolve():
            raise WorkdirRefused("task_root_sensitive", real)
    for name in ("/", "/tmp", "/var", "/var/lib", _site_path("/var/lib/jarvis/loop-data")):
        broad = Path(name).resolve()
        if real == broad or real == Path(name):
            raise WorkdirRefused("task_root_too_broad", real)
    if real.stat().st_uid != euid:
        raise WorkdirRefused("task_root_owner_mismatch", real)
    return real


def check_workdir(
    workdir: str | os.PathLike[str],
    task_root: str | os.PathLike[str] | None = None,
    *,
    euid: int | None = None,
) -> Path:
    """校验工作目录，返回 realpath；不满足就抛 ``WorkdirRefused``。

    规则（缺一不可）：
    1. 在任务根之下（不能等于任务根本身）；
    2. 从任务根到目标的每一段都不是符号链接（防「先建软链再替换」）；
    3. realpath 仍落在任务根内（防软链逃逸）；
    4. 是真目录，属主是运行用户。
    """
    euid = os.geteuid() if euid is None else euid
    raw_root = _raw(task_root_path(task_root))
    root = _check_root(raw_root, euid)
    raw = _raw(workdir)
    try:
        rel = raw.relative_to(raw_root)
    except ValueError:
        raise WorkdirRefused("outside_task_root", raw) from None
    if not rel.parts:
        raise WorkdirRefused("is_task_root", raw)
    current = raw_root
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            raise WorkdirRefused("symlink_in_workdir", current)
    try:
        real = raw.resolve(strict=True)
    except OSError:
        raise WorkdirRefused("missing_workdir", raw) from None
    if not real.is_dir():
        raise WorkdirRefused("workdir_not_dir", real)
    if not _within(real, root) or real == root:
        raise WorkdirRefused("outside_task_root", real)
    if real.stat().st_uid != euid:
        raise WorkdirRefused("workdir_owner_mismatch", real)
    return real


def check_writable(
    path: str | os.PathLike[str],
    task_root: str | os.PathLike[str] | None = None,
    *,
    euid: int | None = None,
) -> Path:
    """可写挂载只有两类：任务根内的目录，或本次尝试的私有 scratch 目录。"""
    euid = os.geteuid() if euid is None else euid
    root = _check_root(_raw(task_root_path(task_root)), euid)
    scratch = _raw(scratch_root()).resolve()
    raw = _raw(path)
    if raw.is_symlink():
        raise WorkdirRefused("symlink_writable", raw)
    try:
        real = raw.resolve(strict=True)
    except OSError:
        raise WorkdirRefused("missing_writable", raw) from None
    if not real.is_dir():
        raise WorkdirRefused("writable_not_dir", real)
    if real == Path("/"):
        raise WorkdirRefused("root_writable", real)
    in_task = _within(real, root)
    # 严格在 scratch 之下：不允许把整个 /tmp 绑进去。scratch 根若被显式配置到
    # /var/lib/jarvis 里面，下面的 SENSITIVE_ROOTS 检查仍会拒绝（宁可 fail closed）。
    in_scratch = scratch in real.parents
    if not in_task and not in_scratch:
        raise WorkdirRefused("writable_outside_task_or_scratch", real)
    if not in_task:
        for name in SENSITIVE_ROOTS:
            if _within(real, Path(name).resolve()):
                raise WorkdirRefused("sensitive_writable", real)
    if real.stat().st_uid != euid:
        raise WorkdirRefused("writable_owner_mismatch", real)
    return real


def check_read_only(
    path: str | os.PathLike[str],
) -> Path:
    """只读挂载（CLI 安装根）不许指向凭据/生产目录：只读也能把账号库原样递进去。

    不查属主：``/opt/jarvis-cbc`` 本来就是 root 所有、jarvis 可执行。
    """
    raw = _raw(path)
    try:
        real = raw.resolve(strict=True)
    except OSError:
        raise WorkdirRefused("missing_read_only", raw) from None
    if real == Path("/"):
        raise WorkdirRefused("root_read_only", real)
    for name in READ_ONLY_FORBIDDEN:
        if _within(real, Path(name)):
            raise WorkdirRefused("sensitive_read_only", real)
    return real


def install_roots(bin_path: str | os.PathLike[str], node_bin_dir: str | None = None) -> list[Path]:
    """CLI 自身需要只读挂进来的根目录。

    真身（``/opt/jarvis-cbc/bin/codebuddy``，解析后落在 node_modules 里）只绑
    ``/opt/jarvis-cbc``；测试替身按它所在的目录树绑，绝不扩大到整个 /tmp。
    """
    source = Path(bin_path)
    try:
        resolved = source.resolve()
    except OSError:
        resolved = source
    roots: list[Path] = []
    if resolved == CLI_ROOT or CLI_ROOT in resolved.parents:
        roots.append(CLI_ROOT)
    else:
        roots.append(resolved.parent if resolved.parent != Path("/") else resolved)
    if node_bin_dir:
        node = Path(node_bin_dir)
        if node.is_dir():
            covered = any(root == node or root in node.parents or node in root.parents for root in roots)
            if not covered:
                roots.append(node.parent if node.name == "bin" else node)
    return roots


def wrap(
    argv: Sequence[str],
    *,
    workdir: str | os.PathLike[str],
    writable: Iterable[str | os.PathLike[str]] = (),
    read_only: Iterable[str | os.PathLike[str]] = (),
    task_root: str | os.PathLike[str] | None = None,
) -> list[str]:
    """把 argv 包成「空根 + 白名单」的 bwrap 调用。

    每个挂载参数都先过闸（``check_workdir`` / ``check_writable`` /
    ``check_read_only``）：越界抛 ``WorkdirRefused``，绝不构造出一条把
    ``/etc/jarvis`` 或 ``/var/lib/jarvis`` 绑进笼子的命令行。

    ``workdir`` 必须是任务根下已存在的目录；不在 ``writable`` 里就只读挂载。
    ``writable`` 里的路径按原路径绑回原位（HOME/配置目录靠它可写）。
    """
    cwd = check_workdir(workdir, task_root)
    writable_paths = [check_writable(item, task_root) for item in writable]
    # macOS 是唯一部署平台：seatbelt 版 = 整机只读 + 只写白名单 + 禁读家目录/其他账号/外接盘 + 允许网络。
    # read_only 在这里用作「显式放行读」：家目录整体禁读时，白名单里的子目录要放行回来。
    allow_read: list[str] = []
    for root in read_only:
        path = Path(root)
        if not path.exists():
            continue
        allow_read.append(str(check_read_only(path)))
    return sandbox_backend.wrap(
        list(argv),
        writable=writable_paths,
        network=True,
        chdir=cwd,
        allow_read=allow_read,
    )


def _run_probe() -> tuple[bool, str]:
    try:
        with tempfile.TemporaryDirectory(prefix="wb-sbx-probe-") as tmp:
            # 探针自己造一个任务根 + 任务目录：新边界校验是真的在跑，不是被绕过去。
            root = Path(tmp) / "tasks"
            work = root / "probe"
            work.mkdir(parents=True)
            argv = wrap(["/bin/true"], workdir=work, writable=[work], task_root=root)
            completed = subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=20,
                check=False,
            )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return False, type(exc).__name__
    if completed.returncode == 0:
        return True, ""
    detail = completed.stderr.decode("utf-8", "replace").strip().splitlines()
    return False, (detail[-1] if detail else "rc=%d" % completed.returncode)[:200]


def available() -> bool:
    """真在 Linux 上、且这套「空根 + 白名单」的 bwrap 调用能跑通才算可用。"""
    return probe()[0]


def probe(refresh: bool = False) -> tuple[bool, str]:
    global _probe
    if refresh or _probe is None:
        if not sandbox_backend.available():
            _probe = (False, f"{sandbox_backend.name()} sandbox not available")
        else:
            _probe = _run_probe()
    return _probe


def self_evaluate() -> dict[str, object]:
    ok, reason = probe()
    return {
        "module": "wb_sandbox",
        "domain": "bubblewrap jail for the third-party WorkBuddy CLI",
        "current_version": "empty-root tmpfs with whitelisted read-only /usr /lib* /etc files and /opt/jarvis-cbc, RO-or-RW task dir (realpath must sit under the configured task root, no symlinks, owner = run user), private writable HOME, shared net, PID namespace",
        "available": ok,
        "detail": reason,
        "known_limitations": [
            "Read-only whitelist covers /usr, /lib*, a minimal /etc set and /opt/jarvis-cbc; a CLI update that needs another host path would fail until it is added here.",
            "The auth token still travels in the environment of the sandboxed process, so the CLI itself can read its own account token and, with --share-net, could send it anywhere. This is accepted residual risk #3 (see docs/workbuddy-pool.md): the token is rotatable and refresh failures alert; a different-UID credential broker is not supported by this CLI.",
            "No CPU/memory limit; callers keep their own timeout (killing the process group tears the container down).",
            "The task root must be pre-created and owned by the run user; a task directory outside it is refused (error_class=workdir_refused) instead of being mounted.",
        ],
        "improvement_directions": [
            "Add a seccomp profile for the CLI once its syscall set is known to be stable.",
        ],
        "last_evaluated_at": datetime.now(UTC).isoformat(),
    }
