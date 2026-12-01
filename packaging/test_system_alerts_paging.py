"""Paging contract for GET /v1/system-alerts (system_alerts.page + gateway).

纯本地：临时目录里的 JSONL 与本地网关，不联网、不读生产文件。
Run from packaging/: python3 -m unittest test_system_alerts_paging -v
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
import urllib.parse
from pathlib import Path

import system_alerts
import test_watch_gateway as twg


def _row(alert_id: str, created_at: float = 1.0, message: str = "m") -> dict:
    return {"id": alert_id, "level": "warning", "source": "system",
            "message": message, "created_at": created_at, "acknowledged": False}


class PageTests(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.root = Path(self._dir.name)
        self.path = self.root / "system-alerts.jsonl"

    def tearDown(self) -> None:
        self._dir.cleanup()

    def write_rows(self, rows: list[dict], newline: bytes = b"\n") -> None:
        self.path.write_bytes(b"".join(
            json.dumps(r, ensure_ascii=False).encode("utf-8") + newline for r in rows))

    def test_three_pages_follow_append_order_not_time_or_id(self) -> None:
        ids = ["z", " A+b ", "m", "sa-9", "B", "a", "q"]
        times = [9.0, 1.0, 5.0, 0.0, 7.0, 3.0, 2.0]
        self.write_rows([_row(i, t) for i, t in zip(ids, times)])
        seen, cursor, pages = [], None, 0
        while True:
            page = system_alerts.page(self.root, since=cursor, limit=3)
            self.assertEqual(set(page), {"alerts", "next_cursor", "has_more", "cursor_reset"})
            self.assertFalse(page["cursor_reset"])
            pages += 1
            seen += [r["id"] for r in page["alerts"]]
            if page["alerts"]:
                self.assertEqual(page["next_cursor"], page["alerts"][-1]["id"])
                cursor = page["next_cursor"]
            if not page["has_more"]:
                break
        self.assertEqual(pages, 3)
        self.assertEqual(seen, ids)

    def test_first_pull_starts_at_oldest_and_full_last_page_has_no_more(self) -> None:
        self.write_rows([_row(f"r{i}") for i in range(4)])
        first = system_alerts.page(self.root, limit=2)
        self.assertEqual([r["id"] for r in first["alerts"]], ["r0", "r1"])
        self.assertTrue(first["has_more"])
        last = system_alerts.page(self.root, since="r1", limit=2)
        self.assertEqual([r["id"] for r in last["alerts"]], ["r2", "r3"])
        self.assertEqual((last["next_cursor"], last["has_more"]), ("r3", False))
        caught_up = system_alerts.page(self.root, since="r3", limit=2)
        self.assertEqual(caught_up, {"alerts": [], "next_cursor": None,
                                     "has_more": False, "cursor_reset": False})

    def test_unknown_cursor_resets_to_oldest_even_when_empty(self) -> None:
        self.write_rows([_row("a"), _row("b")])
        page = system_alerts.page(self.root, since="gone", limit=1)
        self.assertEqual([r["id"] for r in page["alerts"]], ["a"])
        self.assertTrue(page["cursor_reset"])
        self.assertTrue(page["has_more"])
        empty = system_alerts.page(self.root / "absent", since="gone", limit=5)
        self.assertEqual(empty, {"alerts": [], "next_cursor": None,
                                 "has_more": False, "cursor_reset": True})

    def test_cursor_is_byte_exact(self) -> None:
        self.write_rows([_row("A"), _row("a"), _row(" a")])
        self.assertTrue(system_alerts.page(self.root, since="A ", limit=5)["cursor_reset"])
        page = system_alerts.page(self.root, since="A", limit=5)
        self.assertEqual([r["id"] for r in page["alerts"]], ["a", " a"])

    def test_record_rows_and_empty_message_and_crlf_are_accepted(self) -> None:
        a = system_alerts.record(self.root, message="", created_at=1.0)
        self.assertIsNotNone(a)
        self.assertEqual(system_alerts.page(self.root, limit=5)["alerts"][0]["message"], "")
        self.write_rows([_row("x"), _row("y")], newline=b"\r\n")
        self.assertEqual([r["id"] for r in system_alerts.page(self.root, limit=5)["alerts"]],
                         ["x", "y"])
        self.path.write_bytes(json.dumps(_row("u", message="a\u2028b")).encode("utf-8"))
        self.assertEqual(system_alerts.page(self.root, limit=5)["alerts"][0]["message"], "a\u2028b")

    def test_corrupt_ledgers_raise_instead_of_skipping(self) -> None:
        good = json.dumps(_row("ok")).encode("utf-8")
        bad_variants = [
            good + b"\n{broken\n",
            good + b"\n\n" + good.replace(b'"ok"', b'"ok2"') + b"\n",
            good + b"\n" + good + b"\n",
            b"\xff\xfe\n",
            good.replace(b'"created_at": 1.0', b'"created_at": NaN') + b"\n",
            good.replace(b'"created_at": 1.0', b'"created_at": true') + b"\n",
            good.replace(b'"acknowledged": false', b'"acknowledged": 0') + b"\n",
            good.replace(b'"id": "ok"', b'"id": 7') + b"\n",
            good.replace(b'"id": "ok"', b'"id": ""') + b"\n",
            b"[1, 2]\n",
        ]
        for blob in bad_variants:
            with self.subTest(blob=blob[:40]):
                self.path.write_bytes(blob)
                with self.assertRaises(system_alerts.SystemAlertsUnavailable):
                    system_alerts.page(self.root, limit=5)

    def test_directory_in_place_of_ledger_is_unavailable(self) -> None:
        self.path.mkdir()
        with self.assertRaises(system_alerts.SystemAlertsUnavailable):
            system_alerts.page(self.root, limit=5)

    def test_missing_ledger_is_a_valid_empty_page(self) -> None:
        self.assertEqual(system_alerts.page(self.root, limit=5),
                         {"alerts": [], "next_cursor": None, "has_more": False,
                          "cursor_reset": False})

    def test_limit_and_since_validation(self) -> None:
        for bad in (0, 101, True, 1.5, "3"):
            with self.subTest(limit=bad), self.assertRaises(ValueError):
                system_alerts.page(self.root, limit=bad)
        with self.assertRaises(ValueError):
            system_alerts.page(self.root, since=3, limit=5)

    def test_record_keeps_rows_with_unicode_line_separators(self) -> None:
        system_alerts.record(self.root, message="hello", created_at=1.0, alert_id="A")
        system_alerts.record(self.root, message="x\u2028y\u2029z\x85", created_at=2.0, alert_id="B")
        system_alerts.record(self.root, message="later", created_at=3.0, alert_id="C")
        page = system_alerts.page(self.root, limit=10)
        self.assertEqual([r["id"] for r in page["alerts"]], ["A", "B", "C"])
        self.assertEqual(page["alerts"][1]["message"], "x\u2028y\u2029z\x85")

    def test_record_never_writes_non_finite_time(self) -> None:
        for bad in (float("inf"), float("-inf"), float("nan")):
            self.assertIsNotNone(system_alerts.record(self.root, message="m", created_at=bad, now=5.0))
        self.assertNotIn(b"Infinity", self.path.read_bytes())
        self.assertNotIn(b"NaN", self.path.read_bytes())
        self.assertEqual(len(system_alerts.page(self.root, limit=10)["alerts"]), 3)

    def test_salvage_keeps_valid_rows_with_unicode_line_separators(self) -> None:
        legit = json.dumps(_row("legit", message="a\u2028b\u2029c"), ensure_ascii=False).encode("utf-8")
        self.path.write_bytes(legit + b"\n{broken\n")
        with self.assertRaises(system_alerts.SystemAlertsUnavailable):
            system_alerts.page(self.root, limit=10)
        self.assertIsNotNone(system_alerts.record(self.root, message="n", created_at=9.0, alert_id="new"))
        page = system_alerts.page(self.root, limit=10)
        self.assertEqual([r["id"] for r in page["alerts"]], ["legit", "new"])
        self.assertEqual(page["alerts"][0]["message"], "a\u2028b\u2029c")

    def test_next_record_heals_a_corrupt_ledger(self) -> None:
        good = json.dumps(_row("ok")).encode("utf-8")
        self.path.write_bytes(good + b"\n\n{broken\n"
                              + json.dumps(_row("inf")).replace('1.0', 'Infinity').encode("utf-8") + b"\n"
                              + good + b"\n")
        with self.assertRaises(system_alerts.SystemAlertsUnavailable):
            system_alerts.page(self.root, limit=10)
        self.assertIsNotNone(system_alerts.record(self.root, message="new", created_at=9.0, alert_id="new"))
        self.assertEqual([r["id"] for r in system_alerts.page(self.root, limit=10)["alerts"]], ["ok", "new"])


class GatewayPagingTests(unittest.TestCase):
    # 只借夹具，不继承：继承 GatewayCase 会把它的四十多条用例在本模块再跑一遍。
    _base_setup = twg.GatewayCase.setUp
    _base_teardown = twg.GatewayCase.tearDown
    call = twg.GatewayCase.call

    def setUp(self) -> None:
        self._base_setup()
        self.data_dir = Path(self.tmp) / "loop-data"
        self.data_dir.mkdir()
        self._old_root = os.environ.get("JARVIS_DATA_ROOT")
        os.environ["JARVIS_DATA_ROOT"] = str(self.data_dir)

    def tearDown(self) -> None:
        if self._old_root is None:
            os.environ.pop("JARVIS_DATA_ROOT", None)
        else:
            os.environ["JARVIS_DATA_ROOT"] = self._old_root
        self._base_teardown()

    def get(self, query: str = "") -> tuple[int, dict]:
        status, body, _ = self.call("GET", "/v1/system-alerts" + query, token=self.token)
        return status, json.loads(body)

    def write_rows(self, ids: list[str]) -> None:
        (self.data_dir / "system-alerts.jsonl").write_bytes(b"".join(
            json.dumps(_row(i)).encode("utf-8") + b"\n" for i in ids))

    def test_gateway_pages_through_backlog_with_four_fields(self) -> None:
        self.write_rows(["a", "b", "c", "d", "e"])
        status, first = self.get("?limit=2")
        self.assertEqual(status, 200)
        self.assertEqual([r["id"] for r in first["alerts"]], ["a", "b"])
        self.assertEqual({k: first[k] for k in ("next_cursor", "has_more", "cursor_reset")},
                         {"next_cursor": "b", "has_more": True, "cursor_reset": False})
        status, second = self.get("?limit=2&since=b")
        self.assertEqual([r["id"] for r in second["alerts"]], ["c", "d"])
        status, third = self.get("?limit=2&since=d")
        self.assertEqual(([r["id"] for r in third["alerts"]], third["has_more"]), (["e"], False))
        self.assertEqual(self.upstream.requests, [])

    def test_plus_and_space_round_trip_exactly(self) -> None:
        self.write_rows(["a+b", "a b", "tail"])
        status, page = self.get("?since=a+b")
        self.assertEqual((status, [r["id"] for r in page["alerts"]]), (200, ["a b", "tail"]))
        status, page = self.get("?since=" + urllib.parse.quote("a b"))
        self.assertEqual([r["id"] for r in page["alerts"]], ["tail"])
        status, page = self.get("?since=%20a")
        self.assertTrue(page["cursor_reset"])

    def test_invalid_queries_are_400(self) -> None:
        for query in ("?foo=1", "?limit=abc", "?limit=1&limit=2", "?since=a&since=b",
                      "?since", "?since=%FF", "?limit=%EF%BC%95", "?limit=" + "9" * 4301,
                      "?limit=1234567"):
            with self.subTest(query=query):
                self.assertEqual(self.call("GET", "/v1/system-alerts" + query,
                                           token=self.token)[0], 400)

    def test_corrupt_or_unreadable_ledger_is_503_not_empty_page(self) -> None:
        (self.data_dir / "system-alerts.jsonl").write_bytes(b"{broken\n")
        status, body, _ = self.call("GET", "/v1/system-alerts", token=self.token)
        self.assertEqual(status, 503)
        self.assertIn(b"system_alerts_unavailable", body)
        (self.data_dir / "system-alerts.jsonl").unlink()
        (self.data_dir / "system-alerts.jsonl").mkdir()
        self.assertEqual(self.call("GET", "/v1/system-alerts", token=self.token)[0], 503)

    def test_missing_ledger_is_200_empty_and_unknown_cursor_resets(self) -> None:
        status, page = self.get("?since=gone")
        self.assertEqual((status, page), (200, {"alerts": [], "next_cursor": None,
                                                "has_more": False, "cursor_reset": True}))


if __name__ == "__main__":
    unittest.main()
