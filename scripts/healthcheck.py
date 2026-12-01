#!/usr/bin/env python3
"""JARVIS 黑盒探活与资源阈值检查。

判定的是"用户能不能用 / 大脑还在不在想"，不是"进程在不在"：
- 语音网关端口是否可连（TCP 握手，不发协议帧）
- 网关最近是否真的接过设备（日志里近 N 分钟有 hello）
- 守护进程心跳文件是否新鲜、状态是否 healthy（degraded/失败阶段也报，ENG-009）
- 认知是否在推进：mind.db 最近一次 model_response 多久以前
- vendor 完整性：实际文件数是否与 VENDOR_MANIFEST.json 一致（ENG-001 同类静默停摆的外部信号）
- 最新备份年龄（scripts/backup_data.py 写的 latest.json）
- 记忆库大小、WAL 体积、磁盘剩余
- 进程 RSS 是否超过阈值

用法：
  healthcheck.py                               # 打印报告，异常时退出码 1
  healthcheck.py --json                        # 机器可读
  healthcheck.py --alert-state-dir DIR         # 同一问题一小时内只报一次（去重状态落盘）
退出码：0 正常，1 有异常
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import socket
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

HOME = Path(os.environ.get("JARVIS_HOME", Path.home() / ".jarvis"))
REPO_ROOT = Path(__file__).resolve().parents[1]
GATEWAY_PORT = int(os.environ.get("JARVIS_GATEWAY_PORT", "8765"))
LOOP_DATA = HOME / "loop-data"
MIND_DB = LOOP_DATA / "mind.db"
GATEWAY_LOG = HOME / "voice-gateway.log"
# ENG-009: jarvis_daemon.py writes <data-root>/daemon.heartbeat (Daemon.
# _write_heartbeat_throttled); nothing in this repo ever wrote
# loop-data/heartbeat.json, so the old check here was a permanent no-op.
HEARTBEAT = LOOP_DATA / "daemon.heartbeat"
VENDOR_DIR = REPO_ROOT / "components" / "agent_engine" / "upstream"
VENDOR_MANIFEST = REPO_ROOT / "packaging" / "VENDOR_MANIFEST.json"
BACKUP_DIR = Path(os.environ.get("JARVIS_BACKUP_DIR", str(HOME / "backups")))

MAX_DB_GB = float(os.environ.get("JARVIS_MAX_DB_GB", "8"))
MAX_WAL_MB = float(os.environ.get("JARVIS_MAX_WAL_MB", "512"))
MIN_DISK_GB = float(os.environ.get("JARVIS_MIN_DISK_GB", "20"))
MAX_RSS_MB = float(os.environ.get("JARVIS_MAX_RSS_MB", "2048"))
HELLO_WINDOW_MIN = int(os.environ.get("JARVIS_HELLO_WINDOW_MIN", "30"))
# jarvis_daemon.py: IDLE_SECONDS=300, MODEL_BUDGET_SECONDS=2100 (longest single
# model call budget). Mirrored here as named constants (not imported -- this
# script runs standalone, often under a different user/venv than the daemon)
# so both threshold derivations below cite the same source numbers instead of
# each restating the arithmetic as bare literals.
DAEMON_IDLE_SECONDS = 300.0
DAEMON_MODEL_BUDGET_SECONDS = 2100.0
# The longest retry a deliberate pause asks for, plus one idle margin. Must
# match think_schedule.MIN_MINUTES (10 min): after a pause the scheduler sets
# its next and expected due time to pause + that retry. A paused round that is
# later than this has not retried at all, so the exemption must end and the
# stall alarm must fire again (red-team rts3 medium).
PAUSE_RETRY_SECONDS = 600.0
PAUSE_GRACE_SECONDS = DAEMON_IDLE_SECONDS
# stage()/heartbeat() only write daemon.heartbeat on stage entry/exit, not
# mid-call, so a single legitimate slow model call can leave the heartbeat
# file untouched for up to DAEMON_MODEL_BUDGET_SECONDS (MAJOR, independent
# review 2026-10-24): the previous hardcoded 900 was tighter than that one
# call's own budget and misfired on any call that simply ran long but still
# finished. One idle tick of scheduling margin is added on top, same shape as
# MAX_COGNITION_AGE_S below.
MAX_HEARTBEAT_AGE_S = float(
    os.environ.get(
        "JARVIS_MAX_HEARTBEAT_AGE_S", str(DAEMON_MODEL_BUDGET_SECONDS + DAEMON_IDLE_SECONDS)
    )
)
# 2*IDLE + MODEL_BUDGET is the longest gap a healthy loop can leave between
# model_response rows; anything past that means cognition has actually
# stalled (ENG-001-style silent failure), not just an idle tick.
MAX_COGNITION_AGE_S = float(
    os.environ.get(
        "JARVIS_MAX_COGNITION_AGE_S",
        str(2 * DAEMON_IDLE_SECONDS + DAEMON_MODEL_BUDGET_SECONDS),
    )
)
MAX_BACKUP_AGE_H = float(os.environ.get("JARVIS_MAX_BACKUP_AGE_H", "48"))
ALERT_DEDUP_SECONDS = float(os.environ.get("JARVIS_ALERT_DEDUP_SECONDS", "3600"))
# 记忆蒸馏最后一次成功距今多久算停摆。蒸馏坏掉时守护进程完全正常：每轮都在
# 失败、每轮都只落一条 daemon.log，心跳里看不到任何异常（2026-11-13→11-22
# 实际就是这样静了 10 天）。除了成功时刻，没有别的外部信号。
DISTILL_STATE = LOOP_DATA / "distillation_log.json"
MAX_DISTILL_AGE_H = float(os.environ.get("JARVIS_MAX_DISTILL_AGE_H", "48"))


def tcp_ok(host: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def recent_hello(minutes: int) -> bool | None:
    if not GATEWAY_LOG.exists():
        return None
    cutoff = datetime.now(UTC) - timedelta(minutes=minutes)
    try:
        # 只读尾部，避免整份日志进内存
        with GATEWAY_LOG.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 2_000_000))
            tail = handle.read().decode("utf-8", "replace")
    except OSError:
        return None
    for line in reversed(tail.splitlines()):
        if "hello device=" not in line:
            continue
        stamp = line[:19]
        try:
            # ENG-009: voice_gateway.py's RotatingFileHandler uses the stdlib
            # default `%(asctime)s`, which logging.Formatter renders in
            # *local* time (time.localtime), not UTC. Attaching tzinfo=UTC to
            # a local-time string shifted every comparison by the local UTC
            # offset (8h under CST) -- `when` ended up in the future, so
            # `when >= cutoff` was always true and "no device in N minutes"
            # could never fire. A naive datetime's bare .astimezone() does
            # exactly what's needed here: treat it as local time (which it
            # is) and attach the correct local tzinfo without changing the
            # wall-clock value.
            when = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").astimezone()
        except ValueError:
            continue
        return when >= cutoff
    return False


def _seconds(value: Any) -> float | None:
    """A finite number of seconds, or None. A corrupt field is not a verdict."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def heartbeat_info() -> dict[str, Any] | None:
    """Parsed daemon.heartbeat, or None if missing/corrupt (treated as unknown,
    not as "fine" -- the caller still alarms on a missing file separately).
    """
    if not HEARTBEAT.exists():
        return None
    try:
        payload = json.loads(HEARTBEAT.read_text())
    except (OSError, ValueError):
        return None
    wall_time = payload.get("wall_time")
    age = time.time() - wall_time if isinstance(wall_time, int | float) else None
    cortex = payload.get("cognition")
    schedule = payload.get("think_schedule")
    return {
        "age_s": None if age is None else round(age, 1),
        "status": payload.get("status"),
        "failing_stages": payload.get("failing_stages") or {},
        "cognition_status": cortex.get("status") if isinstance(cortex, dict) else None,
        "think_schedule": schedule if isinstance(schedule, dict) else None,
    }


def cognition_age() -> float | None:
    """Seconds since the last model_response entry in mind.db, or None if the
    database/table is missing or empty (fresh install, not a stall)."""
    if not MIND_DB.exists():
        return None
    try:
        with closing(sqlite3.connect(str(MIND_DB), timeout=2)) as db:
            row = db.execute(
                "SELECT created_at FROM entries WHERE category='model_response' "
                "ORDER BY seq DESC LIMIT 1"
            ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    try:
        when = datetime.fromisoformat(row[0])
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return (datetime.now(UTC) - when).total_seconds()


def vendor_integrity() -> dict[str, Any] | None:
    """Cheap vendor-tree check: actual file count vs. VENDOR_MANIFEST.json's
    recorded count (ENG-001: a mismatch -- often just OS noise like
    .DS_Store -- makes engine_entry.verify_vendor reject every model call;
    that failure mode is otherwise invisible to anything watching the
    daemon, since the daemon itself never crashes). This intentionally does
    not replicate engine_entry's full tree-hash check or spawn the
    engine-venv self-test subprocess; it is meant to run every few minutes.
    """
    if not VENDOR_MANIFEST.is_file() or not VENDOR_DIR.is_dir():
        return None
    try:
        manifest = json.loads(VENDOR_MANIFEST.read_text())
        expected = int(manifest["file_count"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    actual = sum(1 for path in VENDOR_DIR.rglob("*") if path.is_file() and not path.is_symlink())
    return {
        "expected_file_count": expected,
        "actual_file_count": actual,
        "match": actual == expected,
    }


def distill_status() -> dict[str, Any] | None:
    """Age of the last successful memory-distillation round.

    A wedged distiller leaves no trace anywhere else: the daemon keeps looping,
    every round logs one line, the heartbeat stays "healthy", and mind.db simply
    stops producing preferences/lessons. 2026-11-13→11-22 it was silent for ten
    days for exactly that reason.
    """
    if not DISTILL_STATE.is_file():
        return None
    try:
        state = json.loads(DISTILL_STATE.read_text(encoding="utf-8"))
        when = datetime.fromisoformat(str(state["last_distilled_at"]))
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    age_hours = (datetime.now(UTC) - when).total_seconds() / 3600
    return {
        "age_hours": round(age_hours, 1),
        "pending_entries": state.get("pending_entries"),
        "ok": age_hours <= MAX_DISTILL_AGE_H,
    }


def blocked_task_roots() -> list[dict[str, Any]]:
    """Task-config roots wedged by an "unknown outcome" model-call placeholder.

    task_executor reserves one placeholder per dispatch and, by default
    (after_unknown="refuse"), refuses every later dispatch in the same
    task-executions/<config> root while an unresolved one exists. One crashed
    launch (timeout, missing engine file) therefore disables every model task
    on that route until a human resolves it (scripts/resolve_attempts.py).
    Only the task-executions roots block; dialogue roots pass an explicit
    attempt_id and are reported as an informational count.
    """
    blocked: list[dict[str, Any]] = []
    base = LOOP_DATA / "task-executions"
    for directory in sorted(base.glob("*/launcher-attempts")) if base.is_dir() else []:
        pending = 0
        for path in directory.glob("*.json"):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pending += 1
                continue
            if isinstance(record, dict) and record.get("state") in ("started", "unknown"):
                pending += 1
        if pending:
            blocked.append({"root": directory.parent.name, "unresolved": pending})
    return blocked


def backup_status() -> dict[str, Any] | None:
    latest_path = BACKUP_DIR / "latest.json"
    if not latest_path.is_file():
        return None
    try:
        payload = json.loads(latest_path.read_text())
        created_at = datetime.fromisoformat(payload["created_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    age_hours = (datetime.now(UTC) - created_at).total_seconds() / 3600
    return {"age_hours": round(age_hours, 1), "ok": bool(payload.get("ok", False))}


def process_rss() -> dict[str, float]:
    """按命令行匹配（python 进程的 comm 只有 python3，认不出是谁）。"""
    out: dict[str, float] = {}
    for marker in ("jarvis_daemon.py", "voice_gateway.py", "JarvisMacApp"):
        try:
            pids = (
                subprocess.run(["pgrep", "-f", marker], capture_output=True, timeout=5)
                .stdout.decode()
                .split()
            )
        except (OSError, subprocess.SubprocessError):
            continue
        total = 0.0
        for pid in pids:
            try:
                rss = (
                    subprocess.run(["ps", "-o", "rss=", "-p", pid], capture_output=True, timeout=5)
                    .stdout.decode()
                    .strip()
                )
                total += float(rss) / 1024
            except (OSError, subprocess.SubprocessError, ValueError):
                continue
        if total:
            out[marker] = total
    return out


def check() -> tuple[list[tuple[str, str]], dict[str, Any]]:
    """Returns (problems, report). problems is (stable_code, human_message)
    so callers can dedupe/alert on the code without the message's volatile
    numbers (age, counts) defeating the dedup key.
    """
    problems: list[tuple[str, str]] = []
    report: dict[str, Any] = {"at": datetime.now().astimezone().isoformat(timespec="seconds")}

    report["gateway_port"] = tcp_ok("127.0.0.1", GATEWAY_PORT)
    if not report["gateway_port"]:
        problems.append(("gateway_port", f"语音网关 {GATEWAY_PORT} 端口连不上"))

    hello = recent_hello(HELLO_WINDOW_MIN)
    report["device_hello_within_min"] = hello
    if hello is False:
        problems.append(("device_hello", f"近 {HELLO_WINDOW_MIN} 分钟没有设备连上网关"))

    heartbeat = heartbeat_info()
    report["heartbeat"] = heartbeat
    if heartbeat is None:
        problems.append(("heartbeat_missing", f"守护进程心跳文件缺失或损坏（{HEARTBEAT}）"))
    else:
        age = heartbeat["age_s"]
        if age is not None and age > MAX_HEARTBEAT_AGE_S:
            problems.append(("heartbeat_stale", f"守护进程心跳已停 {int(age)} 秒"))
        if heartbeat["status"] not in (None, "healthy"):
            problems.append(
                ("heartbeat_status", f"守护进程状态为 {heartbeat['status']}（非 healthy）")
            )
        if heartbeat["failing_stages"]:
            stages = ", ".join(sorted(heartbeat["failing_stages"]))
            problems.append(("heartbeat_failing_stages", f"守护进程持续失败的阶段：{stages}"))

    cog_age = cognition_age()
    report["cognition_age_s"] = None if cog_age is None else round(cog_age, 1)
    # Sir 2026-10-30 (think_schedule): thinking is now deliberately spaced by
    # JARVIS's own decision, so "no model response for 45 minutes" stopped
    # meaning "cognition stalled". When the daemon reports an active schedule,
    # the fault is a round that is later than its own due time by more than one
    # model budget -- not age since the last round. `off`/`shadow` keep the old
    # fixed-age rule unchanged.
    schedule = (heartbeat or {}).get("think_schedule") if heartbeat else None
    if isinstance(schedule, dict) and schedule.get("mode") == "on":
        schedule = cast(dict[str, Any], schedule)
        # Judge the round the daemon still *owes*: it reports both
        # `expected_due` (the planned time of that round, which a failed
        # attempt does not move) and the `overdue_seconds` it derived from it.
        # `next_due` is only the fallback -- it is pushed forward by every
        # failed attempt, so on its own a permanently failing round looks
        # punctual (red-team rts1 #4).
        owed = _seconds(schedule.get("expected_due"))
        if owed is None or owed <= 0:
            owed = _seconds(schedule.get("next_due"))
        computed = (
            time.time() - (owed + DAEMON_MODEL_BUDGET_SECONDS)
            if owed is not None and owed > 0
            else None
        )
        reported = _seconds(schedule.get("overdue_seconds"))
        overdue = computed
        if reported is not None:
            # The heartbeat lags its own reading; take the worse of the two.
            overdue = reported if overdue is None else max(overdue, reported)
        paused = bool(schedule.get("paused"))
        pause_reason = schedule.get("pause_reason")
        # A pause is a plan only for as long as its own retry could take: the
        # scheduler comes back at MIN_MINUTES (10 min), so an overdue larger
        # than that plus a grace means the retry never happened and the silence
        # is a stall again. Without a limit, a state file whose last word was
        # `paused` hid a genuinely stuck round forever (red-team rts3 medium).
        pause_exempt = overdue is not None and overdue <= PAUSE_RETRY_SECONDS + PAUSE_GRACE_SECONDS
        report["think_schedule"] = {
            "mode": schedule.get("mode"),
            "interval_seconds": schedule.get("interval_seconds"),
            "due_in_seconds": schedule.get("due_in_seconds"),
            "expected_due": None if owed is None else round(owed, 1),
            "overdue_seconds": None if overdue is None else round(overdue, 1),
            # A deliberate pause (cost cap / token budget) is a plan, not a
            # stalled round: it is reported with its reason and exempted from
            # cognition_overdue -- but only inside its retry window. A round
            # that failed with no answer keeps the alarm (rts2 medium, rts3).
            "paused": paused,
            "pause_reason": pause_reason if isinstance(pause_reason, str) else None,
            "pause_exempt": bool(paused and pause_exempt),
            # A yield (dialogue/chat/sense lane busy) is not a late round while
            # the chain is young; the schedule keeps the owed time and puts it
            # back once the chain outlives its bound, so `yield_expired` here
            # means the silence is real again (red-team rts4 medium).
            "yielded": bool(schedule.get("yielded")),
            "yield_reason": schedule.get("yield_reason"),
            "yield_seconds": _seconds(schedule.get("yield_seconds")),
            "yield_expired": bool(schedule.get("yield_expired")),
        }
        if overdue is not None and overdue > DAEMON_IDLE_SECONDS and not (paused and pause_exempt):
            problems.append(
                (
                    "cognition_overdue",
                    f"预定思考时间已过 {int(overdue)} 秒仍未完成（阈值 {int(DAEMON_IDLE_SECONDS)} 秒）",
                )
            )
    elif cog_age is not None and cog_age > MAX_COGNITION_AGE_S:
        problems.append(
            (
                "cognition_stall",
                f"最近一次模型响应已 {int(cog_age)} 秒前，超过阈值 {int(MAX_COGNITION_AGE_S)} 秒",
            )
        )

    vendor = vendor_integrity()
    report["vendor_integrity"] = vendor
    if vendor is not None and not vendor["match"]:
        problems.append(
            (
                "vendor_mismatch",
                f"vendor 文件数 {vendor['actual_file_count']} != 清单 {vendor['expected_file_count']}"
                "（模型调用可能被完整性校验拒绝；常见原因是 .DS_Store 等 OS 噪声文件）",
            )
        )

    distill = distill_status()
    report["distill"] = distill
    if distill is not None and not distill["ok"]:
        problems.append(
            (
                "distill_stalled",
                f"记忆蒸馏上次成功已 {distill['age_hours']} 小时前，超过阈值 {MAX_DISTILL_AGE_H} 小时"
                f"（积压 {distill['pending_entries']} 条）；记忆只进不出，查 daemon.log 的 memory_distillation_error",
            )
        )

    blocked = blocked_task_roots()
    report["blocked_task_roots"] = blocked
    for item in blocked:
        problems.append(
            (
                "model_task_blocked",
                f"任务模型根 {item['root'][:12]} 有 {item['unresolved']} 个结果未知的调用占位，"
                "该路由上所有模型任务都会被拒；用 scripts/resolve_attempts.py 核对并清掉",
            )
        )

    backup = backup_status()
    report["backup"] = backup
    if backup is None:
        problems.append(("backup_missing", "未发现任何备份记录（latest.json 不存在）"))
    else:
        if backup["age_hours"] > MAX_BACKUP_AGE_H:
            problems.append(
                (
                    "backup_stale",
                    f"最近一次备份已 {backup['age_hours']} 小时前，超过阈值 {MAX_BACKUP_AGE_H} 小时",
                )
            )
        if not backup["ok"]:
            problems.append(("backup_failed", "最近一次备份校验未通过（manifest.ok=false）"))

    if MIND_DB.exists():
        report["db_gb"] = round(MIND_DB.stat().st_size / 1e9, 2)
        wal = Path(str(MIND_DB) + "-wal")
        report["wal_mb"] = round(wal.stat().st_size / 1e6, 1) if wal.exists() else 0
        if report["db_gb"] > MAX_DB_GB:
            problems.append(("db_size", f"记忆库 {report['db_gb']}GB 超过阈值 {MAX_DB_GB}GB"))
        if report["wal_mb"] > MAX_WAL_MB:
            problems.append(
                ("wal_size", f"WAL {report['wal_mb']}MB 超过阈值 {MAX_WAL_MB}MB（可能有长读事务）")
            )

    try:
        free_gb = os.statvfs(HOME).f_bavail * os.statvfs(HOME).f_frsize / 1e9
        report["disk_free_gb"] = round(free_gb, 1)
        if free_gb < MIN_DISK_GB:
            problems.append(
                ("disk_free", f"磁盘剩余 {report['disk_free_gb']}GB 低于阈值 {MIN_DISK_GB}GB")
            )
    except OSError:
        report["disk_free_gb"] = None

    rss = process_rss()
    report["rss_mb"] = {k: round(v) for k, v in rss.items()}
    for name, value in rss.items():
        if value > MAX_RSS_MB:
            problems.append(
                ("rss_high", f"{name} 常驻内存 {round(value)}MB 超过阈值 {MAX_RSS_MB}MB")
            )

    return problems, report


def _dedup_key(codes: list[str]) -> str:
    return hashlib.sha256(",".join(sorted(codes)).encode()).hexdigest()[:16]


def _ensure_private_state_dir(path: Path) -> None:
    """(MINOR, independent review) ``mkdir(mode=0o700, exist_ok=True)`` only
    applies that mode when it actually creates the directory -- an existing
    directory left over with looser permissions (e.g. inherited 0750/0755
    from some earlier install step) stays loose forever. Tighten it to 0700,
    but only when it is already owned by the user running this process; a
    directory owned by someone else is a reason to refuse and raise, not to
    chmod out from under them.
    """
    info = path.stat()
    if info.st_uid != os.getuid():
        raise PermissionError(f"{path} is not owned by the current user; refusing to use it")
    if stat.S_IMODE(info.st_mode) != 0o700:
        os.chmod(path, 0o700)


def apply_dedup(state_dir: Path, codes: list[str]) -> bool:
    """True if this problem set should actually alert now (nanoMuse
    selfcheck.sh pattern: same problem posted at most once per
    ALERT_DEDUP_SECONDS; state kept as a small file, never the problem text
    itself, so no diagnostic detail -- let alone a credential -- ever lands
    in a world-readable dedup marker).
    """
    if not codes:
        return False
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    _ensure_private_state_dir(state_dir)
    marker = state_dir / "last-problem.json"
    key = _dedup_key(codes)
    now = time.time()
    try:
        previous = json.loads(marker.read_text())
    except (OSError, ValueError):
        previous = None
    if (
        isinstance(previous, dict)
        and previous.get("key") == key
        and now - float(previous.get("at", 0)) < ALERT_DEDUP_SECONDS
    ):
        return False
    temporary = marker.with_suffix(".tmp")
    temporary.write_text(json.dumps({"key": key, "at": now}))
    os.chmod(temporary, 0o600)
    os.replace(temporary, marker)
    return True


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--alert-state-dir",
        type=Path,
        default=None,
        help="同一问题每小时最多算一次新告警（写 report['alert']），不设则不去重",
    )
    args = parser.parse_args()
    problems, report = check()
    codes = [code for code, _ in problems]
    messages = [message for _, message in problems]
    report["problems"] = messages
    report["problem_codes"] = codes
    if args.alert_state_dir is not None:
        report["alert"] = apply_dedup(args.alert_state_dir, codes)
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        for key, value in report.items():
            if key not in ("problems", "problem_codes"):
                print(f"{key}: {value}")
        if messages:
            print("\n异常：")
            for item in messages:
                print(f"- {item}")
        else:
            print("\n正常")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
