"""Cross-process write bridge for the spine fact log (D9).

``spine.Store.commit`` compares ``MAX(seq)`` with its in-memory view inside
``BEGIN IMMEDIATE`` and raises ``RuntimeError("fact log changed under the
writer")`` when another process wrote first. Wrap every cross-process write in
:func:`commit`: it takes a file lock, reloads a stale view, and retries a bounded
number of times.
"""

from __future__ import annotations

import fcntl
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

CONFLICT_MESSAGE = "fact log changed under the writer"

MODULE = "spine_writer"
VERSION = "1.0"

try:  # D-P0-6: fail fast at import when the private reload entry point disappears.
    from jarvis.spine import Store as _Store
except Exception:  # pragma: no cover - packaging tests import with src on sys.path
    _Store = None  # type: ignore[assignment]

if _Store is None or not hasattr(_Store, "_load"):
    raise RuntimeError("spine Store 接口变了：缺少 Store._load，spine_writer 需要同步")


class WriterConflict(RuntimeError):
    """Raised when the fact log kept changing under this writer."""


def _root(root: Path | str | None, path: Path | str | None = None) -> Path:
    """数据根：显式 > 环境变量 > 由库路径反推（``<root>/state/spine/spine.db``）。"""
    if root:
        return Path(root)
    env = os.environ.get("JARVIS_DATA_ROOT")
    if env:
        return Path(env)
    if path is not None:
        candidate = Path(path).resolve()
        if candidate.parent.name == "spine" and candidate.parent.parent.name == "state":
            return candidate.parents[2]
    return Path(".")


@contextmanager
def writer_lock(root: Path | str | None, *, blocking: bool = True,
                path: Path | str | None = None) -> Iterator[int]:
    """Hold the machine-wide spine write lock (``<root>/state/spine/spine.write.lock``)."""
    directory = _root(root, path) / "state" / "spine"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / "spine.write.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


BUSY_TIMEOUT_MS = 5000
OPEN_ATTEMPTS = 20


def open_store(path: Path | str, root: Path | str | None = None, *,
               attempts: int = OPEN_ATTEMPTS) -> Any:
    """跨进程打开 spine 库的唯一入口（A-R2-3.6）。

    ``Store.__init__`` 会 ``executescript`` 建表（含 ``PRAGMA journal_mode=WAL``），
    两个进程同时打开同一文件时会互相拿不到锁、直接抛 ``database is locked``。
    这里在写锁内打开（与写操作同一把锁，天然互斥），并对锁竞争做有界重试；
    打开后再设 ``busy_timeout``，让后续读也等而不是立刻失败。
    """
    last: BaseException | None = None
    for attempt in range(attempts):
        try:
            with writer_lock(root, path=path):
                store = _Store(path)
            store._connection.execute(f"PRAGMA busy_timeout={int(BUSY_TIMEOUT_MS)}")
            return store
        except sqlite3.OperationalError as exc:
            last = exc
            text = str(exc).lower()
            if "locked" not in text and "busy" not in text:
                raise
            time.sleep(0.05 * min(attempt + 1, 10))
    raise last  # pragma: no cover - 只有在锁永久被占时到这里


def reload_if_stale(store: Any) -> bool:
    """Reload ``store.view`` when another process appended facts; True if reloaded."""
    with store._lock:
        row = store._connection.execute("SELECT COALESCE(MAX(seq), 0) AS seq FROM facts").fetchone()
        latest = int(row["seq"])
        if latest == store.view.seq:
            return False
        store.view = store._load()
        return True


def commit(store: Any, produce: Callable[..., Any], *, at: str,
           root: Path | str | None = None, retries: int = 5):
    """Commit ``produce`` under the cross-process lock, reloading and retrying."""
    last: BaseException | None = None
    for attempt in range(retries):
        with writer_lock(root):
            reload_if_stale(store)
            try:
                return store.commit(produce, at=at)
            except RuntimeError as exc:
                last = exc
                if CONFLICT_MESSAGE not in str(exc) or attempt == retries - 1:
                    raise
    raise WriterConflict(str(last))  # pragma: no cover - loop always returns or raises


def self_evaluate() -> dict[str, object]:
    """Static metadata only."""
    return {
        "module": MODULE,
        "domain": "spine_fact_log",
        "current_version": VERSION,
        "known_limitations": [
            "依赖 spine.Store 的私有 _load() 与 _connection，接口改名必须同步本模块",
            "锁是单机文件锁，多机共写同一 spine.db 不覆盖",
            "P0 只交付入口，实际接线在 P1 登记阶段",
        ],
    }
