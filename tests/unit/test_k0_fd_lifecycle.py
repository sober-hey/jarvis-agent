"""Product-owned directory handles must close on success and partial failure."""

import gc
import os
import threading

import pytest

from jarvis.k0.tasks.paths import Workspace, WorkspaceError
from jarvis.k0.tasks.runner import TaskRunner


@pytest.fixture(autouse=True)
def no_cyclic_gc():
    """Resource ownership must not depend on a later GC cycle."""
    enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if enabled:
            gc.enable()


def fd_count():
    if not os.path.isdir("/proc/self/fd"):
        pytest.skip("Linux procfs lifecycle measurement")
    return len(os.listdir("/proc/self/fd"))


@pytest.mark.parametrize(
    "operation", ["ensure", "ensure_symlink", "write_read", "missing", "symlink"]
)
def test_workspace_walk_releases_each_parent(tmp_path, operation):
    workspace = Workspace(tmp_path)
    (tmp_path / "one" / "two").mkdir(parents=True)
    (tmp_path / "one" / "two" / "link").symlink_to(tmp_path, target_is_directory=True)
    before = fd_count()
    for _ in range(64):
        if operation == "ensure":
            workspace.ensure_dir("one/two/three")
        elif operation == "ensure_symlink":
            with pytest.raises(WorkspaceError):
                workspace.ensure_dir("one/two/link/three")
        elif operation == "write_read":
            workspace.write("one/two/output", b"data", mode="upsert")
            assert workspace.read("one/two/output", max_bytes=4) == b"data"
        else:
            path = "one/two/absent/file" if operation == "missing" else "one/two/link/file"
            with pytest.raises(WorkspaceError):
                workspace.read(path, max_bytes=4)
        assert fd_count() == before


@pytest.mark.parametrize("mode", ["shadow", "on"])
def test_repeated_runner_creation_execution_review_has_no_fd_growth(tmp_path, monkeypatch, mode):
    import redteam_gate

    monkeypatch.setenv("JARVIS_REDTEAM_MODE", "off")
    before = fd_count()
    for number in range(64):
        gate = redteam_gate.RedteamGate(
            mode=mode,
            policy={
                "redteam": {"model_id": "deepseek-v4-pro", "provider": "dashscope"},
                "guardrails": {"redteam_differs_from_executor": True},
            },
            reviewer=lambda **kwargs: '{"verdict":"pass","findings":[],"reason":"offline"}',
            recorder=lambda entry: None,
            source="test",
            environ={
                "JARVIS_REDTEAM_RECEIPT_KEY": str(tmp_path / "receipt.key"),
                "JARVIS_COMPANY_ROOT": str(tmp_path / "company"),
            },
        )
        runner = TaskRunner(tmp_path / str(number), redteam=gate, executor_model="deepseek-flash")
        job = f"lifecycle-{number}"
        runner.submit(
            {
                "job_id": job,
                "kind": "workspace.write",
                "params": {"path": "nested/output.txt", "mode": "create", "content": "content"},
            }
        )
        assert runner.run(job)["state"] == "REVIEWING"
        assert runner.wait_redteam(5)
        for worker in runner._redteam_workers:
            worker.join(5)
            assert not worker.is_alive()
        assert runner.status(job)["state"] == "SUCCEEDED"
        assert fd_count() == before
    assert not any(t.name.startswith("k0-review-lifecycle-") for t in threading.enumerate())
