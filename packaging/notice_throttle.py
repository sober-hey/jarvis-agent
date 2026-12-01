"""暂停通知的节流：同一个原因在窗口内只发一封，不再一崩一堆邮件。

背景（今天实测）
----------------
`task_workers.notify_paused_tasks()` 对**每个** `waiting_sir` 任务各发一封确认邮件。
5 个任务同时被红队拒 ⇒ Sir 一屏收到 5 封「请放行/重做/取消」。真正该被通知的是
**"这一类事出了问题"**，不是"第 5 个任务也失败了"。

做法
----
按「原因码」聚合，而不是按任务：同一原因在窗口（默认 6 小时）内只发一封，
其余任务只记在状态里（``suppressed`` 计数），窗口过后重新放行。

为什么按原因而不是按 fingerprint(堆栈)
------------------------------------
邮件正文里已经带任务号与原因码；对 Sir 有意义的粒度是「审查拒收」/「工人崩溃耗尽」
这种**类**。堆栈级 fingerprint 会把同类问题拆成多条，反而更吵。

为什么是节流而不是丢弃
----------------------
通知本身是必要的（他要知道有事发生）。这里只压**频率**，不压事实：
状态文件里留着 ``suppressed`` 计数，下一次放行时能看出"这 6 小时里还有 3 个同类"。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

DEFAULT_WINDOW_SECONDS = 6 * 3600.0
STATE_NAME = "notice-throttle.json"


def state_path(root: Path | str) -> Path:
    base = Path(root)
    return base / STATE_NAME


def _load(path: Path) -> dict:
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _save(path: Path, state: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        # 状态写不进去也不能拦着发信（宁可多一封，不可漏一封）
        pass


def peek(
    root: Path | str,
    reason: str,
    *,
    now: float | None = None,
    window: float = DEFAULT_WINDOW_SECONDS,
    record_suppression: bool = True,
) -> bool:
    """这个原因现在能不能发信？**只判定，不记发送时间**。

    发送要经过「预约 → 落盘 → 提交」三步，任何一步失败都不算通知到了 Sir。
    旧接口 ``allow()`` 在判定时就写 ``last_sent``，于是写盘失败后整个窗口内都
    不再重试 —— 通知永远到不了。所以调用方必须用 ``peek()`` 判定、
    ``mark_sent()`` 在真的写出去之后再记账。
    """
    clock = time.time() if now is None else float(now)
    key = str(reason or "unknown")
    path = state_path(root)
    state = _load(path)
    entry = state.get(key)
    if not isinstance(entry, dict):
        return True
    try:
        last = float(entry.get("last_sent") or 0.0)
    except (TypeError, ValueError):
        last = 0.0
    if last and clock - last < window:
        if record_suppression:
            try:
                entry["suppressed"] = int(entry.get("suppressed") or 0) + 1
            except (TypeError, ValueError):
                entry["suppressed"] = 1
            state[key] = entry
            _save(path, state)
        return False
    return True


def mark_sent(root: Path | str, reason: str, *, now: float | None = None) -> None:
    """通知真的发出去之后才调：窗口从这一刻开始算，并带走被压掉的计数。"""
    clock = time.time() if now is None else float(now)
    key = str(reason or "unknown")
    path = state_path(root)
    state = _load(path)
    entry = state.get(key) if isinstance(state.get(key), dict) else {}
    try:
        carried = int(entry.get("suppressed") or 0)
    except (TypeError, ValueError):
        carried = 0
    state[key] = {"last_sent": clock, "suppressed": 0, "carried_from_previous": carried}
    _save(path, state)


def allow(
    root: Path | str,
    reason: str,
    *,
    now: float | None = None,
    window: float = DEFAULT_WINDOW_SECONDS,
    record_suppression: bool = True,
) -> bool:
    """旧接口：判定 + 立刻记账。只有「判定与发送是同一个原子动作」的调用方才能用；
    通知这类三步写入必须用 ``peek()`` + ``mark_sent()``。"""
    ok = peek(root, reason, now=now, window=window, record_suppression=record_suppression)
    if ok:
        mark_sent(root, reason, now=now)
    return ok


def summary(root: Path | str) -> dict[str, dict]:
    """当前节流状态（给运维/审计看，不含任何用户原文）。"""
    return _load(state_path(root))
