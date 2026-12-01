"""R3 red-team regressions: local forwarding identity, strict URLs, unknown outcomes."""
from __future__ import annotations

import concurrent.futures
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import watch_gateway as wg
import shortcut_studio as ss
from test_watch_api_r1 import R1Case, UUID_A, JSON_H


class AttemptRaceTests(R1Case):
    def test_interleaved_different_prompts_cannot_confirm_each_other(self):
        entered = {p: threading.Event() for p in ("first", "second")}
        release = {p: threading.Event() for p in entered}

        def forward(method, path, **kwargs):
            prompt = json.loads(kwargs["body"])["prompt"]
            entered[prompt].set()
            if not release[prompt].wait(5):
                raise RuntimeError("test release timed out")
            return 200, JSON_H, b'{"ok":true}'

        with mock.patch.object(self.gateway, "forward", side_effect=forward):
            with concurrent.futures.ThreadPoolExecutor(2) as pool:
                a = pool.submit(self.chat, UUID_A, "first")
                try:
                    self.assertTrue(entered["first"].wait(5))
                    b = pool.submit(self.chat, UUID_A, "second")
                    self.assertTrue(entered["second"].wait(5))
                    release["first"].set()
                    self.assertEqual(a.result(5)[0], 200)
                    con = sqlite3.connect(self.state_dir / "chat-origin.sqlite")
                    try:
                        rows = con.execute("SELECT prompt_sha, status FROM origin ORDER BY ts").fetchall()
                    finally:
                        con.close()
                    self.assertEqual(len(rows), 2, rows)
                    self.assertEqual([r[1] for r in rows], ["confirmed", "pending"])
                    now = time.time()
                    entries = [{"id": i, "role": "user", "content": p, "timestamp": now}
                               for i, p in enumerate(("first", "second"), 1)]
                    self.assertTrue(all("source_device_id" not in row
                                        for row in self.gateway.chat_origin.annotate(entries)))
                    release["second"].set()
                    self.assertEqual(b.result(5)[0], 200)
                    self.assertTrue(all("source_device_id" not in row
                                        for row in self.gateway.chat_origin.annotate(entries)))
                finally:
                    for event in release.values():
                        event.set()


class OriginIdentityTests(unittest.TestCase):
    def test_all_settlements_touch_only_the_forwarding_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = wg.ChatOrigin(Path(tmp) / "origin.sqlite")
            ids = [store.record(UUID_A, "watch-1", "same") for _ in range(3)]
            self.assertEqual(len(set(ids)), 3)
            store.confirm(ids[0], "watch-1")
            store.mark_unconfirmed(ids[1], "watch-1")
            store.discard(ids[2], "watch-1")
            # An upstream attempt_id is never a valid local settlement key.
            store.discard(UUID_A, "watch-1")
            with sqlite3.connect(store.path) as con:
                rows = dict(con.execute("SELECT origin_id, status FROM origin"))
            self.assertEqual(rows, {ids[0]: "confirmed", ids[1]: "unconfirmed"})

    def test_conflict_survives_other_record_discard(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = wg.ChatOrigin(Path(tmp) / "origin.sqlite")
            first = store.record(UUID_A, "watch-1", "first")
            second = store.record(UUID_A, "watch-1", "second")
            store.confirm(first, "watch-1")
            store.discard(second, "watch-1")
            row = store.annotate([{"role": "user", "content": "first", "timestamp": time.time()}])[0]
            self.assertNotIn("source_device_id", row)

    def test_legacy_confirmed_rows_migrate_as_unconfirmed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "origin.sqlite"
            with sqlite3.connect(path) as con:
                con.execute("CREATE TABLE origin(attempt_id TEXT PRIMARY KEY, device_id TEXT NOT NULL, "
                            "prompt_sha TEXT NOT NULL, ts REAL NOT NULL, status TEXT NOT NULL)")
                con.execute("INSERT INTO origin VALUES(?,?,?,?,?)", (UUID_A, "watch-1", "abc", time.time(), "confirmed"))
            store = wg.ChatOrigin(path)
            store.count()
            with sqlite3.connect(path) as con:
                self.assertEqual(con.execute("SELECT origin_id, status FROM origin").fetchall(),
                                 [("legacy:" + UUID_A, "unconfirmed")])
            self.assertIsNotNone(store.record(UUID_A, "watch-1", "new"))


class StrictUrlTests(unittest.TestCase):
    def test_ip_literals_and_malformed_authorities_are_rejected(self):
        bad = ("http://[::1]junk/", "http://[::1]junk:80/", "http://[::1]/",
               "https://[2001:db8::1]:443/x", "http://127.0.0.1/", "http://192.168.1.1/",
               "http://2130706433/", "http://127.1/", "http://0177.0.0.1/", "http://0x7f000001/",
               "https://a..example/", "https://.example/", "https://example./",
               "https://bad-.example/", "https://_bad.example/", "https://example.com:080/",
               "https://example.com:/", "https://example.com/?", "https://example.com/#")
        for url in bad:
            with self.subTest(url=url):
                with self.assertRaises(ss.PlanRejected):
                    ss.validate_action({"identifier": "is.workflow.actions.openurl",
                                        "params": {"WFInput": url}})

    def test_domain_idna_and_scheme_case_normalization_is_preserved(self):
        for value, expected in (("HTTP://Example.COM/X", "http://example.com/X"),
                                ("https://例え.jp/x", "https://xn--r8jz45g.jp/x"),
                                ("https://example.com:8443/x?q=1#f", "https://example.com:8443/x?q=1#f")):
            out = ss.validate_action({"identifier": "is.workflow.actions.openurl",
                                      "params": {"WFInput": value}})
            self.assertEqual(out["params"]["WFInput"], expected)


class UnexpectedOutcomeTests(R1Case):
    def test_unexpected_exceptions_are_unconfirmed_and_propagate(self):
        # Invoke the real dispatch without a socket thread swallowing BaseException.
        for error in (RuntimeError("upstream bug"), KeyboardInterrupt(), SystemExit(3)):
            with self.subTest(error=type(error).__name__):
                handler = object.__new__(wg.Handler)
                handler.gateway = self.gateway
                handler.path = "/v1/chat"
                handler.headers = {"Content-Type": "application/json"}
                handler._client_ip = lambda: "127.0.0.1"
                handler._bearer = lambda: self.token
                handler._read_body = lambda limit: json.dumps({"prompt": "unknown", "attempt_id": UUID_A}).encode()
                with mock.patch.object(self.gateway, "forward", side_effect=error):
                    with self.assertRaises(type(error)) as caught:
                        handler._dispatch("POST")
                self.assertIs(caught.exception, error)
                with sqlite3.connect(self.state_dir / "chat-origin.sqlite") as con:
                    states = con.execute("SELECT status FROM origin").fetchall()
                self.assertTrue(states)
                self.assertTrue(all(row == ("unconfirmed",) for row in states), states)
                self.assertIsNone(handler._origin_ctx)


if __name__ == "__main__":
    unittest.main()
