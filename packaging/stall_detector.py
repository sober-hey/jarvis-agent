"""Stall detection for long-term items: ratio vs p90 history and type rules (P5 F5.6).

Read-only over ``items``/``item_events``. It never touches ``mind_governance`` (that
module handles JARVIS's own idle thoughts); this module only watches Sir's items.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from item_ledger import ItemLedger

MODULE = "stall_detector"
VERSION = "1.0"

# 待确认参数 STALL_RECALL / STALL_FP_MAX，见方案附录 A（建议初值 95% / 2）
STALL_RECALL = 0.95
STALL_FP_MAX = 2

# 待确认参数 STALL_BASELINE_*，见方案附录 A（冷启动默认，样本<5 时用；单位：天）
STALL_BASELINE_DAYS: dict[str, float] = {
    "todo": 7,
    "commitment": 7,
    "project": 14,
    "plan": 14,
    "research": 21,
    "long_goal": 30,
    "stage_goal": 30,
    "risk": 7,
}
DAY = 86400.0


class StallDetector:
    """Find stalled items and suggest a next push, citing ledger facts."""

    def __init__(self, root: Path, ledger: ItemLedger) -> None:
        self.root = Path(root)
        self.ledger = ledger

    def _p90_interval(self, item_type: str) -> float | None:
        times: list[float] = []
        for event in self.ledger.events():
            try:
                body = json.loads(event["body"])
            except Exception:  # noqa: BLE001
                continue
            for change in body.get("changes", []):
                row = change.get("row") or {}
                if change.get("table") == "items" and row.get("type") == item_type:
                    times.append(float(event["at"]))
        times = sorted(set(times))
        diffs = [times[i + 1] - times[i] for i in range(len(times) - 1) if times[i + 1] > times[i]]
        if len(diffs) < 5:
            return None
        diffs.sort()
        idx = int(round(0.9 * (len(diffs) - 1)))
        return diffs[idx] or None

    def _baseline(self, item_type: str) -> float:
        return STALL_BASELINE_DAYS.get(item_type, 14) * DAY

    def stall_ratio(self, item: Mapping[str, Any], now: float) -> float:
        interval = self._p90_interval(item["type"]) or self._baseline(item["type"])
        elapsed = float(now) - float(item["last_activity_at"])
        return elapsed / interval if interval > 0 else 0.0

    def type_rule_hit(self, item: Mapping[str, Any], now: float) -> str | None:
        t = item["type"]
        if t == "todo" and item.get("due_at") is not None and float(item["due_at"]) < float(now):
            return "todo_overdue"
        if t == "commitment" and item["status"] == "waiting":
            review = item.get("next_review_at")
            if review is not None and float(review) < float(now):
                return "commitment_unmet"
        if t == "risk":
            review = item.get("next_review_at")
            if review is not None and float(review) < float(now):
                return "risk_unattended"
        return None

    def scan(self, now: float) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for item in self.ledger.list_active():
            ratio = self.stall_ratio(item, now)
            rule = self.type_rule_hit(item, now)
            if ratio > 1 or rule is not None:
                out.append({
                    "item_id": item["item_id"],
                    "stall": round(ratio, 3),
                    "rule": rule,
                    "suggest": self.suggest_next(item),
                })
        return out

    def suggest_next(self, item: Mapping[str, Any]) -> str:
        """A push suggestion that cites at least one ledger fact (title / due / last activity)."""
        days = max(0, int((time.time() - float(item["last_activity_at"])) / DAY))
        last = datetime.fromtimestamp(float(item["last_activity_at"]), timezone.utc).strftime("%Y-%m-%d")
        bits = [f"「{item['title']}」", f"上次活动 {last}（已 {days} 天无变化）"]
        if item.get("due_at") is not None:
            due = datetime.fromtimestamp(float(item["due_at"]), timezone.utc).strftime("%Y-%m-%d")
            bits.append(f"原定截止 {due}")
        bits.append("建议先确认下一步或改为暂缓")
        return "，".join(bits)

    def escalate(self, now: float, reminder) -> list[str]:
        """Report stalled items with stall>2 or an unattended-commitment/risk rule, once each."""
        reported: list[str] = []
        for entry in self.scan(now):
            if entry["stall"] > 2 or entry["rule"] in ("commitment_unmet", "risk_unattended"):
                intent_id = reminder.report_event(
                    "risk", {"ref": f"stall:{entry['item_id']}", "evidence": [entry["item_id"]]}
                )
                if intent_id:
                    reported.append(entry["item_id"])
        return reported

    def self_evaluate(self) -> dict[str, object]:
        return {
            "module": MODULE,
            "domain": "stall_detection",
            "current_version": VERSION,
            "known_limitations": [
                "p90 历史周期样本<5 时用冷启动基线天数，需影子期校准",
                "类型规则只覆盖 todo/commitment/risk，其余靠 stall_ratio",
            ],
            "recall_target": STALL_RECALL,
            "fp_max": STALL_FP_MAX,
        }


def self_evaluate() -> dict[str, object]:
    """Static metadata only (module-level for integration registry)."""
    return {
        "module": MODULE,
        "domain": "stall_detection",
        "current_version": VERSION,
        "known_limitations": ["冷启动基线需影子期校准"],
    }
