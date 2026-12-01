"""Workspace-confined filesystem access with dirfd-based checks.

Rules enforced here, in one place so no handler can bypass them:

- relative paths only: no absolute paths, no ``..``/``.`` segments, no NUL,
  no empty or over-long segment, bounded depth;
- symlinks are refused at every component (``O_NOFOLLOW`` on each directory
  and on the leaf), so a link cannot smuggle a write out of the workspace;
- hardlinks are refused for the leaf (``st_nlink`` must be 1);
- only regular files are read or written: devices, FIFOs, sockets and
  directories are refused;
- reads are size-capped *before* the bytes are loaded;
- writes are temp-file + ``os.replace`` inside the same directory, so a
  partial write never replaces a good file;
- reported paths are always the ledger-visible path below the workspace root.

Every refusal raises :class:`TaskRejected` with a stable code, which the runner
records as the rejection reason.
"""

from __future__ import annotations

import errno
import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from .errors import TaskRejected

MAX_DEPTH = 32
MAX_SEGMENT = 128
MAX_PATH_CHARS = 1024
RESERVED_PREFIX = ".k0tmp-"
_OPEN_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def split_relpath(rel: object, *, what: str = "path") -> tuple[str, ...]:
    """Validate a workspace-relative path and return its parts."""

    if not isinstance(rel, str):
        raise TaskRejected("invalid_path", f"{what} must be a string")
    if not rel or len(rel) > MAX_PATH_CHARS:
        raise TaskRejected("invalid_path", f"{what} is empty or too long")
    if "\x00" in rel:
        raise TaskRejected("invalid_path", f"{what} contains NUL")
    if rel.startswith("/"):
        raise TaskRejected("path_escape", f"{what} is absolute")
    parts = rel.split("/")
    if len(parts) > MAX_DEPTH:
        raise TaskRejected("invalid_path", f"{what} is too deep")
    for part in parts:
        if part in {"", ".", ".."}:
            raise TaskRejected("path_escape", f"{what} contains a dot segment")
        if len(part) > MAX_SEGMENT:
            raise TaskRejected("invalid_path", f"{what} has an over-long segment")
        if part.startswith(RESERVED_PREFIX):
            raise TaskRejected("invalid_path", f"{what} uses a reserved name")
        if part != part.strip():
            raise TaskRejected("invalid_path", f"{what} has surrounding whitespace")
    return tuple(parts)


@dataclass(frozen=True)
class FileState:
    """Metadata of an existing regular workspace file."""

    size: int
    sha256: str
    mode: int
    nlink: int


@dataclass(frozen=True)
class WriteResult:
    """What a write did, as recorded in the ledger."""

    created: bool
    size_before: int
    size_after: int
    sha256_before: str
    sha256_after: str


class WorkspaceError(TaskRejected):
    """Kept as a subclass for callers that want a workspace-specific name."""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Workspace:
    """A directory tree that every task file operation is confined to."""

    def __init__(self, root: Path, *, create: bool = False) -> None:
        candidate = Path(root)
        if create and not os.path.lexists(candidate):
            try:
                os.makedirs(candidate, mode=0o700)
            except OSError as exc:
                raise WorkspaceError("workspace_unavailable", type(exc).__name__) from exc
        try:
            info = os.lstat(candidate)
        except OSError as exc:
            raise WorkspaceError("workspace_unavailable", type(exc).__name__) from exc
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise WorkspaceError("workspace_unavailable", "workspace root is not a real directory")
        self.root = Path(os.path.realpath(candidate))

    # -- path helpers -------------------------------------------------
    def path_of(self, rel: object) -> Path:
        parts = split_relpath(rel)
        return self.root.joinpath(*parts)

    def ensure_dir(self, rel: object, *, mode: int = 0o700) -> Path:
        """Create ``rel`` (and parents) inside the workspace, refusing links."""

        parts = split_relpath(rel)
        fd = self._open_root()
        try:
            for part in parts:
                child = self._descend(fd, part, create=True, mode=mode)
                parent, fd = fd, child
                os.close(parent)
        finally:
            os.close(fd)
        # Re-check every component without following links: the dirfd walk
        # already did that, but a later symlink swap must not change the
        # answer reported to callers.
        current = self.root
        for part in parts:
            current = current / part
            if os.path.islink(current):
                raise WorkspaceError("symlink_refused", "directory component is a symlink")
        return current

    def _open_root(self) -> int:
        try:
            return os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        except OSError as exc:
            raise WorkspaceError("workspace_unavailable", type(exc).__name__) from exc

    def _descend(self, parent: int, name: str, *, create: bool, mode: int = 0o700) -> int:
        """Open ``name`` under ``parent`` as a directory, never following links."""

        try:
            return os.open(name, _OPEN_DIR, dir_fd=parent)
        except FileNotFoundError:
            if not create:
                raise WorkspaceError("path_missing", "directory component is missing") from None
        except OSError as exc:
            if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                raise WorkspaceError("symlink_refused", "directory component is a symlink") from exc
            raise WorkspaceError("path_unreadable", type(exc).__name__) from exc
        try:
            os.mkdir(name, mode, dir_fd=parent)
        except FileExistsError:
            pass
        except OSError as exc:
            raise WorkspaceError("path_unwritable", type(exc).__name__) from exc
        try:
            return os.open(name, _OPEN_DIR, dir_fd=parent)
        except OSError as exc:
            raise WorkspaceError("symlink_refused", type(exc).__name__) from exc

    def _open_parent(self, parts: tuple[str, ...], *, create: bool) -> int:
        fd = self._open_root()
        try:
            for part in parts[:-1]:
                child = self._descend(fd, part, create=create)
                parent, fd = fd, child
                os.close(parent)
            return fd
        except BaseException:
            os.close(fd)
            raise

    # -- inspection ---------------------------------------------------
    @staticmethod
    def _stat_leaf(fd: int, name: str) -> os.stat_result | None:
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise WorkspaceError("path_unreadable", type(exc).__name__) from exc
        if stat.S_ISLNK(info.st_mode):
            raise WorkspaceError("symlink_refused", "target is a symlink")
        if not stat.S_ISREG(info.st_mode):
            raise WorkspaceError("not_regular_file", "target is not a regular file")
        if info.st_nlink != 1:
            raise WorkspaceError("hardlink_refused", "target has extra hard links")
        return info

    def exists(self, rel: object) -> bool:
        parts = split_relpath(rel)
        try:
            fd = self._open_parent(parts, create=False)
        except WorkspaceError as exc:
            if exc.code == "path_missing":
                return False
            raise
        try:
            try:
                info = os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                return False
            except OSError as exc:
                raise WorkspaceError("path_unreadable", type(exc).__name__) from exc
            if stat.S_ISLNK(info.st_mode):
                raise WorkspaceError("symlink_refused", "target is a symlink")
            # Directories are legitimate targets for existence checks (a job's
            # working directory), so this deliberately accepts any type.
            return True
        finally:
            os.close(fd)

    def read(self, rel: object, *, max_bytes: int) -> bytes:
        parts = split_relpath(rel)
        fd = self._open_parent(parts, create=False)
        try:
            info = self._stat_leaf(fd, parts[-1])
            if info is None:
                raise WorkspaceError("path_missing", "target file is missing")
            if info.st_size > max_bytes:
                raise WorkspaceError("file_too_large", f"{info.st_size} > {max_bytes}")
            try:
                handle = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            except OSError as exc:
                raise WorkspaceError("path_unreadable", type(exc).__name__) from exc
            try:
                data = os.read(handle, max_bytes + 1)
            finally:
                os.close(handle)
        finally:
            os.close(fd)
        if len(data) > max_bytes:
            raise WorkspaceError("file_too_large", f"read exceeded {max_bytes} bytes")
        return data

    def stat(self, rel: object, *, max_bytes: int = 8 * 1024 * 1024) -> FileState:
        """Return size/hash of an existing file; refuses links and non-files."""

        data = self.read(rel, max_bytes=max_bytes)
        parts = split_relpath(rel)
        fd = self._open_parent(parts, create=False)
        try:
            info = self._stat_leaf(fd, parts[-1])
        finally:
            os.close(fd)
        if info is None:  # pragma: no cover - read() already proved it exists
            raise WorkspaceError("path_missing", "target file is missing")
        return FileState(
            size=info.st_size,
            sha256=_sha256(data),
            mode=stat.S_IMODE(info.st_mode),
            nlink=info.st_nlink,
        )

    # -- mutation -----------------------------------------------------
    def write(self, rel: object, data: bytes, *, mode: str) -> WriteResult:
        """Write ``data`` to ``rel`` using ``create``/``overwrite``/``append``."""

        if mode not in {"create", "overwrite", "append", "upsert"}:
            raise WorkspaceError("invalid_write_mode", mode)
        parts = split_relpath(rel)
        fd = self._open_parent(parts, create=True)
        name = parts[-1]
        try:
            before = self._stat_leaf(fd, name)
            size_before = before.st_size if before is not None else 0
            sha_before = ""
            if before is not None:
                try:
                    handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
                except OSError as exc:
                    raise WorkspaceError("path_unreadable", type(exc).__name__) from exc
                try:
                    sha_before = _sha256(os.read(handle, max(size_before, 1)))
                finally:
                    os.close(handle)
            if mode == "create" and before is not None:
                raise WorkspaceError("path_exists", "create refuses to clobber")
            if mode in {"overwrite", "append"} and before is None:
                raise WorkspaceError("path_missing", f"{mode} needs an existing file")
            if mode == "append":
                self._append(fd, name, data)
            else:
                self._replace(fd, name, data)
            after = self._stat_leaf(fd, name)
            if after is None:
                raise WorkspaceError("write_lost", "written file vanished")
            expected_size = after.st_size
        finally:
            os.close(fd)
        current = self.read("/".join(parts), max_bytes=max(expected_size, 1))
        if len(current) != expected_size:
            raise WorkspaceError("write_verification_failed", "size mismatch after write")
        if mode == "append":
            # Only the appended tail can be verified without keeping the old
            # bytes in memory, but a partial append is exactly what matters.
            if not current.endswith(data):
                raise WorkspaceError(
                    "write_verification_failed", "appended tail mismatch after write"
                )
        elif _sha256(current) != _sha256(data):
            raise WorkspaceError("write_verification_failed", "hash mismatch after write")
        return WriteResult(
            created=before is None,
            size_before=size_before,
            size_after=expected_size,
            sha256_before=sha_before,
            sha256_after=_sha256(current),
        )

    def _append(self, fd: int, name: str, data: bytes) -> None:
        try:
            handle = os.open(
                name, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd
            )
        except OSError as exc:
            raise WorkspaceError("path_unwritable", type(exc).__name__) from exc
        try:
            written = 0
            view = memoryview(data)
            while written < len(data):
                written += os.write(handle, view[written:])
            os.fsync(handle)
        finally:
            os.close(handle)

    def _replace(self, fd: int, name: str, data: bytes) -> None:
        temporary = f"{RESERVED_PREFIX}{os.urandom(8).hex()}"
        try:
            handle = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=fd,
            )
        except OSError as exc:
            raise WorkspaceError("path_unwritable", type(exc).__name__) from exc
        try:
            try:
                written = 0
                view = memoryview(data)
                while written < len(data):
                    written += os.write(handle, view[written:])
                os.fsync(handle)
            finally:
                os.close(handle)
            # Re-check the destination right before the rename: the symlink
            # check in _stat_leaf happened before the temp file was written.
            self._stat_leaf(fd, name)
            os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
        except BaseException:
            try:
                os.unlink(temporary, dir_fd=fd)
            except OSError:
                pass
            raise

    def snapshot(self, source_rel: object, dest_rel: object) -> FileState:
        """Copy the current bytes of ``source_rel`` to ``dest_rel`` (create-only)."""

        parts = split_relpath(source_rel)
        state = self.stat(source_rel)
        data = self.read("/".join(parts), max_bytes=max(state.size, 1))
        self.write(dest_rel, data, mode="create")
        return self.stat(dest_rel, max_bytes=max(len(data), 1))
