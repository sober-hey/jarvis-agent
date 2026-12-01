"""固定时段的念头闸（Sir 2026-11-27：每天 12:00 和 24:00 想，其余时间不自己想）。

与 ``think_schedule`` 的分工：
* ``think_schedule`` 让模型自己决定下一次隔多久（10 分钟~12 小时），默认 off；
* 本模块是**硬时点**：只在 ``JARVIS_THINK_WINDOWS`` 列出的本地时刻（Asia/Shanghai）
  放行一轮自省。没设这个变量 = 完全不介入，沿用原节奏。

一个时点只跑一轮：跑完把「已跑过的时点」写进 ``<root>/state/think_windows.json``，
重启不会把同一时点再跑一遍；启动时如果正好落在某个时点后 15 分钟内且该时点还没
跑过，会补跑一次（daemon 崩溃/发布重启不至于整天没念头）。
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path

ENV = "JARVIS_THINK_WINDOWS"
STATE_RELATIVE = "state/think_windows.json"
START_GRACE_S = 900.0


def _tz():  # 与 jarvis_daemon.CST 同一个时区，不在导入期耦合 daemon
    from jarvis_daemon import CST

    return CST


def parse(value: str) -> tuple[tuple[int, int], ...]:
    """``"12:00,00:00"`` -> 排序去重后的 ((0,0),(12,0))；非法输入抛 ValueError。"""
    slots: set[tuple[int, int]] = set()
    for item in str(value or "").split(","):
        text = item.strip()
        if not text:
            continue
        hour_text, sep, minute_text = text.partition(":")
        if not sep:
            raise ValueError(f"bad think window {text!r}")
        hour, minute = int(hour_text), int(minute_text)
        if hour == 24 and minute == 0:
            hour = 0  # 「24:00」与「00:00」是同一时刻，Sir 习惯说 24 点
        if not 0 <= hour <= 23 or not 0 <= minute <= 59:
            raise ValueError(f"think window out of range {text!r}")
        slots.add((hour, minute))
    return tuple(sorted(slots))


class ThinkWindows:
    """把「下一次念头」钉到本地时刻表上；不设变量时 ``enabled`` 为假。"""

    def __init__(self, root: Path | str, environ=None) -> None:
        env = os.environ if environ is None else environ
        raw = str(env.get(ENV, "") or "").strip()
        self.slots = parse(raw) if raw else ()
        self.root = Path(root).expanduser()
        self.state_path = self.root / STATE_RELATIVE
        self.tz = _tz()

    @property
    def enabled(self) -> bool:
        return bool(self.slots)

    # ---------------------------------------------------------------- 时点计算
    def _at(self, day, hour: int, minute: int) -> float:
        return datetime(day.year, day.month, day.day, hour, minute, tzinfo=self.tz).timestamp()

    def next_after(self, now: float) -> float:
        """严格晚于 ``now`` 的下一个时点（跨天顺延）。"""
        local = datetime.fromtimestamp(now, self.tz)
        for day_offset in (0, 1, 2):
            day = local.date() + timedelta(days=day_offset)
            for hour, minute in self.slots:
                stamp = self._at(day, hour, minute)
                if stamp > now + 1e-6:
                    return stamp
        raise ValueError("no think window ahead")  # 不可达：时点表非空且只看两天

    def previous_before(self, now: float) -> float | None:
        local = datetime.fromtimestamp(now, self.tz)
        for day_offset in (0, 1):
            day = local.date() - timedelta(days=day_offset)
            stamps = sorted(
                (self._at(day, hour, minute) for hour, minute in self.slots), reverse=True
            )
            for stamp in stamps:
                if stamp <= now:
                    return stamp
        return None

    # ---------------------------------------------------------------- 记账
    def _fired(self) -> float | None:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            return float(data["last_slot"])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _mark(self, slot: float) -> None:
        try:
            self.state_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            payload = json.dumps({"last_slot": slot}, ensure_ascii=False)
            tmp = self.state_path.with_name(self.state_path.name + ".tmp")
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, self.state_path)
        except OSError:
            pass  # 记账失败只会多跑一轮，不能反过来挡住念头

    # ---------------------------------------------------------------- 调度
    def startup_due(self, now: float) -> float:
        """进程刚起：落在时点后 15 分钟内且没跑过 → 现在补；否则等下一个时点。"""
        previous = self.previous_before(now)
        if previous is not None and now - previous <= START_GRACE_S and self._fired() != previous:
            return now
        return self.next_after(now)

    def after_round(self, now: float) -> float:
        """一轮跑完：把刚过去的时点记掉，等下一个。"""
        previous = self.previous_before(now)
        if previous is not None:
            self._mark(previous)
        return self.next_after(now)
