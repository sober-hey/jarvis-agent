"""开机对账：把上一次被强杀留下的「结果未知」占位按证据收干净。

为什么需要它：``task_executor`` 每次派活前先写一个占位，默认
``after_unknown="refuse"``——同一个 ``task-executions/<配置>`` 根里只要留着一个
``started``/``unknown`` 的占位，之后这条路由上**每一次**模型任务都会被拒。
守护进程被重启（部署、崩溃、SIGTERM）时正在跑的模型调用必然留下这种占位，
于是「重启一次 → 这条路由永久锁死 → 记忆蒸馏静默停摆」这套链条会自我复制。
2026-11-13→11-22 那次就是这么来的。

这里的对账只认证据，不猜结果：

* 只在 ``task-executions/*/launcher-attempts`` 里动（主对话根的占位由调用方带
  ``attempt_id``，从不阻塞，也不必收）；
* 只收 ``state in {started, unknown}``、**没有 result**、且文件静置超过
  ``max_age_seconds`` 的占位——静置够久说明写它的那个进程早没了；
* 动作是 ``chat_launcher.resolve_attempt``：标记 ``resolved`` + 写明理由，
  **不重发、不伪造结果**；
* 收了什么写进 daemon 日志与 ``system-alerts.jsonl``，不让它无声无息。

不能因为「怕锁死」就改成 ``after_unknown="continue"``：那会把「结果未知」这件事
本身抹掉。对账是把未知**记在账上并关掉这张单**，不是当它没发生。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

#: 占位静置多久才算「那个进程肯定没了」。一次模型调用的上限是 1300s（launcher
#: 侧 timeout），加一轮余量取 30 分钟，避免把正在跑的调用误收。
STALE_AFTER_SECONDS = 1800.0
UNRESOLVED_STATES = ("started", "unknown")


def _attempt_dirs(root: Path) -> list[Path]:
    base = Path(root) / "task-executions"
    if not base.is_dir():
        return []
    return sorted(path for path in base.glob("*/launcher-attempts") if path.is_dir())


def reconcile_stale_attempts(
    root: Path,
    *,
    now: float | None = None,
    max_age_seconds: float = STALE_AFTER_SECONDS,
) -> list[dict[str, Any]]:
    """收掉过期占位，返回被处理的清单（空 = 没有需要收的）。"""

    import chat_launcher

    moment = time.time() if now is None else float(now)
    resolved: list[dict[str, Any]] = []
    for directory in _attempt_dirs(Path(root)):
        attempt_root = directory.parent
        for path in sorted(directory.glob("*.json")):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
                age = moment - path.stat().st_mtime
            except (OSError, ValueError):
                # 读不出来的占位同样阻塞（unresolved_attempts 记 unreadable）。
                record, age = {}, float("inf")
            state = record.get("state") if isinstance(record, dict) else None
            if state not in UNRESOLVED_STATES:
                continue
            if age < max_age_seconds:
                continue
            if isinstance(record.get("result"), dict) and record["result"].get("text"):
                # 有正文就是有结果，属于正常收尾没写回状态，留给人工判断。
                continue
            attempt_id = str(record.get("attempt_id") or path.stem)
            try:
                chat_launcher.resolve_attempt(
                    attempt_root,
                    attempt_id,
                    note=(
                        f"daemon 启动对账：占位静置 {round(age / 60)} 分钟、无 result 落盘，"
                        "写它的进程已不存在；未重发该调用，仅标记已核对"
                    ),
                )
            except Exception:  # noqa: BLE001 - 单条失败不影响其余，也不该拖垮启动
                continue
            resolved.append(
                {
                    "attempt_id": attempt_id,
                    "root": str(attempt_root),
                    "state": state,
                    "age_hours": round(age / 3600, 1),
                }
            )
    return resolved


def alert(root: Path, resolved: list[dict[str, Any]]) -> None:
    """把对账结果推到告警台；存储异常一律吞掉（不能拖垮启动）。"""

    if not resolved:
        return
    try:
        import system_alerts

        ids = "、".join(item["attempt_id"][:8] for item in resolved[:3])
        system_alerts.record(
            root,
            level="warning",
            source="attempt_reconcile",
            message=(
                f"启动对账收掉 {len(resolved)} 个结果未知的模型调用占位（{ids}…）："
                "它们会锁死对应路由上的所有模型任务，本次已标记核对、未重发。"
            ),
            alert_id="attempt-reconcile-" + time.strftime("%Y-%m-%d", time.localtime()),
        )
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------- P4 S4.7.3
#: reconcile_queue 条目的「静置多久仍未确认」才升级给 Sir（沿用占位静置口径）
RECONCILE_STALE_SECONDS = STALE_AFTER_SECONDS
_TERMINAL = ("done", "failed", "cancelled", "canceled", "skipped")


def reconcile_all(root: Path, *, ledger, lookups, now: float | None = None,
                  stale_after: float = RECONCILE_STALE_SECONDS,
                  task_ledger=None) -> list[dict[str, Any]]:
    """逐条处置 ``reconcile_queue`` 的 pending：能确认的补终态，久不能确认的升级给 Sir。

    ``lookups`` 按执行面注入真实状态查询（``kind -> fn(ref_id) -> status|None``），
    **不跨库直连**。动作：确认成功/失败 -> ``resolve_reconcile``；仍未知且静置超阈值 ->
    ``escalate_reconcile``（state='to_sir'）；否则保持 pending。绝不重放。

    ``task_ledger``（可选）给定时，若升级对象可判定为内部任务（``task_id`` 形如
    ``t-…`` 且 audience=internal），则不走 ``to_sir``，把该任务落到 ``waiting_ceo``
    交 CEO 处理（S4）；不传时行为与改前逐字一致。
    """
    moment = time.time() if now is None else float(now)
    handled: list[dict[str, Any]] = []
    for row in ledger.pending_reconciles():
        kind = row["ref_kind"]
        rid = str(row["ref_id"])
        status = None
        fn = (lookups or {}).get(kind)
        if fn is not None:
            try:
                status = fn(rid)
            except Exception:  # noqa: BLE001 - 单条查询失败不影响其余
                status = None
        ref = (kind, rid)
        if status in _TERMINAL:
            ledger.resolve_reconcile(ref, resolution=str(status), now=moment)
            handled.append({"ref": ref, "action": "resolved", "status": status})
            continue
        age = moment - float(row.get("unknown_at") or moment)
        if age >= stale_after:
            if task_ledger is not None and _to_ceo(task_ledger, rid):
                handled.append({"ref": ref, "action": "to_ceo", "age_s": round(age)})
                continue
            ledger.escalate_reconcile(ref, now=moment)
            handled.append({"ref": ref, "action": "to_sir", "age_s": round(age)})
        else:
            handled.append({"ref": ref, "action": "pending", "age_s": round(age)})
    return handled


def _to_ceo(task_ledger, rid: str) -> bool:
    """内部任务不升级给 Sir，改落 waiting_ceo。返回是否已处理。"""
    try:
        from channel_policy import audience_of_task
        import time as _t
        if not rid.startswith("t-"):
            return False
        task = task_ledger.get(rid)
        if task is None or audience_of_task(task) != "internal":
            return False
        if getattr(task, "state", "") in {"queued", "running"}:
            with task_ledger.transaction() as db:
                db.execute(
                    "UPDATE tasks SET state='waiting_ceo',state_seq=state_seq+1,"
                    "error=COALESCE(error,'reconcile_unknown'),updated_at=? WHERE task_id=?",
                    (_t.time(), rid))
                task_ledger._event(db, rid, int(getattr(task, "revision", 1) or 1),
                                   "internal_hold", {"reason": "reconcile_unknown"})
        return True
    except Exception:  # noqa: BLE001 - 保守：判定/迁移失败就回退到原升级路径
        return False


class ReconcileUpkeep:
    """周期对账（挂在 daemon ``background()``）。``tick`` 只比时间，工作起 daemon 线程 + 文件锁。"""

    def __init__(self, root, *, ledger_factory, clock=None, interval_s: float = 300.0,
                 task_ledger_factory=None) -> None:
        self.root = Path(root)
        self._ledger_factory = ledger_factory
        self._task_ledger_factory = task_ledger_factory
        self._clock = clock or time.time
        self.interval_s = float(interval_s)
        self._next_due = 0.0

    def _open_task_ledger(self):
        """打开 task-ledger（内部任务判定/落 waiting_ceo 用）；打不开返回 None。

        默认走 task_workers.open_ledger，让 ``reconcile_all`` 的 ``_to_ceo`` 分支在生产
        真正生效（内部未知回执落 waiting_ceo，而不是升级到 Sir）。
        """
        try:
            if self._task_ledger_factory is not None:
                return self._task_ledger_factory()
            import task_workers
            return task_workers.open_ledger(self.root)
        except Exception:  # noqa: BLE001 - 打不开就退回旧行为（None → 原升级路径）
            return None

    def tick(self) -> None:
        now = self._clock()
        if now < self._next_due:
            return
        self._next_due = now + self.interval_s
        import threading

        threading.Thread(target=self._run_locked, name="reconcile_upkeep", daemon=True).start()

    def _run_locked(self) -> None:
        lock_path = self.root / "state" / "coord" / "reconcile_upkeep.lock"
        try:
            lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        except Exception:  # noqa: BLE001
            return
        try:
            import fcntl

            fd = open(lock_path, "a+")
        except Exception:  # noqa: BLE001
            return
        try:
            try:
                fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return  # 另一实例在跑，跳过本轮
            try:
                ledger = self._ledger_factory()
                task_ledger = self._open_task_ledger()
                reconcile_all(self.root, ledger=ledger, lookups={}, task_ledger=task_ledger)
            finally:
                fcntl.flock(fd.fileno(), fcntl.LOCK_UN)
        except Exception as exc:  # noqa: BLE001 - 后台异常吞掉并告警
            try:
                import system_alerts

                system_alerts.record(
                    self.root, level="warning", source="reconcile_upkeep",
                    message=f"reconcile upkeep error: {type(exc).__name__}",
                    alert_id="reconcile-upkeep-" + time.strftime("%Y-%m-%d", time.localtime()))
            except Exception:  # noqa: BLE001
                pass
        finally:
            try:
                fd.close()
            except Exception:  # noqa: BLE001
                pass

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "attempt_reconcile",
        "domain": "tool_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
