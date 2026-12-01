"""Non-diagnostic engineering alerts for analyzer dictionaries.

Defaults implement requested engineering thresholds, not clinical guidance.
Override JSON: {"version": 1, "rules": {"rule_id": {"threshold": number}}}.
Supported rule IDs: resting_heart_rate_high, resting_heart_rate_low,
spo2_low, daily_spo2_low, sleep_low, sleep_very_low_streak,
steps_low_streak, wrist_temperature_deviation. Only known thresholds may
be overridden; invalid files/values raise ValueError. No readings are read.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

# Shadow learning ledger (collection only, JARVIS_LEARNING_MODE). The import is
# stdlib-only and side-effect free; off mode never touches the filesystem.
try:
    import learning_ledger
except Exception:  # pragma: no cover - collection must never block an alert
    learning_ledger = None  # type: ignore[assignment]


@dataclass
class HealthAlert:
    severity: str
    metric: str
    message: str
    value: float
    threshold: float
    context: str = ""
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())


_DEFAULTS = {
    "resting_heart_rate_high": 100.0,
    "resting_heart_rate_low": 45.0,
    "spo2_low": 95.0,
    "daily_spo2_low": 97.0,
    "sleep_low": 5.0,
    "sleep_very_low_streak": 6.0,
    "steps_low_streak": 3000.0,
    "wrist_temperature_deviation": 1.5,
}


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except (OverflowError, ValueError):
        return None


def _date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


class HealthRules:
    """Apply versioned defaults and optional safe local threshold overrides."""

    DEFAULT_VERSION = 1

    def __init__(self, data_root: Path):
        self.data_root = Path(data_root)
        self.version = self.DEFAULT_VERSION
        self.thresholds = dict(_DEFAULTS)
        override = self.data_root / "health_rules.json"
        if override.exists():
            try:
                payload = json.loads(override.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                raise ValueError(f"Invalid health_rules.json: {exc}") from exc
            if not isinstance(payload, dict) or payload.get("version") != self.DEFAULT_VERSION:
                raise ValueError("health_rules.json must have supported version 1")
            rules = payload.get("rules", {})
            if not isinstance(rules, dict) or set(rules) - set(_DEFAULTS):
                raise ValueError("health_rules.json has unknown or invalid rules")
            for name, config in rules.items():
                if not isinstance(config, dict) or set(config) != {"threshold"}:
                    raise ValueError(f"Invalid override for {name}")
                value = _number(config["threshold"])
                if value is None or value <= 0:
                    raise ValueError(f"Invalid threshold for {name}")
                self.thresholds[name] = value

    def self_evaluate(self) -> dict[str, Any]:
        """Describe active rule configuration without reading personal readings."""
        return {
            "module": "health_rules",
            "domain": "non-diagnostic health engineering thresholds and consecutive-day trends",
            "current_version": f"规则 v{self.version}：八项阈值规则，支持本地 threshold 覆盖与连续日期校验",
            "known_limitations": [
                "固定工程阈值不是临床诊断；不结合症状、训练背景或个体风险自动判断疾病",
                "腕温只比较相对个人基线的偏差趋势，不用绝对体温诊断发热；基线由上游提供而非本模块估算",
                "连续日规则依赖上游 daily 与 end_date，缺测中断序列；同日重复行以最后一行覆盖，不做源质量合并",
                "仅返回 HealthAlert，不读健康库、不写 mind/KG、不调度或投递通知；阈值覆盖只校验正有限数，未校验规则间一致性",
            ],
            "improvement_directions": [
                "用合成边界、缺测、重复日期和阈值覆盖用例固化非诊断性规则语义",
                "增加阈值之间的一致性校验及来源质量/基线充分性标记，避免将缺测当正常",
                "在保留工程阈值可解释性的前提下研究个体趋势，不将腕温偏差升级为诊断",
            ],
            "last_evaluated_at": datetime.now(UTC).isoformat(),
        }

    def _alert(
        self,
        severity: str,
        metric: str,
        rule: str,
        value: float,
        guidance: tuple[str, ...],
        **extra: Any,
    ) -> HealthAlert:
        """Structured alert only; no sentence for Sir (README constraint 2).

        ``message`` carries the machine rule ID, never a hardcoded Chinese
        sentence. ``guidance`` lists stable, non-diagnostic safety-guidance
        codes; the model author (via HealthScheduler's outreach intent) is
        the one who turns them into words, and always frames them as
        engineering-threshold, non-diagnostic context.
        """
        threshold = self.thresholds[rule]
        details = {
            "rule_id": rule,
            "rules_version": self.version,
            "non_diagnostic": True,
            "guidance": list(guidance),
            **extra,
        }
        return HealthAlert(
            severity,
            metric,
            rule,
            value,
            threshold,
            json.dumps(details, ensure_ascii=False, sort_keys=True),
        )

    @staticmethod
    def _daily(analysis: dict) -> list[dict]:
        daily = analysis.get("daily")
        if isinstance(daily, list):
            return [x for x in daily if isinstance(x, dict)]
        return []

    def _streak(
        self, analysis: dict, metric: str, field: str, threshold: float, days: int, predicate
    ) -> tuple[int, float | None, date | None]:
        rows = self._daily(analysis)
        anchor = _date(analysis.get("end_date") or analysis.get("date"))
        if anchor is None and rows:
            anchor = max((_date(r.get("date")) for r in rows if _date(r.get("date"))), default=None)
        if anchor is None:
            return 0, None, None
        by_date = {_date(r.get("date")): r for r in rows if _date(r.get("date")) is not None}
        values = []

        def valid(v: float | None) -> bool:
            if v is None:
                return False
            if metric == "spo2":
                return 0 < v <= 100
            if metric == "sleep":
                return 0 <= v <= 24
            return v >= 0

        for ago in range(days):
            row = by_date.get(anchor - timedelta(days=ago))
            v = _number(row.get(field)) if row else None
            if not valid(v) or not predicate(v):
                break
            values.append(v)
        return len(values), (values[-1] if values else None), anchor

    def _record_rules(
        self, analysis: dict, alerts: list[HealthAlert], version: int
    ) -> None:
        """Shadow collection of the rule verdict (baseline), never a decision change.

        Features are the *shape* of the input and the alert severity set -- the
        metric name, which fields were present, and the rule IDs that fired.
        Raw readings (heart rate, SpO2, sleep hours) are deliberately excluded:
        they are health data, and the rule ID already encodes the verdict.

        Failures are swallowed inside learning_ledger; a broken learning
        database can never suppress or alter an alert.
        """
        if learning_ledger is None:
            return
        try:
            if not learning_ledger.enabled():
                return
            metric = analysis.get("metric")
            rule_ids = sorted({alert.message for alert in alerts})
            features = {
                "metric": str(metric) if isinstance(metric, str) else None,
                "rules_version": version,
                "fields": sorted(str(key) for key in analysis),
                "alert_count": len(alerts),
                "severities": sorted({alert.severity for alert in alerts}),
                "has_daily": isinstance(analysis.get("daily"), list),
                "kind": analysis.get("kind") if isinstance(analysis.get("kind"), str) else None,
            }
            # The label is the baseline verdict this rule engine produced: either
            # the fired rule IDs or "no_alert". Outcomes, if they ever arrive,
            # are attached later through learning_ledger.record_outcome.
            label = "|".join(rule_ids) if rule_ids else "no_alert"
            learning_ledger.record_judgment(
                self.data_root,
                task="health_rule",
                label=label,
                features=features,
                confidence=None,
                source="rule",
            )
        except Exception:  # pragma: no cover - defensive: never block an alert
            return

    def evaluate(self, analysis: dict) -> list[HealthAlert]:
        """Rule verdict, unchanged, plus one shadow sample per call.

        The returned alerts are produced exactly as before; the recording is
        downstream of them and cannot alter or suppress a result.
        """
        alerts = self._evaluate(analysis)
        if isinstance(analysis, dict):
            self._record_rules(analysis, alerts, self.version)
        return alerts

    def _evaluate(self, analysis: dict) -> list[HealthAlert]:
        if not isinstance(analysis, dict):
            return []
        metric = analysis.get("metric")
        summary = analysis.get("daily_summary")
        if not isinstance(summary, dict) and (
            metric == "daily_summary"
            or any(
                isinstance(analysis.get(k), dict)
                for k in ("heart_rate", "sleep", "steps", "spo2", "temperature")
            )
        ):
            summary = analysis
        if isinstance(summary, dict):
            metric = "daily_summary"
            # Subsection aggregate values represent the target day; retain only
            # its supplied daily history for consecutive-day rules.
            if metric == "daily_summary":
                result = []
                for name in ("heart_rate", "spo2", "sleep", "steps", "temperature"):
                    section = summary.get(name)
                    if isinstance(section, dict):
                        item = {
                            **section,
                            "metric": name,
                            "daily": section.get("daily", summary.get("daily", [])),
                            "date": section.get("date", summary.get("date")),
                            "end_date": section.get("end_date", summary.get("date")),
                        }
                        result.extend(self._evaluate(item))
                return result
        if metric not in {"heart_rate", "sleep", "steps", "spo2", "temperature"}:
            return []
        alerts = []
        if metric == "heart_rate":
            v = _number(analysis.get("max_resting_heart_rate"))
            if v is None:
                v = _number(analysis.get("avg_resting_heart_rate"))
            low = _number(analysis.get("min_resting_heart_rate"))
            if low is None:
                low = _number(analysis.get("avg_resting_heart_rate"))
            if v is not None and v > self.thresholds["resting_heart_rate_high"]:
                alerts.append(
                    self._alert(
                        "critical",
                        metric,
                        "resting_heart_rate_high",
                        v,
                        (
                            "recheck_measurement_at_rest",
                            "seek_care_if_persistent_or_chest_pain_dyspnea_syncope",
                        ),
                    )
                )
            if low is not None and 0 < low < self.thresholds["resting_heart_rate_low"]:
                alerts.append(
                    self._alert(
                        "warning",
                        metric,
                        "resting_heart_rate_low",
                        low,
                        (
                            "compare_personal_trend_and_training",
                            "recheck_record",
                            "single_low_not_abnormal",
                        ),
                    )
                )
        elif metric == "spo2":
            v = _number(analysis.get("min_spo2"))
            if v is not None and 0 < v <= 100 and v < self.thresholds["spo2_low"]:
                alerts.append(
                    self._alert(
                        "critical",
                        metric,
                        "spo2_low",
                        v,
                        (
                            "recheck_still_with_correct_fit",
                            "seek_care_if_persistent_or_dyspnea_chest_pain_confusion",
                        ),
                    )
                )
            streak, val, anchor = self._streak(
                analysis,
                metric,
                "avg_spo2",
                self.thresholds["daily_spo2_low"],
                3,
                lambda x: x < self.thresholds["daily_spo2_low"],
            )
            if streak == 3:
                alerts.append(
                    self._alert(
                        "warning",
                        metric,
                        "daily_spo2_low",
                        val,
                        ("review_trend",),
                        end_date=anchor.isoformat(),
                    )
                )
        elif metric == "sleep":
            v = _number(analysis.get("avg_sleep_hours"))
            if v is not None and 0 <= v <= 24 and v < self.thresholds["sleep_low"]:
                alerts.append(
                    self._alert("warning", metric, "sleep_low", v, ("review_trend",))
                )
            streak, val, anchor = self._streak(
                analysis,
                metric,
                "sleep_hours",
                self.thresholds["sleep_very_low_streak"],
                3,
                lambda x: x < self.thresholds["sleep_very_low_streak"],
            )
            if streak == 3:
                alerts.append(
                    self._alert(
                        "critical",
                        metric,
                        "sleep_very_low_streak",
                        val,
                        ("review_trend",),
                        end_date=anchor.isoformat(),
                    )
                )
        elif metric == "steps":
            streak, val, anchor = self._streak(
                analysis,
                metric,
                "steps",
                self.thresholds["steps_low_streak"],
                7,
                lambda x: x < self.thresholds["steps_low_streak"],
            )
            if streak == 7:
                alerts.append(
                    self._alert(
                        "info",
                        metric,
                        "steps_low_streak",
                        val,
                        ("review_trend",),
                        end_date=anchor.isoformat(),
                    )
                )
        elif metric == "temperature" and analysis.get("kind") == "wrist":
            deviation = _number(analysis.get("deviation_from_baseline"))
            if deviation is None:
                temp, baseline = (
                    _number(analysis.get("avg_temperature")),
                    _number(analysis.get("baseline_temperature")),
                )
                deviation = (
                    abs(temp - baseline) if temp is not None and baseline is not None else None
                )
            if (
                deviation is not None
                and abs(deviation) > self.thresholds["wrist_temperature_deviation"]
            ):
                alerts.append(
                    self._alert(
                        "warning",
                        metric,
                        "wrist_temperature_deviation",
                        abs(deviation),
                        (
                            "watch_personal_trend",
                            "relative_to_personal_baseline_not_absolute_temperature",
                        ),
                    )
                )
        return alerts
