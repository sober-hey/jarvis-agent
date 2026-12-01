"""JARVIS 自己的定时活运行器（不依赖本机 Hermes 安装）。

Sir 2026-11-13 令：架构不得使用电脑上的 Hermes，JARVIS 必须自建一套。本文件就是那套的入口。

工作方式
--------
用**本产品自带的**引擎源码（``components/agent_engine/upstream``）与自带引擎解释器
（``packaging/runtime/engine-venv``），在 JARVIS 自己的 cron home（``<data-root>/cron-home``）
里维护引擎的 cron 存储（``cron/jobs.json``、``cron/executions.db``），每 ``--interval`` 秒
调一次引擎的 ``cron.scheduler_tick.tick()``，让「脚本作业（no_agent，0 token）」到点执行。

为什么不重写调度
----------------
cron 表达式解析、到点推进（含 at-most-once 语义）、单实例 tick 锁、执行记录、超时与重试
全部复用引擎实现（这也是为什么这里只允许 ``no_agent`` 脚本作业：JARVIS 的判断不外包给定时器）。
本文件只补三件引擎不管的事：
1. 把 ``HERMES_HOME`` 钉死在 JARVIS 自己的数据根，并在启动时拒绝落在宿主 Hermes 里；
2. 把打包自带的作业声明**幂等**登记进存储（缺则建，有则不动）；
3. 循环 tick + 心跳 + 连续失败计数，供 JARVIS 的 supervisor 探活。

边界
----
* 只登记 ``JOB_DECLARATIONS`` 里声明过的作业；``scripts/`` 下的脚本由打包目录复制而来，不用符号链接。
* 任何一次 tick 出错都不退出进程：记 ``last_error_type``（只记类型，不记消息/堆栈）后继续下一跳。
* 心跳文件只写 pid/时间/计数，不写作业内容、不写路径、不写异常消息。
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import shutil
import signal
import stat
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PROJECT = Path(__file__).resolve().parents[1]
VENDOR = PROJECT / "components" / "agent_engine" / "upstream"
PACKAGED_SCRIPTS = Path(__file__).resolve().with_name("cron_scripts")
HOST_ROOTS = (Path("/Volumes/扩展硬盘/hermes"), Path.home() / ".hermes", Path.home() / "hermes-agent")

DEFAULT_INTERVAL = 30.0
HEARTBEAT_NAME = "cron-ticker.heartbeat"
LOCK_NAME = "cron-ticker.lock"
HOME_NAME = "cron-home"


@dataclass(frozen=True)
class JobDeclaration:
    """一条产品级定时作业声明。只允许脚本作业（no_agent），判断不进定时器。"""

    name: str
    schedule: str
    script: str


#: 当前由 JARVIS 自己跑的纯定时活。空的也是答案：JARVIS 内部剩下的周期项都是秒级进程内机制
#: 或持连接/内存状态的轮询（见 run/acceptance/pyramid-20261111/cron-ownership-audit.md），
#: 而原先由宿主 cron 生产的 Mac 感知摘要已确认没有任何读取方（JARVIS 只读 senses/health 与
#: senses/tracks），因此不迁、也不再产无用数据。新纯定时活一律加到这张表里。
JOB_DECLARATIONS: tuple[JobDeclaration, ...] = ()


def cron_home(data_root: Path) -> Path:
    """JARVIS 自己的 cron 存储根（引擎用它当 HERMES_HOME）。"""
    return data_root.resolve() / HOME_NAME


def heartbeat_path(data_root: Path) -> Path:
    return data_root.resolve() / HEARTBEAT_NAME


def lock_path(data_root: Path) -> Path:
    return data_root.resolve() / LOCK_NAME


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def assert_not_host_home(home: Path) -> None:
    """拒绝把定时活状态放在宿主 Hermes 里（否则又变成「用电脑上的 hermes」）。"""
    resolved = home.resolve()
    for root in HOST_ROOTS:
        try:
            root_resolved = root.resolve()
        except OSError:
            continue
        if _inside(resolved, root_resolved):
            raise RuntimeError("cron home 不得落在宿主 Hermes 里: " + str(resolved))


_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _open_dir_fd(path: Path) -> int:
    """按 fd 打开目录（O_NOFOLLOW）：后续所有操作都用这个 fd，避免路径被换掉。"""
    try:
        return os.open(str(path), _DIR_FLAGS | _NOFOLLOW)
    except OSError as exc:
        raise RuntimeError("cron 目录不可用（不存在或是符号链接）: " + path.name) from exc


def _open_or_create_subdir(parent_fd: int, name: str) -> int:
    """在已核实的父目录 fd 下建/开子目录，返回子目录 fd（全程 O_NOFOLLOW）。"""
    try:
        os.mkdir(name, 0o700, dir_fd=parent_fd)
    except FileExistsError:
        pass
    try:
        return os.open(name, _DIR_FLAGS | _NOFOLLOW, dir_fd=parent_fd)
    except OSError as exc:  # 符号链接目录在 macOS 上是 ENOTDIR；统一成 RuntimeError
        raise RuntimeError("cron 子目录不可用（符号链接或非目录）: " + name) from exc


def ensure_layout(home: Path) -> None:
    """0700 目录树 + 引擎期望的 scripts/、cron/ 子目录。

    全程 fd 绑定：先 O_NOFOLLOW 打开 home，再在 home 的 fd 下建/开 scripts、cron，并对 fd 做 fchmod。
    路径式 lstat 之后再用路径 chmod/mkstemp/replace 会留下「检查与使用之间被换成符号链接」的窗口。
    """
    home.mkdir(parents=True, exist_ok=True)
    home_fd = _open_dir_fd(home)
    try:
        os.fchmod(home_fd, 0o700)
        for name in ("scripts", "cron"):
            sub_fd = _open_or_create_subdir(home_fd, name)
            try:
                os.fchmod(sub_fd, 0o700)
            finally:
                os.close(sub_fd)
    finally:
        os.close(home_fd)


@contextlib.contextmanager
def _fd(fd: int):
    """把裸 fd 变成上下文（异常路径也一定关）。"""
    try:
        yield fd
    finally:
        os.close(fd)


def _read_regular_file(dir_fd: int, name: str) -> bytes:
    """在已绑定的目录 fd 下按 O_NOFOLLOW 读普通文件：检查与读取作用于同一个 inode。"""
    try:
        # O_NONBLOCK：源目录里若出现无人写入的 FIFO，阻塞式 open 会永久挂起，fstat 的拒绝根本走不到。
        fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK, dir_fd=dir_fd)
    except OSError as exc:
        raise RuntimeError("源脚本不可读（符号链接或缺失）: " + name) from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeError("源脚本不是普通文件: " + name)
        chunks = []
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def install_scripts(home: Path, source: Path | None = None) -> list[str]:
    """把打包的作业脚本铺到 ``<home>/scripts``（覆盖旧版本，不留符号链接/硬链接）。

    默认源在**调用时**解析（``source or PACKAGED_SCRIPTS``）：默认参数在 def 时就绑定了，
    写成默认值会让「打包目录」这个模块常量在测试/装配里改不动（实测踩过：脚本没铺进去，
    作业跑起来报 Script not found）。

    源与目标都用目录 fd 绑定：源目录 O_NOFOLLOW 打开后按名字逐个 O_NOFOLLOW 读普通文件，
    目标侧在 scripts fd 下 O_CREAT|O_EXCL|O_NOFOLLOW 建临时文件、循环写满、fsync、fchmod，
    再用 ``os.replace(src_dir_fd=, dst_dir_fd=)`` 发布。目标侧 ``os.stat(follow_symlinks=False)``
    判定：任何既有的非普通文件（悬空符号链接、FIFO、socket）一律拒绝。
    """
    installed: list[str] = []
    source = Path(source) if source is not None else PACKAGED_SCRIPTS
    if not source.is_dir():
        return installed
    with contextlib.ExitStack() as stack:
        home_fd = stack.enter_context(_fd(_open_dir_fd(home)))
        scripts_fd = stack.enter_context(_fd(_open_or_create_subdir(home_fd, "scripts")))
        source_fd = stack.enter_context(_fd(_open_dir_fd(source)))
        for name in sorted(os.listdir(source_fd)):
            if name.startswith("."):
                continue
            try:
                info = os.stat(name, dir_fd=scripts_fd, follow_symlinks=False)
            except FileNotFoundError:
                info = None
            if info is not None and not stat.S_ISREG(info.st_mode):
                raise RuntimeError("目标脚本不是普通文件，拒绝覆盖: " + name)
            payload = _read_regular_file(source_fd, name)
            temporary = ".script-%d-%s" % (os.getpid(), name)
            try:
                os.unlink(temporary, dir_fd=scripts_fd)
            except FileNotFoundError:
                pass
            out_fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW,
                             0o700, dir_fd=scripts_fd)
            try:
                os.fchmod(out_fd, 0o700)
                view = memoryview(payload)
                while view:
                    written = os.write(out_fd, view)
                    if written <= 0:  # 零进展写入不能当成进度，否则循环永远转
                        raise RuntimeError("脚本写入无进展: " + name)
                    view = view[written:]  # 短写必须续写，不能当成写完
                os.fsync(out_fd)
            finally:
                os.close(out_fd)
            os.replace(temporary, name, src_dir_fd=scripts_fd, dst_dir_fd=scripts_fd)
            installed.append(name)
    return installed


def _engine():
    """延迟导入引擎（测试里注入假模块时不会走到这里）。

    导入前先把 ``HERMES_HOME`` 钉在 JARVIS 自己的 cron home 上：引擎的 ``_current_cron_store()``
    在没有任何 override 时会退回 ``get_hermes_home()``，环境变量不设就会落到**宿主**的
    ``~/.hermes/cron/jobs.json``——那正是要杜绝的事（实测踩过：直接写脏了宿主存储）。
    """
    if str(VENDOR) not in sys.path:
        sys.path.insert(0, str(VENDOR))
    _keep_bytecode_out_of_vendor()
    from cron import jobs as cron_jobs  # noqa: PLC0415
    from cron import scheduler_tick  # noqa: PLC0415

    return cron_jobs, scheduler_tick


def _verified_private_dir(path: Path, boundary: Path | None = None) -> bool:
    """Create-if-needed and prove ``path`` is a private directory owned by us.

    ``mkdir(mode=0o700, exist_ok=True)`` proves nothing about an *existing* directory
    (r1 finding 1) and succeeds for one we cannot write (r1 finding 2): both are
    checked here, with ``O_NOFOLLOW`` so a symlink is never followed.
    """

    if boundary is not None:
        # A boundary that is not a strict ancestor of the leaf would make the loop
        # below break immediately and skip every ancestor check (r6 finding 1):
        # an unusable boundary is a failure, never "skip the checks".
        if not isinstance(boundary, Path) or boundary not in path.parents:
            return False
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        handle = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        info = os.fstat(handle)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
            return False
        if info.st_mode & 0o077:
            os.fchmod(handle, 0o700)
            if os.fstat(handle).st_mode & 0o077:
                return False
    except OSError:
        return False
    finally:
        try:
            os.close(handle)
        except OSError:
            pass
    # Ancestors matter too: a private leaf inside a world-writable parent can be
    # renamed away and replaced by another user (r2 finding 1). Sticky shared dirs
    # such as /tmp are the one accepted exception.
    # Every ancestor *down to the candidate base* must be either ours or root's and
    # not writable by others: a directory owned by someone else lets its owner
    # rename this subtree and drop a poisoned cache at the same path (r3 finding 1).
    #
    # Stopping at the base is deliberate: above it lies the operator's own volume
    # (this machine's /Volumes/扩展硬盘 is group-writable), and a party able to
    # rename the product's data root owns far more than our bytecode cache. Checking
    # it anyway made the guarded branch unreachable on the real install — the cache
    # silently fell back to "write nothing", which is how this was caught.
    limit = boundary if isinstance(boundary, Path) else None
    for parent in path.parents:
        if limit is not None and not (parent == limit or limit in parent.parents):
            break  # above the candidate base: not ours to police
        try:
            ancestor = os.stat(parent)
        except OSError:
            return False
        if ancestor.st_mode & 0o022 and not ancestor.st_mode & 0o1000:
            return False
        if ancestor.st_uid not in (os.geteuid(), 0):
            return False
    return os.access(path, os.W_OK | os.X_OK)


#: True only when *this* module turned bytecode writing off because no private
#: cache directory was usable. A later call that finds one restores it, so a
#: temporary directory problem can not become a permanent slowdown.
_we_disabled_bytecode = False


def _keep_bytecode_out_of_vendor() -> None:
    """缓存仍写，但不写在 vendor 源码树里（事故 2026-11-14）。

    这里 import 的 ``cron.jobs`` / ``cron.scheduler_tick`` 来自 vendored 引擎，
    默认会在树里生成 ``__pycache__/*.pyc``；而 ``verify_vendor`` 按固定 manifest
    校验整棵树，多一个文件就让**每一轮对话**在子进程里失败（诊断被抑制，
    日志只剩 ``launcher_unknown``）。把缓存前缀指到数据根下的私有目录即可：
    缓存照旧生效，树保持与 manifest 一致。候选逐个验证，都不行才退化为不写。
    """

    vendor = Path(VENDOR).resolve()
    base_home = os.environ.get("JARVIS_BASE")
    candidates = (
        os.environ.get("JARVIS_CRON_HOME"),
        os.environ.get("JARVIS_DATA_ROOT"),
        # 产品自己的数据根：装机环境里 JARVIS_BASE 一定有，而 CRON_HOME/DATA_ROOT 未必有，
        # 少了这个候选，生产会长期走"宁可不缓存"的兜底分支。
        str(Path(base_home) / "data" / "loop-data") if base_home else None,
    )
    for candidate in candidates:
        if not candidate:
            continue
        try:
            # Absolute, resolved, and never inside the tree this must protect
            # (r2 finding 2): a relative env value would follow a later chdir, and
            # a value pointing into VENDOR would create the very cache we forbid.
            base = Path(candidate).expanduser().resolve()
        except (OSError, RuntimeError):
            continue
        prefix = base / "pycache"
        if prefix == vendor or vendor in prefix.parents:
            continue
        if _verified_private_dir(prefix, boundary=base):
            global _we_disabled_bytecode
            sys.pycache_prefix = str(prefix)
            if _we_disabled_bytecode:
                sys.dont_write_bytecode = False  # the earlier fallback was ours
                _we_disabled_bytecode = False
            return
    # 没有可用目录时宁可完全不写，也不要写进 vendor 树。
    if not sys.dont_write_bytecode:
        _we_disabled_bytecode = True
    sys.dont_write_bytecode = True


def assert_jobs_are_scripts_only(cron_jobs) -> None:
    """存储里只允许「启用的 no_agent 脚本作业」。

    只在建作业时传 no_agent=True 是不够的：存储里已存在的、手工写入的、或同名遗留的作业照样会被
    tick 执行（模型作业意味着把判断外包给定时器，也意味着会去要密钥）。发现一个就整体拒绝本跳。
    """
    offenders = []
    for job in cron_jobs.load_jobs():
        if job.get("paused") or job.get("enabled") is False:
            continue
        if not job.get("no_agent") or not job.get("script"):
            offenders.append(str(job.get("id") or job.get("name") or "?"))
    if offenders:
        raise RuntimeError("cron 存储里有非脚本作业，拒绝 tick: " + ",".join(offenders[:5]))


def assert_store_is_ours(cron_jobs, engine_home: Path) -> None:
    output_dir = Path(cron_jobs.get_cron_output_dir()).resolve()
    if not _inside(output_dir, engine_home.resolve()):
        raise RuntimeError("cron 存储不在 JARVIS 自己的 cron home 里，拒绝执行")


def ensure_jobs(home: Path, declarations: tuple[JobDeclaration, ...]) -> list[str]:
    """幂等登记：同名作业已存在就不动，缺才建。返回本次新建的作业名。"""
    if not declarations:
        return []
    cron_jobs, _ = _engine()
    created: list[str] = []
    with cron_jobs.use_cron_store(str(home.resolve())):
        assert_store_is_ours(cron_jobs, home)
        existing = {str(job.get("name") or "") for job in cron_jobs.load_jobs()}
        for decl in declarations:
            if decl.name in existing:
                continue
            cron_jobs.create_job(
                None,
                decl.schedule,
                name=decl.name,
                script=decl.script,
                no_agent=True,
                deliver="local",
            )
            created.append(decl.name)
    return created


def _write_heartbeat(data_root: Path, payload: dict[str, Any]) -> None:
    """原子写心跳。

    临时文件必须用 O_CREAT|O_EXCL|O_NOFOLLOW + 随机名：固定名字的临时文件可以先被预置成符号链接，
    open 会跟着链接截断外部文件（之后 os.replace 也救不回来）。
    """
    body = dict(payload, pid=os.getpid(), wall_time=time.time())
    data = json.dumps(body, ensure_ascii=False, sort_keys=True).encode("utf-8")
    # 全程 fd 绑定：data_root 用 O_NOFOLLOW 打开，临时文件与 replace 都走 dir_fd，
    # 目录在创建与发布之间被换掉也不会把内容写进/发布到外部目录。
    root_fd = os.open(str(data_root), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                      | getattr(os, "O_NOFOLLOW", 0))
    temporary = ".cron-ticker-heartbeat-%d-%d.tmp" % (os.getpid(), int(time.monotonic() * 1e6))
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                     0o600, dir_fd=root_fd)
        try:
            os.fchmod(fd, 0o600)
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("heartbeat write made no progress")
                view = view[written:]  # os.write 可能短写；一次写完才能发布完整 JSON
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, heartbeat_path(data_root).name, src_dir_fd=root_fd, dst_dir_fd=root_fd)
    finally:
        os.close(root_fd)


class Ticker:
    """一跳一步；循环在 ``run`` 里，出错只记账不退出。"""

    def __init__(self, data_root: Path, home: Path, interval: float = DEFAULT_INTERVAL):
        self.data_root = data_root
        self.home = home
        # 启动时锚定 home 的 (dev, ino)：目录被换掉（挂成符号链接指向宿主/外部）必然换 inode。
        info = home.stat()
        self._home_anchor = (info.st_dev, info.st_ino)
        self.interval = interval
        self.ticks = 0
        self.executed = 0
        self.consecutive_failures = 0
        self.last_error_type: str | None = None
        self.last_tick_wall: float | None = None
        self.stopped = False

    def assert_home_unchanged(self) -> None:
        """每跳核对 cron home 还是启动时那个目录（fd 早已关闭，路径可能被换掉）。"""
        try:
            fd = os.open(str(self.home), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                         | getattr(os, "O_NOFOLLOW", 0))
        except OSError as exc:
            raise RuntimeError("cron home 不可用（被替换或删除）") from exc
        try:
            info = os.fstat(fd)
        finally:
            os.close(fd)
        if (info.st_dev, info.st_ino) != self._home_anchor:
            raise RuntimeError("cron home 已被替换（inode 变化），拒绝在本跳使用")

    def payload(self) -> dict[str, Any]:
        return {
            "ticks": self.ticks,
            "jobs_executed": self.executed,
            "last_tick_wall": self.last_tick_wall,
            "consecutive_failures": self.consecutive_failures,
            "last_error_type": self.last_error_type,
            "interval": self.interval,
        }

    def step(self) -> int:
        """跑一跳。返回**本跳**执行的作业数；异常只记类型（不记消息/堆栈）。

        失败计数语义：引擎失败或心跳写不出都算一次失败，且只有「引擎与心跳都成功」才清零，
        否则磁盘持续满的时候计数会被下一次成功 tick 归零，探活永远看不出问题。
        """
        before = self.executed
        error = None
        try:
            self.assert_home_unchanged()  # fd 早已关闭：每跳重新核对 home 还是启动时那个 inode
            cron_jobs, scheduler_tick = _engine()
            with cron_jobs.use_cron_store(str(self.home.resolve())):
                assert_store_is_ours(cron_jobs, self.home)
                assert_jobs_are_scripts_only(cron_jobs)
                self.executed += int(scheduler_tick.tick(verbose=False) or 0)
            # 引擎 tick 只接受路径，CPython 没法把已核实的目录 fd 传下去；那就**跳后再核一次**：
            # 目录若在 tick 期间被换掉，本跳结论不可信，按失败记账（把静默跑错目录变成可发现的故障）。
            self.assert_home_unchanged()
        except SystemExit:  # 引擎在某些配置错误上会 sys.exit：当作一次失败，不杀进程
            error = "SystemExit"
        except BaseException as exc:  # noqa: BLE001 - 定时器不能被一跳打死
            error = type(exc).__name__

        self.ticks += 1
        self.last_tick_wall = time.time()
        previous_failures = self.consecutive_failures
        # 先按“引擎结果”记账（假设心跳能写），这样心跳文件里的就是**本跳**的真实结论。
        if error is None:
            self.consecutive_failures = 0
            self.last_error_type = None
        else:
            self.consecutive_failures = previous_failures + 1
            self.last_error_type = error
        # 心跳写盘（磁盘满/权限/替换失败）不许把 ticker 打死，但必须计入失败：
        # 用“上一跳值 + 1”而不是自增，避免同一次失败被记两遍；下一跳写成功自然清零（可恢复）。
        try:
            _write_heartbeat(self.data_root, self.payload())
        except OSError:
            self.consecutive_failures = previous_failures + 1
            self.last_error_type = "HeartbeatWriteFailed"
        return self.executed - before

    def run(self) -> None:
        while not self.stopped:
            started = time.monotonic()
            self.step()
            elapsed = time.monotonic() - started
            remaining = self.interval - elapsed
            while remaining > 0 and not self.stopped:
                time.sleep(min(1.0, remaining))
                remaining -= 1.0


def _acquire_lock(data_root: Path):
    """拿进程锁。返回 ``(handle, reason)``：handle=None 时 reason 说明原因。

    ``busy``＝另一个实例持锁（正常竞争，可静默退出）；``unsafe``＝锁文件是符号链接/硬链接/属主不对/
    权限不足等**安全拒绝**——这种情况根本没跑 tick，绝不能按成功退出。
    """
    path = lock_path(data_root)
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    except OSError:
        return None, "unsafe"
    try:
        info = os.fstat(fd)
        # nlink==1：预置一个硬链接就能让 truncate 清空外部普通文件，硬链接必须拒绝。
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            os.close(fd)
            return None, "unsafe"
        os.fchmod(fd, 0o600)
        handle = os.fdopen(fd, "r+")
    except OSError:
        os.close(fd)
        return None, "unsafe"
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None, "busy"
    except OSError:
        handle.close()
        return None, "unsafe"
    handle.seek(0)
    handle.truncate()
    handle.write(str(os.getpid()))
    handle.flush()
    return handle, "ok"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="JARVIS 自己的 cron ticker（不依赖宿主 Hermes）")
    parser.add_argument("--data-root", required=True)
    parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL)
    parser.add_argument("--once", action="store_true", help="只跑一跳就退出（排障用）")
    args = parser.parse_args(argv)

    data_root = Path(args.data_root).expanduser()
    if not data_root.is_absolute():
        raise SystemExit("--data-root 必须是绝对路径")
    data_root.mkdir(parents=True, exist_ok=True)  # 首次运行时锁文件/data-root 都可能还不存在
    if data_root.is_symlink() or not stat.S_ISDIR(data_root.lstat().st_mode):
        raise SystemExit("--data-root 必须是真实目录（不得是符号链接）")
    home = cron_home(data_root)
    assert_not_host_home(home)
    # 先拿锁再动存储：先查后建在并发启动下会双建（两进程都读到“不存在”），--once 也不能绕过锁。
    lock, lock_reason = _acquire_lock(data_root)
    if lock is None:
        if lock_reason == "busy":
            return 0  # 另一个实例在跑：静默退出 0（探针/重复启动不应产生噪音）
        print("refusing to run: lock file failed safety checks", flush=True)
        return 3
    ensure_layout(home)
    os.environ["HERMES_HOME"] = str(home)  # 必须在任何引擎导入之前
    install_scripts(home)
    created = ensure_jobs(home, JOB_DECLARATIONS)

    ticker = Ticker(data_root, home, interval=max(1.0, args.interval))
    if created:
        print("cron jobs created:", ",".join(created), flush=True)

    if args.once:
        try:
            ticker.step()
        finally:
            lock.close()
        # 探针/自动验收靠退出码分辨真成功：本跳有任何失败都必须非零。
        return 0 if ticker.consecutive_failures == 0 else 1

    def _stop(_signum, _frame):
        ticker.stopped = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        ticker.run()
    finally:
        try:
            lock.close()
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "cron_runner",
        "domain": "tool_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
