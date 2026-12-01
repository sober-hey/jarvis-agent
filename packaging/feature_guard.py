"""Feature guard: 指标采集 + 上线卡 + CEO 巡检 + 急刹（新功能上线/影子/降级/恢复全由 CEO 评判）。

设计（Sir 主脑改令）：
- 上线、影子、降级、恢复、出错修复**全部由 CEO 评判、监督、执行**，不由机械规则自己决定。
- 本模块只做两件事：
  ① 采集每个开关的健康指标，写 ``state/feature_guard/metrics.json``；
  ② 维护每个开关的“上线卡” ``state/feature_guard/cards.json``（当前档位 / 放开条件 /
     回退条件 / 当前指标 / 最近一次 CEO 决定）。
- CEO 巡检：后台 upkeep（起线程，不占 daemon 15 秒）每 ``FEATURE_REVIEW_INTERVAL_S`` 一次，
  以及任一指标越过回退条件时立即触发一次；调 ``ceo_judge.judge``，payload = 全部上线卡 +
  指标 + 最近错误摘要；schema ``{"decisions":[{"flag","mode","reason","fix_task"}]}``。CEO 的
  决定写 ``state/feature_guard/overrides.json``（``mode_flags.mode()`` 读它、优先于环境变量）；
  ``fix_task`` 非空时经 ``task_ledger.TaskLedger.create_task``（公司任务入口）登记一条修复任务，
  并写进 19:00 日报。CEO 不得改：花钱/不可逆删除/Sir 项目方向亲批规则、岗位模型配置。
- 唯一保留的机械动作：**急刹**——某开关导致 daemon background 连续 StepTimeout ≥3 次或
  进程崩溃重启 ≥2 次/10 分钟，立即把该开关临时置 off 并马上触发一次 CEO 巡检；急刹本身
  不做恢复（何时/以什么档位恢复由 CEO 决定）。
- CEO 调用失败：保持当前档位不变（急刹除外），按退避重试，日报记录。

import 时无副作用（不读库、不联网）。
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping

MODULE = "feature_guard"
VERSION = "1.0"

#: 后台 CEO 巡检间隔（秒），建议初值 3600。
FEATURE_REVIEW_INTERVAL_S = 3600.0
#: 急刹：daemon background 连续 StepTimeout 阈值
BRAKE_CONSECUTIVE_TIMEOUTS = 3
#: 急刹：进程崩溃重启窗口与阈值
BRAKE_CRASH_WINDOW_S = 600.0
BRAKE_CRASH_COUNT = 2
#: CEO 调用失败后的退避（秒），逐次取用
REVIEW_RETRY_BACKOFF = (600.0, 1800.0, 3600.0)

#: 修复单失败冷却（复审 L-N1 / P0 生产缺陷 2）：同一 flag 的修复单以非成功终态结束后，
#: 第 1 次失败冷却 6h、第 2 次 24h、第 3 次起**不再自动建单**（直到该 flag 巡检转为健康
#: 或 CEO/人工显式重开）。冷却状态从账本推导，不新建库；reset 标记存 health.json。
FIX_COOLDOWN_S: tuple[float, ...] = (6 * 3600.0, 24 * 3600.0)
FIX_COOLDOWN_MAX_FAILURES = 3

#: 12 个新功能开关（与 mode_flags.REGISTERED 对齐；不含 GLINER/LEARNING）
FEATURE_FLAGS: tuple[str, ...] = (
    "JARVIS_SESSION_MODE",
    "JARVIS_SESSION_ROUTER_MODE",
    "JARVIS_SESSION_ARCHIVE_MODE",
    "JARVIS_MEMORY_BUS_MODE",
    "JARVIS_KNOWLEDGE_MODE",
    "JARVIS_COORD_MODE",
    "JARVIS_ITEMS_MODE",
    "JARVIS_REMINDER_MODE",
    "JARVIS_AUTONOMY_MODE",
    "JARVIS_RESOURCE_MODE",
    "JARVIS_ROUTER_MODEL_MODE",
    "JARVIS_CONFIRM_POLICY_MODE",
)

#: CEO 不得改的开关（三类亲批规则不许被关掉；岗位模型配置不在开关内另说）。
PROTECTED_FLAGS: frozenset[str] = frozenset({"JARVIS_CONFIRM_POLICY_MODE"})

#: 初始上线卡（人能读的句子 + 阈值）。thresholds 用于 breach 判定。
INITIAL_CARDS: dict[str, dict[str, Any]] = {
    "JARVIS_SESSION_MODE": {
        "on_conditions": "session.db 可读写；摘要/方向判定无连续失败；不发消息不开卡（只在日报告知）。",
        "rollback_conditions": "连续 3 次 background StepTimeout，或方向/摘要异常计数 ≥5/天。",
        "thresholds": {"consecutive_step_timeouts": 3, "feature_errors": 5},
    },
    "JARVIS_SESSION_ROUTER_MODE": {
        "on_conditions": "归属准确率 route_accuracy ≥ 0.93（冻结评测集回放；实测基线 0.95–0.97，低于 0.93 视为退化）；company 入站不超时。",
        "rollback_conditions": "route_accuracy < 0.93，或连续 3 次 StepTimeout。",
        "thresholds": {"route_accuracy_min": 0.93, "consecutive_step_timeouts": 3},
    },
    "JARVIS_SESSION_ARCHIVE_MODE": {
        "on_conditions": "归档只改 state 不删历史；闲置阈值已用历史数据校准。",
        "rollback_conditions": "归档误判导致在用会话漏召回，或异常计数 ≥5/天。",
        "thresholds": {"feature_errors": 5},
    },
    "JARVIS_MEMORY_BUS_MODE": {
        "on_conditions": "已回填、水位推到最新；后台不超 15s（已线程化）。",
        "rollback_conditions": "连续 3 次 StepTimeout，或单轮模型调用异常计数 ≥5。",
        "thresholds": {"consecutive_step_timeouts": 3, "feature_errors": 5},
    },
    "JARVIS_KNOWLEDGE_MODE": {
        "on_conditions": "知识库检索并入全局召回正常；自动建库成功。",
        "rollback_conditions": "知识检索持续报错，或异常计数 ≥5/天。",
        "thresholds": {"feature_errors": 5},
    },
    "JARVIS_COORD_MODE": {
        "on_conditions": "parked 冲突能按时解除（release_wait/超时兜底）；无永久卡死。",
        "rollback_conditions": "出现任务被永久卡死，或连续 3 次 StepTimeout。",
        "thresholds": {"consecutive_step_timeouts": 3, "feature_errors": 5},
    },
    "JARVIS_ITEMS_MODE": {
        "on_conditions": "事项抽取入库正常；与 MEMORY_BUS 限量一致。",
        "rollback_conditions": "抽取异常计数 ≥5/天，或连续 3 次 StepTimeout。",
        "thresholds": {"consecutive_step_timeouts": 3, "feature_errors": 5},
    },
    "JARVIS_REMINDER_MODE": {
        "on_conditions": "19:00 日报与紧急推送按规则发送；静默/去重正常。",
        "rollback_conditions": "误发/骚扰 Sir 或异常计数 ≥5/天。",
        "thresholds": {"feature_errors": 5},
    },
    "JARVIS_AUTONOMY_MODE": {
        "on_conditions": "仅在已授权范围推进事项；红线目标不被触碰。",
        "rollback_conditions": "越权推进或异常计数 ≥5/天。",
        "thresholds": {"feature_errors": 5},
    },
    "JARVIS_RESOURCE_MODE": {
        "on_conditions": "采样写 coord.db 正常；预算缺省不拦；超预算只暂停新任务派发。",
        "rollback_conditions": "预算误拦非预算任务，或连续 3 次 StepTimeout。",
        "thresholds": {"consecutive_step_timeouts": 3, "feature_errors": 5},
    },
    "JARVIS_ROUTER_MODEL_MODE": {
        "on_conditions": "每步仅埋点、不改岗位模型；调用量在预算内。",
        "rollback_conditions": "异常计数 ≥5/天或连续 3 次 StepTimeout。",
        "thresholds": {"consecutive_step_timeouts": 3, "feature_errors": 5},
    },
    "JARVIS_CONFIRM_POLICY_MODE": {
        "on_conditions": "花钱/不可逆删除强制 ask 且下游真的等 Sir；三类亲批规则不弱化。",
        "rollback_conditions": "（受保护）由 Sir 决定，CEO 不得关闭三类亲批规则。",
        "thresholds": {},
    },
}

_CEO_SYSTEM = (
    "你是 JARVIS 的功能上线监督 CEO。给你全部功能开关的上线卡、当前健康指标与最近错误摘要，"
    "由你评判每个开关应当放开上线(on)、灰度观察(shadow)、降级(off)或恢复。只输出 JSON："
    '{"decisions":[{"flag":"<开关名>","mode":"off|shadow|on","reason":"一句话","fix_task":"需要修复时的任务描述，否则空串"}]}。'
    "硬约束：绝不改变「花钱/不可逆删除/Sir 项目方向大改」三类亲批规则，绝不改岗位模型配置；"
    "受保护开关不得关闭其保护语义。"
)
_CEO_SCHEMA = {"decisions": list}


# --------------------------------------------------------------------------- paths
def _root(root: Path | str | None) -> Path:
    return Path(root) if root is not None else Path(os.environ.get("JARVIS_DATA_ROOT") or ".")


def _dir(root: Path | str | None) -> Path:
    d = _root(root) / "state" / "feature_guard"
    try:
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError:
        pass
    return d


def metrics_path(root): return _dir(root) / "metrics.json"
def cards_path(root): return _dir(root) / "cards.json"
def overrides_path(root): return _dir(root) / "overrides.json"
def health_path(root): return _dir(root) / "health.json"


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return default


def _write_json(path: Path, data: Any) -> None:
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001 - 观测文件写不成不影响主路径
        pass


# --------------------------------------------------------------------------- health counters
def _load_health(root) -> dict:
    data = _read_json(health_path(root), {})
    if not isinstance(data, dict):
        data = {}
    data.setdefault("flags", {})
    data.setdefault("crash_restarts", [])
    return data


def _flag_health(health: dict, flag: str) -> dict:
    return health["flags"].setdefault(flag, {"consecutive_step_timeouts": 0,
                                              "feature_errors": 0, "last_timeout_at": 0.0})


def note_background_ok(root: Path | str | None, flag: str) -> None:
    """某开关相关后台阶段正常跑完一轮：清零连续 StepTimeout 计数。"""
    h = _load_health(root)
    _flag_health(h, flag)["consecutive_step_timeouts"] = 0
    _write_json(health_path(root), h)


def note_background_timeout(root: Path | str | None, flag: str, *, now: float | None = None) -> bool:
    """记录一次 background StepTimeout；连续 ≥3 次触发急刹（把该开关临时置 off + 立即巡检）。

    返回是否触发了急刹。
    """
    at = time.time() if now is None else float(now)
    h = _load_health(root)
    fh = _flag_health(h, flag)
    fh["consecutive_step_timeouts"] = int(fh.get("consecutive_step_timeouts") or 0) + 1
    fh["last_timeout_at"] = at
    brake = fh["consecutive_step_timeouts"] >= BRAKE_CONSECUTIVE_TIMEOUTS
    _write_json(health_path(root), h)
    if brake:
        emergency_brake(root, flag, reason="background_step_timeout_x%d" % fh["consecutive_step_timeouts"], now=at)
    return brake


def note_crash_restart(root: Path | str | None, *, now: float | None = None) -> bool:
    """记录一次进程崩溃重启；10 分钟内 ≥2 次触发急刹（把所有 on 的开关临时置 off + 立即巡检）。"""
    at = time.time() if now is None else float(now)
    h = _load_health(root)
    restarts = [float(x) for x in h.get("crash_restarts", []) if isinstance(x, (int, float))]
    restarts = [x for x in restarts if at - x <= BRAKE_CRASH_WINDOW_S] + [at]
    h["crash_restarts"] = restarts[-32:]
    brake = len(restarts) >= BRAKE_CRASH_COUNT
    _write_json(health_path(root), h)
    if brake:
        for flag in FEATURE_FLAGS:
            try:
                if _current_mode(flag) != "off":
                    emergency_brake(root, flag, reason="crash_restart_x%d" % len(restarts), now=at,
                                    _trigger=False)
            except Exception:  # noqa: BLE001
                pass
        _trigger_review(root, now=at)
    return brake


def note_feature_error(root: Path | str | None, flag: str, count: int = 1) -> None:
    """累计某开关的功能异常计数（用于上线卡的回退条件判定）。"""
    h = _load_health(root)
    fh = _flag_health(h, flag)
    fh["feature_errors"] = int(fh.get("feature_errors") or 0) + int(count)
    _write_json(health_path(root), h)


# --------------------------------------------------------------------------- modes / overrides
def _current_mode(flag: str) -> str:
    try:
        import mode_flags

        return mode_flags.mode(flag)
    except Exception:  # noqa: BLE001
        return "off"


def load_overrides(root) -> dict[str, str]:
    data = _read_json(overrides_path(root), {})
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items() if isinstance(v, str)}


def write_overrides(root, updates: Mapping[str, str]) -> dict[str, str]:
    """把 CEO 决定写入覆盖文件（保留未提及的既有覆盖）。受保护开关不允许被关闭保护语义。"""
    current = load_overrides(root)
    for flag, mode in updates.items():
        if flag not in FEATURE_FLAGS:
            continue
        mode = str(mode).strip().lower()
        if mode not in ("off", "shadow", "on"):
            continue
        if flag in PROTECTED_FLAGS and mode == "off":
            continue  # CEO 不得关闭三类亲批规则
        current[flag] = mode
    _write_json(overrides_path(root), current)
    return current


# --------------------------------------------------------------------------- metrics
def collect_metrics(root: Path | str | None = None, *, now: float | None = None) -> dict[str, Any]:
    """采集每个开关的健康指标并写 ``metrics.json``。返回该 metrics 字典。"""
    at = time.time() if now is None else float(now)
    health = _load_health(root)
    prev = _read_json(metrics_path(root), {})
    route_accuracy = prev.get("route_accuracy") if isinstance(prev, dict) else None
    # 如外部校准写入了 route_accuracy 源文件则优先用它。
    ra_src = _read_json(_dir(root) / "route_accuracy.json", None)
    if isinstance(ra_src, dict) and isinstance(ra_src.get("route_accuracy"), (int, float)):
        route_accuracy = float(ra_src["route_accuracy"])
    flags: dict[str, dict[str, Any]] = {}
    for flag in FEATURE_FLAGS:
        fh = _load_health(root)["flags"].get(flag, {})
        m = {
            "mode": _current_mode(flag),
            "consecutive_step_timeouts": int(fh.get("consecutive_step_timeouts") or 0),
            "feature_errors": int(fh.get("feature_errors") or 0),
            "last_timeout_at": fh.get("last_timeout_at") or 0.0,
        }
        if flag == "JARVIS_SESSION_ROUTER_MODE":
            m["route_accuracy"] = route_accuracy
        m["breach"] = _is_breach(flag, m)
        flags[flag] = m
    metrics = {"collected_at": at, "route_accuracy": route_accuracy, "flags": flags,
               "crash_restarts_recent": len(health.get("crash_restarts", [])),
               "errors_summary": _errors_summary(flags)}
    _write_json(metrics_path(root), metrics)
    return metrics


def _errors_summary(flags: Mapping[str, dict]) -> str:
    bits = []
    for flag, m in flags.items():
        if m.get("breach"):
            bits.append(f"{flag}(timeouts={m.get('consecutive_step_timeouts')},"
                        f"errors={m.get('feature_errors')})")
    return "; ".join(bits)[:1000] if bits else "无越线"


def _is_breach(flag: str, m: Mapping[str, Any]) -> bool:
    th = INITIAL_CARDS.get(flag, {}).get("thresholds", {})
    if "consecutive_step_timeouts" in th and \
            int(m.get("consecutive_step_timeouts") or 0) >= int(th["consecutive_step_timeouts"]):
        return True
    if "feature_errors" in th and int(m.get("feature_errors") or 0) >= int(th["feature_errors"]):
        return True
    if "route_accuracy_min" in th and isinstance(m.get("route_accuracy"), (int, float)):
        if float(m["route_accuracy"]) < float(th["route_accuracy_min"]):
            return True
    return False


# --------------------------------------------------------------------------- cards
def load_cards(root) -> dict[str, dict[str, Any]]:
    """合并初始卡与已持久化的上线卡（当前档位 / 最近 CEO 决定）。"""
    persisted = _read_json(cards_path(root), {})
    if not isinstance(persisted, dict):
        persisted = {}
    out: dict[str, dict[str, Any]] = {}
    for flag in FEATURE_FLAGS:
        base = dict(INITIAL_CARDS.get(flag, {}))
        saved = persisted.get(flag) if isinstance(persisted.get(flag), dict) else {}
        card = {
            "flag": flag,
            "on_conditions": base.get("on_conditions", ""),
            "rollback_conditions": base.get("rollback_conditions", ""),
            "thresholds": base.get("thresholds", {}),
            "protected": flag in PROTECTED_FLAGS,
            "current_mode": _current_mode(flag),
            "metrics": saved.get("metrics", {}),
            "last_decision": saved.get("last_decision"),
        }
        out[flag] = card
    return out


def update_cards(root, metrics: Mapping[str, Any] | None = None,
                 decisions: Mapping[str, Mapping[str, Any]] | None = None, *,
                 now: float | None = None) -> dict[str, dict[str, Any]]:
    """把最新指标与 CEO 决定写回上线卡。"""
    at = time.time() if now is None else float(now)
    cards = load_cards(root)
    metrics = metrics or {}
    mflags = (metrics.get("flags") if isinstance(metrics, Mapping) else {}) or {}
    for flag, card in cards.items():
        card["current_mode"] = _current_mode(flag)
        if flag in mflags:
            card["metrics"] = dict(mflags[flag])
        if decisions and flag in decisions:
            d = dict(decisions[flag])
            d["at"] = at
            card["last_decision"] = d
    _write_json(cards_path(root), cards)
    return cards


# --------------------------------------------------------------------------- review
def _trigger_review(root, *, now: float | None = None, judge: Callable | None = None) -> None:
    """立即触发一次 CEO 巡检（起独立线程，不占 daemon 15 秒预算）。"""
    def _worker() -> None:
        try:
            review(root, now=now, judge=judge)
        except Exception:  # noqa: BLE001 - 巡检失败不得影响主路径
            pass

    threading.Thread(target=_worker, name="feature-guard-review", daemon=True).start()


def _validate_decisions(raw: Any) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(raw, dict):
        return out
    items = raw.get("decisions")
    if not isinstance(items, list):
        return out
    for item in items:
        if not isinstance(item, dict):
            continue
        flag = str(item.get("flag") or "")
        mode = str(item.get("mode") or "").strip().lower()
        if flag not in FEATURE_FLAGS or mode not in ("off", "shadow", "on"):
            continue
        out[flag] = {"flag": flag, "mode": mode,
                     "reason": str(item.get("reason") or "")[:400],
                     "fix_task": str(item.get("fix_task") or "")[:400]}
    return out


def review(root: Path | str | None = None, *, now: float | None = None,
           judge: Callable | None = None) -> dict[str, Any]:
    """执行一次 CEO 巡检：采集指标 → 组织上线卡 → 问 CEO → 落 overrides / 登记修复任务 / 写日报。

    CEO 失败：保持当前档位不变（急刹例外），记一条退避重试，日报记录。返回摘要字典。
    """
    at = time.time() if now is None else float(now)
    metrics = collect_metrics(root, now=at)
    cards = load_cards(root)
    if judge is None:
        try:
            import ceo_judge
            judge = ceo_judge.judge
        except Exception:  # noqa: BLE001
            judge = None
    payload = {
        "cards": [cards[f] for f in FEATURE_FLAGS],
        "metrics": metrics,
        "recent_errors": metrics.get("errors_summary", ""),
    }
    raw: Any = None
    if judge is not None:
        try:
            raw = judge("feature_guard", _CEO_SYSTEM, payload, schema_keys=_CEO_SCHEMA,
                        root=_root(root))
        except Exception:  # noqa: BLE001 - CEO 调用失败按不变处理
            raw = None
    decisions = _validate_decisions(raw)
    # CEO 失败/无决定：保持当前档位不变（记录退避重试），只更新指标。
    if not decisions:
        _record_review_event(root, at, ok=False, changed={})
        update_cards(root, metrics, decisions=None, now=at)
        return {"ok": False, "changed": {}, "metrics": metrics, "decisions": {}}
    # 应用 CEO 决定（受保护开关的 off 会被 write_overrides 拦下）。
    updates: dict[str, str] = {}
    fix_tasks: list[dict[str, Any]] = []
    for flag, d in decisions.items():
        updates[flag] = d["mode"]
        if d.get("fix_task"):
            tid = _register_fix_task(root, flag, d, now=at)
            if tid:
                fix_tasks.append({"flag": flag, "task_id": tid})
        else:
            # 巡检认为该 flag 无需修复（转健康）：清掉失败冷却，允许以后再次自动建单。
            try:
                clear_fix_cooldown(root, flag, now=at)
            except Exception:  # noqa: BLE001 - 冷却清零失败不影响巡检结论
                pass
    before = {f: _current_mode(f) for f in updates}
    write_overrides(root, updates)
    after = {f: _current_mode(f) for f in updates}
    changed = {f: {"from": before[f], "to": after[f]} for f in updates if before[f] != after[f]}
    update_cards(root, metrics, decisions=decisions, now=at)
    # 巡检报告发内部总线（内部事务，不进 Sir 推送）。
    try:
        import internal_bus
        internal_bus.publish(_root(root), topic="internal.feature_guard.review",
                             sender="feature_guard", kind="report",
                             body={"review_at": at, "changed": changed,
                                   "fix_tasks": fix_tasks, "ok": True},
                             severity="normal")
    except Exception:  # noqa: BLE001 - 总线故障不影响巡检结论
        pass
    _record_review_event(root, at, ok=True, changed=changed, fixes=fix_tasks)
    return {"ok": True, "changed": changed, "metrics": metrics,
            "decisions": decisions, "fix_tasks": fix_tasks}


def _open_fix_ledger(root):
    """按当前档位打开修复单所在的那本账：on→内部账本；off/shadow→task-ledger。"""
    import task_workers

    if task_workers.split_mode() == "on":
        return task_workers.open_internal_ledger(root)
    return task_workers.open_ledger(root)


def _find_active_fix_task(ledger, flag: str) -> str | None:
    """在同一本账里找同一 flag 的非终态内部修复单（delivery_json.feature_guard 且 flag 相同）。

    命中返回该 task_id（取最新一张），否则 None。读失败一律当作没有（不挡建单）。
    """
    try:
        with ledger.connection() as db:
            rows = db.execute(
                "SELECT task_id, delivery_json FROM tasks "
                "WHERE state IN ('waiting_ceo','queued','running','waiting_sir') "
                "ORDER BY created_at DESC").fetchall()
    except Exception:  # noqa: BLE001 - 查重失败退化为按旧行为建单
        return None
    for row in rows:
        try:
            meta = json.loads(row["delivery_json"] or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(meta, dict) and meta.get("feature_guard") and str(meta.get("flag")) == flag:
            return str(row["task_id"])
    return None


def _append_repeat_event(ledger, task_id: str, flag: str, decision: Mapping[str, Any]) -> None:
    """把本次重复巡检的 reason 作为一条事件追加到已有修复单（event='feature_guard_repeat'）。"""
    try:
        task = ledger.get(task_id)
        revision = int(getattr(task, "revision", 1) or 1)
        ledger.event(task_id, revision, "feature_guard_repeat",
                     {"flag": flag,
                      "reason": decision.get("reason", ""),
                      "fix_task": decision.get("fix_task", ""),
                      "mode": decision.get("mode", "")})
    except Exception:  # noqa: BLE001 - 追加事件失败不影响复用该单
        pass


# --------------------------------------------------------------------- fix cooldown
def _fix_task_rows(ledger, flag: str) -> list[Any]:
    """同一本账里所有属于该 flag 的修复单，按 updated_at 倒序（最新在前）。读失败返回 []。"""
    try:
        with ledger.connection() as db:
            rows = db.execute(
                "SELECT task_id, state, error, delivery_json, created_at, updated_at "
                "FROM tasks ORDER BY updated_at DESC").fetchall()
    except Exception:  # noqa: BLE001 - 读失败当作没有历史
        return []
    out: list[Any] = []
    for row in rows:
        try:
            meta = json.loads(row["delivery_json"] or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(meta, dict) and meta.get("feature_guard") and str(meta.get("flag")) == flag:
            out.append(row)
    return out


#: 非失败的取消原因：这些“取消”不代表修复失败，不计入连续失败冷却。
#: * ``superseded_by:`` —— ``internal_hold`` 同话题兼并（复审 L8-1）：重复单只能
#:   经 ``waiting_ceo --cancel--> cancelled`` 落地，状态是 ``cancelled`` 而非 ``superseded``，
#:   只看状态会把“被兼并”误当成“真失败”，3 张同 flag 即永久停建。
#: * ``dup_fix_task`` —— 主控手工去掉重复修复单时的取消原因（生产历史
#:   ``dup_fix_task_same_flag_hermes``），属人工清理，不是产品失败。
#: * ``shadow_mirror`` —— shadow 档在内部账本记的镜像单建成即 cancelled
#:   （``error='shadow_mirror'``，复审 REVIEW_11 P1）：它只做迁移比对、从不执行，
#:   绝不能算作该 flag 的修复失败。
NON_FAILURE_CANCEL_PREFIXES: tuple[str, ...] = ("superseded_by:", "dup_fix_task", "shadow_mirror")


def _terminal_reason(ledger, task_id: str, error: Any) -> str:
    """一张终态单的「终态原因」：优先 ``tasks.error``，否则取最后一条带 reason 的事件。

    ``task_ledger._transition`` 只把原因写进 ``transition`` 事件、不改 ``tasks.error``，
    而 ``internal_hold._apply`` 之后还会追加一条 ``internal_hold`` 事件（payload.reason 才是
    兼并原因 ``superseded_by:<id>``）。因此按事件顺序从后往前找第一条非空 reason。
    读失败返回空串（保守：按失败计，不因为脏数据永久停建）。
    """
    text = str(error or "").strip()
    if text and text.upper() != "NULL":
        return text
    try:
        events = ledger.events(task_id)
    except Exception:  # noqa: BLE001 - 读事件失败按无原因处理
        return ""
    for event in reversed(events):
        payload = getattr(event, "payload", None)
        if not isinstance(payload, dict):
            continue
        reason = str(payload.get("reason") or "").strip()
        if reason:
            return reason
    return ""


def _is_non_failure_cancel(reason: str) -> bool:
    return str(reason or "").strip().startswith(NON_FAILURE_CANCEL_PREFIXES)


def _consecutive_fix_failures(ledger, flag: str, *, reset_at: float = 0.0) -> tuple[int, float]:
    """从账本推导「该 flag 连续失败了几次修复单」：返回 (次数, 最近一次失败时刻)。

    成功（done）打断计数；superseded（被同话题兼并）与在途单（waiting_ceo/queued/running/
    waiting_sir）不计入；只有 cancelled/failed 这类非成功终态算失败——但终态原因属于
    ``NON_FAILURE_CANCEL_PREFIXES``（兼并 / 人工去重取消）的取消单也不算失败（复审 L8-1）。
    早于 ``reset_at``（巡检转健康/人工重开时写下的标记）的失败不计。
    """
    failures = 0
    last_at = 0.0
    for row in _fix_task_rows(ledger, flag):
        state = str(row["state"] or "")
        upd = float(row["updated_at"] or 0.0)
        if state == "done":
            break
        if state in ("superseded", "waiting_ceo", "queued", "running", "waiting_sir"):
            continue
        if state in ("cancelled", "failed"):
            if _is_non_failure_cancel(_terminal_reason(ledger, str(row["task_id"]), row["error"])):
                continue
            if upd <= reset_at:
                break
            failures += 1
            last_at = max(last_at, upd)
            continue
        # 未知状态：不推进计数（保守，不因脏状态永久停建单）
    return failures, last_at


def fix_cooldown_state(root, ledger, flag: str, *, now: float | None = None) -> tuple[int, float, bool]:
    """返回 (连续失败次数, 冷却截止时刻, 是否已停止自动建单)。纯读，不写盘。"""
    at = time.time() if now is None else float(now)
    h = _load_health(root)
    reset_at = float((h.get("flags", {}).get(flag) or {}).get("fix_cooldown_reset_at") or 0.0)
    failures, last_at = _consecutive_fix_failures(ledger, flag, reset_at=reset_at)
    if failures <= 0:
        return 0, 0.0, False
    if failures >= FIX_COOLDOWN_MAX_FAILURES:
        return failures, float("inf"), True
    window = FIX_COOLDOWN_S[min(failures, len(FIX_COOLDOWN_S)) - 1]
    until = last_at + window
    return failures, until, at < until


def clear_fix_cooldown(root, flag: str, *, now: float | None = None) -> None:
    """巡检转为健康 / CEO 或人工显式重开：把该 flag 的失败冷却清零。

    只在 health.json 里写一个 ``fix_cooldown_reset_at`` 断点——冷却次数依旧从账本推导，
    早于该断点的失败不再计数。不新建库、不改任何任务行。
    """
    at = time.time() if now is None else float(now)
    h = _load_health(root)
    _flag_health(h, flag)["fix_cooldown_reset_at"] = at
    _write_json(health_path(root), h)


def reopen_fix_tasks(root, flag: str, *, now: float | None = None) -> None:
    """CEO/人工显式重开：与 ``clear_fix_cooldown`` 同义（语义别名，便于审计日志辨认）。"""
    clear_fix_cooldown(root, flag, now=now)


def _notify_fix_cooldown(root, flag: str, failures: int, until: float,
                         *, now: float | None = None) -> None:
    """冷却期内的巡检只留一条内部记录（presenter digest，每日最多一条）。"""
    if failures >= FIX_COOLDOWN_MAX_FAILURES:
        text = f"该开关修复已连续失败 {failures} 次，已停止自动重试（{flag}）"
    else:
        text = (f"该开关修复已连续失败 {failures} 次，冷却中，暂不自动建单（{flag}，"
                f"至 {time.strftime('%m-%d %H:%M', time.localtime(until))}）")
    try:
        import presenter
        presenter.notify_sir(root, kind="feature_guard_cooldown", text=text,
                             source=MODULE, dedupe_key=f"fg-cooldown:{flag}", now=now)
    except Exception:  # noqa: BLE001 - 记录失败不影响巡检结论
        pass


def _register_fix_task(root, flag: str, decision: Mapping[str, Any],
                       *, now: float | None = None) -> str | None:
    """把修复单交给统一内部入口登记（on 写内部账本；shadow 双写；off 旧路径）。失败不外抛。

    去重（P0 生产缺陷）：同一 flag 已有非终态内部修复单时**不新建**，直接复用该单并追加
    一条 ``feature_guard_repeat`` 事件；否则才登记新单。查重账本与提交账本保持同一档位。

    冷却（复审 L-N1）：同一 flag 的修复单以非成功终态结束后，第 1 次失败冷却 6h、第 2 次
    24h、第 3 次起不再自动建单；冷却期内只留一条 presenter digest。冷却状态从账本推导。
    """
    text = f"修复功能开关 {flag}：{decision.get('reason') or ''}｜{decision.get('fix_task') or ''}".strip()
    at = time.time() if now is None else float(now)
    try:
        import task_workers

        ledger = _open_fix_ledger(root)
        existing = _find_active_fix_task(ledger, flag)
        if existing:
            _append_repeat_event(ledger, existing, flag, decision)
            return existing
        failures, until, stopped = fix_cooldown_state(root, ledger, flag, now=at)
        if stopped or (failures and at < until):
            _notify_fix_cooldown(root, flag, failures, until, now=at)
            return None
        msg_id = f"feature-guard:{flag}:{int(time.time() * 1000)}"
        # 低-1：一步到位——建成即 waiting_ceo（dispatch_ready=0，任务池不派），与建单同一
        # 事务；由 internal_hold.review 判 retry 才真正执行（cancel/done 不花工人钱）。
        tid = task_workers.submit_internal(
            root, "feature_guard", msg_id, text[:2000],
            metadata={"feature_guard": True, "flag": flag,
                      "reason": decision.get("reason", ""),
                      "fix_task": decision.get("fix_task", "")},
            ready=False, initial_state="waiting_ceo")
        return str(tid)
    except Exception:  # noqa: BLE001 - 登记失败不影响巡检结论
        return None


def _record_review_event(root, at: float, *, ok: bool, changed: Mapping[str, Any],
                         fixes: list[dict[str, Any]] | None = None) -> None:
    """把巡检结果写进 health.json（供日报读取）与断点。"""
    h = _load_health(root)
    h["last_review_at"] = at
    h["last_review_ok"] = bool(ok)
    h["last_changed"] = dict(changed)
    if fixes:
        h.setdefault("pending_fix_tasks", [])
        h["pending_fix_tasks"].extend(fixes)
    # 记录本次是否触发退避重试
    _write_json(health_path(root), h)


def emergency_brake(root: Path | str | None, flag: str, *, reason: str,
                    now: float | None = None, _trigger: bool = True) -> None:
    """急刹：把某开关临时置 off（写覆盖文件）并立即触发一次 CEO 巡检。

    急刹本身**不做恢复**——何时、以什么档位恢复由 CEO 决定（下次巡检）。受保护开关不关。
    """
    at = time.time() if now is None else float(now)
    write_overrides(root, {flag: "off"})
    h = _load_health(root)
    h.setdefault("brakes", []).append({"flag": flag, "reason": reason, "at": at})
    h["last_review_at"] = 0.0 if _trigger else h.get("last_review_at", 0.0)  # 触发立即巡检
    _write_json(health_path(root), h)
    if _trigger:
        _trigger_review(root, now=at)


# --------------------------------------------------------------------------- upkeep
def metrics_breach(root, *, now: float | None = None) -> bool:
    """是否有任一开关当前越过回退条件（触发立即巡检）。"""
    metrics = collect_metrics(root, now=now)
    return any(bool(m.get("breach")) for m in metrics.get("flags", {}).values())


def tick(root: Path | str | None = None, *, now: float | None = None,
         judge: Callable | None = None) -> bool:
    """后台 upkeep 入口：到点（或指标越线/急刹待巡检）时起线程跑一次 CEO 巡检。

    返回是否本次发起了巡检。起独立线程，不占 daemon background 15 秒预算。
    """
    at = time.time() if now is None else float(now)
    h = _load_health(root)
    last = float(h.get("last_review_at") or 0.0)
    due = (at - last) >= FEATURE_REVIEW_INTERVAL_S
    breach = metrics_breach(root, now=at)
    if not (due or breach):
        return False
    _trigger_review(root, now=at, judge=judge)
    return True


def health_snapshot(root) -> dict:
    """公开只读快照（供日报读取）：返回 health.json 内容。"""
    return _load_health(root)


def self_evaluate() -> dict[str, object]:
    """Static metadata only: no database, no network."""
    return {
        "module": MODULE,
        "domain": "feature rollout supervision",
        "current_version": VERSION,
        "known_limitations": [
            "只采集/记录指标与上线卡，上线/降级/恢复由 CEO 巡检决定，不做机械判断",
            "急刹只临时置 off 并触发巡检，恢复由 CEO 决定",
            "CEO 不得改三类亲批规则与岗位模型配置（受保护开关不会被关闭）",
        ],
        "review_interval_s": FEATURE_REVIEW_INTERVAL_S,
        "feature_flags": list(FEATURE_FLAGS),
        "protected_flags": sorted(PROTECTED_FLAGS),
    }
