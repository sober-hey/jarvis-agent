"""Health anomaly persistence and graph projection; no Sir-facing wording here.

README constraint 2 / audit TASK-004: this module never phrases anything for
Sir. It normalizes alerts, writes health_event graph nodes, appends critical
alerts to mind.db, and returns structured facts; HealthScheduler turns those
facts into an Outreach intent and the model authors the actual words at
dispatch. Audit MEM-005: graph maintenance for a batch of alerts uses
``KnowledgeGraph.auto_link_nodes`` (bounded, incremental) once per batch,
never the whole-graph ``auto_link`` snapshot, since this runs on the health
alert hot path.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from inner_loop import MindStore

# rts3 medium: the identities live in a dependency-free module so readers (the
# think scheduler) can import them without importing this module's whole stack.
# Re-exported under the historical names: this module stays the writer's own
# statement of where it writes.
from mind_sources import HEALTH_ALERT_CATEGORY as CATEGORY
from mind_sources import HEALTH_ALERT_SOURCE as SOURCE

if TYPE_CHECKING:
    from knowledge_graph import KnowledgeGraph


class HealthAlertManager:
    """Project health alerts into the shared graph and append critical alerts to mind."""

    def __init__(self, data_root: Path, knowledge_graph: KnowledgeGraph) -> None:
        self.data_root = Path(data_root)
        self.knowledge_graph = knowledge_graph
        self.mind = MindStore(self.data_root)

    def self_evaluate(self) -> dict[str, Any]:
        """Describe persistence/reporting gaps without querying private stores."""
        return {
            "module": "health_alert",
            "domain": "health alert provenance persistence graph projection and reporting",
            "current_version": (
                "health_event 图谱投影（process_alerts 按批调用有界 auto_link_nodes）、"
                "critical 级 health_alert 入 mind.db、结构化事实供模型渲染"
            ),
            "known_limitations": [
                "仅 critical 告警进入 mind.db；近期查询只查最多 1000 条 health_alert，不能代表所有级别或完整历史",
                "KG 与 mind 写入不是跨库原子事务；本模块无独立重放去重，重复处理 critical 可能追加重复 mind 记录",
                "不生成任何面向 Sir 的措辞（由 HealthScheduler 生成 outreach 意图，模型在投递时现场渲染）；"
                "不读取健康测量、不作医学诊断，也不负责通知送达；上游排队不能算送达",
                "auto_link_nodes 只对本批新节点做有界增量连边，是相关性而非因果推断；"
                "跨批次的历史候选留给低频全图 auto_link 维护；缺失/无效时间戳回退为处理时间，不能冒充可靠测量时间",
            ],
            "improvement_directions": [
                "增加跨库失败恢复与稳定告警 ID 去重协议，区分投影完成、排队和真实投递回执",
                "为全部告警级别建立可分页历史查询并保留原始时间戳质量标记",
                "让 report_facts 的结构化字段持续覆盖阈值来源、非诊断性与缺测边界，"
                "供模型渲染时有据可依，而不是退回通用建议文本",
            ],
            "last_evaluated_at": datetime.now(UTC).isoformat(),
        }

    @staticmethod
    def _field(alert: Any, *names: str, default: Any = None) -> Any:
        record: Any = alert
        for name in names:
            if isinstance(record, Mapping) and name in record:
                return record[name]
            if hasattr(record, name):
                return getattr(record, name)
        return default

    @classmethod
    def _normalize(cls, alert: Any) -> dict[str, Any]:
        if not isinstance(alert, Mapping) and not hasattr(alert, "__dict__"):
            raise ValueError("Health alert must be a mapping or record object")
        observed = cls._field(alert, "observed_at", "timestamp", "created_at")
        if isinstance(observed, datetime):
            observed = observed.isoformat()
        if not isinstance(observed, str) or not observed.strip():
            observed = datetime.now(UTC).isoformat()
        try:
            parsed = datetime.fromisoformat(observed.replace("Z", "+00:00"))
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                raise ValueError
            observed = parsed.astimezone(UTC).isoformat()
        except (ValueError, OverflowError):
            observed = datetime.now(UTC).isoformat()
        severity = str(cls._field(alert, "severity", "level", default="warning")).lower()
        metric = str(
            cls._field(alert, "metric", "kind", "category", default="unspecified_metric")
        )[:200]
        message = str(
            cls._field(alert, "message", "description", "summary", default="health_alert")
        )[:2000]
        identity = cls._field(alert, "id", "alert_id", "event_id")
        if not isinstance(identity, str) or not identity.strip():
            identity = None
        data = {
            "severity": severity,
            "metric": metric,
            "message": message,
            "observed_at": observed,
            "value": cls._field(alert, "value"),
            "unit": cls._field(alert, "unit"),
            "source": cls._field(alert, "source", default="health_analyzer"),
        }
        # Keep arbitrary extra attributes only when they are valid JSON data.
        for key in ("threshold", "baseline", "trend", "evidence_ids"):
            value = cls._field(alert, key)
            if value is not None:
                data[key] = value
        try:
            json.dumps(data, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError):
            data = {
                k: v
                for k, v in data.items()
                if k in {"severity", "metric", "message", "observed_at", "source"}
            }
        data["id"] = identity
        return data

    def process_alerts(self, alerts: list[Any]) -> list[str]:
        """Project a batch into the graph; return the projected node IDs.

        No words for Sir are produced here (README constraint 2, audit
        TASK-004): wording is authored by the model from the scheduler's
        structured outreach intent. Graph linking is incremental for this
        batch's nodes only (audit MEM-005): one bounded
        ``auto_link_nodes`` call covering the whole batch, never a
        whole-graph ``auto_link`` snapshot on the alert hot path.
        """
        node_ids: list[str] = []
        for alert in alerts:
            item = self._normalize(alert)
            identity = item["id"] or f"{item['metric']}:{item['observed_at']}:{item['severity']}"
            evidence_ids = item.get("evidence_ids", [])
            if not isinstance(evidence_ids, list) or any(
                not isinstance(ref, str) for ref in evidence_ids
            ):
                evidence_ids = []
            node_ids.append(
                self.knowledge_graph.add_node(
                    "health_event",
                    "health",
                    item["metric"],
                    item["message"],
                    1.0 if item["severity"] == "critical" else 0.7,
                    str(item["source"]),
                    evidence_ids,
                    origin_table="health_alerts",
                    origin_id=identity,
                    metadata={
                        key: value
                        for key, value in item.items()
                        if key not in {"id", "evidence_ids"}
                    },
                )
            )
            if item["severity"] == "critical":
                self.mind.append(
                    CATEGORY,
                    {key: value for key, value in item.items() if key != "id"},
                    source=SOURCE,
                    refs=evidence_ids,
                )
        if node_ids:
            self.knowledge_graph.auto_link_nodes(node_ids)
        return node_ids

    def get_recent_alerts(self, days: int = 7) -> list[dict[str, Any]]:
        if type(days) is not int or days < 0:
            raise ValueError("days must be a nonnegative integer")
        cutoff = datetime.now(UTC) - timedelta(days=days)
        rows = self.mind.entries(category="health_alert", limit=1000)
        result: list[dict[str, Any]] = []
        for row in rows:
            try:
                created = datetime.fromisoformat(str(row["created_at"]).replace("Z", "+00:00"))
                payload = row["payload"]
                observed = datetime.fromisoformat(
                    str(payload.get("observed_at", row["created_at"])).replace("Z", "+00:00")
                )
                if (
                    created.tzinfo is None
                    or observed.tzinfo is None
                    or observed.astimezone(UTC) < cutoff
                ):
                    continue
                result.append(row)
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
        return result

    def report_facts(self, analyzer_summary: dict[str, Any], alerts: list[Any]) -> dict[str, Any]:
        """Structured daily-report facts for the model author; never a sentence.

        README constraint 2 / audit TASK-004: this replaces the former
        template-generated report sentence. HealthScheduler folds this into
        an outreach intent; the model renders the actual words at dispatch.
        """
        status = analyzer_summary.get("summary", analyzer_summary.get("status"))
        normalized = [self._normalize(alert) for alert in alerts]
        return {
            "analyzer_status": status[:200] if isinstance(status, str) else None,
            "critical_metrics": list(
                dict.fromkeys(
                    item["metric"] for item in normalized if item["severity"] == "critical"
                )
            ),
            "notable_metrics": list(
                dict.fromkeys(
                    item["metric"]
                    for item in normalized
                    if item["severity"] in {"high", "warning", "moderate"}
                )
            ),
            "alert_count": len(normalized),
            "non_diagnostic": True,
        }

