"""D9: spine_writer serialises cross-process writes to the spine fact log."""

from __future__ import annotations

import multiprocessing
import sys
import threading
import time
from pathlib import Path

import pytest

# src/jarvis/ 才是真正的包；packaging/ 里有一个同名的 ``jarvis.py`` 模块。
# 兄弟测试模块在导入期就把 packaging/ 插到 sys.path[0]，于是跑全量时下面 spawn
# 出来的子进程继承了「packaging/ 排在 src/ 前面」的 sys.path，``import jarvis``
# 就解析成那个模块（"'jarvis' is not a package"），子进程直接崩。这里在导入包
# 之前把 src/ 重新钉到 packaging/ 前面，让本进程和每个 spawn 子进程都拿到真实包。
_SRC = Path(__file__).resolve().parent.parent / "src"
_PKG = Path(__file__).resolve().parent
if _SRC.is_dir():
    for _entry in (str(_PKG), str(_SRC)):
        while _entry in sys.path:
            sys.path.remove(_entry)
    sys.path.insert(0, str(_PKG))
    sys.path.insert(0, str(_SRC))

import sys as _sys
import pathlib as _pathlib
_src = str(_pathlib.Path(__file__).resolve().parents[1] / "src")
while _src in _sys.path:
    _sys.path.remove(_src)
_sys.path.insert(0, _src)
_j = _sys.modules.get("jarvis")
if _j is not None and not hasattr(_j, "__path__"):
    del _sys.modules["jarvis"]

from jarvis.spine import Store
from jarvis.spine.model import Change, Fact

import spine_writer

AT = "2026-11-22T09:00:00Z"


def _append(store, label: str):
    def produce(view):
        seq = view.next_id("events")
        return [Fact(seq, AT, "written", (Change("events", str(seq), {"at": AT, "type": "written", "body": label}),))]

    return produce


def _worker(path: str, count: int, label: str, root: str, done) -> None:
    store = spine_writer.open_store(path, root)  # A-R2-3.6：跨进程统一入口
    try:
        for index in range(count):
            spine_writer.commit(store, _append(store, f"{label}-{index}"), at=AT, root=root)
    finally:
        store.close()
        done.set()


def test_two_processes_no_conflict(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    db = tmp_path / "spine.db"
    root = tmp_path / "data"
    root.mkdir()
    events = [ctx.Event(), ctx.Event()]
    procs = [
        ctx.Process(target=_worker, args=(str(db), 500, f"p{i}", str(root), events[i]))
        for i in range(2)
    ]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(120)
    assert [proc.exitcode for proc in procs] == [0, 0]

    store = spine_writer.open_store(db, root)
    try:
        assert store.fact_count() == 1000
        assert store.integrity() is True
        seqs = [int(row["seq"]) for row in store._connection.execute("SELECT seq FROM facts ORDER BY seq")]
        assert seqs == list(range(1, 1001))
        online = store.view.snapshot()
    finally:
        store.close()
    reopened = spine_writer.open_store(db, root)
    try:
        assert reopened.view.snapshot() == online
    finally:
        reopened.close()


def test_conflict_retries_on_stale(tmp_path):
    db = tmp_path / "spine.db"
    root = tmp_path / "data"
    root.mkdir()
    first = spine_writer.open_store(db, root)
    second = spine_writer.open_store(db, root)
    try:
        spine_writer.commit(first, _append(first, "a"), at=AT, root=root)
        # second's view is stale now; commit must reload instead of raising.
        spine_writer.commit(second, _append(second, "b"), at=AT, root=root)
        assert second.fact_count() == 2
    finally:
        first.close()
        second.close()


def test_lock_is_exclusive(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    held = threading.Event()
    release = threading.Event()
    errors: list[BaseException] = []

    def holder() -> None:
        try:
            with spine_writer.writer_lock(root):
                held.set()
                release.wait(5)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    thread = threading.Thread(target=holder)
    thread.start()
    held.wait(5)
    try:
        with pytest.raises(BlockingIOError):
            with spine_writer.writer_lock(root, blocking=False):
                pass
    finally:
        release.set()
        thread.join(5)
    assert errors == []


def test_lock_file_permissions(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    with spine_writer.writer_lock(root):
        path = Path(root) / "state" / "spine" / "spine.write.lock"
        assert path.exists()
        assert path.stat().st_mode & 0o777 == 0o600
