"""Single-user product data directory validation, not an OS sandbox.

Never chmod an existing directory or migrate/delete existing user data.
The legacy run subtree remains available for development compatibility.
"""

from __future__ import annotations

import os
import pwd
import stat
from datetime import UTC
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
LEGACY = PROJECT / ".runs_01/b01-chat-20261014"
HOST_ROOT = Path("/Volumes/扩展硬盘/hermes")
ACCEPTANCE_BASE_ALIAS = Path("/Volumes/扩展硬盘/软件开发/JARVIS")
NAMES = ("home", "engine-home", "runtime", "tmp", "cache", "config")
#: 引擎的隔离子目录：审计 b1 finding 4 发现它既不在 NAMES 也不是已知文件路径的祖先，
#: 可以在里面放指向树外的符号链接而不被检查。
ISOLATED_SUBDIRS = ("engine-home/inner-home",)


#: macOS 上属于**系统自身**的符号链接前缀：这些不是攻击面，放行。
_SYSTEM_ALIASES = {"/var": "/private/var", "/tmp": "/private/tmp",
                   "/etc": "/private/etc"}


def _is_system_alias(part_path: Path) -> bool:
    target = _SYSTEM_ALIASES.get(str(part_path))
    if target is None:
        return False
    try:
        return os.path.realpath(str(part_path)) == target
    except OSError:
        return False


def safe_absolute(path: Path) -> Path:
    """校验并**规范化**数据目录绝对路径。

    2026-11-16 自查修正：原实现拒绝路径上**任何**符号链接，而 macОS 的临时目录
    `/var/folders/...` 里 `/var` 本身就是 `/private/var` 的符号链接，运维别名（`jarvis开发` 软链，2026-11-22 已取消）
    也曾是符号链接 —— 结果全量测试 1024 项失败，
    生产用别名启动也会被误拒。

    正确做法：先用 ``realpath`` 消掉**系统级**符号链接，再在**规范化结果**上做同一套
    校验（绝对路径、无 ``..``、无符号链接分量），并把规范化后的路径返回给调用方。
    这样"数据目录不经过外来符号链接"的要求仍然成立，因为后续一切判断都用真实路径。
    """
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("Data directory requires an absolute path without traversal")
    # 只放行**系统自带**的符号链接（macOS: /var、/tmp、/etc → /private/...）。
    # 用户/执行器自己造的符号链接一律拒绝——原来的实现一刀切拒绝全部，
    # 连 TMPDIR=/var/folders/... 都被判非法（全量测试 1024 项红、生产别名起不来）。
    for part_path in (path, *path.parents):
        if part_path.is_symlink() and not _is_system_alias(part_path):
            raise ValueError("Data path contains a symbolic link")
    resolved = Path(os.path.realpath(str(path)))
    if not resolved.is_absolute() or ".." in resolved.parts:
        raise ValueError("Data directory requires an absolute path without traversal")
    if any(part.is_symlink() for part in (resolved, *resolved.parents)):
        raise ValueError("Data path contains a symbolic link")
    return resolved


def overlap(path: Path, other: Path) -> bool:
    return path == other or path in other.parents or other in path.parents


def _user_home() -> Path | None:
    """当前账号的家目录；查不到就返回 None（不抛异常）。

    为什么要有这个兜底：在沙箱/容器/launchd 子进程里 ``pwd.getpwuid(os.getuid())``
    可能抛 ``KeyError: 'getpwuid(): uid not found: 501'``，而它原来在
    ``protected_paths()`` 里裸调用 —— 于是整个 web_server **启动即崩**，
    外层只看到一个 ``startup_failed``（2026-11-25 实测，排查了很久）。
    保护目录少了"用户家目录"这一条只会更宽松一点点，而代价是：
    HOME 通常同时由 ``HERMES_HOME``/``extra`` 覆盖，真正的重叠校验仍在。
    """
    try:
        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except (KeyError, OSError):
        home = os.environ.get("HOME") or os.environ.get("USERPROFILE")
        return Path(home) if home else None


def protected_paths(root: Path, extra: tuple[Path, ...] = ()) -> tuple[Path, ...]:
    home = _user_home()
    paths = [HOST_ROOT, *extra]
    if home is not None:
        paths.insert(1, home / ".hermes")
    for name in ("HERMES_HOME", "HERMES_ROOT"):
        value = os.environ.get(name)
        if not value:
            continue
        # 2026-11-16 自查：先规范化再比较。root 已是规范路径（/private/var/...），
        # 而 env 里是未规范化的同一目录（/var/...），原来直接比字符串 → 隔离目录
        # engine-home 没被豁免，子进程一跑就报"数据目录与宿主重叠"。
        candidate = Path(os.path.realpath(str(Path(value).absolute())))
        isolated_homes = {root / "engine-home", root / "engine-home" / "inner-home"}
        if candidate in isolated_homes:
            continue
        paths.append(candidate)
    return tuple(paths)


def private_directory(path: Path) -> None:
    info = path.stat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise ValueError("Data directories must be owned by current UID with mode 0700")


def validate_root(
    root: Path,
    *,
    legacy: Path = LEGACY,
    extra: tuple[Path, ...] = (),
    validation_mode: str = "product",
) -> Path:
    if validation_mode not in {"product", "acceptance"}:
        raise ValueError("Unknown data root validation mode")
    acceptance = validation_mode == "acceptance"
    root = safe_absolute(root)
    if not acceptance:
        try:
            canonical_parent = safe_absolute(ACCEPTANCE_BASE_ALIAS.resolve(strict=True) / "t")
            relative = root.relative_to(canonical_parent)
        except (OSError, ValueError):
            pass
        else:
            if relative.parts and relative.parts[0].startswith("acceptance-"):
                raise ValueError("Acceptance roots are not valid product data roots")
    if acceptance:
        # Resolve the configured BASE alias, then validate only canonical paths.
        # 2026-11-16 自查：允许用 `JARVIS_ACCEPTANCE_BASE` 覆盖验收地基（换机/换盘不必改代码；
        # 测试也可以把地基指到自己的临时目录）。**生产不设该变量 → 默认仍是真实 BASE，锁死不变**。
        base_override = os.environ.get("JARVIS_ACCEPTANCE_BASE")
        if base_override:
            candidate = Path(os.path.realpath(str(Path(base_override).absolute())))
            if not candidate.is_absolute():
                raise ValueError("Acceptance BASE override must be absolute")
            acceptance_base = candidate
        else:
            try:
                acceptance_base = ACCEPTANCE_BASE_ALIAS.resolve(strict=True)
            except OSError as exc:
                raise ValueError("Canonical acceptance BASE is unavailable") from exc
        acceptance_parent = safe_absolute(acceptance_base / "t")
        if not acceptance_parent.is_dir():
            raise ValueError("Acceptance BASE requires an existing t directory")
        parent_info = acceptance_parent.stat()
        if (
            parent_info.st_uid != os.getuid()
            or stat.S_IMODE(parent_info.st_mode) & 0o022
        ):
            raise ValueError("Acceptance BASE/t must have a user-owned non-shared parent")
        try:
            relative = root.relative_to(acceptance_parent)
        except ValueError as exc:
            raise ValueError("Acceptance data must live below canonical BASE/t") from exc
        if len(relative.parts) != 1:
            raise ValueError("Acceptance data must name one dedicated root")
        name = relative.parts[0]
        if not name.startswith("acceptance-") or name == "acceptance-":
            raise ValueError("Acceptance data requires the acceptance- prefix")
        acceptance_root = acceptance_parent / name
        if not acceptance_root.is_dir():
            raise ValueError("Acceptance root must already exist")
        private_directory(safe_absolute(acceptance_root))
    root = safe_absolute(root)
    legacy_ok = legacy in root.parents and legacy == LEGACY
    if overlap(root, PROJECT) and not legacy_ok:
        raise ValueError("Data directory overlaps product source tree")
    for other in protected_paths(root, extra):
        # 只有"受保护目录是 root 的祖先（或 root 本身）"才是真的危险：那意味着
        # 我们会在宿主自己的目录里建/写数据根。反过来 root 包含受保护目录时并不危险
        # —— 典型例子是引擎子进程的 HOME 就在 root 里（…/loop-data/home），于是
        # HOME/.hermes 落在 root 内部，原来被判成"重叠"直接拒掉，warm engine 起不来
        # （2026-11-25 实测：Data directory overlaps host Hermes: …/loop-data/home/.hermes）。
        if other == root or other in root.parents:
            raise ValueError(f"Data directory overlaps host Hermes: {other}")
    nearest = next((part for part in root.parents if part.exists()), None)
    if nearest is None:
        raise ValueError("Data directory has no existing parent")
    parent = nearest.stat()
    parent_mode = stat.S_IMODE(parent.st_mode)
    # 2026-11-16 自查：`/tmp` 这类**root 属主 + sticky 位**的系统临时目录是公认安全模式，
    # 原来按"父目录必须属我且不可被组/他人写"直接拒，导致临时目录下建根一律失败
    # （chat_launcher 的"配置冲突"用例实为此错）。sticky 例外与祖先链判定保持一致。
    sticky_system_tmp = bool(parent_mode & stat.S_ISVTX) and parent.st_uid == 0
    if sticky_system_tmp:
        pass
    elif parent.st_uid != os.getuid() or parent_mode & 0o022:
        raise ValueError("Data directory requires a user-owned non-shared parent")
    # 祖先链：任何人拥有的祖先都能被其属主重命名/替换（审计 b1 finding 1）。
    # 只拒"属主既不是我也不是 root"和"其他人可写"——组可写但属主是我的目录（本机
    # /Volumes/<外置盘> 就是 0775）必须放行，否则真实装机根本起不来。
    for ancestor_path in nearest.parents:
        try:
            ancestor = ancestor_path.stat()
        except OSError:
            raise ValueError("Data directory ancestor is unreadable") from None
        if ancestor.st_uid not in (os.getuid(), 0):
            raise ValueError("Data directory ancestor must be owned by this user or root")
        mode = stat.S_IMODE(ancestor.st_mode)
        # 2026-11-16 自查：/tmp 这类**带 sticky 位且属主为 root** 的系统临时目录
        # 是公认的安全模式（别人删不掉你的条目），原来一并按"人人可写"拒绝，
        # 导致所有把数据根放在临时目录的场景（测试、验收）全部起不来。
        sticky_system_tmp = bool(mode & stat.S_ISVTX) and ancestor.st_uid == 0
        if mode & 0o002 and not sticky_system_tmp:
            raise ValueError("Data directory ancestor must not be world-writable")
    if root.exists():
        private_directory(root)
        for name in NAMES + ISOLATED_SUBDIRS:
            target = safe_absolute(root / name)
            if target.exists():
                private_directory(target)
        # Only inspect known product files; unrelated user files remain untouched.
        for name in (
            "engine-home/config.yaml",
            "engine-home/inner-config.yaml",
            "engine-home/state.db",
            "engine-home/state.db-wal",
            "engine-home/state.db-shm",
            "launcher-session.lock",
            "launcher-session.json",
        ):
            target = safe_absolute(root / name)
            if target.exists():
                info = target.stat()
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid()
                    or info.st_nlink != 1
                    # 0644/0666 的配置、库、会话文件同样是泄漏面（审计 b1 finding 3）
                    or stat.S_IMODE(info.st_mode) & 0o077
                ):
                    raise ValueError(
                        "Product files must be owned regular files without hard links: "
                        + str(name))
        attempts = safe_absolute(root / "launcher-attempts")
        if attempts.exists():
            private_directory(attempts)
    return root


def self_evaluate() -> dict[str, object]:
    """Inspect public path policy only; never stat/create a user's data root."""
    from datetime import datetime

    names = list(NAMES)
    checks = {
        "safe_directory_names": bool(names)
        and len(set(names)) == len(names)
        and all(
            isinstance(n, str)
            and n not in {"", ".", ".."}
            and Path(n).name == n
            and not Path(n).is_absolute()
            for n in names
        ),
        "absolute_boundaries": all(p.is_absolute() for p in (PROJECT, HOST_ROOT, LEGACY)),
        "legacy_is_product_subtree": PROJECT in LEGACY.parents,
        "overlap_guard": overlap(PROJECT, PROJECT / "candidate")
        and not overlap(PROJECT, HOST_ROOT),
    }
    return {
        "module": "product_home",
        "domain": "POSIX private data directories path traversal ownership permissions",
        "current_version": "1.0.0",
        "known_limitations": [
            "Directory validation is not an OS sandbox or race-free descriptor traversal.",
            "This evaluation inspects policy only, not production directories, ownership or permissions.",
        ],
        "improvement_directions": [
            "Evaluate descriptor-based traversal against symlink replacement races."
        ],
        "last_evaluated_at": datetime.now(UTC).isoformat(),
        "directory_names": names,
        "checks": checks,
        "ok": all(checks.values()),
    }


def make_private(path: Path) -> None:
    missing: list[Path] = []
    current = path
    while not current.exists():
        missing.append(current)
        current = current.parent
    for target in reversed(missing):
        target.mkdir(mode=0o700, exist_ok=True)
        private_directory(target)
    private_directory(path)


def prepare_root(path: Path | None, *, legacy: Path = LEGACY) -> Path:
    if path is None:
        value = os.environ.get("JARVIS_HOME")
        home = Path(value) if value else Path(pwd.getpwuid(os.getuid()).pw_dir) / ".jarvis"
        home = validate_root(home, legacy=legacy)
        make_private(home)
        path = home / "sessions"
    root = validate_root(path, legacy=legacy)
    make_private(root)
    for name in NAMES:
        make_private(root / name)
    return validate_root(root, legacy=legacy)
