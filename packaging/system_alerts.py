"""Durable, bounded system-alert log behind ``GET /v1/system-alerts``.

Sir 2026-11-18 令：模型失败、网关失联、额度/密钥异常这类告警以前只能经服务端
Bark 推到手机**通知栏**，那是权宜通道。真正的落点是 iPhone 客户端**内部**的告警台：
Bark 只负责「叫一声」，客户端才是告警台。

本模块就是那条链路的服务端落点：任何 Bark 推送方（当前是 ``model_alerts`` 的
模型反复失败）在决定「要告诉 Sir」时，除了 ``spend_notify.send_text`` 之外，也往
这里落一条结构化告警。网关 ``watch_gateway`` 的 ``GET /v1/system-alerts`` 直接读
本文件，把同一批告警按增量下发给客户端——即使 Bark 那次没送达，客户端照样看得到。

存储：``<data_root>/system-alerts.jsonl``，一行一条，追加式、容量有上限（新的保留）。
跨进程（daemon / company_runner / task_workers 写，watch_gateway 读）共享同一
data_root，故用 ``fcntl.flock`` 串行化读改写，``os.replace`` 原子落盘。

字段与客户端 ``SystemAlert`` 契约一致：
  id(字符串稳定去重) / level / source / message / created_at(Unix 秒 Double) / acknowledged

本模块是纯本地存储，不联网、不调用模型、不读 SQLite；任何异常都不应影响调用链，
所有写入口都吞异常（推送方绝不能被告警存储拖垮）。
"""
from __future__ import annotations

import fcntl
import json
import math
import os
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

# 服务端保留的告警上限；客户端本地容量与它一致（SystemAlertsLedger.maxAlerts = 200）。
# 客户端离线期间积压超过这个数，滚出窗口的旧告警服务端已删，客户端回来时收到 cursor_reset。
MAX_ALERTS = 200

# message 落库截断，避免一条巨型失败详情撑爆文件。
_MAX_MESSAGE = 2000

_LEVELS = {"info", "warning", "critical"}


def _path(root: Any) -> Path:
    return Path(root) / "system-alerts.jsonl"


def _norm_level(level: Any) -> str:
    text = str(level or "").strip().lower()
    if text in _LEVELS:
        return text
    # 别名对齐客户端：未知等级一律按 warning，宁可多显示一条也不吞掉高等级故障。
    if text in ("error", "fatal", "high", "severity", "critical"):
        return "critical"
    return "warning"


def _new_id(now: float) -> str:
    # 时间戳(ms) + 随机后缀：跨进程唯一，客户端按 id 去重，重复投递只刷新不重复计数。
    return f"sa-{int(now * 1000)}-{os.urandom(4).hex()}"


@contextmanager
def _locked(path: Path) -> Generator[None, None, None]:
    """串行化同一 data_root 下的多进程读改写（写频率低，flock 足够）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _read(path: Path) -> list[dict[str, Any]]:
    """读全部告警行，坏行整条丢弃，绝不因一条脏数据让整页失败。"""
    rows: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return rows
    except Exception:
        return rows
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except Exception:
            continue
        if isinstance(item, dict) and item.get("id") and item.get("message") is not None:
            rows.append(item)
    return rows


def _write(path: Path, rows: list[dict[str, Any]]) -> None:
    rows = rows[-MAX_ALERTS:]
    payload = "".join(
        json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows
    )
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(payload)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def record(
    root: Any,
    *,
    level: str = "warning",
    source: str = "system",
    message: str = "",
    alert_id: str | None = None,
    created_at: float | None = None,
    acknowledged: bool = False,
    now: float | None = None,
) -> dict[str, Any] | None:
    """追加一条告警，返回落库的记录；任何存储异常都返回 None 而不抛出。

    幂等：传了 ``alert_id`` 且已存在时直接返回既有记录（不追加重复行）。
    """
    try:
        now = time.time() if now is None else float(now)
        if not math.isfinite(now):
            now = time.time()
        created = float(created_at) if created_at is not None else now
        # 非有限时间会被 json.dumps 写成 Infinity/NaN，严格读会判整本账坏。
        if not math.isfinite(created):
            created = now
        rec: dict[str, Any] = {
            "id": str(alert_id) if alert_id else _new_id(now),
            "level": _norm_level(level),
            "source": str(source or "system")[:80],
            "message": str(message or "")[:_MAX_MESSAGE],
            "created_at": created,
            "acknowledged": bool(acknowledged),
        }
        path = _path(root)
        with _locked(path):
            # 追加前按与 page() 相同的字节切行读：_read() 的 splitlines 会把含
            # U+2028 等字符的合法行切坏丢掉，再整表重写就永久删了这条。
            try:
                rows = _read_strict(path)
            except SystemAlertsUnavailable:
                rows = _salvage(path)
            if alert_id is not None:
                for existing in rows:
                    if existing.get("id") == rec["id"]:
                        return existing
            rows.append(rec)
            _write(path, rows)
        return rec
    except Exception:  # noqa: BLE001 - 告警存储绝不能拖垮推送方调用链
        return None


def recent(root: Any, *, since: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
    """按时间升序（旧→新）返回至多 ``limit`` 条。

    ``since`` 传上一次返回的 **最后一条 id**（即最新一条），返回其之后的增量。
    升序是刻意的：客户端把返回数组的 ``last`` 当增量游标，最后一条必须是最新的。
    """
    try:
        limit = max(1, int(limit))
    except Exception:
        limit = 30
    rows = _read(_path(root))
    if since:
        idx = next((i for i, row in enumerate(rows) if row.get("id") == since), None)
        if idx is not None:
            rows = rows[idx + 1:]
    return rows[-limit:]


class SystemAlertsUnavailable(Exception):
    """账本存在但读不出可信内容；网关据此回 503，绝不当成「已读完」的空页。"""


def _reject_constant(token: str) -> Any:
    raise ValueError(f"non-finite number {token}")


def _strict_row(raw: bytes) -> dict[str, Any]:
    item = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
    if not isinstance(item, dict):
        raise ValueError("row is not an object")
    alert_id = item.get("id")
    if not isinstance(alert_id, str) or not alert_id:
        raise ValueError("row id must be a non-empty string")
    if not isinstance(item.get("message"), str):
        raise ValueError("row message must be a string")
    for key in ("level", "source"):
        if key in item and not isinstance(item[key], str):
            raise ValueError(f"row {key} must be a string")
    if "created_at" in item:
        created = item["created_at"]
        if isinstance(created, bool) or not isinstance(created, (int, float)) \
                or not math.isfinite(created):
            raise ValueError("row created_at must be a finite number")
    if "acknowledged" in item and not isinstance(item["acknowledged"], bool):
        raise ValueError("row acknowledged must be a boolean")
    return item


def _read_strict(path: Path) -> list[dict[str, Any]]:
    """一次打开读完整个快照；任何坏行、坏编码、重复 id 都整体失败，不跳过。

    ``_write`` 用 ``os.replace`` 原子替换，所以单次打开读到的必然是某一完整版本。
    只有「打开时文件不存在」算空账本。按字节切 LF（兼容 CRLF），不用
    ``str.splitlines()``——后者会把 U+2028 等字符也当换行，切坏合法行。
    """
    try:
        with open(path, "rb") as handle:
            data = handle.read()
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise SystemAlertsUnavailable("ledger unreadable") from exc
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    lines = data.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    try:
        for raw in lines:
            if raw.endswith(b"\r"):
                raw = raw[:-1]
            row = _strict_row(raw)
            if row["id"] in seen:
                raise ValueError("duplicate row id")
            seen.add(row["id"])
            rows.append(row)
    except (UnicodeError, ValueError) as exc:
        raise SystemAlertsUnavailable("ledger corrupt") from exc
    return rows


def _salvage(path: Path) -> list[dict[str, Any]]:
    """账本已坏时，写入前只保留能通过严格校验的行（同 id 留第一条）。

    与 ``_read_strict`` 一样按字节切 LF，逐行严格校验，只丢真正读不出的行；
    不能经 ``_read()``——它的 ``splitlines`` 会把含 U+2028 的合法行切碎丢掉。
    重写之后账本恢复成严格读能读的样子，网关的 503 随下一次落账自愈。
    """
    try:
        with open(path, "rb") as handle:
            data = handle.read()
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in data.split(b"\n"):
        if raw.endswith(b"\r"):
            raw = raw[:-1]
        if not raw:
            continue
        try:
            row = _strict_row(raw)
        except (UnicodeError, ValueError):
            continue
        if row["id"] not in seen:
            seen.add(row["id"])
            rows.append(row)
    return rows

def page(root: Any, *, since: str | None = None, limit: int = 30) -> dict[str, Any]:
    """按追加顺序分页，供 ``GET /v1/system-alerts`` 续读，不改 ``recent()`` 旧语义。

    - 无 ``since``（或空串）：从保留窗口最早一条开始。
    - ``since`` 命中：从它之后开始。
    - ``since`` 非空但不在窗口里：从最早一条开始，``cursor_reset=True``（账本为空也一样）。
    游标是服务端 id 的原样字节，不 strip、不改大小写、不当数字比较。返回四个字段恒在：
    非空页 ``next_cursor`` 是本页最后一条 id；空页为 ``None`` 且 ``has_more=False``。
    读不出可信账本时抛 ``SystemAlertsUnavailable``。
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise ValueError("limit must be an integer in 1..100")
    if since is not None and not isinstance(since, str):
        raise ValueError("since must be a string")
    rows = _read_strict(_path(root))
    start, reset = 0, False
    if since:
        idx = next((i for i, row in enumerate(rows) if row["id"] == since), None)
        if idx is None:
            reset = True
        else:
            start = idx + 1
    chunk = rows[start:start + limit]
    return {
        "alerts": chunk,
        "next_cursor": chunk[-1]["id"] if chunk else None,
        "has_more": start + len(chunk) < len(rows),
        "cursor_reset": reset,
    }


def self_evaluate() -> dict[str, Any]:
    """离线自检：只报契约与边界，不读生产文件、不联网。"""
    return {
        "module": "system_alerts",
        "storage": "<data_root>/system-alerts.jsonl",
        "append_only": True,
        "max_alerts": MAX_ALERTS,
        "order": "ascending (oldest first)",
        "fields": ("id", "level", "source", "message", "created_at", "acknowledged"),
        "writes": "record()",
        "reads": "recent(), page()",
        "reads_from": (),
    }
