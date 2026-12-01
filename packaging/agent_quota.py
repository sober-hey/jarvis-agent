"""全局代理上限与分配：三层上限 + AIMD + 优先级分区 + 租约计数。

租约实现照抄 ``moa_ceo`` 的 ``_reserve_slot/_release_slot/_expire_state`` 写法，但状态
落 ``agent_leases`` 表而非 JSON（裁决 D-P6-3）。三层上限取机器/供应商/预算的最小值，
再用 AIMD 修正。全部受 ``JARVIS_RESOURCE_MODE`` 控制：off 时 ``acquire`` 放行、``cap``
回退 ``task_workers.workers_count()``，保证 off 不改变对外行为。import 时无副作用。
"""

from __future__ import annotations

import os
import time
import uuid
from pathlib import Path
from typing import Any, Mapping

import mode_flags

MODULE = "agent_quota"
VERSION = "1.0"
MODE_FLAG = "JARVIS_RESOURCE_MODE"

# ------------------------------------------------------------- 待确认参数
LEASE_TTL_SEC = 900               # 与 moa SLOT_LEASE_SECONDS 同量级；待确认参数
AIMD_DECREASE = 0.7              # 待确认参数 AIMD_DECREASE，见方案附录 A
GLOBAL_FLOOR = 1                 # 待确认参数 GLOBAL_FLOOR，见方案附录 A
# 分区份额与硬顶：初值由主脑据影子期数据定（裁决 R1）
SHARE_HIGH = 0.5
SHARE_MID = 0.3
SHARE_LOW = 0.2
SHARE_TOLERANCE = 0.10           # ≤10 个百分点
SESSION_HARD_CAP = 4             # 初值由主脑据影子期数据定（裁决 R1）
TASK_HARD_CAP = 2                # 初值由主脑据影子期数据定（裁决 R1）
_DEFAULT_CAP = 3                 # 无 quota_state 时的占位上限（≈ MAX_PARALLEL_CALLS）

#: 内部任务池的独立车道（internal-split P2）：不参与全局 effective_cap / TASK_HARD_CAP
#: 竞争，也不与 task / moa lane 互相抢名额（内部单绝不挤占 Sir 的对话与任务执行槽）。
#: 上限来自 task_workers.internal_workers_count()（JARVIS_INTERNAL_WORKERS / HARD_CAP）。
#: 仅当资源快照 pressure==critical 时整条 lane 冻结（在 acquire 里统一处理，与 moa 同）。
INTERNAL_LANE = "internal"

# MoA 是关键岗位（CEO）的固定三参考机制：并发需求是「一次同时跑 3~4 个参考模型槽位」。
# 这条 lane 单独计数，不被 task 层的全局 effective_cap / TASK_HARD_CAP 压到低于 MoA 自身
# 的 limit（岗位模型配置不可改——Sir 规定），也不与 task lane 互相抢名额。仅当资源快照
# 判定机器资源「严重告急」（pressure==critical）时整条 lane 冻结（在 acquire 里统一处理）。
MOA_LANE = "moa"

PRIORITIES = ("high", "mid", "low")


class QuotaDenied(RuntimeError):
    """被上限或压力冻结拒绝；``reason`` 见 ``args[0]``。"""

    @property
    def reason(self) -> str:
        return self.args[0] if self.args else "at_cap"


# ------------------------------------------------------------------ helpers

def _on() -> bool:
    return mode_flags.is_on(MODE_FLAG)


def _ledger(root: Path | str | None = None):
    import resource_monitor

    return resource_monitor.open_ledger(root)


def _new_lease_id() -> str:
    return "l-" + uuid.uuid4().hex[:12]


def _default_cap() -> int:
    try:
        import task_workers

        return max(1, int(task_workers.workers_count()))
    except Exception:
        return _DEFAULT_CAP


def _moa_cap() -> int:
    """MoA lane 的上限：取 moa_ceo 的 MAX_PARALLEL_CALLS（岗位固定三参考机制）。"""
    try:
        import moa_ceo

        return max(1, int(moa_ceo.MAX_PARALLEL_CALLS))
    except Exception:
        return _DEFAULT_CAP


def _internal_cap() -> int:
    """internal lane 的上限：task_workers.internal_workers_count()。"""
    try:
        import task_workers

        return max(1, int(task_workers.internal_workers_count()))
    except Exception:
        return _DEFAULT_CAP


# ------------------------------------------------------------- leases (S6.2.1)

def _expire(root: Path, db, now: float) -> bool:
    """回收进程已死/身份变化/过期的租约（照 moa _expire_state）。返回是否删过行。"""
    import host_platform

    rows = db.execute(
        "SELECT lease_id, owner_pid, owner_start, expires_at FROM agent_leases"
    ).fetchall()
    removed = False
    for r in rows:
        dead = r["expires_at"] <= now
        if not dead:
            ident = host_platform.process_start_identity(int(r["owner_pid"]))
            dead = ident is None or ident != r["owner_start"]
        if dead:
            db.execute("DELETE FROM agent_leases WHERE lease_id=?", (r["lease_id"],))
            removed = True
    return removed


def acquire(root: Path, *, lane: str, priority: str = "mid", session_id: str = "",
            ref: str = "", now: float | None = None,
            lane_cap: int | None = None) -> str:
    """申请一个代理名额。成功返回 lease_id；被上限或压力冻结则抛 QuotaDenied(reason)。

    ``lane_cap`` 仅供独立车道（目前是 ``moa``）声明自己的并发上限；默认 None 时不参与
    全局 effective_cap 竞争，改用该 lane 自己的固定上限（见 ``_moa_cap``）。
    """
    if not _on():
        return ""  # off 旁路：无租约放行
    if priority not in PRIORITIES:
        priority = "mid"
    moment = time.time() if now is None else now
    import host_platform

    ledger = _ledger(root)
    with ledger.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            state = db.execute(
                "SELECT effective_cap, pressure FROM quota_state WHERE singleton=1"
            ).fetchone()
            effective = int(state["effective_cap"]) if state is not None else _default_cap()
            pressure = (state["pressure"] if state is not None else "normal") or "normal"
            if pressure == "critical":
                raise QuotaDenied("pressure_freeze")
            _expire(root, db, moment)
            lease_id = _new_lease_id()
            owner_start = host_platform.process_start_identity(os.getpid()) or ""
            acquired = moment

            # 对话车道不占后台配额、始终优先（S6.3.2）
            if lane == "chat":
                db.execute(
                    "INSERT INTO agent_leases(lease_id,lane,ref,session_id,priority,"
                    "owner_pid,owner_start,acquired_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (lease_id, lane, ref, session_id, priority, os.getpid(), owner_start,
                     acquired, acquired + LEASE_TTL_SEC),
                )
                db.execute("COMMIT")
                return lease_id

            # MoA 独立车道：只按本 lane 自己的租约数与固定上限计数，不参与全局 effective_cap
            # 竞争，也不与 task lane 互相抢。critical 压力已在上面统一冻结（严重告急才收紧）。
            if lane == MOA_LANE:
                cap_moa = int(lane_cap) if lane_cap is not None else _moa_cap()
                used_moa = db.execute(
                    "SELECT count(*) AS c FROM agent_leases WHERE lane=?", (lane,)
                ).fetchone()["c"]
                if int(used_moa) >= cap_moa:
                    raise QuotaDenied("at_cap")
                db.execute(
                    "INSERT INTO agent_leases(lease_id,lane,ref,session_id,priority,"
                    "owner_pid,owner_start,acquired_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (lease_id, lane, ref, session_id, priority, os.getpid(), owner_start,
                     acquired, acquired + LEASE_TTL_SEC),
                )
                db.execute("COMMIT")
                return lease_id

            # internal 独立车道：只按本 lane 自己的租约数与 internal_workers_count() 上限
            # 计数，不参与全局 effective_cap 竞争，也不与 task lane 互相抢。critical 压力
            # 已在上面统一冻结（严重告急才收紧，铁律：资源临界先保 Sir 对话）。
            if lane == INTERNAL_LANE:
                cap_internal = int(lane_cap) if lane_cap is not None else _internal_cap()
                used_internal = db.execute(
                    "SELECT count(*) AS c FROM agent_leases WHERE lane=?", (lane,)
                ).fetchone()["c"]
                if int(used_internal) >= cap_internal:
                    raise QuotaDenied("at_cap")
                db.execute(
                    "INSERT INTO agent_leases(lease_id,lane,ref,session_id,priority,"
                    "owner_pid,owner_start,acquired_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (lease_id, lane, ref, session_id, priority, os.getpid(), owner_start,
                     acquired, acquired + LEASE_TTL_SEC),
                )
                db.execute("COMMIT")
                return lease_id

            # 单 Session 硬顶（S6.3.2）
            if session_id:
                cap_sess = session_allowance(root, session_id, global_cap=effective)
                used = db.execute(
                    "SELECT count(*) AS c FROM agent_leases WHERE session_id=?", (session_id,)
                ).fetchone()["c"]
                if int(used) >= cap_sess:
                    raise QuotaDenied("session_cap")

            active = db.execute("SELECT count(*) AS c FROM agent_leases").fetchone()["c"]
            if int(active) >= effective:
                # 高档可向低档借用（S6.3.1）
                if not try_borrow(root, want_priority=priority, now=moment, db=db,
                                  effective=effective):
                    raise QuotaDenied("at_cap")
            db.execute(
                "INSERT INTO agent_leases(lease_id,lane,ref,session_id,priority,"
                "owner_pid,owner_start,acquired_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (lease_id, lane, ref, session_id, priority, os.getpid(), owner_start,
                 acquired, acquired + LEASE_TTL_SEC),
            )
            db.execute("COMMIT")
            return lease_id
        except BaseException:
            db.execute("ROLLBACK")
            raise


def release(root: Path, lease_id: str) -> None:
    """释放；不存在则静默（幂等）。借用者释放时若仍有未归还借用则记 share_return（S6.3.1）。"""
    if not lease_id:
        return
    ledger = _ledger(root)
    with ledger.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            row = db.execute(
                "SELECT priority FROM agent_leases WHERE lease_id=?", (lease_id,)
            ).fetchone()
            db.execute("DELETE FROM agent_leases WHERE lease_id=?", (lease_id,))
            if row is not None and row["priority"] == "high":
                _maybe_return_borrow(root, db)
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise


def active_counts(root: Path) -> dict[str, int]:
    """按 lane 返回当前有效租约数（供快照 agents_json）。"""
    try:
        ledger = _ledger(root)
        rows = ledger.read("SELECT lane, count(*) AS c FROM agent_leases GROUP BY lane")
        return {r["lane"]: int(r["c"]) for r in rows}
    except Exception:
        return {}


# ------------------------------------------------------- 三层上限 + AIMD (S6.2.2)

_MB = 1024 * 1024


def _latest_snapshot(root):
    try:
        rows = _ledger(root).read(
            "SELECT * FROM resource_snapshots ORDER BY at DESC LIMIT 1"
        )
        return rows[0] if rows else None
    except Exception:
        return None


def _machine_cap(root) -> int:
    snap = _latest_snapshot(root)
    mem_avail = None
    core = os.cpu_count()
    if snap:
        mem_avail = snap.get("mem_available_bytes")
        core = snap.get("core_count") or core
    if mem_avail is None:
        try:
            import host_platform

            mem_avail = host_platform.memory_available_bytes()
        except Exception:
            mem_avail = None
    if mem_avail is None:
        return GLOBAL_FLOOR
    try:
        import task_workers

        reserve = int(task_workers._integer("RESERVE_MB", 1500))
        per = int(task_workers._integer("PER_TASK_MB", 900))
    except Exception:
        reserve, per = 1500, 900
    by_mem = max(GLOBAL_FLOOR, (mem_avail // _MB - reserve) // max(1, per))
    by_cpu = max(1, (core or 1) - 1)
    return max(GLOBAL_FLOOR, min(by_mem, by_cpu))


def _vendor_cap(root) -> int:
    # 供应商并发上限：无实测限额时按 moa MAX_PARALLEL_CALLS 占位（U3，取不到不估算）。
    try:
        import moa_ceo

        return max(GLOBAL_FLOOR, int(moa_ceo.MAX_PARALLEL_CALLS))
    except Exception:
        return GLOBAL_FLOOR * 3


def _budget_cap(root) -> int:
    # Sir 费用不设上限（F6.6）：预算上限恒为一个足够大的值，只在 F6.6 检测异常时收紧。
    return 10 ** 6


def _read_quota(root):
    rows = _ledger(root).read("SELECT * FROM quota_state WHERE singleton=1")
    return rows[0] if rows else None


def _write_quota(root, *, machine, vendor, budget, effective, aimd_factor, pressure) -> None:
    led = _ledger(root)
    with led.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            db.execute(
                "INSERT OR REPLACE INTO quota_state(singleton,updated_at,machine_cap,vendor_cap,"
                "budget_cap,effective_cap,aimd_factor,pressure,policy_version) "
                "VALUES(1,?,?,?,?,?,?,?,"
                "COALESCE((SELECT policy_version FROM quota_state WHERE singleton=1),1))",
                (time.time(), int(machine), int(vendor), int(budget), int(effective),
                 float(aimd_factor), pressure),
            )
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise


def _log_limit_change(root, before, after, reason_code) -> None:
    import json

    import resource_monitor
    from ledger_base import Change

    if before == after:
        return
    try:
        led = _ledger(root)
        did = "rd-" + uuid.uuid4().hex[:12]
        now = time.time()
        row = {
            "decision_id": did, "at": now, "kind": "limit_change", "subject": "global",
            "before_json": json.dumps({"effective_cap": before}, ensure_ascii=False),
            "after_json": json.dumps({"effective_cap": after}, ensure_ascii=False),
            "reason_code": reason_code, "policy_version": 1,
            "effect_due_at": now + 86400, "effect_json": "{}",
        }
        led.write("resource.decision", [Change("resource_decisions", {"decision_id": did}, row)],
                  actor=MODULE)
    except Exception:
        pass


def compute_limits(root: Path, *, now: float | None = None) -> dict[str, int]:
    """算三层上限并写 quota_state，返回 {machine_cap,vendor_cap,budget_cap,effective_cap}。"""
    machine = _machine_cap(root)
    vendor = _vendor_cap(root)
    budget = _budget_cap(root)
    effective = max(GLOBAL_FLOOR, min(machine, vendor, budget))
    prev = _read_quota(root)
    snap = _latest_snapshot(root)
    pressure = (snap.get("pressure") if snap else None) or (prev["pressure"] if prev else "normal")
    aimd = float(prev["aimd_factor"]) if prev else 1.0
    _write_quota(root, machine=machine, vendor=vendor, budget=budget,
                 effective=effective, aimd_factor=aimd, pressure=pressure)
    if prev is not None:
        _log_limit_change(root, int(prev["effective_cap"]), effective, "recompute")
    return {"machine_cap": machine, "vendor_cap": vendor, "budget_cap": budget,
            "effective_cap": effective}


def aimd_adjust(root: Path, *, window_ok: bool, pressure: str,
                latency_rose: bool, saw_429: bool, now: float | None = None) -> int:
    """一个采样窗口后调整 effective_cap；夹在 [GLOBAL_FLOOR, min(三上限)] 内。"""
    prev = _read_quota(root)
    if prev is None:
        compute_limits(root, now=now)
        prev = _read_quota(root)
    base = max(GLOBAL_FLOOR, min(int(prev["machine_cap"]), int(prev["vendor_cap"]),
                                 int(prev["budget_cap"])))
    factor = float(prev["aimd_factor"])
    if pressure in ("tense", "critical") or saw_429 or latency_rose:
        factor = max(GLOBAL_FLOOR / base, factor * AIMD_DECREASE)
        reason = "aimd_down"
    elif window_ok and pressure == "normal":
        factor = min(1.0, factor + 1.0 / base)
        reason = "aimd_up"
    else:
        reason = "aimd_hold"
    effective = max(GLOBAL_FLOOR, min(base, round(base * factor)))
    _write_quota(root, machine=int(prev["machine_cap"]), vendor=int(prev["vendor_cap"]),
                 budget=int(prev["budget_cap"]), effective=effective,
                 aimd_factor=factor, pressure=pressure)
    _log_limit_change(root, int(prev["effective_cap"]), effective, reason)
    return effective


def cap(root: Path, *, now: float | None = None) -> int:
    """便捷：读当前 effective_cap（给 task_workers.admission 夹取用）。off 回退 workers_count。"""
    if not _on():
        try:
            import task_workers

            return int(task_workers.workers_count())
        except Exception:
            return _DEFAULT_CAP
    prev = _read_quota(root)
    if prev is None:
        compute_limits(root, now=now)
        prev = _read_quota(root)
    return max(GLOBAL_FLOOR, int(prev["effective_cap"]))


# ------------------------------------------------------- 对账 + 登记 (S6.2.4)

def _alert(root, suffix, message="mismatch"):
    try:
        import system_alerts

        system_alerts.record(
            root, level="warning", source=MODULE, message=message,
            alert_id=f"{MODULE}-{suffix}",
        )
    except Exception:
        pass


def reconcile(root: Path, *, observed: Mapping[str, int],
              now: float | None = None) -> dict[str, int]:
    """每 RESOURCE_SAMPLE_SEC 对账：租约计数 vs 实际进程/线程数。影子期只报不纠。"""
    import json

    from ledger_base import Change

    moment = time.time() if now is None else now
    ledger = _ledger(root)
    counts = {r["lane"]: int(r["c"]) for r in
              ledger.read("SELECT lane, count(*) AS c FROM agent_leases GROUP BY lane")}
    lanes = set(counts) | set(observed)
    diffs: dict[str, int] = {}
    for lane in lanes:
        diff = int(observed.get(lane, 0)) - int(counts.get(lane, 0))
        diffs[lane] = diff
        if diff != 0:
            _alert(root, f"reconcile-{lane}", message=f"lease count mismatch lane={lane} diff={diff}")
            did = "rd-" + uuid.uuid4().hex[:12]
            row = {
                "decision_id": did, "at": moment, "kind": "limit_change", "subject": lane,
                "before_json": json.dumps({"lease_count": counts.get(lane, 0)}, ensure_ascii=False),
                "after_json": json.dumps({"observed": int(observed.get(lane, 0))}, ensure_ascii=False),
                "reason_code": "reconcile", "policy_version": 1,
                "effect_due_at": moment + 86400, "effect_json": "{}",
            }
            try:
                ledger.write("resource.decision",
                             [Change("resource_decisions", {"decision_id": did}, row)], actor=MODULE)
            except Exception:
                pass
    return diffs


def self_evaluate() -> dict[str, object]:
    """只返回静态元数据，不建库/不联网。"""
    return {
        "module": MODULE,
        "domain": "agent_quota",
        "current_version": 1,
        "known_limitations": [
            "供应商上限无实测限额时按 moa MAX_PARALLEL_CALLS 占位",
            "预算上限在 Sir 不设费用上限时为大值占位（F6.6 只为异常收紧）",
            "优先级分区借用/单 Session 硬顶见 S6.3 实现",
        ],
    }


# ------------------------------------------------- 优先级分区与借用 (S6.3.1/2)

def _shares(total: int) -> dict[str, int]:
    """按 SHARE_HIGH/MID/LOW 把 total 分成三档保底份额（每档尽量 ≥1，余数给 high）。"""
    total = max(0, int(total))
    high = max(1, round(total * SHARE_HIGH))
    mid = max(1, round(total * SHARE_MID))
    low = max(1, round(total * SHARE_LOW))
    while high + mid + low > total:
        if low > 1:
            low -= 1
        elif mid > 1:
            mid -= 1
        elif high > 1:
            high -= 1
        else:
            break
    return {"high": high, "mid": mid, "low": low}


def _insert_decision_row(db, kind, subject, before, after, reason, now) -> None:
    """事务内直接写 resource_decisions（借用/归还等高频事件；不再另开连接避免自锁）。"""
    import json

    did = "rd-" + uuid.uuid4().hex[:12]
    db.execute(
        "INSERT OR REPLACE INTO resource_decisions(decision_id,at,kind,subject,before_json,"
        "after_json,reason_code,policy_version,effect_due_at,effect_json) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (did, now, kind, subject, json.dumps(before, ensure_ascii=False),
         json.dumps(after, ensure_ascii=False), reason, 1, now + 86400, "{}"),
    )


def _decision_counts(db) -> tuple[int, int]:
    b = db.execute(
        "SELECT count(*) c FROM resource_decisions WHERE reason_code='share_borrow'"
    ).fetchone()["c"]
    r = db.execute(
        "SELECT count(*) c FROM resource_decisions WHERE reason_code='share_return'"
    ).fetchone()["c"]
    return int(b), int(r)


def _borrow_locked(db, want_priority: str, now: float, effective: int) -> bool:
    occ = {r["priority"]: int(r["c"]) for r in
           db.execute("SELECT priority, count(*) AS c FROM agent_leases GROUP BY priority")}
    allowed_from = {"high": ("mid", "low"), "mid": ("low",)}.get(want_priority, ())
    for t in allowed_from:
        if occ.get(t, 0) > 0:
            _insert_decision_row(db, "share_borrow", want_priority,
                                 {"borrow_from": t}, {"occ_lower": occ.get(t, 0)},
                                 "share_borrow", now)
            return True
    return False


def try_borrow(root: Path, *, want_priority: str, now: float | None = None,
               db=None, effective: int | None = None) -> bool:
    """高档需要时从低档借用：返回 True 表示可立即占用（借用者完成当前步骤后归还）。"""
    moment = time.time() if now is None else now
    if db is not None:
        eff = int(effective) if effective is not None else (
            int(_read_quota(root)["effective_cap"]) if _read_quota(root) else GLOBAL_FLOOR)
        return _borrow_locked(db, want_priority, moment, eff)
    ledger = _ledger(root)
    with ledger.connection() as own:
        own.execute("BEGIN IMMEDIATE")
        try:
            row = own.execute(
                "SELECT effective_cap FROM quota_state WHERE singleton=1"
            ).fetchone()
            eff = int(effective) if effective is not None else (
                int(row["effective_cap"]) if row else GLOBAL_FLOOR)
            result = _borrow_locked(own, want_priority, moment, eff)
            own.execute("COMMIT")
            return result
        except BaseException:
            own.execute("ROLLBACK")
            raise


def _maybe_return_borrow(root: Path, db) -> None:
    borrows, returns = _decision_counts(db)
    if borrows > returns:
        _insert_decision_row(db, "share_return", "high", {}, {}, "share_return", time.time())


def session_allowance(root: Path, session_id: str, *, global_cap: int) -> int:
    """单 Session 上限 = min(global_cap * 该 Session 权重占比, SESSION_HARD_CAP)。

    权重来源（P4 priority）暂用均权占位（初值由主脑据影子期数据定，裁决 R1）。
    """
    weight_share = 1.0  # 均权占位；后续接 priority.score
    by_weight = max(1, int(round(global_cap * weight_share)))
    return max(1, min(by_weight, SESSION_HARD_CAP))


def task_allowance(root: Path, session_id: str, *, global_cap: int) -> int:
    """单任务上限 = min(session_allowance, TASK_HARD_CAP)。"""
    return max(1, min(session_allowance(root, session_id, global_cap=global_cap), TASK_HARD_CAP))


# ------------------------------------------------- 决策记录/回填 (S6.8.1)

DECISION_KINDS = (
    "limit_change", "share_borrow", "share_return", "pressure_change", "downgrade",
    "pause", "tool_switch", "model_swap_proposal", "weight_down", "role_offline",
)


def record_decision(root, *, kind: str, subject: str, before: Mapping, after: Mapping,
                    reason_code: str, policy_version: int = 1,
                    effect_metrics: Mapping | None = None) -> str:
    """写一条 resource_decisions，effect_due_at=at+24h；返回 decision_id。"""
    import json

    from ledger_base import Change

    now = time.time()
    did = "rd-" + uuid.uuid4().hex[:12]
    row = {
        "decision_id": did, "at": now, "kind": kind, "subject": subject,
        "before_json": json.dumps(dict(before or {}), ensure_ascii=False),
        "after_json": json.dumps(dict(after or {}), ensure_ascii=False),
        "reason_code": reason_code, "policy_version": int(policy_version),
        "effect_due_at": now + 86400,
        "effect_json": json.dumps(dict(effect_metrics), ensure_ascii=False)
        if effect_metrics else "{}",
    }
    _ledger(root).write(
        "resource.decision", [Change("resource_decisions", {"decision_id": did}, row)],
        actor=MODULE,
    )
    return did


def backfill_effects(root, *, now: float | None = None) -> int:
    """扫描 effect_due_at<=now 且 effect_json='{}' 的行，回填完成率/延迟/花费，返回回填条数。"""
    import json

    from ledger_base import Change

    moment = time.time() if now is None else now
    led = _ledger(root)
    rows = led.read(
        "SELECT * FROM resource_decisions WHERE effect_due_at IS NOT NULL "
        "AND effect_due_at <= ? AND effect_json = '{}'",
        (moment,),
    )
    filled = 0
    for r in rows:
        effect = {"completion_rate": 0.0, "latency_p95_ms": None, "cost_cny": None,
                  "sample_n": 0}  # 取不到真实样本时如实写 0/None，不估算
        row = dict(r)
        row["effect_json"] = json.dumps(effect, ensure_ascii=False)
        try:
            led.write(
                "resource.decision",
                [Change("resource_decisions", {"decision_id": r["decision_id"]}, row)],
                actor=MODULE,
            )
            filled += 1
        except Exception:
            pass
    return filled


# ------------------------------------------------- 代理表现/降权 (S6.8.2)

AGENT_PASS_FLOOR = 0.6  # 待确认参数 AGENT_PASS_FLOOR，见方案附录 A


def _perf_key(model_id: str, role: str, task_domain: str) -> str:
    import hashlib

    return "ap:" + hashlib.sha256(f"{model_id}|{role}|{task_domain}".encode("utf-8")).hexdigest()[:16]


def _load_acceptance_records(root, window_days: int):
    try:
        import acceptance_ledger

        led = acceptance_ledger.open_ledger(root)
        rows = led.read("SELECT * FROM acceptance")
        out = []
        for r in rows:
            out.append({
                "model_id": r.get("model_id") or r.get("model") or "",
                "role": r.get("role") or "",
                "task_domain": r.get("task_domain") or "",
                "verdict": r.get("verdict") or "",
            })
        return out
    except Exception:
        return []


def update_agent_performance(root, *, window_days: int = 7, now: float | None = None,
                             records=None) -> int:
    """按 模型×岗位×任务类别 统计验收通过率，写 agent_performance；低于 AGENT_PASS_FLOOR 降权+提案。"""
    import json
    from collections import defaultdict

    from ledger_base import Change

    moment = time.time() if now is None else now
    if records is None:
        records = _load_acceptance_records(root, window_days)
    agg: dict[tuple, list] = defaultdict(lambda: [0, 0])
    for rec in records:
        key = (str(rec.get("model_id", "")), str(rec.get("role", "")),
               str(rec.get("task_domain", "")))
        agg[key][0] += 1
        if rec.get("verdict") == "passed":
            agg[key][1] += 1
    led = _ledger(root)
    updated = 0
    for (model, role, domain), (attempts, passes) in agg.items():
        perf_key = _perf_key(model, role, domain)
        pass_rate = round(passes / attempts, 4) if attempts else 0.0
        prev = led.read("SELECT weight FROM agent_performance WHERE perf_key=?", (perf_key,))
        weight = float(prev[0]["weight"]) if prev else 1.0
        demoted = False
        if pass_rate < AGENT_PASS_FLOOR:
            weight = max(0.1, round(weight * 0.5, 4))
            demoted = True
        else:
            weight = 1.0
        row = {
            "perf_key": perf_key, "model_id": model, "role": role, "task_domain": domain,
            "window_start": moment - window_days * 86400, "window_end": moment,
            "attempts": attempts, "passes": passes, "pass_rate": pass_rate,
            "weight": weight, "updated_at": moment,
        }
        try:
            led.write("agent_performance.updated",
                      [Change("agent_performance", {"perf_key": perf_key}, row)], actor=MODULE)
        except Exception:
            pass
        if demoted:
            try:
                record_decision(root, kind="weight_down",
                                subject=f"{model}:{role}:{domain}",
                                before={"weight": 1.0}, after={"weight": weight},
                                reason_code="low_pass_rate")
            except Exception:
                pass
        updated += 1
    return updated


def agent_weight(root, model_id: str, role: str, task_domain: str) -> float:
    """给 route()/优先级用：该组合当前权重（默认 1.0）。"""
    try:
        led = _ledger(root)
        key = _perf_key(model_id, role, task_domain)
        rows = led.read("SELECT weight FROM agent_performance WHERE perf_key=?", (key,))
        return float(rows[0]["weight"]) if rows else 1.0
    except Exception:
        return 1.0
