"""K0-wire 最小闭环与五条安全语义的专门测试。

每条安全语义一个用例，全部走真实的 SQLite + Worker + Publisher 路径，不做桩。
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from jarvis.k0 import store
from jarvis.k0.guard import K0Guard
from jarvis.k0.service import K0Error, K0Service
from jarvis.mode import mode


def _make_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[K0Service, Path]:
    root = tmp_path / "k0"
    (root / "input").mkdir(parents=True)
    (root / "input" / "a.txt").write_text("alpha\n", encoding="utf-8")
    (root / "input" / "b.txt").write_text("beta\n", encoding="utf-8")
    monkeypatch.setenv("JARVIS_K0_MODE", "on")
    monkeypatch.setenv("JARVIS_K0_ROOT", str(root))
    return K0Service(root=root), root


def _spec(root: Path, key: str = "demo-1") -> dict:
    return {
        "schema_version": 1,
        "request_key": key,
        "task_kind": "inventory.generate",
        "input": {"root": str(root / "input")},
        "output": {"name": "inventory.json"},
    }


def _db(root: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(root / "k0.sqlite3")
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def _rows(connection: sqlite3.Connection, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    cursor = connection.execute(sql, params)
    return cursor.fetchall()


def _run_until_publish_then_kill(root: Path, marker: Path, *, stage: str = "before_effect") -> None:
    """在子进程里造出“崩溃现场”后 SIGKILL（真实 kill -9，无清理机会）。

    stage="before_effect": Attempt 已 ACTIVE、Intent 已 PUBLISHING，但链接尚未发生。
    stage="after_link":   链接已经成功、字节已可读，但 Attempt 还没 close。
    """
    if stage not in ("before_effect", "after_link"):
        raise ValueError(stage)
    script = f"""
import pathlib, time
import jarvis.k0.service as service_module
import jarvis.publisher as publisher_module
from jarvis.k0.service import K0Service

marker = pathlib.Path({str(marker)!r})
stage = {stage!r}

if stage == "before_effect":
    original = service_module.IntentRepository.start_attempt

    def blocking(self, *args, **kwargs):
        attempt = original(self, *args, **kwargs)
        marker.write_text("attempt-active", encoding="utf-8")
        time.sleep(120)
        return attempt

    service_module.IntentRepository.start_attempt = blocking
else:
    original_link = publisher_module.os.link

    def blocking_link(*args, **kwargs):
        result = original_link(*args, **kwargs)
        marker.write_text("linked", encoding="utf-8")
        time.sleep(120)
        return result

    publisher_module.os.link = blocking_link

K0Service(root=pathlib.Path({str(root)!r})).run()
"""
    environment = dict(os.environ)
    environment["PYTHONPATH"] = "src:packaging:voice"
    child = subprocess.Popen(
        [sys.executable, "-c", script], cwd=Path(__file__).resolve().parents[2], env=environment
    )
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if marker.exists():
                break
            if child.poll() is not None:
                raise AssertionError(f"child exited early with {child.returncode}")
            time.sleep(0.05)
        else:
            raise AssertionError("publisher never started")
    finally:
        child.kill()
        child.wait(timeout=30)


# 1. 失败重试有界：常量写死，超过上界 guard 一律拒绝。
def test_retry_budget_is_a_hard_coded_constant(tmp_path, monkeypatch):
    service, root = _make_service(tmp_path, monkeypatch)
    submitted = service.submit(_spec(root))
    service.run()
    operation_id = submitted["operation_ids"][0]

    assert store.MAX_ATTEMPTS == 3

    connection = _db(root)
    try:
        step_id = _rows(
            connection,
            "SELECT step_id FROM operation_intents WHERE operation_id=?",
            (operation_id,),
        )[0][0]
        epoch = _rows(connection, "SELECT worker_epoch FROM system_control WHERE singleton_id=1")[
            0
        ][0]
        # 真实 run 已写下 attempt_no=1；再补两条失败历史，模拟“已经用掉 3 次”。
        for number in (2, 3):
            connection.execute(
                "INSERT INTO attempts (id, step_id, operation_id, attempt_no, worker_epoch,"
                " state, started_at_ms, finished_at_ms) VALUES (?,?,?,?,?,'ERROR',?,?)",
                (f"hist-{number}", step_id, operation_id, number, epoch, 1, 2),
            )
        connection.commit()
        guard = K0Guard(connection)
        assert guard("retry_policy_proved", {"operation_id": operation_id}) is False

        # 只留两次历史时必须放行，证明上界确切是 3 而不是永远 False。
        connection.execute("DELETE FROM attempts WHERE id='hist-3'")
        connection.commit()
        assert guard("retry_policy_proved", {"operation_id": operation_id}) is True
    finally:
        connection.close()


# 2. 在途 intent 可查：副作用发生前，intent 已经持久化，只读 status 能查到。
def test_in_flight_intent_is_queryable_before_side_effect(tmp_path, monkeypatch):
    import threading

    import jarvis.k0.service as service_module

    service, root = _make_service(tmp_path, monkeypatch)
    submitted = service.submit(_spec(root))
    started = threading.Event()
    release = threading.Event()
    original = service_module.AtomicPublisher.publish

    def blocking_publish(self, source, target, operation_id):
        started.set()
        assert release.wait(20), "test release timeout"
        return original(self, source, target, operation_id)

    monkeypatch.setattr(service_module.AtomicPublisher, "publish", blocking_publish)
    failures: list[BaseException] = []

    def drive() -> None:
        try:
            service.run()
        except BaseException as exc:  # pragma: no cover - surfaced below
            failures.append(exc)

    thread = threading.Thread(target=drive, name="k0-inflight-test", daemon=True)
    thread.start()
    try:
        assert started.wait(20), "publisher never reached"
        status = service.status(submitted["task_id"])
        intents = status["tasks"][0]["intents"]
        assert len(intents) == 1
        assert intents[0]["state"] == "PREPARED"
        assert intents[0]["operation_id"] == submitted["operation_ids"][0]
        # 副作用尚未发生：目标文件还不存在。
        assert not (root / "inventory" / "inventory.json").exists()
    finally:
        release.set()
        thread.join(30)
    assert not failures, failures

    connection = _db(root)
    try:
        events = _rows(connection, "SELECT event_type FROM events")
        assert any(row[0] == "k0.intent.prepared" for row in events)
    finally:
        connection.close()


# 3. kill -9 后接管：ACTIVE attempt 先对账，再继续；同一 operation key，不重复副作用。
def test_crash_takeover_reconciles_before_retrying(tmp_path, monkeypatch):
    service, root = _make_service(tmp_path, monkeypatch)
    submitted = service.submit(_spec(root))
    operation_id = submitted["operation_ids"][0]
    target = Path(submitted["target_path"])
    assert target.parent == root / "inventory"

    # 崩溃点在链接之后：目标已可见、字节完整，但 attempt 未 close。
    assert not target.exists()
    _run_until_publish_then_kill(root, tmp_path / "publishing.marker", stage="after_link")
    assert (
        target.read_bytes()
        == (root / ".k0" / "inputs" / f"{submitted['task_id']}.json").read_bytes()
    )

    connection = _db(root)
    try:
        attempts = _rows(
            connection,
            "SELECT attempt_no, state FROM attempts WHERE operation_id=? ORDER BY attempt_no",
            (operation_id,),
        )
        assert [(row[0], row[1]) for row in attempts] == [(1, "ACTIVE")]
        intent = _rows(
            connection, "SELECT state FROM operation_intents WHERE operation_id=?", (operation_id,)
        )[0]
        assert intent[0] == "PUBLISHING"
    finally:
        connection.close()

    # 重启：先对账既有证据（目标字节与 Intent 一致）→ VERIFIED，不得重复发布。
    service.run()

    connection = _db(root)
    try:
        attempts = _rows(
            connection,
            "SELECT attempt_no, state FROM attempts WHERE operation_id=? ORDER BY attempt_no",
            (operation_id,),
        )
        assert [(row[0], row[1]) for row in attempts] == [(1, "UNKNOWN")]
        intent = _rows(
            connection, "SELECT state FROM operation_intents WHERE operation_id=?", (operation_id,)
        )[0]
        assert intent[0] == "VERIFIED"
        reconciled = _rows(
            connection, "SELECT COUNT(*) FROM events WHERE event_type='draft.intent.reconciled'"
        )[0][0]
        assert reconciled >= 1
    finally:
        connection.close()
    assert (
        target.read_bytes()
        == (root / ".k0" / "inputs" / f"{submitted['task_id']}.json").read_bytes()
    )


# 4. 结果未知先对账，禁止盲目重试：目标被写坏时必须 BLOCK，attempt 数不增加。
def test_unknown_outcome_blocks_instead_of_blind_retry(tmp_path, monkeypatch):
    service, root = _make_service(tmp_path, monkeypatch)
    submitted = service.submit(_spec(root))
    operation_id = submitted["operation_ids"][0]
    target = Path(submitted["target_path"])
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("corrupted-by-someone-else\n", encoding="utf-8")

    _run_until_publish_then_kill(root, tmp_path / "publishing.marker")
    assert target.read_text(encoding="utf-8") == "corrupted-by-someone-else\n"

    # 结果未知 + 目标内容对不上 => 必须停在 NEEDS_RECONCILIATION/BLOCKED，不得再发布一次。
    with pytest.raises(K0Error):
        service.run()

    connection = _db(root)
    try:
        count = _rows(
            connection, "SELECT COUNT(*) FROM attempts WHERE operation_id=?", (operation_id,)
        )[0][0]
        assert count == 1  # 没有第二次发布
        intent = _rows(
            connection, "SELECT state FROM operation_intents WHERE operation_id=?", (operation_id,)
        )[0][0]
        assert intent in ("NEEDS_RECONCILIATION", "BLOCKED")
        assert (
            _rows(
                connection, "SELECT COUNT(*) FROM events WHERE event_type='draft.intent.reconciled'"
            )[0][0]
            >= 1
        )
    finally:
        connection.close()
    assert target.read_text(encoding="utf-8") == "corrupted-by-someone-else\n"


# 5. 单执行器 flock + epoch fencing：旧 epoch 的写事务必须被拒。
def test_stale_epoch_cannot_write(tmp_path, monkeypatch):
    from jarvis.repository import StaleEpochError
    from jarvis.worker import Worker

    service, root = _make_service(tmp_path, monkeypatch)
    submitted = service.submit(_spec(root))

    connection = sqlite3.connect(root / "k0.sqlite3")  # draft 要求默认 tuple row_factory
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        with Worker(connection, project_root=root, draft_fixture=True) as worker:
            repository = worker.execute(lambda r: r, domain_guard=K0Guard(worker.connection))
            # 模拟新 Worker 已把全局 epoch 推进，而本对象仍持有旧 epoch。
            connection.execute(
                "UPDATE system_control SET worker_epoch = worker_epoch + 1 WHERE singleton_id=1"
            )
            connection.commit()
            before = repository.get_task(submitted["task_id"])
            with pytest.raises(StaleEpochError):
                repository.transition_task_state(
                    submitted["task_id"],
                    from_state=before["state"],
                    to_state="RUNNING" if before["state"] != "RUNNING" else "READY",
                    expected_version=before["version"],
                    now_ms=store.now_ms(),
                )
            after = repository.get_task(submitted["task_id"])
            assert after["state"] == before["state"]
            assert after["version"] == before["version"]
    finally:
        connection.close()


# 开关：默认 off，非法值 fail-closed。
def test_mode_defaults_off_and_fails_closed():
    assert mode({}) == "off"
    assert mode({"JARVIS_K0_MODE": "on"}) == "on"
    assert mode({"JARVIS_K0_MODE": "shadow"}) == "shadow"
    for bad in ("live", "", "1", "shdaow", "on on"):
        assert mode({"JARVIS_K0_MODE": bad}) == "off"
