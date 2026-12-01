"""Internal hold review: the CEO (not Sir) decides what happens to internal tasks
that reached a "needs a human" branch.

S2：内部单终态不再是 ``waiting_sir``，而是 ``waiting_ceo``。本模块由 daemon 后台
（线程化，与 feature_guard 同节拍，不吃 15s 预算）周期性调用，对每条 ``waiting_ceo``
用 ``ceo_judge.judge("internal_hold", ...)`` 让 CEO 判 ``retry|cancel|done``：

* retry 每单最多 2 次；第 3 次自动 cancel 并记原因；
* 每日 CEO 调用上限 50；
* CEO 不可用（judge 返回 None）时保持 ``waiting_ceo``，下一轮再试。

结果写进日报「内部事务」段（``state/escalation/internal.jsonl``）。
不改岗位模型、不改 ceo_judge 线路，只用它的 ``judge``。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Callable

MAX_RETRIES = 2
DAILY_CAP = 50

_SYSTEM_PROMPT = (
    "你是 JARVIS 的 CEO。下面是一条内部任务（不是 Sir 的任务），它走到了需要人裁决的分支。"
    "请只输出 JSON：{\"decision\":\"retry|cancel|done\",\"reason\":\"一句话\"}。"
    "retry=清掉这次失败、重新排一次（有次数上限）；cancel=停止；done=这条内部事情已经处理完。"
    "不要问 Sir，这是内部事务，由你拍板。"
)


def _root(root: Any) -> Path:
    if root is not None:
        return Path(root)
    base = os.environ.get("JARVIS_DATA_ROOT")
    return Path(base) if base else Path("/var/lib/jarvis/loop-data")


def _calls_state_path(root: Any) -> Path:
    return _root(root) / "state" / "escalation" / "internal_hold_calls.json"


def _load_calls(root: Any, day: str) -> int:
    try:
        data = json.loads(_calls_state_path(root).read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("day") == day:
            return int(data.get("calls") or 0)
    except (OSError, ValueError, TypeError):
        pass
    return 0


def _save_calls(root: Any, day: str, calls: int) -> None:
    path = _calls_state_path(root)
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_text(json.dumps({"day": day, "calls": int(calls)}), encoding="utf-8")
    except OSError:
        pass


def _retry_count(ledger: Any, task_id: str) -> int:
    count = 0
    try:
        for event in ledger.events(task_id):
            if event.event == "internal_hold":
                payload = event.payload or {}
                if isinstance(payload, dict) and payload.get("decision") == "retry":
                    count += 1
    except Exception:  # noqa: BLE001
        return 0
    return count


def _append_internal(root: Any, record: dict) -> None:
    import escalation_gate

    escalation_gate._append(root, "internal", record)
    # 决定发总线 internal.hold.decided（供呈现层/日报/审计消费）
    try:
        import internal_bus
        internal_bus.publish(
            root, topic="internal.hold.decided", sender="internal_hold", kind="decision",
            body={"task_id": record.get("task_id"), "decision": record.get("decision"),
                  "reason": record.get("reason"), "retries": record.get("retries"),
                  "auto": record.get("auto", False)},
            task_id=str(record.get("task_id") or ""),
            context_id=str(record.get("task_id") or ""), severity="normal")
    except Exception:  # noqa: BLE001 - 总线故障不影响裁决落地
        pass


def _is_company_step(task: Any) -> bool:
    """公司子步骤（company_delivery_kind != 'external'）：由公司执行器接管。"""
    if task is None:
        return False
    try:
        import task_workers
        return task_workers.company_delivery_kind(task) != "external"
    except Exception:  # noqa: BLE001 - 判定失败按非公司步骤处理（保持旧行为）
        return False


def _hold_payload(task: Any, reason: str, retried: int) -> dict:
    return {
        "task_id": str(getattr(task, "task_id", "")),
        "title": str(getattr(task, "title", "") or "")[:200],
        "reason": str(reason or ""),
        "retries": retried,
        "channel": str(getattr(task, "origin_channel", "") or ""),
        "brief": str(getattr(task, "brief", "") or "")[:2000],
    }


def _internal_ledger_path(root: Any) -> Path:
    """内部账本文件路径（与 ``task_workers.open_internal_ledger`` 同一口径）。"""
    override = os.environ.get("JARVIS_INTERNAL_LEDGER_DB")
    if override:
        return Path(override)
    return _root(root) / "internal-ledger.db"


def _split_off() -> bool:
    """总闸是否在 off（判定失败一律按 off：不碰内部库，刹车优先）。"""
    try:
        import task_workers
        return task_workers.split_mode() == "off"
    except Exception:  # noqa: BLE001
        return True


def _should_scan_internal(root: Any) -> bool:
    """off 档是否还需要扫内部账本（复审 L8-2）。

    off 档下内部生产者全走旧路径，不该再因为一次巡检/迁移**新建**一个空的
    ``internal-ledger.db``；只有该文件已经存在（曾迁移过、或曾 on 档跑过、回滚 off 后）
    才继续扫它——保证回滚 off 后存量内部单仍被 CEO 处理。
    """
    if not _split_off():
        return True
    try:
        return _internal_ledger_path(root).exists()
    except OSError:
        return False


def review(root: Any = None, *, ledger: Any = None, judge: Callable[..., Any] | None = None,
           now: float | None = None, max_retries: int = MAX_RETRIES,
           daily_cap: int = DAILY_CAP) -> dict[str, int]:
    """处理两本账里的 ``waiting_ceo``：内部账本（P1 之后的新单）+ 旧账本（存量/旧路径）。"""
    root = _root(root)
    if ledger is not None:
        return _review_one(root, ledger, judge=judge, now=now,
                           max_retries=max_retries, daily_cap=daily_cap)
    import task_workers

    ledgers = []
    if _should_scan_internal(root):
        ledgers.append(task_workers.open_internal_ledger(root))
    ledgers.append(task_workers.open_ledger(root))
    total = {"reviewed": 0, "retry": 0, "cancel": 0, "done": 0, "kept": 0, "unavailable": 0}
    for led in ledgers:
        stats = _review_one(root, led, judge=judge, now=now,
                            max_retries=max_retries, daily_cap=daily_cap)
        for key in total:
            total[key] += int(stats.get(key, 0))
    return total


def _task_topic(task: Any) -> str | None:
    """一张内部单的“话题键”，用于同话题兼并（同轮多张 waiting_ceo 只送 CEO 最新一张）。

    * feature_guard 修复单（``delivery_json.feature_guard`` 为真）按 **flag** 成组；
      渠道是 feature_guard 但缺 flag 的少数派不参与兼并（返回 None）。
    * 其它内部单按 ``internal_intake.topic_key``（若可得）；非内部渠道返回 None。
    * None = 不参与兼并（各算各的）。
    """
    try:
        import task_workers
        meta = task_workers.task_delivery_meta(task)
    except Exception:  # noqa: BLE001
        meta = {}
    if isinstance(meta, dict) and meta.get("feature_guard"):
        flag = str(meta.get("flag") or "")
        return ("fg:" + flag) if flag else None
    channel = str(getattr(task, "origin_channel", "") or "")
    try:
        from channel_policy import is_internal_channel
        internal = is_internal_channel(channel)
    except Exception:  # noqa: BLE001
        internal = False
    if not internal:
        return None
    source = channel.split(":", 1)[-1] if ":" in channel else channel
    if source == "feature_guard":
        return None
    try:
        import internal_intake
        text = str(getattr(task, "title", "") or "") or str(getattr(task, "brief", "") or "")
        if not text:
            return None
        return "topic:" + internal_intake.topic_key(text, source)
    except Exception:  # noqa: BLE001 - 拿不到话题键就不兼并
        return None


def _active_topics(ledger: Any) -> dict[str, str]:
    """本账里已在办（queued/running）的任务话题 → task_id；用于“新到的 waiting_ceo 直接 superseded”。"""
    out: dict[str, str] = {}
    try:
        with ledger.connection() as db:
            rows = db.execute(
                "SELECT * FROM tasks WHERE state IN ('queued','running') "
                "ORDER BY created_at ASC").fetchall()
    except Exception:  # noqa: BLE001
        return out
    for row in rows:
        task = ledger.get(row["task_id"])
        topic = _task_topic(task)
        if topic and topic not in out:
            out[topic] = str(row["task_id"])
    return out


def _supersede(ledger: Any, root: Path, row: Any, reason: str, moment: float) -> None:
    """把一张 waiting_ceo 直接 superseded 取消（不调 CEO、不计 retry 上限）。"""
    tid = row["task_id"]
    _apply(ledger, tid, "cancel", reason=reason)
    _append_internal(root, {
        "at": moment, "kind": "internal_hold", "task_id": tid,
        "source": str(row["origin_channel"] or ""), "decision": "cancel",
        "auto": True, "retries": 0, "reason": reason,
        "verdict": "internal", "text": str(row["title"] or "")[:120],
    })


def _review_one(root: Path, ledger: Any, *, judge: Callable[..., Any] | None = None,
                now: float | None = None, max_retries: int = MAX_RETRIES,
                daily_cap: int = DAILY_CAP) -> dict[str, int]:
    """处理**一本**账里的 ``waiting_ceo`` 任务；返回本轮统计。CEO 不可用则保持等待。"""
    if judge is None:
        import ceo_judge

        judge = ceo_judge.judge
    moment = time.time() if now is None else float(now)
    day = time.strftime("%Y-%m-%d", time.localtime(moment))
    calls_used = _load_calls(root, day)
    stats = {"reviewed": 0, "retry": 0, "cancel": 0, "done": 0, "kept": 0, "unavailable": 0}

    try:
        with ledger.connection() as db:
            rows = db.execute(
                "SELECT * FROM tasks WHERE state='waiting_ceo' ORDER BY updated_at"
            ).fetchall()
    except Exception:  # noqa: BLE001
        return stats
    if not rows:
        return stats

    active = _active_topics(ledger)

    # ---- 第一遍：公司子步骤由公司执行器接管，只 cancel（E-4，不参与兼并） ----
    pending: list[tuple[Any, Any]] = []
    for row in rows:
        tid = row["task_id"]
        task = ledger.get(tid)
        if _is_company_step(task):
            _apply(ledger, tid, "cancel", reason="company_runner_owns_step")
            _append_internal(root, {
                "at": moment, "kind": "internal_hold", "task_id": tid,
                "source": str(row["origin_channel"] or ""), "decision": "cancel",
                "auto": True, "retries": 0, "reason": "company_runner_owns_step",
                "verdict": "internal", "text": str(row["title"] or "")[:120],
            })
            stats["cancel"] += 1
            continue
        pending.append((row, task))

    # ---- 第二遍：同话题兼并（同轮只送 CEO 最新一张；已有 queued/running 的直接 superseded） ----
    groups: dict[str, list[tuple[Any, Any]]] = {}
    for row, task in pending:
        topic = _task_topic(task)
        key = topic if topic is not None else ("task:" + str(row["task_id"]))
        groups.setdefault(key, []).append((row, task))
    survivors: list[tuple[Any, Any]] = []
    for key, members in groups.items():
        mergeable = not key.startswith("task:")
        if mergeable and len(members) > 1:
            # 最新一张（updated_at 最大）留作候选，其余直接 superseded。
            members = sorted(members, key=lambda mt: (float(mt[0]["updated_at"] or 0),
                                                      str(mt[0]["task_id"])))
            newest_row, newest_task = members[-1]
            for row, _task in members[:-1]:
                _supersede(ledger, root, row, f"superseded_by:{newest_row['task_id']}", moment)
                stats["cancel"] += 1
            candidate = (newest_row, newest_task)
        else:
            candidate = members[0]
        if mergeable and key in active:
            _supersede(ledger, root, candidate[0], f"superseded_by:{active[key]}", moment)
            stats["cancel"] += 1
        else:
            survivors.append(candidate)

    # ---- 第三遍：存活者按原逻辑问 CEO / 自动 cancel ----
    for row, task in sorted(survivors, key=lambda rt: float(rt[0]["updated_at"] or 0)):
        tid = row["task_id"]
        reason = str(row["error"] or "")
        retried = _retry_count(ledger, tid)
        # 第 (max_retries+1) 次到这里：重试已耗尽，自动 cancel 并记原因，不再问 CEO。
        if retried >= max_retries:
            _apply(ledger, tid, "cancel", reason=f"retry_exhausted:{retried}")
            _append_internal(root, {
                "at": moment, "kind": "internal_hold", "task_id": tid,
                "source": str(row["origin_channel"] or ""), "decision": "cancel",
                "auto": True, "retries": retried, "reason": f"retry_exhausted:{retried}",
                "verdict": "internal", "text": str(row["title"] or "")[:120],
            })
            stats["cancel"] += 1
            continue
        if calls_used >= daily_cap:
            stats["kept"] += 1
            continue
        payload = _hold_payload(task, reason, retried)
        try:
            verdict = judge("internal_hold", _SYSTEM_PROMPT, payload,
                            schema_keys={"decision": str, "reason": (str, type(None))},
                            root=root)
        except Exception:  # noqa: BLE001 - CEO 判定异常一律当不可用
            verdict = None
        calls_used += 1
        _save_calls(root, day, calls_used)
        stats["reviewed"] += 1
        decision = verdict.get("decision") if isinstance(verdict, dict) else None
        if decision not in {"retry", "cancel", "done"}:
            # CEO 不可用 / 答非所问：保持 waiting_ceo，下一轮再试。
            stats["unavailable"] += 1
            stats["kept"] += 1
            continue
        detail = str((verdict or {}).get("reason") or "")[:200]
        _apply(ledger, tid, decision, reason=detail)
        _append_internal(root, {
            "at": moment, "kind": "internal_hold", "task_id": tid,
            "source": str(row["origin_channel"] or ""), "decision": decision,
            "retries": retried, "reason": detail, "verdict": "internal",
            "text": str(row["title"] or "")[:120],
        })
        stats[decision] += 1
    return stats


def migrate_existing(root: Any = None, *, ledger: Any = None, now: float | None = None) -> dict[str, int]:
    """存量迁移（启动时一次、幂等）：内部且 ``waiting_sir`` 的任务 → ``waiting_ceo``。

    事件 ``migrated_internal_hold``；不删任何行。已经迁过（waiting_ceo）的一律跳过。
    默认扫两本账（旧账本里 P0 迁来的内部 waiting_sir，内部账本里如已有也一并迁）；
    显式传 ``ledger=`` 时只处理那一本（行为与旧版一致）。
    off 档且内部账本文件不存在时不扫内部账本（不新建空库），见 ``_should_scan_internal``。
    """
    root = _root(root)
    if ledger is not None:
        return _migrate_one(root, ledger, now=now)
    import task_workers

    ledgers = []
    if _should_scan_internal(root):
        ledgers.append(task_workers.open_internal_ledger(root))
    ledgers.append(task_workers.open_ledger(root))
    total = {"migrated": 0}
    for led in ledgers:
        total["migrated"] += int(_migrate_one(root, led, now=now).get("migrated", 0))
    return total


def _migrate_one(root: Path, ledger: Any, *, now: float | None = None) -> dict[str, int]:
    """在**一本**账上做存量迁移。"""
    moment = time.time() if now is None else float(now)
    moved = 0
    try:
        with ledger.connection() as db:
            rows = db.execute("SELECT * FROM tasks WHERE state='waiting_sir'").fetchall()
    except Exception:  # noqa: BLE001
        return {"migrated": 0}
    try:
        from channel_policy import audience_of_task
    except Exception:  # noqa: BLE001
        return {"migrated": 0}
    for row in rows:
        if audience_of_task(row) != "internal":
            continue
        try:
            with ledger.transaction() as db:
                changed = db.execute(
                    "UPDATE tasks SET state='waiting_ceo',state_seq=state_seq+1,updated_at=? "
                    "WHERE task_id=? AND state='waiting_sir'",
                    (moment, row["task_id"])).rowcount
                if changed:
                    ledger._event(db, row["task_id"], int(row["revision"] or 1),
                                  "migrated_internal_hold",
                                  {"from": "waiting_sir", "to": "waiting_ceo"})
                    moved += 1
        except Exception:  # noqa: BLE001 - 单条失败不挡其余
            continue
    return {"migrated": moved}


def _apply(ledger: Any, tid: str, decision: str, *, reason: str = "") -> None:
    """把 CEO 的裁决落到实处：retry→queued / cancel→cancelled / done→done。"""
    from task_ledger import InvalidTransition

    try:
        if decision == "retry":
            payload = {"decision": "retry", "reason": reason}
            with ledger.transaction() as db:
                current = db.execute("SELECT * FROM tasks WHERE task_id=?", (tid,)).fetchone()
                if current is None or current["state"] != "waiting_ceo":
                    return
                # 清掉遗留的 unknown 尝试，否则 recoverable() 永远不会再派这次重试。
                db.execute(
                    "UPDATE task_attempts SET state='failed' WHERE task_id=? AND state IN ('unknown','dispatched')",
                    (tid,))
                ledger._transition(db, tid, "queued", "internal_hold_retry")
                db.execute("UPDATE tasks SET dispatch_ready=1,error=NULL,updated_at=? WHERE task_id=?",
                           (time.time(), tid))
                ledger._event(db, tid, current["revision"], "internal_hold", payload)
        elif decision == "cancel":
            with ledger.transaction() as db:
                current = db.execute("SELECT * FROM tasks WHERE task_id=?", (tid,)).fetchone()
                if current is None or current["state"] != "waiting_ceo":
                    return
                ledger._transition(db, tid, "cancelled", "internal_hold_cancel")
                ledger._event(db, tid, current["revision"], "internal_hold",
                              {"decision": "cancel", "reason": reason})
        elif decision == "done":
            with ledger.transaction() as db:
                current = db.execute("SELECT * FROM tasks WHERE task_id=?", (tid,)).fetchone()
                if current is None or current["state"] != "waiting_ceo":
                    return
                ledger._transition(db, tid, "done", "internal_hold_done")
                ledger._event(db, tid, current["revision"], "internal_hold",
                              {"decision": "done", "reason": reason})
    except InvalidTransition:
        return


def self_evaluate() -> dict[str, object]:
    return {
        "module": "internal_hold",
        "domain": "channel isolation",
        "current_version": "1.0",
        "known_limitations": [
            "只处理 state=waiting_ceo 的内部单；不改岗位模型，只用 ceo_judge.judge",
            "CEO 不可用时保持等待，不猜、不代判",
        ],
        "max_retries": MAX_RETRIES,
        "daily_cap": DAILY_CAP,
    }
