"""呈现层：唯一对 Sir 说话的出口门面（P3）。

内部模块一律不许直接调 outreach / Sir 时间线 / Sir 邮件；要惊动 Sir 一律经本模块：

* ``notify_sir``  —— 单个事件。内部先交 ``escalation_gate.decide_verdict`` 判级：
  只有 ``immediate``（Sir 三类：spend / irreversible_delete / direction_change）
  才调 ``outreach.enqueue_intent`` 并镜像 Sir 时间线；``digest`` / ``internal`` 写
  内部总线 + 日报账，不即时推送。
* ``digest_sections`` —— 给 19:00 日报用的两段「内部事务（CEO 已处理）」「需要你知道」，
  条数上限 ``PRESENTER_DIGEST_MAX``。
* ``deliver_digest`` —— reminder_engine 合成的日报唯一合法投递口（Sir 单渠道）。
* ``consume`` —— 周期：读总线 ``recipient='presenter'`` 与 ``kind='escalation'``，
  逐条交 ``notify_sir``；写入的 ``digest/internal`` 是 ``kind='note'``、``recipient=''``，
  不会被自己再次消费（防自循环）。

import 无副作用：顶层不建库、不起线程、不联网。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import threading
from contextlib import contextmanager
from pathlib import Path

MODULE = "presenter"
VERSION = "1.0"

PRESENTER_DIGEST_MAX = int(os.environ.get("PRESENTER_DIGEST_MAX", "5"))

#: 跨进程互斥锁的线程内重入深度（同一线程重复进锁不再 flock，避免自锁死）。
_LOCK_STATE = threading.local()


@contextmanager
def _state_lock(root):
    """``state/escalation/.dedupe.lock`` 上的跨进程互斥锁（fcntl.flock，线程内可重入）。

    presenter 的“读-判-写”去重与 consume 的游标推进都用它包住：两个进程同时跑也不会
    重复投递。同一线程再次进入只增加重入计数（不二次 flock）；不同线程/不同进程用各自
    的 fd，flock 按 open file description 互斥，天然串行。锁文件不存在就建（0600）。
    """
    import fcntl

    depth = getattr(_LOCK_STATE, "depth", 0)
    if depth:
        _LOCK_STATE.depth = depth + 1
        try:
            yield
        finally:
            _LOCK_STATE.depth -= 1
        return
    import escalation_gate
    lock_path = escalation_gate.account_dir(root) / ".dedupe.lock"
    lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        _LOCK_STATE.depth = 1
        try:
            yield
        finally:
            _LOCK_STATE.depth = 0
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


def _root(root) -> Path:
    if root is not None:
        return Path(root)
    return Path(os.environ.get("JARVIS_DATA_ROOT") or ".")


def _intent_id(source: str, kind: str, task_id: str | None, text: str) -> str:
    raw = f"{source}|{kind}|{task_id or ''}|{text[:64]}|{int(time.time())}"
    return "presenter:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _shanghai_day(ts: float) -> str:
    """自然日口径（Asia/Shanghai，§5.3）：把 epoch 秒折成 ``YYYY-MM-DD``。"""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.fromtimestamp(float(ts), ZoneInfo("Asia/Shanghai")).date().isoformat()


def _dedupe_seen(root, verdict: str, dedupe_key: str, day: str) -> bool:
    """同 dedupe_key + 同自然日是否已记过一条 digest/internal。

    持久化落在 presenter 现有存储：escalation_gate 的 ``state/escalation/<verdict>.jsonl``
    （不新建 db 文件）。记录里带 ``dedupe_key`` / ``dedupe_day`` 即视为已记。
    """
    import escalation_gate
    path = escalation_gate.account_dir(root) / f"{verdict}.jsonl"
    try:
        with open(path, "r", encoding="utf-8") as stream:
            for line in stream:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict) \
                        and rec.get("dedupe_key") == dedupe_key \
                        and rec.get("dedupe_day") == day:
                    return True
    except OSError:
        return False
    return False


def _deliver_immediate(root, *, kind, text, source, category, severity, task_id, record) -> None:
    """只有 Sir 三类才走到这里：outreach.enqueue_intent + 镜像 Sir 时间线。"""
    root = _root(root)
    urgency = {"critical": "emergency", "high": "high", "normal": "normal"}.get(severity, "normal")
    intent_id = _intent_id(source, kind, task_id, str(text or ""))
    reason = str(text or kind or "")[:500].replace("\n", " ").replace("\r", " ")
    intent = {
        "id": intent_id,
        "reason": reason or "escalation",
        "urgency": urgency,
        "needs_response": True,
        "evidence": [f"presenter:{source}:{kind}"][:8],
        "kind": str(kind)[:120],
    }
    if category:
        intent["category"] = category
    try:
        import outreach as _outreach_mod
        _outreach_mod.Outreach(root).enqueue_intent(intent)
    except Exception:  # noqa: BLE001 - 投递异常不能反噬内部调用方
        pass
    # 镜像 Sir 时间线（唯一时间线写口仍由 task_workers.append_timeline 承载）
    try:
        import task_workers
        task_workers.append_timeline(root, task_id or None, str(text or ""),
                                     key="presenter:" + intent_id, source_channel="web")
    except Exception:  # noqa: BLE001
        pass
    try:
        import escalation_gate
        escalation_gate._append(root, "immediate",
                                {**record, "emitted": "delivered", "intent_id": intent_id})
    except Exception:  # noqa: BLE001
        pass


def _record_and_bus(root, *, verdict, kind, text, source, category, severity, task_id, record) -> None:
    """digest / internal：写日报账（escalation_gate jsonl）+ 总线（kind='note' 广播）。"""
    root = _root(root)
    try:
        import escalation_gate
        escalation_gate._append(root, verdict, record)  # verdict ∈ {'internal','digest'}
    except Exception:  # noqa: BLE001
        pass
    try:
        import internal_bus
        internal_bus.publish(
            root, topic="internal.escalation", sender=str(source or "internal")[:120],
            kind="note",
            body={"text": str(text or ""), "verdict": verdict, "kind": str(kind),
                  "category": category, "task_id": task_id},
            recipient="", task_id=str(task_id or ""), severity=severity,
            category=str(category or ""),
        )
    except Exception:  # noqa: BLE001 - 总线故障不影响内部调用方
        pass


def notify_sir(root, *, kind: str, text: str, source: str, category: str | None = None,
               severity: str = "normal", task_id: str | None = None,
               dedupe_key: str | None = None, now: float | None = None) -> str:
    """唯一 Sir 出口门面。内部先判级；只有 immediate 才真正推送 Sir。

    ``dedupe_key``（默认 ``None`` = 不去重，向后兼容）：同一 ``dedupe_key`` 在同一自然日
    （Asia/Shanghai）只记一次 digest/总线；``immediate``（Sir 三类）永不去重。
    """
    import escalation_gate
    root = _root(root)
    verdict = escalation_gate.decide_verdict(
        source=source, task_id=task_id, category=category, root=root)
    ts = time.time() if now is None else float(now)
    record = {
        "at": ts, "kind": str(kind or "")[:120], "source": str(source or "")[:120],
        "task_id": task_id, "category": category, "severity": severity,
        "text": str(text or "")[:500], "verdict": verdict,
    }
    if verdict == escalation_gate.IMMEDIATE:
        _deliver_immediate(root, kind=kind, text=text, source=source, category=category,
                           severity=severity, task_id=task_id, record=record)
        return verdict
    if dedupe_key is not None:
        day = _shanghai_day(ts)
        record["dedupe_key"] = dedupe_key
        record["dedupe_day"] = day
        # 读-判-写用文件锁包住：两个进程同时进来也不会都判“没见过”而各记一条。
        with _state_lock(root):
            if _dedupe_seen(root, verdict, dedupe_key, day):
                return verdict
            _record_and_bus(root, verdict=verdict, kind=kind, text=text, source=source,
                            category=category, severity=severity, task_id=task_id, record=record)
        return verdict
    _record_and_bus(root, verdict=verdict, kind=kind, text=text, source=source,
                    category=category, severity=severity, task_id=task_id, record=record)
    return verdict


def digest_sections(root, day: str) -> dict:
    """给日报的「内部事务（CEO 已处理）」「需要你知道」两段，条数上限 PRESENTER_DIGEST_MAX。"""
    import escalation_gate
    root = _root(root)
    try:
        ts = time.mktime(time.strptime(day, "%Y-%m-%d"))
    except (ValueError, TypeError):
        ts = time.time()

    def _line(item: dict) -> str:
        return str(item.get("text") or item.get("reason") or item.get("kind") or "")[:60]

    internal_all = escalation_gate.read_today(root, "internal", now=ts)
    digest_all = escalation_gate.read_today(root, "digest", now=ts)
    return {
        "internal": [_line(it) for it in internal_all][:PRESENTER_DIGEST_MAX],
        "digest": [_line(it) for it in digest_all][:PRESENTER_DIGEST_MAX],
        "internal_total": len(internal_all),
        "digest_total": len(digest_all),
    }


def deliver_digest(root, *, text: str, day: str, now: float | None = None) -> str | None:
    """reminder_engine 合成的 19:00 日报唯一合法投递口（Sir 单渠道，走 outreach.enqueue）。"""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    root = _root(root)
    # 日界口径与 reminder_engine 一致：Asia/Shanghai（总则 §5.3），且必须 tz-aware
    # （outreach._now 拒绝 naive datetime）。
    cst = ZoneInfo("Asia/Shanghai")
    moment = datetime.now(cst) if now is None else datetime.fromtimestamp(float(now), cst)
    try:
        import outreach as _outreach_mod
        return _outreach_mod.Outreach(root).enqueue(
            text, reason="daily_digest", urgency="normal",
            dedupe_key=f"digest:{day}", channel="auto", now=moment)
    except Exception:  # noqa: BLE001
        return None


def consume(root) -> int:
    """周期：读总线 recipient='presenter' 与 kind='escalation'，逐条交 notify_sir。

    整个“读游标→逐条投递→推进游标”用 ``state/escalation/.dedupe.lock`` 的跨进程文件锁
    包住：两个进程并发 consume 时被串行化，后者读到已推进的游标、不会重复投递同一条。
    """
    import internal_bus
    root = _root(root)
    with _state_lock(root):
        try:
            by_recipient = internal_bus.read(root, consumer="presenter", recipient="presenter")
            by_kind = internal_bus.read(root, consumer="presenter", kinds=("escalation",))
        except Exception:  # noqa: BLE001 - 总线读失败吞掉，下一轮再来
            return 0
        merged: dict[int, dict] = {m["rowid"]: m for m in by_recipient}
        for m in by_kind:
            merged.setdefault(m["rowid"], m)
        if not merged:
            return 0
        last = 0
        handled = 0
        for rowid in sorted(merged):
            m = merged[rowid]
            body = m.get("body") or {}
            text = body.get("text") if isinstance(body, dict) else str(body)
            try:
                notify_sir(root, kind=str(m.get("topic") or "internal"),
                           text=str(text or ""), source=str(m.get("sender") or "internal"),
                           category=(m.get("category") or None),
                           severity=(m.get("severity") or "normal"),
                           task_id=(m.get("task_id") or None))
            except Exception:  # noqa: BLE001 - 单条失败不影响其余，也不挡游标推进
                pass
            last = rowid
            handled += 1
        if last:
            try:
                internal_bus.ack(root, "presenter", last)
            except Exception:  # noqa: BLE001
                pass
        return handled


def self_evaluate() -> dict[str, object]:
    return {
        "module": MODULE,
        "domain": "presentation / Sir exit gate",
        "current_version": VERSION,
        "digest_max": PRESENTER_DIGEST_MAX,
        "known_limitations": [
            "唯一 Sir 出口门面；内部来源绝不调 outreach",
            "immediate 才投递，digest/internal 只写总线与日报账",
        ],
    }
