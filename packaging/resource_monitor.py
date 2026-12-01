"""资源采样：六类信号 + 岗位断线可观测，写 coord.db 环形快照。

本模块是 P6 的公共底座之一：既实现 F6.1 的资源采样，也把 P6 追加到 coord.db 的
全部建表语句（§1.3）与一个统一的 ``open_ledger`` 入口提供给 F6.2–F6.8 使用。
import 时无副作用（不在顶层建库/起线程/联网/读密钥）；真实信号取不到时降级并记
告警，绝不造假数据（00 §1.4、裁决 D-P6-3/D-P6-6）。
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping

import mode_flags

MODULE = "resource_monitor"
VERSION = "1.0"

MODE_FLAG = "JARVIS_RESOURCE_MODE"

# ------------------------------------------------------------- 待确认参数（§1.4）
RESOURCE_SAMPLE_SEC = 10          # 待确认参数 RESOURCE_SAMPLE_SEC，见方案附录 A
RESOURCE_RETAIN_DAYS = 7          # 待确认参数 RESOURCE_RETAIN_DAYS，见增补请求 A4
PRESSURE_MEM_HIGH = 0.85          # 待确认参数 PRESSURE_MEM_HIGH，见增补请求 A4
PRESSURE_CPU_HIGH = 0.85          # 待确认参数 PRESSURE_CPU_HIGH，见增补请求 A4
PRESSURE_DISK_LOW_MB = 2000       # 待确认参数 PRESSURE_DISK_LOW_MB，见增补请求 A4

PRESSURE_LEVELS = ("normal", "elevated", "tense", "critical")

# ------------------------------------------------------------- P6 追加表（§1.3）
# 全部 CREATE ... IF NOT EXISTS；一次 executescript 幂等建表（D-P6-2 / 增补 A2）。
SNAPSHOT_DDL = """
CREATE TABLE IF NOT EXISTS resource_snapshots (
  snap_id            TEXT PRIMARY KEY,
  at                 REAL NOT NULL,
  pressure           TEXT NOT NULL CHECK (pressure IN ('normal','elevated','tense','critical')),
  cpu_pct            REAL,
  load_1m            REAL, load_5m REAL, load_15m REAL,
  core_count         INTEGER,
  mem_total_bytes    INTEGER,
  mem_available_bytes INTEGER,
  mem_compress_bytes INTEGER,
  swap_used_bytes    INTEGER,
  disk_free_mb       INTEGER,
  disk_write_ms      REAL,
  net_json           TEXT NOT NULL DEFAULT '{}',
  models_json        TEXT NOT NULL DEFAULT '{}',
  agents_json        TEXT NOT NULL DEFAULT '{}',
  roles_json         TEXT NOT NULL DEFAULT '{}',
  cpu_self_pct       REAL,
  collector          TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS resource_snapshots_at ON resource_snapshots(at);
"""

QUOTA_STATE_DDL = """
CREATE TABLE IF NOT EXISTS quota_state (
  singleton        INTEGER PRIMARY KEY CHECK (singleton = 1),
  updated_at       REAL NOT NULL,
  machine_cap      INTEGER NOT NULL DEFAULT 1,
  vendor_cap       INTEGER NOT NULL DEFAULT 1,
  budget_cap       INTEGER NOT NULL DEFAULT 1,
  effective_cap    INTEGER NOT NULL DEFAULT 1,
  aimd_factor      REAL NOT NULL DEFAULT 1.0,
  pressure         TEXT NOT NULL DEFAULT 'normal',
  policy_version   INTEGER NOT NULL DEFAULT 1
);
"""

AGENT_LEASES_DDL = """
CREATE TABLE IF NOT EXISTS agent_leases (
  lease_id      TEXT PRIMARY KEY,
  lane          TEXT NOT NULL,
  ref           TEXT NOT NULL DEFAULT '',
  session_id    TEXT NOT NULL DEFAULT '',
  priority      TEXT NOT NULL CHECK (priority IN ('high','mid','low')),
  owner_pid     INTEGER NOT NULL,
  owner_start   TEXT NOT NULL,
  acquired_at   REAL NOT NULL,
  expires_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS agent_leases_lane ON agent_leases(lane);
CREATE INDEX IF NOT EXISTS agent_leases_session ON agent_leases(session_id);
"""

RESOURCE_DECISIONS_DDL = """
CREATE TABLE IF NOT EXISTS resource_decisions (
  decision_id     TEXT PRIMARY KEY,
  at              REAL NOT NULL,
  kind            TEXT NOT NULL CHECK (kind IN
    ('limit_change','share_borrow','share_return','pressure_change','downgrade','pause',
     'tool_switch','model_swap_proposal','weight_down','role_offline')),
  subject         TEXT NOT NULL DEFAULT '',
  before_json     TEXT NOT NULL DEFAULT '{}',
  after_json      TEXT NOT NULL DEFAULT '{}',
  reason_code     TEXT NOT NULL,
  policy_version  INTEGER NOT NULL DEFAULT 1,
  effect_due_at   REAL,
  effect_json     TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS resource_decisions_at ON resource_decisions(at);
CREATE INDEX IF NOT EXISTS resource_decisions_due ON resource_decisions(effect_due_at);
"""

MODEL_ROUTE_DECISIONS_DDL = """
CREATE TABLE IF NOT EXISTS model_route_decisions (
  route_id        TEXT PRIMARY KEY,
  at              REAL NOT NULL,
  policy_version  INTEGER NOT NULL,
  features_json   TEXT NOT NULL,
  candidates_json TEXT NOT NULL,
  chosen_model    TEXT,
  tier            TEXT NOT NULL,
  reason_code     TEXT NOT NULL,
  side_effects    INTEGER NOT NULL DEFAULT 0,
  idem_key        TEXT
);
CREATE INDEX IF NOT EXISTS model_route_decisions_at ON model_route_decisions(at);
"""

ESCALATION_EVENTS_DDL = """
CREATE TABLE IF NOT EXISTS escalation_events (
  esc_id          TEXT PRIMARY KEY,
  at              REAL NOT NULL,
  route_id        TEXT NOT NULL DEFAULT '',
  kind            TEXT NOT NULL CHECK (kind IN ('escalate','failover','selfcheck_pass','selfcheck_fail')),
  from_tier       TEXT NOT NULL,
  to_tier         TEXT NOT NULL DEFAULT '',
  from_model      TEXT NOT NULL DEFAULT '',
  to_model        TEXT NOT NULL DEFAULT '',
  side_effect     INTEGER NOT NULL DEFAULT 0,
  confidence      REAL,
  policy_version  INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS escalation_events_at ON escalation_events(at);
"""

TOOL_HEALTH_DDL = """
CREATE TABLE IF NOT EXISTS tool_health (
  tool            TEXT PRIMARY KEY,
  window_start    REAL NOT NULL,
  window_end      REAL NOT NULL,
  calls           INTEGER NOT NULL DEFAULT 0,
  failures        INTEGER NOT NULL DEFAULT 0,
  fail_rate       REAL NOT NULL DEFAULT 0,
  error_classes_json TEXT NOT NULL DEFAULT '{}',
  state           TEXT NOT NULL CHECK (state IN ('healthy','degraded','failed')),
  substitute      TEXT NOT NULL DEFAULT '',
  updated_at      REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS tool_health_state ON tool_health(state);
"""

AGENT_PERFORMANCE_DDL = """
CREATE TABLE IF NOT EXISTS agent_performance (
  perf_key        TEXT PRIMARY KEY,
  model_id        TEXT NOT NULL,
  role            TEXT NOT NULL DEFAULT '',
  task_domain     TEXT NOT NULL DEFAULT '',
  window_start    REAL NOT NULL,
  window_end      REAL NOT NULL,
  attempts        INTEGER NOT NULL DEFAULT 0,
  passes          INTEGER NOT NULL DEFAULT 0,
  pass_rate       REAL NOT NULL DEFAULT 0,
  weight          REAL NOT NULL DEFAULT 1.0,
  updated_at      REAL NOT NULL
);
"""

#: 全部 P6 追加表（§1.3）合并，供 open_ledger 一次建齐（D-P6-2 / 增补 A2）。
P6_DDL = (
    SNAPSHOT_DDL
    + QUOTA_STATE_DDL
    + AGENT_LEASES_DDL
    + RESOURCE_DECISIONS_DDL
    + MODEL_ROUTE_DECISIONS_DDL
    + ESCALATION_EVENTS_DDL
    + TOOL_HEALTH_DDL
    + AGENT_PERFORMANCE_DDL
)

#: 走事件投影的 P6 表（每次写经 CoordLedger.write 落 coord_events）；其余为高频紧凑表。
P6_PROJECTIONS = (
    "resource_decisions",
    "model_route_decisions",
    "escalation_events",
    "tool_health",
    "agent_performance",
)


# ------------------------------------------------------------------ helpers

def data_root(root: Path | str | None = None) -> Path:
    if root is not None:
        return Path(root)
    return Path(os.environ.get("JARVIS_DATA_ROOT") or ".")


def open_ledger(root: Path | str | None = None, *, readonly: bool = False):
    """打开 coord.db，并把 P6 追加表与投影表补进同一个库（D-P6-2）。

    返回的 ``CoordLedger`` 实例的 ``PROJECTIONS`` 已扩展为 P4 投影 + P6 事件投影，
    这样 ``write()`` 才能把 ``resource_decisions`` / ``model_route_decisions`` 等
    当成投影表来写。只读模式下不建表。
    """
    import coord_ledger

    ledger = coord_ledger.open_ledger(root, readonly=readonly)
    if not readonly:
        ledger.ensure_tables(P6_DDL)
        merged = tuple(coord_ledger.CoordLedger.PROJECTIONS) + tuple(
            t for t in P6_PROJECTIONS if t not in coord_ledger.CoordLedger.PROJECTIONS
        )
        ledger.PROJECTIONS = merged
    return ledger


def cst_date(now: float | None = None) -> str:
    import datetime as _dt

    ts = time.time() if now is None else now
    return _dt.datetime.fromtimestamp(ts, _dt.timezone(_dt.timedelta(hours=8))).strftime("%Y-%m-%d")


def _alert(root: Path, message: str, *, suffix: str) -> None:
    try:
        import system_alerts

        system_alerts.record(
            root,
            level="warning",
            source=MODULE,
            message=message,
            alert_id=f"{MODULE}-{suffix}-{cst_date()}",
        )
    except Exception:
        pass


# ---------------------------------------------------------------- 内存 / CPU

def _page_size() -> int | None:
    try:
        out = subprocess.run(
            ["sysctl", "-n", "hw.pagesize"], capture_output=True, timeout=2, text=True
        )
        return int(out.stdout.strip())
    except Exception:
        return None


def _parse_vm_stat() -> tuple[int | None, int | None]:
    """返回 (compressor_bytes, swap_used_bytes)；解析不到置 None（不造假）。"""
    try:
        out = subprocess.run(["vm_stat"], capture_output=True, timeout=2, text=True)
        text = out.stdout or ""
    except Exception:
        return None, None
    pagesize = _page_size()
    compress_pages = None
    swap_pages = None
    for line in text.splitlines():
        if "Pages occupied by compressor" in line:
            compress_pages = _leading_int(line)
        elif line.strip().startswith("Swapouts"):
            swap_pages = _leading_int(line)
    compress = compress_pages * pagesize if (compress_pages is not None and pagesize) else None
    swap = swap_pages * pagesize if (swap_pages is not None and pagesize) else None
    return compress, swap


def _leading_int(line: str) -> int | None:
    digits = ""
    for ch in line:
        if ch.isdigit():
            digits += ch
        elif digits:
            break
    return int(digits) if digits else None


def _memory() -> dict[str, Any]:
    """优先 psutil；不可用回退 host_platform + vm_stat（U1 实测 .venv 无 psutil）。"""
    total = avail = None
    try:
        import psutil  # type: ignore

        vm = psutil.virtual_memory()
        total, avail = int(vm.total), int(vm.available)
    except Exception:
        try:
            import host_platform

            total = host_platform.memory_total_bytes()
            avail = host_platform.memory_available_bytes()
        except Exception:
            total = avail = None
    compress, swap = _parse_vm_stat()
    return {
        "mem_total_bytes": total,
        "mem_available_bytes": avail,
        "mem_compress_bytes": compress,
        "swap_used_bytes": swap,
    }


def _cpu() -> dict[str, Any]:
    out: dict[str, Any] = {"load_1m": None, "load_5m": None, "load_15m": None,
                           "core_count": None, "cpu_pct": None}
    try:
        one, five, fifteen = os.getloadavg()
        out["load_1m"], out["load_5m"], out["load_15m"] = one, five, fifteen
    except Exception:
        pass
    try:
        out["core_count"] = os.cpu_count()
    except Exception:
        pass
    pct = None
    try:
        import psutil  # type: ignore

        pct = float(psutil.cpu_percent(interval=None))
    except Exception:
        load = out["load_1m"]
        core = out["core_count"]
        if load is not None and core:
            pct = min(100.0, load / core * 100.0)
    out["cpu_pct"] = pct
    return out


def _disk(root: Path) -> dict[str, Any]:
    out: dict[str, Any] = {"disk_free_mb": None, "disk_write_ms": None}
    try:
        out["disk_free_mb"] = int(shutil.disk_usage(root).free // (1024 * 1024))
    except Exception:
        out["disk_free_mb"] = None
    try:
        probe_dir = Path(root) / "state" / "coord"
        probe_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        probe = probe_dir / ".probe"
        payload = os.urandom(64 * 1024)
        started = time.perf_counter()
        fd = os.open(probe, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        try:
            os.write(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)
        elapsed = (time.perf_counter() - started) * 1000.0
        try:
            probe.unlink()
        except OSError:
            pass
        out["disk_write_ms"] = round(elapsed, 3)
    except Exception:
        out["disk_write_ms"] = None
    return out


# ---------------------------------------------------------------- 网络 / 模型 / 代理

def _net(root: Path) -> dict[str, Any]:
    """复用 model_group 的健康快照；不主动探测（需求原话）。

    只在 ``JARVIS_MODEL_CONFIG_PATH`` 配置了线路文件时才读；否则返回 {}（U5 降级）。
    任何异常吞掉返回 {}。
    """
    try:
        cfg = os.environ.get("JARVIS_MODEL_CONFIG_PATH")
        if not cfg:
            return {}
        import model_group

        grp = model_group.load_group(Path(cfg), Path(root), os.environ.get("JARVIS_PRIMARY_KEY", "***"))
        if grp is None:
            return {}
        snapshot = grp.status(time.time())
        out: dict[str, Any] = {}
        for route in snapshot.get("routes", []) or []:
            vendor = route.get("relay") or route.get("provider") or route.get("route_id") or "?"
            out[str(vendor)] = {
                "ok": bool(route.get("ready")),
                "latency_ms": None,
                "source": "model_group",
            }
        return out
    except Exception:
        return {}


def _models(root: Path) -> dict[str, Any]:
    try:
        import model_roster

        stats = model_roster.stats(Path(root), days=1)
        models = stats.get("models", {}) or {}
        out: dict[str, Any] = {}
        for name, rec in models.items():
            out[str(name)] = {
                "success_rate": rec.get("success_rate"),
                "calls": rec.get("calls"),
                "r429": None,  # stats 不直接给 429（U3）；不估算
                "cost_cny": rec.get("cost_cny"),
            }
        return out
    except Exception:
        return {}


def _agents(root: Path) -> dict[str, Any]:
    try:
        import agent_quota

        return dict(agent_quota.active_counts(Path(root)))
    except Exception:
        return {}


# ---------------------------------------------------------------- 压力 / 岗位

def pressure_level(row: Mapping[str, Any]) -> str:
    """返回 'normal'|'elevated'|'tense'|'critical'。纯函数，看内存/CPU/磁盘/load。

    任一关键字段为 None 时按“不升级”处理（保守，不误冻结）。
    """
    total = row.get("mem_total_bytes")
    avail = row.get("mem_available_bytes")
    avail_ratio = None
    if total and avail is not None and total > 0:
        avail_ratio = avail / total
    mem_high = avail_ratio is not None and avail_ratio < (1.0 - PRESSURE_MEM_HIGH)
    mem_half = avail_ratio is not None and avail_ratio < (1.0 - PRESSURE_MEM_HIGH / 2.0)

    cpu = row.get("cpu_pct")
    cpu_high = cpu is not None and cpu > PRESSURE_CPU_HIGH * 100.0

    disk = row.get("disk_free_mb")
    disk_low = disk is not None and disk < PRESSURE_DISK_LOW_MB

    core = row.get("core_count") or 0
    load = row.get("load_1m")
    load_crit = load is not None and core > 0 and load > core * 2.0
    load_tense = load is not None and core > 0 and load > core * 1.5
    load_elev = load is not None and core > 0 and load > core

    if disk_low or (mem_high and cpu_high) or load_crit:
        return "critical"
    if mem_high or cpu_high or load_tense:
        return "tense"
    if load_elev or mem_half:
        return "elevated"
    return "normal"


def role_status(root: Path) -> dict[str, dict[str, Any]]:
    """每个 active_roles 岗位的 {state:'online|degraded|offline', model, in_use}。

    岗位断线判据（D-P6-10）：``model_routes`` 为空 → offline；密钥读不出 → degraded；
    CEO 特判：钉死模型无承载 → degraded 且 ``in_use=ceo_pin.FALLBACK_MODEL``（代班）。
    系统告警台 24h 内该岗位有 ``role-down-*`` 告警也判 degraded。
    """
    out: dict[str, dict[str, Any]] = {}
    try:
        import model_roster

        roster = model_roster.load(Path(root))
        active = dict(getattr(roster, "active_roles", {}) or {})
    except Exception:
        return out

    try:
        import ceo_pin
    except Exception:
        ceo_pin = None  # type: ignore

    alert_roles = _role_down_alerts(root)

    for role, model in active.items():
        state = "online"
        in_use = model
        try:
            routes = model_roster.model_routes(Path(root), model) or []
        except Exception:
            routes = []
        if not routes:
            state = "offline"
        else:
            try:
                model_roster.read_route_key(routes[0])
            except Exception:
                state = "degraded"
        if ceo_pin is not None and role == "ceo" and ceo_pin.is_pinned(model) and not routes:
            state = "degraded"
            in_use = ceo_pin.FALLBACK_MODEL
        if state == "online" and role in alert_roles:
            state = "degraded"
        out[str(role)] = {"state": state, "model": model, "in_use": in_use}
    return out


def _role_down_alerts(root: Path) -> set[str]:
    """系统告警台 24h 内出现过的 role-down-* 岗位名集合；读不到返回空。"""
    roles: set[str] = set()
    try:
        import time as _time

        import system_alerts

        recent = system_alerts.recent(root, hours=24)  # type: ignore[attr-defined]
        for item in recent or []:
            aid = str(item.get("alert_id") or "")
            if aid.startswith("role-down-"):
                parts = aid.split("-")
                if len(parts) >= 3:
                    roles.add(parts[2])
    except Exception:
        return set()
    return roles


# ---------------------------------------------------------------- 采样主体

_EMPTY_ROW_FIELDS = (
    "snap_id", "at", "pressure", "cpu_pct", "load_1m", "load_5m", "load_15m",
    "core_count", "mem_total_bytes", "mem_available_bytes", "mem_compress_bytes",
    "swap_used_bytes", "disk_free_mb", "disk_write_ms", "net_json", "models_json",
    "agents_json", "roles_json", "cpu_self_pct", "collector",
)


def _insert_snapshot(ledger, row: Mapping[str, Any]) -> None:
    cols = ", ".join(row.keys())
    placeholders = ", ".join("?" for _ in row)
    with ledger.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            db.execute(
                f"INSERT OR REPLACE INTO resource_snapshots({cols}) VALUES({placeholders})",
                tuple(row[c] for c in row.keys()),
            )
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise


def _warm() -> None:
    """预导入采集用到的重模块，把「首次 import 的 CPU」排除在 cpu_self_pct 计时之外。

    只在进程内第一次真正采样时起作用；后续命中 sys.modules 近乎零成本。
    """
    for name in ("host_platform", "model_roster", "model_group", "agent_quota",
                 "system_alerts", "coord_ledger", "ledger_base"):
        try:
            __import__(name)
        except Exception:
            pass


def collect_snapshot(root: Path, *, now: float | None = None,
                     clock: Callable[[], float] = time.time) -> dict[str, Any]:
    """采一次快照，写 resource_snapshots 一行并返回该行 dict。

    任一子信号失败只置对应字段 None 或 ''，绝不抛；越权/异常一律吞掉并记 system_alerts。
    """
    root = Path(root)
    ts = clock() if now is None else now
    _warm()
    wall0 = time.perf_counter()
    proc0 = time.process_time()
    pid = os.getpid()
    row: dict[str, Any] = {field: None for field in _EMPTY_ROW_FIELDS}
    row.update({"snap_id": "rs-" + uuid.uuid4().hex[:12], "at": ts,
                "pressure": "normal", "net_json": "{}", "models_json": "{}",
                "agents_json": "{}", "roles_json": "{}",
                "collector": f"{platform.node()}:{pid}"})
    try:
        row.update(_memory())
        row.update(_cpu())
        row.update(_disk(root))
        row["net_json"] = json.dumps(_net(root), ensure_ascii=False, sort_keys=True)
        row["models_json"] = json.dumps(_models(root), ensure_ascii=False, sort_keys=True)
        row["agents_json"] = json.dumps(_agents(root), ensure_ascii=False, sort_keys=True)
        row["roles_json"] = json.dumps(role_status(root), ensure_ascii=False, sort_keys=True)
        row["pressure"] = pressure_level(row)
        wall = time.perf_counter() - wall0
        proc = time.process_time() - proc0
        # 采集自身 CPU 预算：占「一个采样周期」(RESOURCE_SAMPLE_SEC) 的百分比。
        # 这样在极短的采集里不会因墙钟过小而虚高；判据是每周期 ≤1%（见 10.2）。
        row["cpu_self_pct"] = round(100.0 * proc / max(1.0, RESOURCE_SAMPLE_SEC), 4)
        ledger = open_ledger(root)
        _insert_snapshot(ledger, row)
        return row
    except Exception:
        _alert(root, "collect_failed", suffix="collect")
        return {"snap_id": row["snap_id"], "at": ts, "pressure": "normal"}


# ---------------------------------------------------------------- 裁剪 / 周期

def prune_snapshots(root: Path, *, now: float | None = None,
                    retain_days: int = RESOURCE_RETAIN_DAYS) -> int:
    """删除 at < now-retain_days*86400 的快照，返回删除行数（直接 DELETE，事务内）。"""
    ledger = open_ledger(Path(root))
    cutoff = (time.time() if now is None else now) - retain_days * 86400
    with ledger.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            cur = db.execute("DELETE FROM resource_snapshots WHERE at < ?", (cutoff,))
            removed = int(cur.rowcount or 0)
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
    return removed


def _latest_pressure(ledger) -> str | None:
    rows = ledger.read("SELECT pressure FROM resource_snapshots ORDER BY at DESC LIMIT 1")
    return rows[0]["pressure"] if rows else None


def _record_pressure_change(root: Path, before: str, after: str, now: float) -> None:
    """压力跨级写一条 resource_decisions（kind='pressure_change'）。"""
    try:
        from ledger_base import Change

        ledger = open_ledger(Path(root))
        did = "rd-" + uuid.uuid4().hex[:12]
        row = {
            "decision_id": did, "at": now, "kind": "pressure_change", "subject": "machine",
            "before_json": json.dumps({"pressure": before}, ensure_ascii=False),
            "after_json": json.dumps({"pressure": after}, ensure_ascii=False),
            "reason_code": f"pressure_{before}_to_{after}", "policy_version": 1,
            "effect_due_at": now + 86400, "effect_json": "{}",
        }
        ledger.write("resource.decision", [Change("resource_decisions", {"decision_id": did}, row)],
                     actor=MODULE)
    except Exception:
        _alert(root, "pressure_change_record_failed", suffix="pressure")


class ResourceUpkeep:
    """tick() 只比较时间；到点后起 daemon 线程采样 + 裁剪 + 降级告警。

    供 ``daemon_wiring.background()``。线程内用文件锁保证全机唯一（00 §4.4），
    任何异常在线程里吞掉并记 system_alerts。
    """

    def __init__(self, root: Path, *, clock: Callable[[], float] = time.time) -> None:
        self.root = Path(root)
        self.clock = clock
        self._next_due = 0.0
        self._last_pressure: str | None = None

    def tick(self) -> None:
        if mode_flags.mode(MODE_FLAG) == "off":
            return
        now = self.clock()
        if now - self._next_due < RESOURCE_SAMPLE_SEC:
            return
        self._next_due = now
        self._spawn()

    def _spawn(self) -> None:
        import threading

        threading.Thread(target=self._work, daemon=True).start()

    def _work(self) -> None:
        try:
            self._run_once()
        except Exception:
            _alert(self.root, "work_failed", suffix="work")

    def _run_once(self) -> bool:
        """拿到文件锁则采一次 + 裁剪 + 跨级留痕；拿不到直接跳过。返回是否采样。"""
        import fcntl

        lock_dir = self.root / "state" / "coord"
        lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = lock_dir / "resource_monitor.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return False
            now = self.clock()
            ledger = open_ledger(self.root)
            before = self._last_pressure or _latest_pressure(ledger)
            row = collect_snapshot(self.root, now=now, clock=self.clock)
            after = row.get("pressure", "normal")
            self._last_pressure = after
            if before is not None and before != after:
                _record_pressure_change(self.root, before, after, now)
            prune_snapshots(self.root, now=now)
            # S6.8.1：到期资源决策效果回填
            try:
                import agent_quota

                agent_quota.backfill_effects(self.root, now=now)
            except Exception:
                pass
            return True
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(fd)



def self_evaluate() -> dict[str, object]:
    """只返回静态元数据，不建库/不联网。"""
    return {
        "module": MODULE,
        "domain": "resources",
        "current_version": 1,
        "known_limitations": [
            "psutil 缺失时 CPU 为 load 估算；disk_write_ms 为 64KiB fsync 探测",
            "网络健康复用 model_group 记录，不主动探测（JARVIS_MODEL_CONFIG_PATH 未配置时为 {}）",
            "r429 来自 stats 时若缺失置 None（U3），不估算",
        ],
    }
