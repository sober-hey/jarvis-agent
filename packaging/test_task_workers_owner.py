"""D5: only one process may own the worker pool (flock), so the owner is fixed
by configuration rather than by start-up order.
"""

from __future__ import annotations

import pytest

import task_workers as tw


def test_second_start_raises_owned(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_TASK_WORKERS", "1")
    root = tmp_path / "root"
    root.mkdir()
    first = tw.TaskPool(root, _Ledger(), executor=object(), gate=lambda _: None, resources=lambda: 1)
    second = tw.TaskPool(root, _Ledger(), executor=object(), gate=lambda _: None, resources=lambda: 1)
    monkeypatch.setattr(tw, "recover_tasks", lambda ledger: None)
    monkeypatch.setattr(tw.TaskPool, "_loop", lambda self: None)
    first.start()
    try:
        with pytest.raises(RuntimeError) as info:
            second.start()
        assert "task_pool_already_owned" in str(info.value)
    finally:
        first.stop()
        if first.owner_fd is not None:
            __import__("os").close(first.owner_fd)
            first.owner_fd = None


class _Ledger:
    def event(self, *a, **k):
        return None
