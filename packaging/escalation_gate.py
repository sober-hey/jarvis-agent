"""Single escalation gate: internal / digest / immediate.

内部事情默认**不**逐条推送 Sir，收敛到日报摘要；只有 Sir 的三类（花钱 /
不可逆删除 / 方向大改）才即时触达。闸门是「谁能惊动 Sir」的唯一入口：

* ``immediate`` — Sir 三类，走现有 outreach 投递 + 时间线镜像（由调用方注入投递器）；
* ``internal``  — 内部来源（evolution / health_stall / feature_guard / eval_curator /
  spine 或内部任务），只写内部账 ``state/escalation/internal.jsonl``，进日报
  「内部事务（CEO 已处理）」段；不推送、不进时间线；
* ``digest``    — 其余，进日报「需要你知道」段，不即时推送。

不读网络、不调模型；只做判定 + 本地账本落盘。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Callable, Mapping

import channel_policy

IMMEDIATE = "immediate"
INTERNAL = "internal"
DIGEST = "digest"


def _root(root: Any) -> Path:
    if root is not None:
        return Path(root)
    base = os.environ.get("JARVIS_DATA_ROOT")
    return Path(base) if base else Path("/var/lib/jarvis/loop-data")


def account_dir(root: Any) -> Path:
    return _root(root) / "state" / "escalation"


def _append(root: Any, name: str, record: Mapping[str, Any]) -> str:
    """追加一行到 ``state/escalation/<name>.jsonl``（0600，不跟随符号链接）。"""
    base = account_dir(root)
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = base / f"{name}.jsonl"
    line = json.dumps(dict(record), ensure_ascii=False, sort_keys=True)
    fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, (line + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    return str(path)


def _load_task(root: Any, task_id: Any, ledger: Any) -> Any:
    if task_id is None:
        return None
    try:
        if ledger is None:
            import task_workers
            ledger = task_workers.open_ledger(root, readonly=True)
        return ledger.get(task_id)
    except Exception:  # noqa: BLE001 - 读不到就当没有任务，退回来源判定
        return None


def decide_verdict(*, source: Any, task_id: Any = None, category: Any = None,
                   root: Any = None, ledger: Any = None) -> str:
    """纯判定：immediate / internal / digest。"""
    if category in channel_policy.SIR_CATEGORIES:
        return IMMEDIATE
    if channel_policy.audience_of_intent(None, source) == "internal":
        return INTERNAL
    task = _load_task(root, task_id, ledger)
    if task is not None and channel_policy.audience_of_task(task) == "internal":
        return INTERNAL
    return DIGEST


def submit(kind: str, text: str, *, source: str, task_id: str | None = None,
           severity: str = "normal", category: str | None = None,
           root: Any = None, ledger: Any = None,
           deliver: Callable[[str], Any] | None = None) -> str:
    """唯一升级入口；返回判定 ``immediate`` / ``internal`` / ``digest``。

    ``deliver`` 已废弃：本函数只判定不投递，投递由 presenter 承载（P3 唯一 Sir 出口收口）。
    其它两档绝不推送。
    """
    root = _root(root)
    verdict = decide_verdict(source=source, task_id=task_id, category=category,
                             root=root, ledger=ledger)
    record = {
        "at": time.time(),
        "kind": str(kind or "")[:120],
        "source": str(source or "")[:120],
        "task_id": task_id,
        "severity": severity,
        "category": category,
        "verdict": verdict,
        "text": str(text or "")[:500],
    }
    if verdict == IMMEDIATE:
        # P3：本模块只判定不投递；immediate 的实际投递由 presenter.notify_sir 承载。
        # deliver 参数仅为向后兼容保留，这里绝不调用它（否则又会绕过呈现层）。
        record["emitted"] = "recorded"
        _append(root, "immediate", record)
    elif verdict == INTERNAL:
        _append(root, "internal", record)
    else:
        _append(root, "digest", record)
    return verdict


def read_today(root: Any, name: str, *, now: float | None = None) -> list[dict]:
    """读回某账本当天（本地日期）的记录，供日报聚合；文件不存在返回空表。"""
    moment = time.time() if now is None else float(now)
    day = time.strftime("%Y-%m-%d", time.localtime(moment))
    path = account_dir(root) / f"{name}.jsonl"
    out: list[dict] = []
    try:
        with open(path, "r", encoding="utf-8") as stream:
            for line in stream:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                if time.strftime("%Y-%m-%d", time.localtime(float(record.get("at") or 0))) == day:
                    out.append(record)
    except OSError:
        return []
    return out


def self_evaluate() -> dict[str, object]:
    return {
        "module": "escalation_gate",
        "domain": "channel isolation",
        "current_version": "1.0",
        "known_limitations": [
            "immediate 的实际投递由 presenter 承载；本模块只判定不投递，绝不直连网络",
            "internal/digest 只写本地账本，聚合进日报由 reminder_engine 完成",
        ],
    }
