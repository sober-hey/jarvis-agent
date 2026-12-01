"""R1 server contract tests: shortcut routes, origin device id.

Fake upstream, fake LLM and fake signer only: no real model, no real
``shortcuts sign`` and no production state is touched.

Run from packaging/: python3 -m pytest test_watch_api_r1.py -q
"""
from __future__ import annotations

import json
import os
import re
import hashlib
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import shortcut_studio as ss  # noqa: E402
import watch_gateway as wg  # noqa: E402
from watch_chat_origin import ChatOrigin  # noqa: E402

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeUpstream:
    def __init__(self) -> None:
        self.requests: list = []
        self.response = (200, {"Content-Type": "application/json"}, b'{"ok":true}')
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                return

            def _any(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                outer.requests.append({"method": self.command, "path": self.path, "body": body})
                status, headers, payload = outer.response
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = _any
            do_POST = _any

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


UUID_A = "12345678-1234-4123-8123-1234567890ab"
UUID_B = "22345678-1234-4123-8123-1234567890ab"
UUID_C = "32345678-1234-4123-8123-1234567890ab"
JSON_H = {"Content-Type": "application/json"}


def fake_signer(unsigned: str, signed: str) -> None:
    Path(signed).write_bytes(b"AEA1" + Path(unsigned).read_bytes() + b"\0" * 10000)


def plan(text="该喝水了"):
    return json.dumps({
        "name": "喝水", "summary": "通知",
        "actions": [{"identifier": "is.workflow.actions.notification",
                     "params": {"WFNotificationActionTitle": "喝水", "WFNotificationActionBody": text}}],
    }, ensure_ascii=False)


class R1Case(unittest.TestCase):
    """Own base (not GatewayCase) so the 56 existing gateway tests are not re-collected."""

    llm_text = None

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="wg-r1-")
        self.devices_path = Path(self.tmp) / "watch-devices.json"
        self.state_dir = Path(self.tmp) / "state"
        self.state_dir.mkdir(mode=0o700)
        self.upstream = FakeUpstream()
        self.token = "test-token-" + os.urandom(8).hex()
        self.phone_token = "phone-token-" + os.urandom(8).hex()
        sha = lambda t: hashlib.sha256(t.encode()).hexdigest()  # noqa: E731
        self.devices_path.write_text(json.dumps({"devices": [
            {"device_id": "watch-1", "name": "test", "kind": "watch", "sha256": sha(self.token),
             "created_at": 0, "revoked_at": None},
            {"device_id": "phone-1", "name": "phone", "kind": "phone", "sha256": sha(self.phone_token),
             "created_at": 0, "revoked_at": None}]}), encoding="utf-8")
        os.chmod(self.devices_path, 0o600)
        self.gateway = wg.Gateway(
            devices=wg.DeviceStore(str(self.devices_path)),
            pairs=wg.PairCodes(str(self.state_dir)),
            upstream="127.0.0.1:%d" % self.upstream.port)
        self.server = wg.make_server(self.gateway, "127.0.0.1:0")
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]
        self.llm_calls = []
        self.llm_text = plan()

        def llm(messages):
            self.llm_calls.append(messages)
            if isinstance(self.llm_text, Exception):
                raise self.llm_text
            return self.llm_text

        self.shortcut_dir = Path(self.tmp) / "shortcuts"
        self.gateway.shortcuts = ss.ShortcutStudio(self.shortcut_dir, llm=llm, signer=fake_signer)

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.upstream.close()

    def call(self, method, path, body=None, token=None, headers=None):
        hdrs = dict(headers or {})
        if token is not None:
            hdrs["Authorization"] = "Bearer " + token
        if body is not None:
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(self.base + path, data=body, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), dict(exc.headers)

    def gen(self, prompt="提醒我喝水", token=None, extra=None):
        body = {"prompt": prompt}
        body.update(extra or {})
        return self.call("POST", "/v1/shortcuts/generate", json.dumps(body, ensure_ascii=False).encode(),
                         token=token or self.token)

    def chat(self, attempt, prompt, token=None, extra=None):
        body = {"prompt": prompt, "attempt_id": attempt}
        body.update(extra or {})
        return self.call("POST", "/v1/chat", json.dumps(body).encode(), token=token or self.token)

    def timeline(self, entries, token=None):
        self.upstream.response = (200, JSON_H, json.dumps({"entries": entries}).encode())
        status, body, _ = self.call("GET", "/v1/timeline", token=token or self.token)
        self.assertEqual(status, 200)
        return json.loads(body)["entries"]


class ShortcutRouteTests(R1Case):
    def test_generate_requires_bearer_but_download_and_health_are_anonymous(self):
        status, _, _ = self.call("POST", "/v1/shortcuts/generate", b'{"prompt":"x"}')
        self.assertEqual(status, 401)
        status, _, _ = self.call("POST", "/v1/shortcuts/generate", b'{"prompt":"x"}', token="wrong-token")
        self.assertEqual(status, 401)
        self.assertEqual(self.llm_calls, [])
        status, body, _ = self.gen()
        self.assertEqual(status, 200, body)
        out = json.loads(body)
        # no Authorization header on download and health
        status, data, headers = self.call("GET", "/" + out["file"])
        self.assertEqual(status, 200)
        status, body, _ = self.call("GET", "/v1/shortcuts/health")
        self.assertEqual(status, 200)

    def test_generate_download_roundtrip_and_headers(self):
        status, body, headers = self.gen()
        self.assertEqual(status, 200, body)
        out = json.loads(body)
        self.assertEqual(set(out), {"name", "file", "actions", "summary", "actions_detail", "triggers", "unsupported_capabilities", "import_questions", "planner"})
        self.assertRegex(out["file"], r"^v1/shortcuts/files/[0-9a-f]{32}\.shortcut$")
        self.assertEqual(out["actions"], ["notification"])
        self.assertEqual(headers["Cache-Control"], "no-store")
        status, data, headers = self.call("GET", "/" + out["file"])
        self.assertEqual(status, 200)
        self.assertGreater(len(data), 10000)
        self.assertEqual(data[:4], b"AEA1")
        self.assertEqual(headers["Content-Type"], "application/octet-stream")
        self.assertEqual(headers["Content-Disposition"], 'attachment; filename="jarvis.shortcut"')
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["Content-Length"], str(len(data)))
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(self.upstream.requests, [])  # never touches the upstream

    def test_download_never_requires_or_reads_bearer(self):
        out = json.loads(self.gen()[1])
        status, _, _ = self.call("GET", "/" + out["file"], token="garbage")
        self.assertEqual(status, 200)

    def test_file_id_traversal_and_malformed_ids_are_404(self):
        outside = Path(self.tmp) / "outside.shortcut"
        outside.write_bytes(b"TOPSECRET")
        self.gen()
        bad = [
            "..%2foutside", "../outside", "..%2f..%2fetc%2fpasswd", "%2e%2e/outside",
            "a" * 31, "a" * 33, "A" * 32, "g" * 32, "0" * 32 + "%0a", "0" * 32 + "/../x",
        ]
        for ident in bad:
            with self.subTest(ident=ident):
                status, body, _ = self.call("GET", "/v1/shortcuts/files/%s.shortcut" % ident)
                self.assertEqual(status, 404)
                self.assertNotIn(b"TOPSECRET", body)
        # a literal slash cannot reach another directory either
        status, body, _ = self.call("GET", "/v1/shortcuts/files/../outside.shortcut")
        self.assertEqual(status, 404)
        self.assertNotIn(b"TOPSECRET", body)

    def test_missing_and_expired_files_return_404_with_message(self):
        expected = {"error": "文件已过期，请重新生成"}
        status, body, _ = self.call("GET", "/v1/shortcuts/files/%s.shortcut" % ("0" * 32))
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body), expected)
        out = json.loads(self.gen()[1])
        path = self.shortcut_dir / out["file"].rsplit("/", 1)[1]
        old = time.time() - 25 * 3600
        os.utime(path, (old, old))
        status, body, _ = self.call("GET", "/" + out["file"])
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body), expected)
        self.assertFalse(path.exists())

    def test_generate_is_rate_limited_per_device(self):
        statuses = [self.gen()[0] for _ in range(wg.RATE_LIMITS["shortcut_generate"] + 2)]
        self.assertEqual(statuses[:wg.RATE_LIMITS["shortcut_generate"]], [200] * wg.RATE_LIMITS["shortcut_generate"])
        self.assertEqual(statuses[-1], 429)
        status, _, headers = self.gen()
        self.assertEqual(status, 429)
        self.assertIn("Retry-After", headers)
        # another device is not affected
        self.assertEqual(self.gen(token=self.phone_token)[0], 200)

    def test_download_is_rate_limited_per_ip(self):
        path = "/v1/shortcuts/files/%s.shortcut" % ("1" * 32)
        limit = wg.RATE_LIMITS["shortcut_file_miss"]
        statuses = [self.call("GET", path)[0] for _ in range(limit + 3)]
        self.assertEqual(statuses[:limit], [404] * limit)
        self.assertEqual(statuses[-1], 429)

    def test_generate_rejects_bad_bodies(self):
        for body in (b"not json", b"[]", b'{"prompt": 5}', b'{"prompt": ""}', b'{"prompt":"x","name":5}', b"{}"):
            with self.subTest(body=body):
                status, resp, _ = self.call("POST", "/v1/shortcuts/generate", body, token=self.token)
                self.assertEqual(status, 400)
                self.assertIn("error", json.loads(resp))
        status, _, _ = self.call("POST", "/v1/shortcuts/generate", b"x" * 200_000, token=self.phone_token)
        self.assertEqual(status, 413)

    def test_generate_error_never_leaks_internals(self):
        # 拼出来，避免源码里出现密钥形状的字面量（SECRET-GATE 会拦）。
        secret = "sk-" + "SECRET-should-not-appear"
        self.llm_text = RuntimeError("HTTP 401 Bearer " + secret)

        def failing_signer(unsigned, signed):
            raise ss.StudioError(502, "sign_failed", ss.MSG_SIGN_FAILED)

        status, body, _ = self.gen()
        self.assertEqual(status, 200)  # LLM failure -> rules fallback
        self.assertNotIn(secret.encode(), body)
        self.gateway.shortcuts = ss.ShortcutStudio(self.shortcut_dir, llm=lambda m: plan(), signer=failing_signer)
        status, body, _ = self.gen()
        self.assertEqual(status, 502)
        text = body.decode()
        self.assertNotIn("/Users", text)
        self.assertNotIn("Traceback", text)

    def test_off_whitelist_plan_still_returns_signed_rule_file(self):
        self.llm_text = json.dumps({"actions": [{"identifier": "is.workflow.actions.runshellscript",
                                                 "params": {"Script": "id"}}]})
        status, body, _ = self.gen("提醒我喝水")
        self.assertEqual(status, 200)
        out = json.loads(body)
        self.assertNotIn("runshellscript", out["actions"])
        status, health, _ = self.call("GET", "/v1/shortcuts/health")
        self.assertEqual(json.loads(health)["planner"], "rules")

    def test_health_shape_planner_and_sign(self):
        status, body, _ = self.call("GET", "/v1/shortcuts/health")
        self.assertEqual(status, 200)
        h = json.loads(body)
        self.assertIs(h["ok"], True)
        self.assertIs(h["sign"], True)
        self.assertIs(h["llm"], True)
        self.gen()
        h = json.loads(self.call("GET", "/v1/shortcuts/health")[1])
        self.assertEqual(h["planner"], "llm")

    def test_revoked_device_cannot_generate(self):
        self.assertTrue(self.gateway.devices.revoke("watch-1"))
        self.assertEqual(self.gen()[0], 401)

    def test_old_routes_unchanged(self):
        self.assertEqual(self.call("GET", "/v1/shortcuts/other")[0], 404)
        self.assertEqual(self.call("GET", "/v1/shortcuts/generate")[0], 404)
        self.assertEqual(self.call("POST", "/v1/shortcuts/health", b"{}")[0], 404)


class OriginDeviceTests(R1Case):
    def test_mismatched_source_device_id_is_409_and_not_forwarded(self):
        status, body, _ = self.chat(UUID_A, "hi", extra={"source_device_id": "phone-1"})
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(body)["code"], "device_mismatch")
        self.assertEqual(self.upstream.requests, [])

    def test_matching_source_device_id_is_accepted_and_not_sent_upstream(self):
        status, _, _ = self.chat(UUID_A, "hi", extra={"source_device_id": "watch-1"})
        self.assertEqual(status, 200)
        sent = json.loads(self.upstream.requests[-1]["body"])
        self.assertEqual(sent, {"prompt": "hi", "attempt_id": UUID_A, "source_channel": "voice"})

    def test_old_client_without_field_forwards_exactly_as_before(self):
        status, _, _ = self.chat(UUID_A, "hi")
        self.assertEqual(status, 200)
        sent = json.loads(self.upstream.requests[-1]["body"])
        self.assertEqual(sent, {"prompt": "hi", "attempt_id": UUID_A, "source_channel": "voice"})

    def test_bad_types_and_unknown_fields_still_rejected(self):
        for extra in ({"source_device_id": 5}, {"source_device_id": ["watch-1"]}, {"source_device_id": ""},
                      {"source_device_id": "x" * 200}, {"source_channel": "web"}, {"other": 1}):
            with self.subTest(extra=extra):
                self.assertEqual(self.chat(UUID_A, "hi", extra=extra)[0], 400)
        self.assertEqual(self.upstream.requests, [])
        # null means "not provided"
        self.assertEqual(self.chat(UUID_A, "hi", extra={"source_device_id": None})[0], 200)

    def test_timeline_echoes_origin_device_for_the_turn_pair(self):
        self.chat(UUID_A, "来自手表", token=self.token)
        self.chat(UUID_B, "来自手机", token=self.phone_token)
        now = time.time()
        rows = self.timeline([
            {"id": 1, "role": "user", "content": "来自手表", "timestamp": now, "source_channel": "voice"},
            {"id": 2, "role": "assistant", "content": "好的A", "timestamp": now, "source_channel": "voice"},
            {"id": 3, "role": "user", "content": "来自手机", "timestamp": now + 1, "source_channel": "voice"},
            {"id": 4, "role": "assistant", "content": "好的B", "timestamp": now + 1, "source_channel": "voice"},
            {"id": 5, "role": "user", "content": "电脑上敲的", "timestamp": now + 2, "source_channel": "web"},
        ])
        self.assertEqual([r.get("source_device_id") for r in rows], ["watch-1", "watch-1", "phone-1", "phone-1", None])
        self.assertNotIn("source_device_id", rows[4])

    def test_proactive_rows_never_carry_a_device(self):
        self.chat(UUID_A, "你好", token=self.token)
        now = time.time()
        rows = self.timeline([
            {"id": 1, "role": "user", "content": "你好", "timestamp": now, "source_channel": "voice"},
            {"id": 2, "role": "assistant", "content": "主动消息", "timestamp": now,
             "source_channel": "jarvis_proactive", "source_device_id": "watch-1"},
        ])
        self.assertEqual(rows[0].get("source_device_id"), "watch-1")
        self.assertNotIn("source_device_id", rows[1])

    def test_timeline_without_any_origin_is_identical_to_before(self):
        entries = [{"id": 1, "role": "user", "content": "hi", "timestamp": 1.0, "source_channel": "web",
                    "secret_field": "x"}]
        rows = self.timeline(entries)
        self.assertEqual(rows, [{"id": 1, "role": "user", "content": "hi", "timestamp": 1.0,
                                 "source_channel": "web"}])

    def test_identical_prompts_from_two_devices_are_not_annotated(self):
        # R2 (red-team #7): same digest + several devices in the window is ambiguous,
        # so no row is annotated and the client keeps its old approximation.
        self.chat(UUID_A, "在吗", token=self.token)
        time.sleep(0.05)
        self.chat(UUID_B, "在吗", token=self.phone_token)
        now = time.time()
        rows = self.timeline([
            {"id": 1, "role": "user", "content": "在吗", "timestamp": now},
            {"id": 2, "role": "assistant", "content": "r1", "timestamp": now},
            {"id": 3, "role": "user", "content": "在吗", "timestamp": now + 1},
            {"id": 4, "role": "assistant", "content": "r2", "timestamp": now + 1},
        ])
        self.assertEqual([r.get("source_device_id") for r in rows], [None, None, None, None])

    def test_old_unrelated_rows_are_not_attributed(self):
        self.chat(UUID_A, "老问题", token=self.token)
        rows = self.timeline([
            {"id": 1, "role": "user", "content": "老问题", "timestamp": time.time() - 86400},
            {"id": 2, "role": "assistant", "content": "r", "timestamp": time.time() - 86400},
        ])
        self.assertNotIn("source_device_id", rows[0])

    def test_origin_survives_gateway_restart(self):
        self.chat(UUID_A, "持久化", token=self.token)
        db = self.state_dir / "chat-origin.sqlite"
        self.assertTrue(db.exists())
        self.assertEqual(oct(db.stat().st_mode & 0o777), "0o600")
        self.gateway.chat_origin = ChatOrigin(db)
        now = time.time()
        rows = self.timeline([{"id": 1, "role": "user", "content": "持久化", "timestamp": now}])
        self.assertEqual(rows[0].get("source_device_id"), "watch-1")

    def test_origin_store_is_bounded(self):
        store = ChatOrigin(Path(self.tmp) / "o.sqlite", max_rows=20)
        for i in range(60):
            store.record("%08d-1234-4123-8123-1234567890ab" % i, "watch-1", "p%d" % i)
        self.assertLessEqual(store.count(), 20)

    def test_origin_failure_never_breaks_chat(self):
        class Broken:
            def record(self, *a, **k):
                raise OSError("disk full")

            def annotate(self, entries):
                raise OSError("disk full")

        self.gateway.chat_origin = Broken()
        self.assertEqual(self.chat(UUID_A, "hi")[0], 200)
        self.upstream.response = (200, JSON_H, json.dumps({"entries": [{"id": 1, "role": "user", "content": "hi"}]}).encode())
        self.assertEqual(self.call("GET", "/v1/timeline", token=self.token)[0], 200)


class PushIsOutOfScopeTests(R1Case):
    def test_no_push_routes_exist(self):
        self.assertEqual(self.call("POST", "/v1/push/register", b"{}", token=self.token)[0], 404)
        self.assertEqual(self.call("GET", "/v1/health")[0], 200)
        self.assertNotIn(b"push", self.call("GET", "/v1/health")[1])


if __name__ == "__main__":
    unittest.main()
