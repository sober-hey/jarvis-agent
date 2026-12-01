"""Unit tests for the durable system-alert log behind GET /v1/system-alerts.

纯本地：临时目录里的 JSONL，不联网、不调用模型、不读生产文件。
Run from packaging/: python3 -m unittest test_system_alerts -v
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

import system_alerts


class SystemAlertsStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.root = Path(self._dir.name)

    def tearDown(self) -> None:
        self._dir.cleanup()

    def test_record_and_recent_ascending_with_contract_fields(self) -> None:
        a = system_alerts.record(self.root, level="critical", source="model",
                                 message="模型反复失败", created_at=1000.0)
        b = system_alerts.record(self.root, level="warning", source="gateway",
                                 message="网关失联", created_at=1001.0)
        self.assertIsNotNone(a)
        self.assertIsNotNone(b)
        self.assertEqual(set(a), {"id", "level", "source", "message", "created_at", "acknowledged"})
        rows = system_alerts.recent(self.root, limit=10)
        # 升序：旧→新，客户端把返回数组的 last 当增量游标
        self.assertEqual([r["id"] for r in rows], [a["id"], b["id"]])
        self.assertEqual(rows[0]["level"], "critical")
        self.assertEqual(rows[0]["created_at"], 1000.0)
        self.assertIs(rows[0]["acknowledged"], False)

    def test_since_returns_only_newer_entries(self) -> None:
        a = system_alerts.record(self.root, message="a", created_at=1.0)
        b = system_alerts.record(self.root, message="b", created_at=2.0)
        c = system_alerts.record(self.root, message="c", created_at=3.0)
        self.assertEqual([r["id"] for r in system_alerts.recent(self.root, since=a["id"])],
                         [b["id"], c["id"]])
        self.assertEqual([r["id"] for r in system_alerts.recent(self.root, since=b["id"])],
                         [c["id"]])
        self.assertEqual(system_alerts.recent(self.root, since=c["id"]), [])

    def test_since_unknown_or_blank_falls_back_to_recent(self) -> None:
        system_alerts.record(self.root, message="a", created_at=1.0)
        system_alerts.record(self.root, message="b", created_at=2.0)
        self.assertEqual(len(system_alerts.recent(self.root, since="does-not-exist", limit=5)), 2)
        self.assertEqual(len(system_alerts.recent(self.root, since="", limit=5)), 2)

    def test_limit_caps_returned_rows_keeping_newest(self) -> None:
        for i in range(5):
            system_alerts.record(self.root, message=f"m{i}", created_at=float(i))
        rows = system_alerts.recent(self.root, limit=2)
        self.assertEqual([r["message"] for r in rows], ["m3", "m4"])

    def test_capacity_is_bounded_and_keeps_newest(self) -> None:
        original = system_alerts.MAX_ALERTS
        try:
            system_alerts.MAX_ALERTS = 3
            for i in range(5):
                system_alerts.record(self.root, message=f"m{i}", created_at=float(i))
            rows = system_alerts.recent(self.root, limit=100)
            self.assertEqual([r["message"] for r in rows], ["m2", "m3", "m4"])
        finally:
            system_alerts.MAX_ALERTS = original

    def test_idempotent_when_alert_id_repeats(self) -> None:
        first = system_alerts.record(self.root, message="x", alert_id="fixed-1", created_at=1.0)
        second = system_alerts.record(self.root, message="x-again", alert_id="fixed-1", created_at=2.0)
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(system_alerts.recent(self.root, limit=10)), 1)

    def test_missing_store_is_empty_not_error(self) -> None:
        self.assertEqual(system_alerts.recent(Path(self._dir.name) / "absent", limit=10), [])

    def test_corrupt_lines_are_dropped_not_fatal(self) -> None:
        path = self.root / "system-alerts.jsonl"
        good = json.dumps({"id": "ok-1", "level": "info", "source": "system",
                           "message": "kept", "created_at": 1.0, "acknowledged": False})
        path.write_text("{not json}\n\n" + good + "\n{broken\n", encoding="utf-8")
        rows = system_alerts.recent(self.root, limit=10)
        self.assertEqual([r["id"] for r in rows], ["ok-1"])

    def test_record_never_raises_on_bad_root(self) -> None:
        # 传一个无法建目录的 root，record 必须吞掉异常返回 None，不能拖垮推送方。
        self.assertIsNone(system_alerts.record("/proc/definitely/not/writable", message="x"))

    def test_level_aliases_normalized(self) -> None:
        self.assertEqual(system_alerts.record(self.root, level="ERROR", message="x")["level"], "critical")
        self.assertEqual(system_alerts.record(self.root, level="notice", message="y")["level"], "warning")
        self.assertEqual(system_alerts.record(self.root, level="weird", message="z")["level"], "warning")

    def test_self_evaluate_shape(self) -> None:
        report = system_alerts.self_evaluate()
        self.assertEqual(report["module"], "system_alerts")
        self.assertGreaterEqual(report["max_alerts"], 50)
        self.assertIn("created_at", report["fields"])


class SystemAlertsPageTests(unittest.TestCase):
    """服务端分页读 page()：只补分页与错误语义，旧 recent() 行为原样保留。"""

    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.root = Path(self._dir.name)

    def tearDown(self) -> None:
        self._dir.cleanup()

    def test_missing_store_is_empty_page_not_error(self) -> None:
        self.assertEqual(system_alerts.page(Path(self._dir.name) / "absent"), ([], None))

    def test_read_failure_raises_instead_of_empty_page(self) -> None:
        # 把账本路径造成一个目录：read 抛 IsADirectoryError（真正的读失败）。
        # page 必须抛出，绝不回「成功空页」；旧 recent 仍吞异常回空列表。
        (self.root / "system-alerts.jsonl").mkdir()
        with self.assertRaises(OSError):
            system_alerts.page(self.root)
        self.assertEqual(system_alerts.recent(self.root), [])

    def test_initial_page_returns_newest_limit_ascending(self) -> None:
        for i in range(5):
            system_alerts.record(self.root, message=f"m{i}", created_at=float(i))
        rows, cursor = system_alerts.page(self.root, limit=2)
        self.assertEqual([r["message"] for r in rows], ["m3", "m4"])
        self.assertIsNone(cursor)

    def test_incremental_backlog_pages_forward_without_dropping_middle(self) -> None:
        recs = [system_alerts.record(self.root, message=f"m{i}", created_at=float(i))
                for i in range(5)]
        page1, cursor = system_alerts.page(self.root, since=recs[0]["id"], limit=2)
        self.assertEqual([r["message"] for r in page1], ["m1", "m2"])
        self.assertEqual(cursor, recs[2]["id"])
        page2, cursor2 = system_alerts.page(self.root, since=cursor, limit=2)
        self.assertEqual([r["message"] for r in page2], ["m3", "m4"])
        self.assertIsNone(cursor2)
        # 两页合起来 = since 之后的全部增量，中间那段没丢。
        self.assertEqual([r["message"] for r in page1 + page2], ["m1", "m2", "m3", "m4"])


class ModelAlertsHookTests(unittest.TestCase):
    """模型失败真正推送时，也应落到 system-alerts 账本（同一条告警可被客户端拉取）。"""

    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.root = Path(self._dir.name)

    def tearDown(self) -> None:
        self._dir.cleanup()

    def test_note_failure_records_alert_when_threshold_reached(self) -> None:
        import model_alerts

        # 第一次失败：不推、不落账。
        self.assertFalse(model_alerts.note_failure(self.root, "m1", "rate_limited", now=1000.0))
        self.assertEqual(system_alerts.recent(self.root, limit=10), [])
        # 第二次（同窗口同 key）：达到 FIRST_AT=2，推 + 落账。Bark 传输用桩替代。
        import sys
        import types

        stub = types.ModuleType("spend_notify")
        sent = []
        stub.send_text = lambda *a, **k: sent.append((a, k))  # noqa: E731
        sys.modules["spend_notify"] = stub
        try:
            pushed = model_alerts.note_failure(
                self.root, "m1", "rate_limited", detail="http 429", now=1100.0)
        finally:
            sys.modules.pop("spend_notify", None)
        self.assertTrue(pushed)
        self.assertEqual(len(sent), 1)
        rows = system_alerts.recent(self.root, limit=10)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source"], "model")
        self.assertEqual(rows[0]["level"], "critical")
        self.assertIn("rate_limited", rows[0]["message"])
        self.assertEqual(rows[0]["created_at"], 1100.0)


if __name__ == "__main__":
    unittest.main()
