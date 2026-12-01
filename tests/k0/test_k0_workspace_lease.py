"""K0 工作区租约的端到端测试与 off 负控（ACCEPTANCE_R2 §4 第 1 条）。

真实入口＝``JobWorkspace.write()``（handler 写文件的唯一通道）以及真实的
``workspace_write.run`` handler。ON 档从 coord.db 用 SQL 查到对应的 ``path_leases``
行（含 fencing 令牌）与 ``coord_events`` 的 ``lease.acquired`` 事件行；off 档
coord.db 不建、不写租约、写入照常成功。

不起真沙箱、不跑真命令；只用 tmp 目录与假 job 参数。
"""

from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

import coord_ledger
import file_lease
import pytest

from jarvis.k0.tasks.errors import TaskFailure
from jarvis.k0.tasks.handlers import workspace_write
from jarvis.k0.tasks.paths import Workspace
from jarvis.k0.tasks.runner import JobWorkspace


def _coord_db(root):
    return root / "state" / "coord" / "coord.db"


def _rows(db_path, sql, params=()):
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql, params).fetchall()]
    finally:
        con.close()


@pytest.fixture()
def on_env(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_COORD_MODE", "on")
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path))
    ws = Workspace(tmp_path / "workspace", create=True)
    return tmp_path, ws


def test_on_write_acquires_lease_and_records_coord_event(on_env):
    root, ws = on_env
    jw = JobWorkspace(ws, "", job_id="k0t-lease-a", timeout_s=30.0)

    jw.write("deliver/report.txt", b"hello", mode="create")

    # 文件真的落盘（写入没被租约挡住）
    assert (ws.root / "deliver" / "report.txt").read_bytes() == b"hello"

    db = _coord_db(root)
    assert db.exists(), "ON 档应建出 coord.db"
    leases = _rows(db, "SELECT * FROM path_leases")
    assert len(leases) == 1
    lease = leases[0]
    # 作用域＝工作区内目标相对路径；owner_ref＝job_id；fencing 是自增序号≥1
    assert lease["owner_ref"] == "k0t-lease-a"
    assert int(lease["fencing"]) >= 1
    assert lease["path"].endswith("workspace/deliver/report.txt")

    # 令牌记进 coord 事件：lease.acquired 事件体里带着同一条租约行的 fencing
    events = _rows(db, "SELECT * FROM coord_events WHERE type = 'lease.acquired'")
    assert len(events) == 1
    body = json.loads(events[0]["body"])
    fencing_in_body = [
        int(c["row"]["fencing"]) for c in body["changes"] if c["table"] == "path_leases"
    ]
    assert fencing_in_body == [int(lease["fencing"])]


def test_shadow_private_path_gets_no_lease(on_env):
    root, ws = on_env
    jw = JobWorkspace(ws, "shadow", job_id="k0t-lease-shadow", timeout_s=30.0)

    jw.write("job1/x.txt", b"v", mode="create")

    # 影子私有产物照常写在 shadow/<job>/ 下
    assert (ws.root / "shadow" / "job1" / "x.txt").read_bytes() == b"v"
    db = _coord_db(root)
    # 前缀 shadow/ 的私有路径不加租约：库要么没建，要么建了但零租约行
    if db.exists():
        assert _rows(db, "SELECT * FROM path_leases") == []


def test_conflict_raises_and_does_not_overwrite(on_env):
    root, ws = on_env
    # 另一个 owner 先占住目标锁（模拟并发 job 正在写同一目标）
    ledger = coord_ledger.open_ledger(root)
    guard = file_lease.LeaseGuard(ledger, root=ws.root, default_ttl_s=60.0)
    held = guard.acquire("deliver/contested.txt", "other-job", ttl_s=60.0)
    assert held["leased"] is True
    holder_fencing = int(held["fencing"])

    jw = JobWorkspace(ws, "", job_id="k0t-lease-b", timeout_s=30.0)
    target = ws.root / "deliver" / "contested.txt"

    with pytest.raises(TaskFailure) as excinfo:
        jw.write("deliver/contested.txt", b"should-not-land", mode="create")

    # 抛 K0 既有错误体系里的冲突失败，且明确「未产生副作用」（可重试）
    assert excinfo.value.code == "lease_conflict"
    assert excinfo.value.effect_applied is False
    # 不得静默覆盖：文件根本没被写出来
    assert not target.exists()
    # 别人的锁还在，fencing 没被推进
    live = _rows(
        _coord_db(root),
        "SELECT * FROM path_leases WHERE released_at IS NULL AND owner_ref = 'other-job'",
    )
    assert len(live) == 1 and int(live[0]["fencing"]) == holder_fencing


def test_off_mode_no_coord_db_and_write_succeeds(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_COORD_MODE", "off")
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path))
    ws = Workspace(tmp_path / "workspace", create=True)
    jw = JobWorkspace(ws, "", job_id="k0t-lease-off", timeout_s=30.0)

    jw.write("deliver/off.txt", b"ok", mode="create")

    # 写入照常成功
    assert (ws.root / "deliver" / "off.txt").read_bytes() == b"ok"
    # off 档零改动：不建库、不写租约
    assert not _coord_db(tmp_path).exists()


def test_handler_conflict_records_retryable_failure(on_env):
    # 走真实 handler（workspace_write.run），证明租约冲突在真实写入口被抛成 K0
    # 的 TaskFailure(effect_applied=False)——runner 现有 ``except TaskFailure``
    # 失败路径据此把 job 记为可重试失败，且文件不落盘。
    root, ws = on_env
    ledger = coord_ledger.open_ledger(root)
    guard = file_lease.LeaseGuard(ledger, root=ws.root, default_ttl_s=60.0)
    guard.acquire("deliver/h.txt", "other-job", ttl_s=60.0)

    jw = JobWorkspace(ws, "", job_id="k0t-lease-h", timeout_s=30.0)
    ctx = SimpleNamespace(
        params={"path": "deliver/h.txt", "mode": "create", "content": "x"},
        workspace=jw,
        job_id="k0t-lease-h",
        release="shadow",
        job_dir=ws.root,
        max_output_bytes=1024 * 1024,
        guard=lambda: None,
        mark_effect=lambda: None,
    )

    with pytest.raises(TaskFailure) as excinfo:
        workspace_write.run(ctx)

    assert excinfo.value.code == "lease_conflict"
    assert excinfo.value.effect_applied is False
    assert not (ws.root / "deliver" / "h.txt").exists()


def test_runner_records_lease_conflict_as_retryable_failure(tmp_path, monkeypatch):
    # 从真实入口 TaskRunner.submit()/run() 进来：把 workspace.write 提到 active，
    # 目标（非 shadow 私有）被另一个 owner 占锁 → handler 的 write() 抛
    # TaskFailure → runner 现有 except TaskFailure 失败路径把它记为 FAILED、
    # effect_applied=False（可重试），且文件不落盘。subprocess 打桩，绝不跑真命令。
    from jarvis.k0.tasks import TaskRunner

    monkeypatch.setenv("JARVIS_COORD_MODE", "on")
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path))
    protected = tmp_path / "protected_roots.txt"
    protected.write_text("", encoding="utf-8")
    monkeypatch.setenv("JARVIS_K0_PROTECTED_ROOTS_FILE", str(protected))
    (tmp_path / "LIVE").write_text("workspace.write\n", encoding="utf-8")

    import subprocess

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0))

    runner = TaskRunner(tmp_path, redteam=None)
    # 另一个 owner 先占住目标锁（工作区内目标相对路径）
    ledger = coord_ledger.open_ledger(tmp_path)
    guard = file_lease.LeaseGuard(ledger, root=tmp_path / "workspace", default_ttl_s=60.0)
    guard.acquire("deliver/r.txt", "other-job", ttl_s=60.0)

    view = runner.submit(
        {
            "job_id": "k0t-lease-run",
            "kind": "workspace.write",
            "params": {"path": "deliver/r.txt", "mode": "create", "content": "x"},
            "origin": {"actor": "test", "turn_id": "t"},
        },
        actor="test",
    )
    assert view["release"] == "active", view  # live 列表把 kind 提成了 active
    assert view["state"] == "PENDING", view

    done = runner.run("k0t-lease-run", actor="test")
    assert done["state"] == "FAILED", done
    assert done["error_code"] == "lease_conflict", done
    assert bool(done["effect_applied"]) is False, done
    assert not (tmp_path / "workspace" / "deliver" / "r.txt").exists()
