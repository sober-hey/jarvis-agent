"""K0 最小可运行闭环：submit → 执行 → 对账 → 独立验证。

把已有的 draft 组件接线成一个可运行的 inventory.generate 流水线：

    TaskSpec
      → Planner (K0-006)
      → Snapshot (K0-010)
      → Intent 先于副作用持久化 (K0-011，operation key 稳定)
      → AtomicPublisher 只写 ``$JARVIS_K0_ROOT`` (path_control K0-009)
      → Reconciler 独立验证 (K0-013)
      → 状态与事件同事务写 SQLite (K0-005)

安全语义：
  1) 重试次数由模块常量 ``MAX_ATTEMPTS`` 写死，不读环境变量；
  2) 在途 intent 始终可从数据库查回（``status``）；
  3) 崩溃后先由 ``RecoveryManager`` 把旧 epoch 的 ACTIVE attempt 关闭为 UNKNOWN 并对账，
     才继续推进，绝不盲目重放；
  4) 结果未知时只走 Reconciliation 判定，不假设成功；
  5) 单执行器 flock + epoch fencing：旧 epoch 的写入被仓库层拒绝。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from jarvis.intent import IntentRepository, OperationIntent
from jarvis.k0 import store
from jarvis.k0.guard import K0Guard
from jarvis.mode import artifact_prefix, require_enabled
from jarvis.path_control import PathGuard
from jarvis.planner import Plan, Planner, TaskSpec
from jarvis.publisher import AtomicPublisher
from jarvis.reconciler import Reconciler, RecoveryManager
from jarvis.repository import TaskRepository
from jarvis.snapshot import FrozenSnapshot, Snapshot
from jarvis.worker import Worker

#: Hard compile-time cap on how many attempts one intent may consume.
MAX_ATTEMPTS = store.MAX_ATTEMPTS
#: Bound on how many step executions one ``run`` call performs.
MAX_STEPS_PER_RUN = 64

_ADVANCEABLE = ("CREATED", "READY", "RUNNING", "VERIFYING")
ENV_ROOT = "JARVIS_K0_ROOT"


class K0Error(RuntimeError):
    """K0 闭包拒绝或无法继续执行。"""


class K0RetryExceeded(K0Error):
    """重试预算用尽。"""


def _sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _intent_state(connection: sqlite3.Connection, operation_id: str) -> str | None:
    row = connection.execute(
        "SELECT state FROM operation_intents WHERE operation_id = ?", (operation_id,)
    ).fetchone()
    return None if row is None else str(row[0])


def _step_version(connection: sqlite3.Connection, step_id: str) -> int:
    row = connection.execute("SELECT version FROM task_steps WHERE id = ?", (step_id,)).fetchone()
    if row is None:
        raise K0Error(f"unknown step {step_id}")
    return int(row[0])


def _intent_for_step(connection: sqlite3.Connection, step_id: str) -> str | None:
    row = connection.execute(
        "SELECT operation_id FROM operation_intents WHERE step_id = ?"
        " ORDER BY created_at_ms, operation_id LIMIT 1",
        (step_id,),
    ).fetchone()
    return None if row is None else str(row[0])


def _unfinished(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    cursor = connection.execute(
        "SELECT * FROM tasks WHERE state NOT IN ('SUCCEEDED', 'FAILED', 'CANCELED')"
        " ORDER BY created_at_ms, id"
    )
    names = [item[0] for item in cursor.description]
    return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


def _columns(
    connection: sqlite3.Connection, sql: str, params: tuple[Any, ...]
) -> list[dict[str, Any]]:
    cursor = connection.execute(sql, params)
    names = [item[0] for item in cursor.description]
    return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


class K0Service:
    """inventory.generate 的最小闭环执行器（单一 K0 workspace）。"""

    def __init__(
        self,
        root: str | os.PathLike[str] | None = None,
        *,
        max_attempts: int = MAX_ATTEMPTS,
        max_steps: int = MAX_STEPS_PER_RUN,
    ) -> None:
        raw = root if root is not None else os.environ.get(ENV_ROOT)
        if not raw:
            raise K0Error(f"{ENV_ROOT} 未设置，K0 无授权根")
        self._root = Path(raw).resolve(strict=True)
        if not self._root.is_dir():
            raise K0Error("K0 根必须是已存在目录")
        self._guard = PathGuard([self._root], permissions={str(self._root): ("read", "write")})
        self._db_path = self._root / "k0.sqlite3"
        self._max_attempts = max_attempts
        self._max_steps = max_steps

    # ------------------------------------------------------------------ 连接
    def _open(self) -> sqlite3.Connection:
        connection = store.open_connection(self._db_path)
        store.bootstrap(connection)
        return connection

    def _exec(self, worker: Worker, operation: Any) -> Any:
        return worker.execute(operation, domain_guard=K0Guard(worker.connection))

    # --------------------------------------------------------------- 提交
    def submit(self, task_spec: TaskSpec | Mapping[str, Any]) -> dict[str, Any]:
        """规划 + 快照 + 落库（Task/Plan/Step）+ 缓存输入清单，不产生外部副作用。"""
        require_enabled()
        spec = TaskSpec.model_validate(
            task_spec.model_dump(mode="python") if isinstance(task_spec, TaskSpec) else task_spec
        )
        plan = Planner().plan(spec)
        snapshot = Snapshot(self._guard, root=self._root).create(
            directories=(spec.input.root,), plan_id=plan.id
        )
        self._write_inputs(plan, snapshot)
        connection = self._open()
        try:
            with Worker(connection, project_root=self._root, draft_fixture=True) as worker:
                repository = self._exec(worker, lambda r: r)

                def _record() -> dict[str, Any]:
                    now = store.now_ms()
                    task = repository.create_task(
                        task_id=plan.task_id,
                        request_key=spec.request_key,
                        request_digest=plan.plan_digest,
                        task_kind=spec.task_kind,
                        now_ms=now,
                    )
                    if store.plan_row(repository, plan.task_id) is None:
                        store.record_plan(
                            repository,
                            plan=plan,
                            steps=[step.to_record() for step in plan.steps],
                            target_relpath=self._target_relpath(plan),
                            now=now,
                        )
                    if task["state"] == "CREATED":
                        repository.transition_task_state(
                            plan.task_id,
                            from_state="CREATED",
                            to_state="READY",
                            expected_version=task["version"],
                            now_ms=now,
                        )
                    return repository.get_task(plan.task_id) or {}

                task = _record()
                return {
                    "task_id": plan.task_id,
                    "plan_id": plan.id,
                    "snapshot_id": snapshot.snapshot_id,
                    "state": task.get("state"),
                    "operation_ids": [
                        self._operation_id(plan.task_id, step.logical_effect_id)
                        for step in plan.steps
                    ],
                    "target_path": str(self._root / self._target_relpath(plan)),
                }
        finally:
            connection.close()

    def _write_inputs(self, plan: Plan, snapshot: FrozenSnapshot) -> None:
        """把快照派生的清单落到 root 内的稳定位置，供崩溃重启后复用。"""
        files = [
            {
                "path": item.path,
                "size_bytes": item.size_bytes,
                "sha256": item.sha256,
            }
            for item in snapshot.files
        ]
        document = {
            "schema_version": 1,
            "task_id": plan.task_id,
            "plan_id": plan.id,
            "task_kind": plan.task_spec.task_kind,
            "source_root": snapshot.source_root,
            "snapshot_id": snapshot.snapshot_id,
            "files": files,
        }
        payload = json.dumps(
            document, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        path = self._root / ".k0" / "inputs" / f"{plan.task_id}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        with path.open("rb") as handle:
            os.fsync(handle.fileno())

    # --------------------------------------------------------------- 执行
    def run(self) -> dict[str, Any]:
        """在单一 Worker epoch 下推进所有未完成 Task，返回对账与推进摘要。"""
        require_enabled()
        connection = self._open()
        try:
            with Worker(connection, project_root=self._root, draft_fixture=True) as worker:
                repository = self._exec(worker, lambda r: r)
                reconciler = Reconciler(
                    connection, repository=repository, root=self._root, draft_fixture=True
                )
                recovered = RecoveryManager(worker, reconciler).recover_tasks(now_ms=store.now_ms())
                advanced: list[dict[str, Any]] = []
                for _ in range(self._max_steps):
                    task = self._next_task(connection)
                    if task is None:
                        break
                    before = task["state"]
                    self._drive_task(worker, reconciler, task["id"])
                    after = connection.execute(
                        "SELECT state FROM tasks WHERE id = ?", (task["id"],)
                    ).fetchone()
                    advanced.append(
                        {
                            "task_id": task["id"],
                            "before": before,
                            "after": None if after is None else after[0],
                        }
                    )
                    if after is not None and after[0] not in _ADVANCEABLE:
                        break
                return {
                    "epoch": worker.epoch,
                    "recovered_tasks": [t["id"] for t in recovered],
                    "advanced": advanced,
                    "tasks": self._task_summary(connection),
                }
        finally:
            connection.close()

    def _next_task(self, connection: sqlite3.Connection) -> dict[str, Any] | None:
        pending = _unfinished(connection)
        for state in ("CREATED", "READY", "RUNNING", "VERIFYING"):
            for task in pending:
                if task["state"] == state:
                    return task
        return None

    def _drive_task(self, worker: Worker, reconciler: Reconciler, task_id: str) -> None:
        self._exec(worker, lambda repo: self._ensure_ready(repo, task_id, store.now_ms()))
        self._exec(worker, lambda repo: self._ensure_running(repo, task_id, store.now_ms()))
        for _ in range(self._max_attempts * 2 + 2):
            repository = self._exec(worker, lambda r: r)
            steps = store.step_rows(repository, task_id)
            pending = [s for s in steps if s["state"] != "COMPLETED"]
            if not pending:
                break
            step = pending[0]
            self._exec(
                worker,
                lambda repo, step=step: self._execute_step(
                    repo, reconciler, task_id, step, store.now_ms()
                ),
            )
            operation_id = _intent_for_step(worker.connection, step["id"])
            if _intent_state(worker.connection, operation_id or "") != "VERIFIED":
                break
        self._exec(worker, lambda repo: self._ensure_finished(repo, task_id, store.now_ms()))

    # -- 状态推进 ---------------------------------------------------------
    def _ensure_ready(self, repository: TaskRepository, task_id: str, now: int) -> None:
        task = repository.get_task(task_id)
        if task is None:
            raise K0Error("task 不存在")
        if task["state"] == "CREATED":
            repository.transition_task_state(
                task_id,
                from_state="CREATED",
                to_state="READY",
                expected_version=task["version"],
                now_ms=now,
            )

    def _ensure_running(self, repository: TaskRepository, task_id: str, now: int) -> None:
        task = repository.get_task(task_id)
        if task is not None and task["state"] == "READY":
            repository.transition_task_state(
                task_id,
                from_state="READY",
                to_state="RUNNING",
                expected_version=task["version"],
                now_ms=now,
            )

    def _ensure_finished(self, repository: TaskRepository, task_id: str, now: int) -> None:
        task = repository.get_task(task_id)
        if task is None or task["state"] != "RUNNING":
            return
        steps = store.step_rows(repository, task_id)
        if any(s["state"] != "COMPLETED" for s in steps if s["required"]):
            return
        task = repository.transition_task_state(
            task_id,
            from_state="RUNNING",
            to_state="VERIFYING",
            expected_version=task["version"],
            now_ms=now,
        )
        repository.transition_task_state(
            task_id,
            from_state="VERIFYING",
            to_state="SUCCEEDED",
            expected_version=task["version"],
            now_ms=now,
        )

    # -- 单步执行 ---------------------------------------------------------
    def _execute_step(
        self,
        repository: TaskRepository,
        reconciler: Reconciler,
        task_id: str,
        step: Mapping[str, Any],
        now: int,
    ) -> None:
        connection = repository.connection
        intents = IntentRepository(repository)
        operation_id = _intent_for_step(connection, step["id"])
        if operation_id is None:
            claimed = store.claim_step(repository, step, now=now)
            operation_id = self._prepare_intent(repository, task_id, claimed, now)
        # A crash may leave the Intent already reconciled to RETRY_WAIT. Resuming
        # must round-trip that decision back to PREPARED before a new Attempt; the
        # original operation key is retained, so no duplicate logical effect appears.
        if _intent_state(connection, operation_id) == "NEEDS_RECONCILIATION":
            current = connection.execute(
                "SELECT state,version FROM task_steps WHERE id = ?", (step["id"],)
            ).fetchone()
            if current is None or current[0] != "RETRY_WAIT":
                raise K0Error("intent 处于不可推进状态: NEEDS_RECONCILIATION")
            intents.prepare_retry(
                operation_id,
                root=self._root,
                expected_version=current[1],
                now_ms=store.now_ms(),
            )
        for attempt_no in range(1, self._max_attempts + 1):
            state = _intent_state(connection, operation_id)
            if state == "VERIFIED":
                store.complete_step(
                    repository, store._step_row(repository, step["id"]), now=store.now_ms()
                )
                return
            if state != "PREPARED":
                raise K0Error(f"intent 处于不可推进状态: {state}")
            # The publisher owns Attempt creation/closure: start_attempt must not be
            # issued twice, and a failed publish is recorded as UNKNOWN by it before
            # any reconciliation decision is made.
            try:
                self._publish(repository, operation_id)
            except BaseException:
                pass
            if _intent_state(connection, operation_id) == "VERIFIED":
                return
            report = reconciler.reconcile(operation_id, now_ms=store.now_ms())
            if _intent_state(connection, operation_id) == "VERIFIED":
                store.complete_step(
                    repository, store._step_row(repository, step["id"]), now=store.now_ms()
                )
                return
            if report.status == "SAFE_TO_RETRY":
                if attempt_no >= self._max_attempts:
                    raise K0RetryExceeded(f"重试预算 {self._max_attempts} 已用尽")
                intents.prepare_retry(
                    operation_id,
                    root=self._root,
                    expected_version=_step_version(connection, step["id"]),
                    now_ms=store.now_ms(),
                )
                continue
            raise K0Error(f"无法完成 intent: {report.status} / {report.observation}")

    def _prepare_intent(
        self, repository: TaskRepository, task_id: str, step: Mapping[str, Any], now: int
    ) -> str:
        connection = repository.connection
        target_rel = self._target_relpath_for(task_id)
        prepared_rel = f".k0/prepared/{step['plan_id']}/{step['logical_effect_id']}.json"
        source = self._root / ".k0" / "inputs" / f"{task_id}.json"
        payload = source.read_bytes()
        (self._root / target_rel).parent.mkdir(parents=True, exist_ok=True)
        prepared = self._root / prepared_rel
        prepared.parent.mkdir(parents=True, exist_ok=True)
        prepared.write_bytes(payload)
        with prepared.open("rb") as handle:
            os.fsync(handle.fileno())
        intent = OperationIntent(
            task_id=task_id,
            logical_effect_id=step["logical_effect_id"],
            step_id=step["id"],
            target_path=target_rel,
            prepared_path=prepared_rel,
            expected_sha256=_sha256(payload),
            expected_size=len(payload),
            input_snapshot_sha256=_sha256(payload),
        )
        IntentRepository(repository).create_intent(
            intent, expected_version=_step_version(connection, step["id"]), now_ms=now
        )
        repository.append_event(
            task_id,
            "k0.intent.prepared",
            {"prepared_path": prepared_rel, "operation_id": intent.operation_id},
            now_ms=now,
        )
        return intent.operation_id

    def _publish(self, repository: TaskRepository, operation_id: str) -> None:
        intent = IntentRepository(repository).get_intent(operation_id)
        source = self._root / intent.prepared_path
        target = self._root / intent.target_path
        AtomicPublisher(
            self._guard,
            repository.worker_lock.path,
            intents=IntentRepository(repository),
            intent=intent,
            root=self._root,
            draft_fixture=True,
        ).publish(source, target, operation_id)

    # --------------------------------------------------------------- 查询
    def status(self, task_id: str | None = None) -> dict[str, Any]:
        """只读查询：在途 intent 始终可查（安全语义 #2）。"""
        connection = self._open()
        try:
            if task_id is not None:
                tasks = _columns(connection, "SELECT * FROM tasks WHERE id = ?", (task_id,))
                if not tasks:
                    raise K0Error(f"未知 task {task_id}")
            else:
                tasks = _unfinished(connection)
            for task in tasks:
                task["steps"] = _columns(
                    connection,
                    "SELECT id,state,version,ordinal FROM task_steps WHERE task_id = ?"
                    " ORDER BY ordinal",
                    (task["id"],),
                )
                task["intents"] = _columns(
                    connection,
                    "SELECT i.operation_id,i.state,f.target_relpath FROM operation_intents i"
                    " JOIN file_write_intents f ON f.operation_id=i.operation_id"
                    " WHERE i.step_id IN (SELECT id FROM task_steps WHERE task_id=?)"
                    " ORDER BY i.created_at_ms",
                    (task["id"],),
                )
                task["attempts"] = _columns(
                    connection,
                    "SELECT a.id,a.state,a.attempt_no,a.started_at_ms,a.finished_at_ms FROM attempts a"
                    " JOIN task_steps s ON s.id=a.step_id WHERE s.task_id=?"
                    " ORDER BY a.started_at_ms",
                    (task["id"],),
                )
            return {"mode": os.environ.get("JARVIS_K0_MODE", "off"), "tasks": tasks}
        finally:
            connection.close()

    def _task_summary(self, connection: sqlite3.Connection) -> list[dict[str, Any]]:
        repository = TaskRepository(
            connection,
            worker_lock=_NullLock(),
            worker_epoch=connection.execute(
                "SELECT worker_epoch FROM system_control WHERE singleton_id=1"
            ).fetchone()[0],
            draft_fixture=True,
        )
        return [
            {
                "task_id": task["id"],
                "state": task["state"],
                "steps": [
                    {"id": s["id"], "state": s["state"]}
                    for s in store.step_rows(repository, task["id"])
                ],
            }
            for task in _unfinished(connection)
        ]

    # --------------------------------------------------------------- 路径
    def _target_relpath(self, plan: Plan) -> str:
        return self._target_relpath_for(plan.task_id)

    def _target_relpath_for(self, task_id: str) -> str:
        prefix = artifact_prefix()
        base = f"inventory/{task_id}.json"
        return f"{prefix}/{base}" if prefix else base

    @staticmethod
    def _operation_id(task_id: str, logical_effect_id: str) -> str:
        return OperationIntent(
            task_id=task_id,
            logical_effect_id=logical_effect_id,
            step_id="step-derived",
            target_path="inventory/derived.json",
            prepared_path=".k0/prepared/derived.json",
            expected_sha256="0" * 64,
            expected_size=0,
            input_snapshot_sha256="0" * 64,
        ).operation_id


class _NullLock:
    """只读路径占位的锁对象；不参与任何写操作。"""

    path = Path("/dev/null")

    def assert_held(self) -> None:  # pragma: no cover - 只读摘要不使用写路径
        return None
