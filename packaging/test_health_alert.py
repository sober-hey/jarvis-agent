"""Synthetic alert manager behavior using real isolated SQLite ledgers."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import product_home
from health_alert import HealthAlertManager
from health_rules import HealthAlert
from knowledge_graph import KnowledgeGraph
from test_vision import assert_evaluation


class HealthAlertTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"], prefix="health-alert-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.allowed = patch.object(product_home, "protected_paths", return_value=())
        self.allowed.start()
        self.addCleanup(self.allowed.stop)
        self.graph = KnowledgeGraph(self.root)
        self.manager = HealthAlertManager(self.root, self.graph)

    def test_self_evaluate_describes_partial_persistence_and_no_delivery(self):
        report = assert_evaluation(self, self.manager.self_evaluate, "health_alert")
        text = " ".join(report["known_limitations"])
        for term in ("critical", "1000", "去重", "送达"):
            self.assertIn(term, text)

    def test_only_critical_in_mind_all_alerts_in_graph_with_provenance(self):
        now = datetime.now(UTC).isoformat()
        alerts = [
            dict(
                id="fixture-" + severity,
                severity=severity,
                metric="sleep",
                message="合成提醒",
                observed_at=now,
                evidence_ids=["fixture-ref"],
            )
            for severity in ("critical", "warning", "info")
        ]
        node_ids = self.manager.process_alerts(alerts)
        self.assertEqual(len(node_ids), 3)
        self.assertTrue(all(isinstance(identity, str) and identity for identity in node_ids))
        nodes = self.graph.get_all_nodes()
        self.assertEqual(len(nodes), 3)
        self.assertEqual({n["id"] for n in nodes}, set(node_ids))
        self.assertEqual({n["node_type"] for n in nodes}, {"health_event"})
        rows = self.manager.mind.entries(category="health_alert", limit=10)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["refs"], ["fixture-ref"])
        self.assertEqual(rows[0]["payload"]["severity"], "critical")
        self.assertEqual(len(self.manager.get_recent_alerts()), 1)

    def test_recent_alerts_use_observed_time_and_ignore_malformed_rows(self):
        now = datetime.now(UTC)
        for observed in (
            (now - timedelta(days=20)).isoformat(),
            "invalid",
            now.replace(tzinfo=None).isoformat(),
            now.isoformat(),
        ):
            self.manager.mind.append("health_alert", {"observed_at": observed}, source="fixture")
        rows = self.manager.get_recent_alerts(days=7)
        self.assertEqual(len(rows), 1)
        for days in (True, -1, 1.5):
            with self.assertRaises(ValueError):
                self.manager.get_recent_alerts(days)

    def test_normalization_accepts_dataclass_and_sanitizes_non_json_values(self):
        alert = HealthAlert("warning", "sleep", "合成提醒", 4, 5)
        item = self.manager._normalize(alert)
        self.assertEqual(item["value"], 4)
        self.assertEqual(item["threshold"], 5)
        unsafe = self.manager._normalize(
            dict(severity="critical", metric="sleep", value=float("nan"), observed_at="naive")
        )
        self.assertNotIn("value", unsafe)
        self.assertIsNotNone(datetime.fromisoformat(unsafe["observed_at"]).utcoffset())
        with self.assertRaises(ValueError):
            self.manager._normalize(42)

    def test_report_facts_are_bounded_structured_and_do_not_write(self):
        before = self.manager.mind.entries(category="health_alert", limit=10)
        facts = self.manager.report_facts(
            {"summary": "合成状态" * 100}, [dict(severity="critical", metric="sleep")]
        )
        self.assertLessEqual(len(facts["analyzer_status"]), 200)
        self.assertEqual(facts["critical_metrics"], ["sleep"])
        self.assertTrue(facts["non_diagnostic"])
        self.assertEqual(facts["alert_count"], 1)
        self.assertEqual(self.manager.mind.entries(category="health_alert", limit=10), before)
        self.assertEqual(self.graph.get_all_nodes(), [])

    def test_graph_failure_does_not_claim_alert_persisted(self):
        with patch.object(
            self.graph, "add_node", side_effect=RuntimeError("synthetic graph failure")
        ):
            with self.assertRaises(RuntimeError):
                self.manager.process_alerts([dict(severity="critical", metric="sleep")])
        self.assertEqual(self.manager.mind.entries(category="health_alert", limit=10), [])

    def test_process_alerts_uses_bounded_incremental_linking_not_whole_graph(self):
        """Audit MEM-005: the alert hot path must never call auto_link()."""
        with (
            patch.object(self.graph, "auto_link") as whole_graph,
            patch.object(
                self.graph, "auto_link_nodes", wraps=self.graph.auto_link_nodes
            ) as incremental,
        ):
            node_ids = self.manager.process_alerts(
                [dict(severity="warning", metric="sleep", message="m")]
            )
        whole_graph.assert_not_called()
        incremental.assert_called_once_with(node_ids)

    def test_process_alerts_with_no_alerts_skips_linking_entirely(self):
        with patch.object(self.graph, "auto_link_nodes") as incremental:
            self.assertEqual(self.manager.process_alerts([]), [])
        incremental.assert_not_called()


if __name__ == "__main__":
    unittest.main()
