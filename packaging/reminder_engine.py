"""Reminder engine: daily pool, tiering, dedup and 19:00 digest trigger (P5 F5.3).

Pure helpers (build_pool/tier_of/merge_by_session/is_urgent/collect) have no side
effects beyond the ``reminders`` projection dedup; ``tick`` is mode-gated. Urgency
is decided by rules only -- the model can never single-handedly upgrade an item to
emergency. Urgent dispatch and digest delivery live in later steps.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping
from zoneinfo import ZoneInfo

from item_ledger import ItemLedger
from ledger_base import Change

MODULE = "reminder_engine"
VERSION = "1.0"

CST = ZoneInfo("Asia/Shanghai")

# Sir 2026-11-22 定 19:00，Asia/Shanghai
DAILY_DIGEST_AT = "19:00"

# 待确认参数 URGENT_WINDOW，见方案附录 A（建议初值：截止前 24 小时，裁决 D-P5-3）
URGENT_WINDOW = 24 * 3600
# 待确认参数 ESCALATE_AFTER，见方案附录 A（建议初值 30 分钟）
ESCALATE_AFTER = 30 * 60
# 待确认参数 URGENT_LATENCY_MAX，见方案附录 A（建议初值 1 分钟）
URGENT_LATENCY_MAX = 60
# attrs.severity 达此值判紧急（规则阈值，模型不得单独升级）
URGENT_SEVERITY = 4

QUIET_END_MINUTE = 7 * 60 + 30  # keep in sync with outreach.QUIET_END_MINUTE


def _reminder_mode() -> str:
    """当前 ``JARVIS_REMINDER_MODE``（读不到按 off 处理，不误发）。"""
    try:
        import mode_flags

        return mode_flags.mode("JARVIS_REMINDER_MODE")
    except Exception:  # noqa: BLE001
        return "off"


def _send_allowed(root: Path | str | None, would_do: Mapping[str, Any] | None = None) -> bool:
    """统一“会不会真发信”判定：只有 on 才真发；shadow 只写影子记录、不发；off 静默。

    修复「shadow 也会给 Sir 发消息」的副作用：灰度观察不应打扰 Sir。
    """
    mode = _reminder_mode()
    if mode == "on":
        return True
    if mode == "shadow":
        try:
            import mode_flags

            mode_flags.shadow_record(Path(root) if root is not None else Path("."),
                                     "reminder", dict(would_do or {}))
        except Exception:  # noqa: BLE001
            pass
    return False

# 待确认参数 REPORT_URGENCY_MAP，见方案附录 A / 裁决 D-P5-2（七类汇报事件紧急度）
REPORT_URGENCY_MAP: dict[str, str] = {
    "major_problem": "emergency",     # 重大问题：随时推送
    "risk": "high",                   # 重要风险：当时推一次，之后进日报
    "needs_decision": "high",         # 需 Sir 决策：当时推送（24h 内截止由升级规则处理）
    "long_goal_change": "high",       # 可能影响长期目标的变化
    "task_done": "normal",            # 重要任务完成：进日报
    "progress": "normal",             # 重要进展：进日报
    "breakthrough": "normal",         # 技术突破：进日报
}


def _digest_at() -> str:
    return os.environ.get("JARVIS_DAILY_DIGEST_AT", DAILY_DIGEST_AT)


def _digest_minute() -> int:
    raw = _digest_at()
    try:
        hour, minute = raw.split(":")
        return int(hour) * 60 + int(minute)
    except Exception:  # noqa: BLE001
        return 19 * 60


def cst_date(now: float) -> str:
    return datetime.fromtimestamp(float(now), CST).strftime("%Y-%m-%d")


def _attrs(item: Mapping[str, Any]) -> dict[str, Any]:
    try:
        return json.loads(item.get("attrs_json") or "{}")
    except Exception:  # noqa: BLE001
        return {}



def _life_section(root: Path | str | None, now: float,
                  num: Callable[[int, str], str]) -> list[str]:
    """生活记忆日报段；模块缺失/开关关掉/出错时返回空，日报主体逐字不变。"""
    try:
        import daily_life_section

        return daily_life_section.build_section(root, now, num)
    except Exception:  # noqa: BLE001 - 少一段不影响日报主体
        return []


class ReminderEngine:
    """Daily reminder pool + tiering + dedup for items (F5.3 core)."""

    def __init__(self, root: Path, ledger: ItemLedger, *, clock: Callable[[], float]) -> None:
        self.root = Path(root)
        self.ledger = ledger
        self.clock = clock
        self._outreach = None

    # ---------------------------------------------------------------- outreach

    def _outreach_queue(self):
        if self._outreach is None:
            import outreach as _outreach_mod

            self._outreach = _outreach_mod.Outreach(self.root)
        return self._outreach

    # ------------------------------------------------------------------ pool

    def is_urgent(self, item: Mapping[str, Any], now: float) -> bool:
        attrs = _attrs(item)
        if attrs.get("sir_said_urgent") is True:
            return True
        deadline = item.get("deadline_at")
        if deadline is not None and (float(deadline) - float(now)) <= URGENT_WINDOW:
            return True
        try:
            if float(attrs.get("severity", 0)) >= URGENT_SEVERITY:
                return True
        except (TypeError, ValueError):
            pass
        return False

    def tier_of(self, item: Mapping[str, Any], now: float) -> str:
        if self.is_urgent(item, now):
            return "emergency"
        median = self._priority_median(now)
        if median is None:
            return "normal"
        return "important" if float(item["priority"]) > median else "normal"

    def _priority_median(self, now: float) -> float | None:
        cache = getattr(self, "_median_cache", None)
        if cache is not None and cache[0] == now:
            return cache[1]
        priorities = sorted(float(p["priority"]) for p in self.ledger.list_due(now))
        median = priorities[len(priorities) // 2] if priorities else None
        self._median_cache = (now, median)
        return median

    def build_pool(self, now: float) -> list[dict[str, Any]]:
        """Active/waiting/blocked items whose due/defer is reached. Neg-control target:
        done/canceled/deferred/archived/proposed must never appear here."""
        out: list[dict[str, Any]] = []
        for item in self.ledger.read("SELECT * FROM items"):
            if item["status"] not in ("active", "waiting", "blocked"):
                continue
            defer = item.get("defer_until")
            if defer is not None and float(defer) > float(now):
                continue
            due = item.get("due_at")
            if due is not None and float(due) > float(now):
                continue
            out.append(item)
        return out

    def merge_by_session(self, pool: list[dict[str, Any]]) -> list[dict[str, Any]]:
        segments: dict[str | None, list[dict[str, Any]]] = {}
        for item in pool:
            segments.setdefault(item.get("session_id"), []).append(item)
        return [
            {"session_id": sid, "items": items,
             "dedup_keys": [f"{it['item_id']}:{cst_date(self.clock())}" for it in items]}
            for sid, items in segments.items()
        ]

    # ------------------------------------------------------------------ dedup

    def _enqueue_reminder(self, item_id: str, tier: str, now: float) -> bool:
        day = cst_date(now)
        dedup_key = f"{item_id}:{day}"
        row = {
            "dedup_key": dedup_key,
            "item_id": item_id,
            "digest_date": day,
            "tier": tier,
            "enqueued_at": float(now),
            "delivery_ref": "",
        }
        seq = self.ledger.write(
            "item.reviewed",
            [Change("reminders", {"dedup_key": dedup_key}, row)],
            actor="reminder",
            idem_key=dedup_key,
        )
        return seq is not None

    def collect(self, now: float) -> list[dict[str, Any]]:
        """Build the pool and record one deduped reminder per item for the day."""
        pool = self.build_pool(now)
        enqueued: list[dict[str, Any]] = []
        for item in pool:
            tier = self.tier_of(item, now)
            if self._enqueue_reminder(item["item_id"], tier, now):
                enqueued.append({**item, "tier": tier})
            if tier == "emergency":
                self.dispatch_urgent(item, now)
        return enqueued

    # ------------------------------------------------------------- urgent push

    def dispatch_urgent(self, item: Mapping[str, Any], now: float) -> str | None:
        """Push an emergency outreach intent (idempotent per item+day); emergency bypasses quiet."""
        item_id = str(item["item_id"])
        day = cst_date(now)
        # shadow 不发、只在影子记录；只有 on 才真投 Sir（修复 shadow 也发的副作用）。
        if not _send_allowed(self.root, {"urgent_item": item_id, "day": day}):
            return None
        intent_id = f"item-urgent:{item_id}:{day}"
        intent = {
            "id": intent_id,
            "reason": f"urgent_item:{item_id}",
            "urgency": "emergency",
            "needs_response": False,
            "evidence": [f"item:{item_id}"],
        }
        try:
            queue = self._outreach_queue()
            queue.enqueue_intent(intent, now=datetime.fromtimestamp(float(now), CST))
        except Exception as exc:  # noqa: BLE001
            self._alert(f"urgent dispatch failed: {exc.__class__.__name__}", f"urgent-fail-{item_id}-{day}")
            return None
        self._enqueue_reminder(item_id, "emergency", now)
        self._escalate_if_needed(item_id, now)
        return intent_id

    def _escalate_if_needed(self, item_id: str, now: float) -> None:
        try:
            item = self.ledger.get(item_id)
        except KeyError:
            return
        if item["status"] in ("done", "canceled", "archived"):
            return
        rows = self.ledger.read("SELECT enqueued_at FROM reminders WHERE dedup_key=?",
                                (f"{item_id}:{cst_date(now)}",))
        if not rows:
            return
        if float(now) - float(rows[0]["enqueued_at"]) > ESCALATE_AFTER:
            day = cst_date(now)
            intent_id = f"item-urgent:{item_id}:{day}:n1"
            try:
                self._outreach_queue().enqueue_intent(
                    {"id": intent_id, "reason": f"urgent_item:{item_id}",
                     "urgency": "emergency", "needs_response": False,
                     "evidence": [f"item:{item_id}"]},
                    now=datetime.fromtimestamp(float(now), CST),
                )
            except Exception:  # noqa: BLE001
                pass
            self._alert(f"urgent escalated: {item_id}", f"urgent-escalate-{item_id}-{day}")

    # ---------------------------------------------------------------- reports

    def report_event(self, event_type: str, payload: Mapping[str, Any]) -> str | None:
        """Emit one structured outreach intent for one of the seven report situations.

        Ordinary progress is *not* a report type -> returns None, so call sites that
        only sit on real transitions keep the count at zero for plain progress.
        """
        import mode_flags

        if not _send_allowed(self.root, {"report": event_type}):
            return None
        urgency = REPORT_URGENCY_MAP.get(event_type)
        if urgency is None:
            return None
        stable_ref = str(payload.get("ref") or payload.get("id") or "")
        if not stable_ref:
            return None
        intent = {
            "id": f"report:{event_type}:{stable_ref}",
            "reason": f"{event_type}:{stable_ref}"[:200],
            "urgency": urgency,
            "needs_response": event_type == "needs_decision",
            "evidence": list(payload.get("evidence") or [f"event:{stable_ref}"])[:8],
        }
        try:
            self._outreach_queue().enqueue_intent(
                intent, now=datetime.fromtimestamp(float(self.clock()), CST)
            )
        except Exception as exc:  # noqa: BLE001
            self._alert(f"report_event failed: {exc.__class__.__name__}", f"report-fail-{event_type}")
            return None
        return intent["id"]

    # ---------------------------------------------------------------- digest

    def compose_digest(self, now: float, *, author=None) -> tuple[str, dict[str, Any]]:
        """Structured 19:00 digest; every number in the text is traceable via ``numbers``."""
        import hashlib

        numbers: dict[str, str] = {}

        def num(value: int, source: str) -> str:
            token = str(int(value))
            numbers[token] = source
            return token

        pool = self.build_pool(now)
        emergency = [i for i in pool if self.tier_of(i, now) == "emergency"]
        important = [i for i in pool if self.tier_of(i, now) == "important"]
        normal = [i for i in pool if self.tier_of(i, now) == "normal"]
        proposed = self.ledger.read("SELECT * FROM items WHERE status='proposed'")
        open_inbox: list[dict[str, Any]] = []
        try:
            import decision_inbox

            open_inbox = decision_inbox.list_open(self.root)
        except Exception:  # noqa: BLE001
            open_inbox = []
        stall: list[dict[str, Any]] = []
        try:
            from stall_detector import StallDetector

            stall = StallDetector(self.root, self.ledger).scan(now)
        except Exception:  # noqa: BLE001
            stall = []

        day = cst_date(now)
        year, month, dom = day.split("-")
        for part, src in ((year, "digest_date_year"), (month, "digest_date_month"), (dom, "digest_date_day")):
            numbers[part] = src

        lines = [
            f"JARVIS 日报 {day}",
            f"今天要拍板的事：{num(len(open_inbox), 'inbox.open')} 项",
            f"紧急事项：{num(len(emergency), 'pool.emergency')} 项",
            f"重要事项：{num(len(important), 'pool.important')} 项",
            f"停滞提醒与推动建议：{num(len(stall), 'stall.count')} 项",
            f"普通待办：{num(len(normal), 'pool.normal')} 项",
            f"待确认的新事项：{num(len(proposed), 'items.proposed')} 项",
        ]
        # 生活记忆（定位/健康分析 + 待确认问题）：只读渲染，无内容时一行都不加。
        lines.extend(_life_section(self.root, now, num))
        # 归档建议（P5↔P2 接口，A-R3 §4-2）：只读消费 session_lifecycle.archive_suggestions；
        # 无建议时绝不追加该行，保持现有日报逐字不变。
        suggestions: list[dict[str, Any]] = []
        try:
            import session_lifecycle

            suggestions = session_lifecycle.archive_suggestions(self.root, now=now)
        except Exception:  # noqa: BLE001 - 建议缺失不影响日报主体
            suggestions = []
        if suggestions:
            labels = []
            for sug in suggestions:
                name = str(sug.get("title") or sug.get("session_id") or "未命名")
                labels.append(f"{name}（闲置 {sug.get('idle_ratio')}×）")
            arch_line = f"归档建议：{num(len(suggestions), 'archive.suggestions')} 项可归档：" + "；".join(labels)
            # 行内每个数字都要能溯源，维持“日报每个数字可追溯”的约束
            import re as _re

            for token in _re.findall(r"\d+", arch_line):
                numbers.setdefault(token, "archive.suggestion_text")
            lines.append(arch_line)
        # JARVIS 自行处理的方向变化（告知，非待确认）：只读消费 direction_decisions.jsonl；
        # 当日无记录时绝不追加该行，保持现有日报逐字不变。
        decisions: list[dict[str, Any]] = []
        try:
            import session_lifecycle

            decisions = session_lifecycle.load_direction_decisions(self.root)
        except Exception:  # noqa: BLE001 - 决策读取失败不影响日报主体
            decisions = []
        today_decisions = [d for d in decisions if cst_date(float(d.get("at") or 0)) == day]
        if today_decisions:
            attributions = sum(1 for d in today_decisions if d.get("kind") == "attribution")
            directions = sum(1 for d in today_decisions
                             if str(d.get("kind") or "direction") == "direction")
            research = sum(1 for d in today_decisions if d.get("kind") == "research_push")
            conflicts = sum(1 for d in today_decisions if d.get("kind") == "conflict")
            item_commands = sum(1 for d in today_decisions if d.get("kind") == "item_command")
            ceo_judged = sum(1 for d in today_decisions if d.get("decided_by") == "ceo")
            self_decided = sum(1 for d in today_decisions if bool(d.get("self_decided")))
            dec_line = (
                f"JARVIS 自行处理：今日归属 {num(attributions, 'decision.attribution')} 项、"
                f"方向变化 {num(directions, 'decision.direction')} 项、"
                f"研究推送 {num(research, 'decision.research')} 项、"
                f"冲突 {num(conflicts, 'decision.conflict')} 项、"
                f"事项指令 {num(item_commands, 'decision.item_command')} 项"
                f"（其中 CEO 裁决 {num(ceo_judged, 'decision.ceo')}、"
                f"兜底自定 {num(self_decided, 'decision.self')}）"
            )
            lines.append(dec_line)
        # 资源预算暂停派发（RESOURCE 接线后）：只在不删任何东西地“暂停新任务派发”时告知 Sir。
        # 当日无暂停记录时绝不追加该行，保持日报逐字不变。
        try:
            import resource_monitor

            _led = resource_monitor.open_ledger(self.root)
            _rows = _led.read("SELECT * FROM resource_decisions WHERE kind='pause'")
            pauses = sum(1 for r in _rows if cst_date(float(r.get("at") or 0)) == day)
        except Exception:  # noqa: BLE001 - 资源账本读不到不影响日报主体
            pauses = 0
        if pauses:
            lines.append(f"资源预算暂停派发：{num(pauses, 'resource.pause')} 次"
                         f"（只暂停新任务派发，未删任何东西）")
        # 功能开关 CEO 巡检结果（自动上线/降级/恢复/登记修复任务）：当日有调整才告知。
        try:
            import feature_guard as _fg

            _h = _fg.health_snapshot(self.root)
            _at = float(_h.get("last_review_at") or 0)
            _changed = _h.get("last_changed") or {}
            _fixes = _h.get("pending_fix_tasks") or []
            if _at and cst_date(_at) == day and (_changed or _fixes):
                if _changed:
                    parts = "；".join(f"{f}→{v.get('to')}" for f, v in _changed.items())
                    lines.append(f"功能开关调整：{num(len(_changed), 'feature_guard.changed')} 项（{parts}）")
                if _fixes:
                    lines.append(f"功能修复任务已登记：{num(len(_fixes), 'feature_guard.fix')} 项")
        except Exception:  # noqa: BLE001 - 巡检快照读不到不影响日报主体
            pass
        # 评测集策展（只告知）：只读消费 eval_curator 的状态与当日计入；无状态/off 档绝不追加。
        try:
            import eval_curator

            eval_info = eval_curator.digest_metrics(self.root, now)
        except Exception:  # noqa: BLE001 - 评测集指标缺失不影响日报主体
            eval_info = None
        if eval_info is not None:
            if eval_info.get("sufficient"):
                lines.append("评测集已充分，已停止扩充")
            else:
                agree = eval_info.get("agreement_pct")
                agree_txt = f"{num(agree, 'eval.agreement_pct')}%" if agree is not None else "—"
                missing_txt = "、".join(str(m) for m in eval_info.get("missing") or []) or "无"
                line = (
                    f"评测集：本日新增 {num(eval_info['added_today'], 'eval.added')} 条"
                    f"（轻量 {num(eval_info['light_today'], 'eval.light')}、"
                    f"CEO {num(eval_info['ceo_today'], 'eval.ceo')}），"
                    f"累计 {num(eval_info['total'], 'eval.total')}/{num(eval_info['target'], 'eval.target')}，"
                    f"模型一致率 {agree_txt}，未达项：{missing_txt}"
                )
                lines.append(line)
        # 两段交由呈现层统一产出（唯一判定/排版口），本引擎只拼接。
        try:
            import presenter as _presenter
            _sections = _presenter.digest_sections(self.root, day)
        except Exception:  # noqa: BLE001 - 段缺失不影响日报主体
            _sections = {"internal": [], "digest": [], "internal_total": 0, "digest_total": 0}
        if _sections.get("internal_total"):
            _i_total = _sections["internal_total"]
            lines.append(f"内部事务（CEO 已处理）：{num(_i_total, 'internal.count')} 项")
            for _t in _sections.get("internal") or []:
                lines.append("  - " + _t)
        if _sections.get("digest_total"):
            _d_total = _sections["digest_total"]
            lines.append(f"需要你知道：{num(_d_total, 'digest.count')} 项")
            for _t in _sections.get("digest") or []:
                lines.append("  - " + _t)
        text = "\n".join(lines)
        item_count = len(pool) + len(open_inbox) + len(proposed)
        channel = "email"
        try:
            import os as _os

            channel = _os.environ.get("JARVIS_CONTACT_CHANNEL", "email")
        except Exception:  # noqa: BLE001
            channel = "email"
        row = {
            "digest_date": day,
            "composed_at": float(now),
            "channel": channel,
            "body_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "item_count": item_count,
            "numbers_json": json.dumps(numbers, ensure_ascii=False, sort_keys=True),
        }
        self.ledger.write("digest.composed", [Change("digests", {"digest_date": day}, row)], actor="reminder")
        return text, numbers

    def _assert_digest_window(self, now: float) -> int:
        """Return the effective deliver minute; shift out of quiet hours and alert if misconfigured."""
        minute = _digest_minute()
        if minute < QUIET_END_MINUTE or minute >= 23 * 60 + 30:
            self._alert(f"digest time {_digest_at()} outside window", f"digest-at-outside-window-{cst_date(now)}")
            return QUIET_END_MINUTE + 1  # 07:31
        return minute

    def deliver_digest(self, text: str, numbers: Mapping[str, Any], now: float) -> str | None:
        """Deliver the digest as a legacy single message; never blocked by proactive quota."""
        if not _send_allowed(self.root, {"digest_day": cst_date(now)}):
            return None
        effective = self._assert_digest_window(now)
        local = datetime.fromtimestamp(float(now), CST)
        if local.hour * 60 + local.minute < effective:
            return None  # not yet at digest time (or shifted out of quiet)
        day = cst_date(now)
        try:
            import presenter
            return presenter.deliver_digest(self.root, text=text, day=day, now=float(now))
        except Exception as exc:  # noqa: BLE001
            self._alert(f"digest deliver failed: {exc.__class__.__name__}", f"digest-deliver-{day}")
            return None

    # ------------------------------------------------------------------- tick

    def _digest_already_enqueued(self, day: str) -> bool:
        """当日日报是否已经进过发信队列（持久记录，跨进程重启仍有效）。

        以 outreach 的 ``dedupe_key=digest:<日期>`` 为准：查不到就当没发过（宁可重试一次
        也不静默丢日报；重复进队的风险由 outreach 自己的去重窗口兜住）。
        """
        try:
            return bool(self._outreach_queue().find_by_dedupe_key(f"digest:{day}"))
        except Exception:  # noqa: BLE001
            return False

    def scan_urgent(self, now: float) -> list[str]:
        """紧急事项随时提醒：独立节流（URGENT_LATENCY_MAX），全天运行。

        与日报拆开是 A-R3-3.2 的要点：日报有 19:00 闸门，紧急事没有。
        幂等由 ``dispatch_urgent`` 的 item+日期键保证。
        """
        last = getattr(self, "_last_urgent_scan", None)
        if last is not None and float(now) - float(last) < URGENT_LATENCY_MAX:
            return []
        self._last_urgent_scan = float(now)
        pushed: list[str] = []
        try:
            for item in self.build_pool(now):
                if not self.is_urgent(item, now):
                    continue
                intent_id = self.dispatch_urgent(item, now)
                if intent_id:
                    pushed.append(intent_id)
        except Exception as exc:  # noqa: BLE001 - 紧急扫描失败只告警，不影响日报与主路径
            self._alert(f"urgent scan failed: {exc.__class__.__name__}", f"urgent-scan-{cst_date(now)}")
        return pushed

    def tick(self) -> None:
        """Emergency scan all day; the 19:00 digest is composed and delivered once per day."""
        _mode = _reminder_mode()
        if _mode == "off":
            return
        if _mode == "shadow":
            # 影子期零副作用：不发消息、不写主库，只在影子目录留一条“本会发”的记录。
            try:
                import mode_flags as _mf

                _mf.shadow_record(Path(self.root), "reminder", {"tick": True,
                                                                "day": cst_date(float(self.clock()))})
            except Exception:  # noqa: BLE001
                pass
            return
        now = float(self.clock())
        # 1) 紧急随时提醒：不受 19:00 闸门与静默时段限制（A-R3-3.2）。
        self.scan_urgent(now)
        # 2) 日报：到点当天只做一次，去重靠 outreach 的 digest:<日期> 持久键（A-R3-3.1）。
        minute = _digest_minute()
        local = datetime.fromtimestamp(now, CST)
        if local.hour * 60 + local.minute < minute:
            return
        day = cst_date(now)
        if self._digest_already_enqueued(day):
            return
        try:
            self.collect(now)
            text, numbers = self.compose_digest(now)
            self.deliver_digest(text, numbers, now)
        except Exception as exc:  # noqa: BLE001
            self._alert(f"reminder tick failed: {exc.__class__.__name__}", f"reminder-tick-{day}")

    def _alert(self, message: str, alert_id: str) -> None:
        try:
            import system_alerts

            system_alerts.record(self.root, level="warning", source="reminder_engine",
                                 message=message, alert_id=alert_id)
        except Exception:  # noqa: BLE001
            pass

    def self_evaluate(self) -> dict[str, object]:
        return {
            "module": MODULE,
            "domain": "reminders",
            "current_version": VERSION,
            "known_limitations": [
                "紧急判据仅规则（deadline 窗口/severity/sir_said_urgent），模型不得单独升级",
                "日报当日一次的去重靠 outreach 的 digest:<日期> 持久键；紧急扫描的 1 分钟节流是进程内状态",
                "compose_digest 里的统计口径依赖 item_ledger 与 inbox 的只读视图",
            ],
            "urgent_window_s": URGENT_WINDOW,
            "escalate_after_s": ESCALATE_AFTER,
            "digest_at": _digest_at(),
        }


def self_evaluate() -> dict[str, object]:
    """Static metadata only (module-level for integration registry)."""
    return {
        "module": MODULE,
        "domain": "reminders",
        "current_version": VERSION,
        "known_limitations": ["紧急判据仅规则；模型不得单独升级事项为紧急"],
    }
