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
import os
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

# 服务端保留的告警上限（客户端只留最近 50 条，这里多留一些供增量回补）。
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
        created = float(created_at) if created_at is not None else now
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
            rows = _read(path)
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


def _read_strict(path: Path) -> list[dict[str, Any]]:
    """严格读：文件缺失→空（合法的空账本）；真正的读失败（权限、I/O、坏编码）→抛出。

    与 ``_read`` 的唯一区别是错误语义。``recent`` 为了让旧调用方永远拿到列表而
    吞掉一切异常；分页接口必须能把「读失败」和「空账本」分开——否则磁盘坏了、
    文件没权限，客户端都会收到一个该被当成「一切正常、暂无告警」的成功空页，
    把真正的存储故障彻底藏起来。坏行仍逐条丢弃，不让一条脏数据整页失败。
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    # 其余 OSError（权限、I/O、目录等）与解码错误一律向上抛，由调用方转成错误响应。
    rows: list[dict[str, Any]] = []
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


def page(
    root: Any, *, since: str | None = None, limit: int = 30
) -> tuple[list[dict[str, Any]], str | None]:
    """服务端分页读：返回 ``(rows, next_cursor)``，升序（旧→新）。

    与 ``recent`` 的关键差异是分页语义与错误语义：

    * 无 ``since``（首屏 / 刷新）：返回最近 ``limit`` 条，``next_cursor`` 为 None。
    * 有 ``since``：从 ``since`` 之后按升序取**最早**的 ``limit`` 条；若后面还有更多，
      ``next_cursor`` 为本页最后一条 id，调用方带上它继续翻页直到追平（``next_cursor``
      为 None）。这样积压超过一页时不会像 ``recent`` 那样只回「最新一页」、把中间那段
      静默丢掉——那正是旧增量读法的丢数据缺口。
    * ``since`` 不在账本里（被容量截断或换过文件）：退回首屏语义，回最近 ``limit`` 条。
    * 账本缺失→``([], None)``（合法空页）；真正的读失败向上抛出，交给网关转成错误
      响应，绝不冒充成功空页。
    """
    try:
        limit = max(1, int(limit))
    except Exception:
        limit = 30
    rows = _read_strict(_path(root))
    if since:
        idx = next((i for i, row in enumerate(rows) if row.get("id") == since), None)
        if idx is not None:
            delta = rows[idx + 1:]
            window = delta[:limit]
            next_cursor = (
                str(window[-1].get("id")) if len(delta) > limit and window else None
            )
            return window, next_cursor
        # since 未知：退回首屏语义。
    window = rows[-limit:]
    return window, None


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
        "reads": "recent()",
        "reads_paged": "page()",
        "reads_from": (),
    }
