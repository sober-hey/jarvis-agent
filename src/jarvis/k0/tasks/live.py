"""Runtime live-release gate and filesystem safeguards for K0 task jobs.

The source registry deliberately remains a conservative shadow registry.  A
server operator promotes individual kinds by placing their exact names in the
LIVE file.  Removing that file (or a line) takes effect for subsequent jobs.
"""

from __future__ import annotations

try:
    from site_paths import site_path as _site_path
except ImportError:
    from packaging.site_paths import site_path as _site_path

import hashlib
import os
import shutil
from pathlib import Path
from typing import Any

from .errors import TaskRejected

LIVE_FILE_ENV = "JARVIS_K0_LIVE_FILE"
PROTECTED_ROOTS_ENV = "JARVIS_K0_PROTECTED_ROOTS_FILE"
ARCHIVE_ROOT_ENV = "JARVIS_K0_ARCHIVE_ROOT"
DEFAULT_PROTECTED_ROOTS = _site_path("/usr/local/etc/jarvis-k0/protected_roots.txt")
DEFAULT_ARCHIVE_ROOT = _site_path("/srv/jarvis-archive")
SYSTEM_MAINTAIN = "system.maintain"
ROOT_EXEC = "root.exec"

# A kind listed here must not be promoted out of shadow yet: the value is the
# defect that has to be fixed first, quoted verbatim in the rejection detail so
# the operator reads the reason at the moment promotion is attempted.
RELEASE_BLOCKERS = {
    "skill.generate": "放行前先解决 tmp 总量上限，并把来源标记绑定注册表或 manifest 哈希",
}


def release_blocker(kind: str) -> str:
    """Why ``kind`` may not go live yet; empty string when nothing blocks it."""

    return RELEASE_BLOCKERS.get(kind, "")


def live_file(root: Path, environ: dict[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    return Path(env.get(LIVE_FILE_ENV, str(root / "LIVE")))


def live_kinds(root: Path, environ: dict[str, str] | None = None) -> frozenset[str]:
    """Read the operator's allowlist; a missing/unreadable file means none."""

    try:
        lines = live_file(root, environ).read_text(encoding="utf-8").splitlines()
    except OSError:
        return frozenset()
    return frozenset(
        line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")
    )


def is_live(root: Path, kind: str, environ: dict[str, str] | None = None) -> bool:
    # Device relays have no device-side implementation in this release.
    # ``device.agent`` is the exception: it is served by the server-side router,
    # so it is live whenever the runner has one.
    if kind.startswith("device.") and kind != "device.agent":
        return False
    if kind in RELEASE_BLOCKERS:
        # Fail closed.  The LIVE file is the operator's allowlist, but a kind
        # with an unfixed defect must not execute even if it is listed there:
        # a note in a report is not a gate, so the gate is here.
        return False
    if kind == SYSTEM_MAINTAIN:
        # Only live while the root-side broker queue exists (jarvis-sysmaint-broker.path).
        from .handlers.system_maintain import available

        if not available():
            return False
    if kind == ROOT_EXEC:
        # Only live while the root broker queue exists (jarvis-root-broker.path).
        from .handlers.root_exec import available

        if not available():
            return False
    return kind in live_kinds(root, environ)


def _within(candidate: Path, parent: Path) -> bool:
    try:
        candidate.resolve(strict=False).relative_to(parent.resolve(strict=False))
        return True
    except ValueError:
        return False


def protected_roots(environ: dict[str, str] | None = None) -> tuple[Path, ...]:
    env = os.environ if environ is None else environ
    source = Path(env.get(PROTECTED_ROOTS_ENV, DEFAULT_PROTECTED_ROOTS))
    try:
        lines = source.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise TaskRejected("protected_roots_unavailable", str(source)) from exc
    roots: list[Path] = []
    for raw in lines:
        text = raw.strip()
        if not text or text.startswith("#"):
            continue
        path = Path(text)
        if not path.is_absolute():
            raise TaskRejected("protected_roots_invalid", text)
        roots.append(path.resolve(strict=False))
    return tuple(roots)


def _absolute_values(value: Any) -> list[Path]:
    if isinstance(value, str):
        return [Path(value)] if value.startswith("/") else []
    if isinstance(value, dict):
        return [path for item in value.values() for path in _absolute_values(item)]
    if isinstance(value, (list, tuple)):
        return [path for item in value for path in _absolute_values(item)]
    return []


def guard_live_access(
    *, root: Path, params: Any, environ: dict[str, str] | None = None, kind: str = ""
) -> None:
    """Fail closed if live work could touch protected or source-tree paths.

    ``root.exec`` is the one kind whose arguments are *meant* to name system
    paths: the root broker classifies them and backs up before running.  Its
    workspace root is still checked; only the argv paths are exempt.
    """

    roots = protected_roots(environ)
    candidates = [root.resolve(strict=False)]
    if kind != ROOT_EXEC:
        candidates.extend(_absolute_values(params))
    opt_tree = Path(_site_path("/opt/jarvis"))
    for candidate in candidates:
        resolved = candidate.resolve(strict=False)
        if _within(resolved, opt_tree):
            raise TaskRejected("selfdev_tree_forbidden", str(resolved))
        if any(_within(resolved, item) for item in roots):
            raise TaskRejected("protected_path", str(resolved))


def archive_before_replace(
    path: Path, *, environ: dict[str, str] | None = None
) -> dict[str, str] | None:
    """Copy an existing /var/lib/jarvis file to the archive and hash-check it."""

    target = path.resolve(strict=False)
    data_root = Path(_site_path("/var/lib/jarvis"))
    if not target.exists() or not target.is_file() or not _within(target, data_root):
        return None
    env = os.environ if environ is None else environ
    archive_root = Path(env.get(ARCHIVE_ROOT_ENV, DEFAULT_ARCHIVE_ROOT))
    relative = target.relative_to(data_root)
    destination = archive_root / relative
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(target, destination)
        source_hash = hashlib.sha256(target.read_bytes()).hexdigest()
        archive_hash = hashlib.sha256(destination.read_bytes()).hexdigest()
    except OSError as exc:
        raise TaskRejected("archive_failed", str(target)) from exc
    if source_hash != archive_hash:
        raise TaskRejected("archive_hash_mismatch", str(target))
    return {"path": str(destination), "sha256": source_hash}
