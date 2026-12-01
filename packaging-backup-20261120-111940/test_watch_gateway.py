"""contract tests for the device-token watch gateway.

Every test runs against a local fake upstream that records what it received; no
real model, no real JARVIS process and no production files are touched. The 15
numbered groups follow the acceptance list in docs/handoff/03_接口接入文档.md §7.

Run from packaging/: python3 -m unittest test_watch_gateway -v
"""
from __future__ import annotations

import importlib
import json
import os
import re
import stat
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import watch_gateway as wg

VALID_UUID = "12345678-1234-4123-8123-1234567890ab"


class _RecordingRequest:
    def __init__(self) -> None:
        self.sent = b""

    def sendall(self, data: bytes) -> None:
        self.sent += data

    def close(self) -> None:
        pass


class FakeUpstream:
    """Records requests; replies from a queue of (status, headers, body)."""

    def __init__(self) -> None:
        self.requests: list[dict[str, object]] = []
        self.response: tuple[int, dict[str, str], bytes] = (200, {"Content-Type": "application/json"}, b'{"ok":true}')
        self.delay = 0.0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: object) -> None:  # noqa: A003
                return

            def _any(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                outer.requests.append(
                    {
                        "method": self.command,
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": body,
                    }
                )
                if outer.delay:
                    time.sleep(outer.delay)
                status, headers, payload = outer.response
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = _any  # noqa: N815
            do_POST = _any  # noqa: N815

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class GatewayCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="wg-test-")
        self.devices_path = Path(self.tmp) / "watch-devices.json"
        self.state_dir = Path(self.tmp) / "state"
        self.state_dir.mkdir(mode=0o700)
        self.upstream = FakeUpstream()

        self.token = "test-token-" + os.urandom(8).hex()          # watch token
        self.phone_token = "phone-token-" + os.urandom(8).hex()   # phone token
        _hash = __import__("hashlib").sha256
        self.devices_path.write_text(
            json.dumps({"devices": [
                {"device_id": "watch-1", "name": "test", "kind": "watch",
                 "sha256": _hash(self.token.encode()).hexdigest(), "created_at": 0, "revoked_at": None},
                {"device_id": "phone-1", "name": "phone", "kind": "phone",
                 "sha256": _hash(self.phone_token.encode()).hexdigest(), "created_at": 0, "revoked_at": None},
            ]}),
            encoding="utf-8",
        )
        os.chmod(self.devices_path, 0o600)

        self.gateway = wg.Gateway(
            devices=wg.DeviceStore(str(self.devices_path)),
            pairs=wg.PairCodes(str(self.state_dir)),
            upstream=f"127.0.0.1:{self.upstream.port}",
        )
        self.server = wg.make_server(self.gateway, "127.0.0.1:0")
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.upstream.close()

    def call(self, method: str, path: str, body: bytes | None = None,
             token: str | None = None, headers: dict[str, str] | None = None) -> tuple[int, bytes, dict[str, str]]:
        request_headers = dict(headers or {})
        if token is not None:
            request_headers["Authorization"] = "Bearer " + token
        if body is not None:
            request_headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(self.base + path, data=body, headers=request_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), dict(exc.headers)

    def issue_code(self) -> str:
        return self.server.RequestHandlerClass.gateway.pairs.issue()

    # 1 -------------------------------------------------------------- auth

    def test_01_missing_wrong_revoked_token_are_401_and_never_reach_upstream(self):
        self.assertEqual(self.call("POST", "/v1/chat", b'{"prompt":"hi","attempt_id":"%s"}' % VALID_UUID.encode())[0], 401)
        self.assertEqual(self.call("POST", "/v1/chat", b'{"prompt":"hi","attempt_id":"%s"}' % VALID_UUID.encode(), token="wrong")[0], 401)

        payload = json.loads(self.devices_path.read_text())
        payload["devices"][0]["revoked_at"] = 1
        self.devices_path.write_text(json.dumps(payload), encoding="utf-8")
        os.chmod(self.devices_path, 0o600)
        self.assertEqual(self.call("POST", "/v1/chat", b'{"prompt":"hi","attempt_id":"%s"}' % VALID_UUID.encode(), token=self.token)[0], 401)
        self.assertEqual(self.upstream.requests, [])

    # 2 ------------------------------------------------------------ storage

    def test_02_unavailable_store_is_503_and_never_reaches_upstream(self):
        self.devices_path.unlink()
        self.assertEqual(self.call("POST", "/v1/chat", b'{"prompt":"hi","attempt_id":"%s"}' % VALID_UUID.encode(), token=self.token)[0], 503)

        self.devices_path.write_text("{not json", encoding="utf-8")
        os.chmod(self.devices_path, 0o600)
        self.assertEqual(self.call("POST", "/v1/chat", b'{"prompt":"hi","attempt_id":"%s"}' % VALID_UUID.encode(), token=self.token)[0], 503)

        self.devices_path.write_text('{"devices": []}', encoding="utf-8")
        os.chmod(self.devices_path, 0o644)  # too open
        self.assertEqual(self.call("POST", "/v1/chat", b'{"prompt":"hi","attempt_id":"%s"}' % VALID_UUID.encode(), token=self.token)[0], 503)
        self.assertEqual(self.upstream.requests, [])

    # 3 ------------------------------------------------------ allow list

    def test_03_allow_list_forwards_correct_path_and_method(self):
        self.upstream.response = (200, {"Content-Type": "application/json"}, b'{"ok":true}')
        chat = json.dumps({"prompt": "hi", "attempt_id": VALID_UUID}).encode()
        self.assertEqual(self.call("POST", "/v1/chat", chat, token=self.token)[0], 200)
        self.assertEqual(self.upstream.requests[-1]["path"], "/api/timeline/chat")
        self.assertEqual(self.upstream.requests[-1]["method"], "POST")

        self.assertEqual(self.call("GET", f"/v1/attempts/{VALID_UUID}", token=self.token)[0], 200)
        self.assertEqual(self.upstream.requests[-1]["path"], f"/api/attempts/{VALID_UUID}")

        self.assertEqual(self.call("GET", "/v1/tasks/t-0123456789ab", token=self.token)[0], 200)
        self.assertEqual(self.upstream.requests[-1]["path"], "/api/tasks/t-0123456789ab")

        self.upstream.response = (200, {"Content-Type": "application/json"},
                                  json.dumps({"entries": [{"id": 1, "role": "user", "content": "hi"}]}).encode())
        self.assertEqual(self.call("GET", "/v1/timeline?limit=3", token=self.token)[0], 200)
        self.assertEqual(self.upstream.requests[-1]["path"], "/api/timeline")  # 上游不接受查询串，limit 由网关本地裁剪

        self.assertEqual(self.call("POST", "/v1/tts", b'{"text":"hello"}', token=self.token)[0], 200)
        self.assertEqual(self.upstream.requests[-1]["path"], "/api/voice/tts")

    # 4 ------------------------------------------------------ deny list

    def test_04_denied_paths_never_reach_upstream(self):
        for path in (
            "/v1/memories",
            "/v1/../api/memories",
            "/v1/tasks/t-0123456789ab/files/a",
            "/v1/selftest/x",
            "/v1/voice/stream",
        ):
            status, _body, _headers = self.call("GET", path, token=self.token)
            self.assertEqual(status, 404, path)
        self.assertEqual(self.upstream.requests, [])

    # 5 -------------------------------------------------- forwarded headers

    def test_05_upstream_sees_only_safe_headers(self):
        chat = json.dumps({"prompt": "hi", "attempt_id": VALID_UUID}).encode()
        self.call("POST", "/v1/chat", chat, token=self.token,
                  headers={"Cookie": "secret=1", "X-Forwarded-For": "1.2.3.4", "X-Evil": "x"})
        received = self.upstream.requests[-1]["headers"]
        self.assertEqual(received.get("host"), "127.0.0.1:8767")
        self.assertEqual(received.get("origin"), "http://127.0.0.1:8767")
        self.assertNotIn("authorization", received)
        self.assertNotIn("cookie", received)
        self.assertNotIn("x-forwarded-for", received)
        self.assertNotIn("x-evil", received)

    # 6 ------------------------------------------------------- content type

    def test_06_json_content_type_is_exact(self):
        chat = json.dumps({"prompt": "hi", "attempt_id": VALID_UUID}).encode()
        self.call("POST", "/v1/chat", chat, token=self.token, headers={"Content-Type": "application/json; charset=utf-8"})
        received = self.upstream.requests[-1]["headers"]
        self.assertEqual(received.get("content-type"), "application/json")

    # 7 ------------------------------------------------------------- chat

    def test_07_chat_rejects_extra_fields_and_fixes_source_channel(self):
        self.assertEqual(self.call("POST", "/v1/chat", json.dumps({"prompt": "hi", "attempt_id": VALID_UUID, "x": 1}).encode(), token=self.token)[0], 400)
        self.assertEqual(self.call("POST", "/v1/chat", json.dumps({"prompt": "hi", "attempt_id": VALID_UUID, "source_channel": "web"}).encode(), token=self.token)[0], 400)
        self.assertEqual(self.call("POST", "/v1/chat", json.dumps({"prompt": "   ", "attempt_id": VALID_UUID}).encode(), token=self.token)[0], 400)
        self.assertEqual(self.upstream.requests, [])

        self.call("POST", "/v1/chat", json.dumps({"prompt": "hi", "attempt_id": VALID_UUID}).encode(), token=self.token)
        forwarded = json.loads(self.upstream.requests[-1]["body"])
        self.assertEqual(forwarded["source_channel"], "voice")
        self.assertEqual(forwarded["attempt_id"], VALID_UUID)

    # 8 ------------------------------------------------------- passthrough

    def test_08_upstream_status_and_unknown_fields_pass_through(self):
        for status in (200, 202, 409, 503):
            self.upstream.response = (status, {"Content-Type": "application/json"}, b'{"state":"started","extra_field":1}')
            code, body, _headers = self.call("POST", "/v1/chat",
                                             json.dumps({"prompt": "hi", "attempt_id": VALID_UUID}).encode(),
                                             token=self.token)
            self.assertEqual(code, status)
            self.assertEqual(json.loads(body)["extra_field"], 1)

    # 9 ------------------------------------------------------------- limits

    def test_09_oversize_is_413_before_upstream(self):
        big = b"x" * (wg.LIMIT_TTS + 1)
        status, _body, _headers = self.call("POST", "/v1/tts", big, token=self.token)
        self.assertEqual(status, 413)
        self.assertEqual(self.upstream.requests, [])

    # 10 -------------------------------------------------------- rate limit

    def test_10_rate_limit_is_per_device(self):
        gateway = self.server.RequestHandlerClass.gateway
        for _ in range(wg.RATE_LIMITS["tts"]):
            gateway.limiter.check("watch-1", "tts")
        with self.assertRaises(wg.GatewayError) as caught:
            gateway.limiter.check("watch-1", "tts")
        self.assertEqual(caught.exception.status, 429)
        self.assertIsNotNone(caught.exception.retry_after)
        # A different device is unaffected.
        gateway.limiter.check("watch-2", "tts")

    # 11 ------------------------------------------------------------ upstream

    def test_11_upstream_timeout_and_refusal_map_to_504_502(self):
        self.upstream.delay = 1.0
        gateway = self.server.RequestHandlerClass.gateway
        with self.assertRaises(wg.GatewayError) as caught:
            gateway.forward("GET", "/api/health", body=None, content_type=None, timeout=0.2)
        self.assertEqual(caught.exception.status, 504)

        dead = wg.Gateway(devices=gateway.devices, pairs=gateway.pairs, upstream="127.0.0.1:1")
        with self.assertRaises(wg.GatewayError) as caught:
            dead.forward("GET", "/api/health", body=None, content_type=None, timeout=0.5)
        self.assertEqual(caught.exception.status, 502)

    # 12 ----------------------------------------------------------- timeline

    def test_12_timeline_is_trimmed_and_capped(self):
        entries = [
            {"id": i, "role": "user" if i % 2 else "assistant",
             "content": "x" * (wg.TIMELINE_CONTENT_CHARS + 10), "timestamp": i, "spoken": "s", "voice": "zh",
             "secret_field": "must not leak"}
            for i in range(100)
        ]
        self.upstream.response = (200, {"Content-Type": "application/json"},
                                  json.dumps({"entries": entries}).encode())
        status, body, _headers = self.call("GET", "/v1/timeline?limit=100&after_id=50", token=self.token)
        self.assertEqual(status, 200)
        rows = json.loads(body)["entries"]
        self.assertLessEqual(len(rows), wg.TIMELINE_MAX_LIMIT)
        self.assertTrue(all(row["id"] > 50 for row in rows))
        self.assertTrue(all(row.get("truncated") is True for row in rows))
        self.assertNotIn("secret_field", rows[0])

    def test_12b_timeline_keeps_source_channel(self):
        entries = [{"id": 1, "role": "user", "content": "hi", "source_channel": "watch", "secret_field": "x"}]
        self.upstream.response = (200, {"Content-Type": "application/json"},
                                  json.dumps({"entries": entries}).encode())
        status, body, _headers = self.call("GET", "/v1/timeline", token=self.token)
        self.assertEqual(status, 200)
        row = json.loads(body)["entries"][0]
        self.assertEqual(row.get("source_channel"), "watch")
        self.assertNotIn("secret_field", row)

    def test_transcription_submits_once_and_reads_the_matching_recording(self):
        from unittest.mock import patch

        root = self.state_dir / "lark-minutes"
        root.mkdir()
        (root / "lark-cli").touch()
        (root / "enabled").touch()
        recording = VALID_UUID
        route = f"/v1/recordings/{recording}/transcription"
        audio = b"\x00\x00\x00\x10ftypM4A fixture"
        media = {"Content-Type": "audio/mp4"}
        stages = []

        def run(directory, *arguments, timeout):
            stages.append(arguments[:2])
            if arguments[:2] == ("drive", "+upload"):
                self.assertEqual((directory / "recording.m4a").read_bytes(), audio)
                return {"file_token": "boxfixture"}
            if arguments[:2] == ("minutes", "+upload"):
                return {"minute_token": "obcfixture"}
            transcript = directory / "result" / "transcript.txt"
            transcript.parent.mkdir()
            transcript.write_text("测试逐字稿", encoding="utf-8")
            return {"minutes": [{"minute_token": "obcfixture", "artifacts": {"transcript_file": str(transcript)}}]}

        with patch.object(self.gateway.watch_minutes, "_call", side_effect=run):
            self.assertEqual(self.call("POST", route, audio, token=self.phone_token, headers=media)[0], 403)
            self.assertEqual(self.call("GET", route, token=self.token)[0], 404)
            self.assertEqual(self.call("POST", route, audio, token=self.token, headers=media)[0], 200)
            for _ in range(30):
                result = json.loads(self.call("GET", route, token=self.token)[1])
                if result["state"] == "ready":
                    break
                time.sleep(0.02)
            self.assertEqual(result["transcript"], "测试逐字稿")
            self.assertEqual(self.call("POST", route, audio, token=self.token, headers=media)[0], 200)
            self.assertEqual(self.call("POST", route, audio + b"!", token=self.token, headers=media)[0], 409)
            self.assertEqual(stages, [("drive", "+upload"), ("minutes", "+upload"), ("minutes", "+detail")])
            self.assertEqual(list(root.rglob("recording.m4a")), [])
            self.gateway.devices.add_device(device_id="watch-2", name="test", kind="watch", token="second-watch-token")
            self.assertEqual(self.call("GET", route, token="second-watch-token")[0], 404)

    def test_transcription_does_not_repeat_an_uncertain_cloud_write(self):
        from subprocess import TimeoutExpired
        from unittest.mock import patch

        root = self.state_dir / "lark-minutes"
        root.mkdir()
        (root / "lark-cli").touch()
        (root / "enabled").touch()
        route = f"/v1/recordings/{VALID_UUID}/transcription"
        audio = b"\x00\x00\x00\x10ftypM4A fixture"
        media = {"Content-Type": "audio/mp4"}
        with patch.object(self.gateway.watch_minutes, "_call", side_effect=TimeoutExpired("lark-cli", 1)) as call:
            self.assertEqual(self.call("POST", route, audio, token=self.token, headers=media)[0], 200)
            for _ in range(30):
                result = json.loads(self.call("GET", route, token=self.token)[1])
                if result["state"] == "unknown":
                    break
                time.sleep(0.02)
            self.assertEqual(result["state"], "unknown")
            repeated = self.call("POST", route, audio, token=self.token, headers=media)
            self.assertEqual(json.loads(repeated[1])["state"], "unknown")
            self.assertEqual(call.call_count, 1)

    def test_phone_can_authorize_watch_qr_without_reissuing_or_reviving_tokens(self):
        route = "/v1/auth/watch-token"
        body = b'{"challenge":"J0123456789ABCDEF01234567"}'
        self.assertEqual(self.call("POST", route, body)[0], 401)
        self.assertEqual(self.call("POST", route, body, token=self.token)[0], 403)
        self.assertEqual(self.call("POST", route, b'{"challenge":"bad"}', token=self.phone_token)[0], 400)
        status, payload, _ = self.call("POST", route, body, token=self.phone_token)
        self.assertEqual(status, 200, payload)
        session = json.loads(payload)
        self.assertEqual(session["device_kind"], "watch")
        self.assertEqual(self.gateway.devices.authenticate(session["token"]).kind, "watch")
        self.assertNotIn(session["token"], self.devices_path.read_text())
        self.assertEqual(self.call("POST", route, body, token=self.phone_token)[1], payload)
        rows = json.loads(self.devices_path.read_text())["devices"]
        self.assertEqual(sum(row["device_id"] == session["device_id"] for row in rows), 1)
        self.assertTrue(self.gateway.devices.revoke(session["device_id"]))
        self.assertEqual(self.call("POST", route, body, token=self.phone_token)[0], 409)

    def test_account_login_scopes_watch_devices_and_keeps_phone_default(self):
        account_path = Path(self.tmp) / "test-accounts"
        account_path.write_text("tester:" + wg.apr1_hash("test-password", "testsalt") + "\n")
        self.gateway.accounts = wg.AccountFile(str(account_path))
        credentials = {"username": "tester", "password": "test-password"}

        for kind in ("watch", "phone"):
            with self.subTest(kind=kind):
                request = dict(credentials)
                if kind == "watch":
                    request["device_kind"] = "watch"
                status, payload, _ = self.call("POST", "/v1/auth/login", json.dumps(request).encode())
                self.assertEqual(status, 200, payload)
                session = json.loads(payload)
                self.assertEqual(session["device_kind"], kind)
                self.assertTrue(session["device_id"].startswith(kind + "-"))
                self.assertNotIn(session["token"], self.devices_path.read_text())
                self.assertEqual(self.gateway.devices.authenticate(session["token"]).kind, kind)
                target = "phone-1" if kind == "watch" else "watch-1"
                expected_status = 403 if kind == "watch" else 200
                self.assertEqual(
                    self.call("POST", f"/v1/devices/{target}/revoke", b"", token=session["token"])[0],
                    expected_status,
                )

        ledger_before = self.devices_path.read_bytes()
        invalid = dict(credentials, device_kind="admin")
        self.assertEqual(self.call("POST", "/v1/auth/login", json.dumps(invalid).encode())[0], 400)
        wrong = dict(credentials, device_kind="watch", password="wrong")
        self.assertEqual(self.call("POST", "/v1/auth/login", json.dumps(wrong).encode())[0], 401)
        self.assertEqual(self.devices_path.read_bytes(), ledger_before)

    # 13 ------------------------------------------------------------- pairing

    def test_13_pairing_issues_two_tokens_once_and_stores_only_hashes(self):
        code = self.issue_code()
        body = json.dumps({"code": code, "kind": "phone", "name": "Sir iPhone"}).encode()
        status, payload, _headers = self.call("POST", "/v1/pair", body)
        self.assertEqual(status, 200, payload)
        data = json.loads(payload)
        self.assertIn("token", data)
        self.assertIn("watch_token", data)
        stored = self.devices_path.read_text()
        self.assertNotIn(data["token"], stored)
        self.assertNotIn(data["watch_token"], stored)

        # Single use.
        self.assertEqual(self.call("POST", "/v1/pair", body)[0], 401)

        # Wrong code and expired code share the same code, never a reason.
        wrong = json.dumps({"code": "000000", "kind": "phone"}).encode()
        status_wrong, payload_wrong, _ = self.call("POST", "/v1/pair", wrong)
        self.assertEqual(status_wrong, 401)
        self.assertEqual(json.loads(payload_wrong)["error"], "invalid_code")

    def test_13b_pair_code_source_throttled_not_burned(self):
        code = self.issue_code()
        src = "198.51.100.10"
        for _ in range(wg.PAIR_SOURCE_MAX_ATTEMPTS):
            self.call("POST", "/v1/pair", json.dumps({"code": "999999"}).encode(),
                      headers={"X-Real-IP": src})
        # this source is throttled, the code is NOT burned
        status, _, _ = self.call("POST", "/v1/pair", json.dumps({"code": code}).encode(),
                                 headers={"X-Real-IP": src})
        self.assertEqual(status, 429)
        # a different source with the correct code still pairs
        status, _, _ = self.call("POST", "/v1/pair", json.dumps({"code": code}).encode(),
                                 headers={"X-Real-IP": "203.0.113.50"})
        self.assertEqual(status, 200)

    def test_13c_pair_code_burns_after_cumulative_failures(self):
        code = self.issue_code()
        for i in range(wg.PAIR_GLOBAL_MAX_ATTEMPTS):
            src = f"198.51.{i // 256}.{i % 256}"
            self.call("POST", "/v1/pair", json.dumps({"code": "999999"}).encode(),
                      headers={"X-Real-IP": src})
        # cumulative failures burned the code: the real one is now refused too
        status, _, _ = self.call("POST", "/v1/pair", json.dumps({"code": code}).encode(),
                                 headers={"X-Real-IP": "203.0.113.99"})
        self.assertEqual(status, 401)

    def test_13d_new_code_resets_cumulative_counter(self):
        # burn code 1 via cumulative failures
        for i in range(wg.PAIR_GLOBAL_MAX_ATTEMPTS):
            src = f"198.51.{i // 256}.{i % 256}"
            self.call("POST", "/v1/pair", json.dumps({"code": "999999"}).encode(),
                      headers={"X-Real-IP": src})
        # a fresh code must start clean: one wrong guess must NOT burn it
        code2 = self.issue_code()
        self.call("POST", "/v1/pair", json.dumps({"code": "999999"}).encode(),
                  headers={"X-Real-IP": "203.0.113.7"})
        status, _, _ = self.call("POST", "/v1/pair", json.dumps({"code": code2}).encode(),
                                 headers={"X-Real-IP": "203.0.113.7"})
        self.assertEqual(status, 200)

    def test_13e_new_code_clears_source_throttle(self):
        src = "198.51.100.10"
        code1 = self.issue_code()
        for _ in range(wg.PAIR_SOURCE_MAX_ATTEMPTS):
            self.call("POST", "/v1/pair", json.dumps({"code": "999999"}).encode(),
                      headers={"X-Real-IP": src})
        # the source is throttled even with the correct code
        status, _, _ = self.call("POST", "/v1/pair", json.dumps({"code": code1}).encode(),
                                 headers={"X-Real-IP": src})
        self.assertEqual(status, 429)
        # a fresh code clears the throttle
        code2 = self.issue_code()
        status, _, _ = self.call("POST", "/v1/pair", json.dumps({"code": code2}).encode(),
                                 headers={"X-Real-IP": src})
        self.assertEqual(status, 200)

    # 14 ------------------------------------------------------------- logging

    def test_14_logs_never_contain_token_code_or_audio(self):
        import io
        from contextlib import redirect_stderr

        code = self.issue_code()
        buffer = io.StringIO()
        with redirect_stderr(buffer):
            self.call("POST", "/v1/pair", json.dumps({"code": code, "kind": "phone"}).encode())
            self.call("POST", "/v1/asr", b"\x00\x01\x02audio-bytes",
                      token=self.token, headers={"Content-Type": "audio/mp4"})
        logs = buffer.getvalue()
        self.assertNotIn(self.token, logs)
        self.assertNotIn(code, logs)
        self.assertNotIn("audio-bytes", logs)

    # 15 ---------------------------------------------------- upstream contract

    def test_15_forwarded_headers_satisfy_web_server_authorized(self):
        try:
            web_server = importlib.import_module("web_server")
        except Exception as exc:  # pragma: no cover - optional dependency chain
            self.skipTest(f"web_server unavailable: {exc}")

        handler_cls = getattr(web_server, "Handler", None)
        if handler_cls is None or not hasattr(handler_cls, "authorized"):
            self.skipTest("web_server.Handler.authorized not present")

        class Dev:
            authority = "127.0.0.1:8767"
            origin = "http://127.0.0.1:8767"

        class FakeHeaders:
            def get_all(self, name: str) -> list[str] | None:
                values = {"Host": ["127.0.0.1:8767"], "Origin": ["http://127.0.0.1:8767"]}
                return values.get(name)

        class FakeHandler:
            headers = FakeHeaders()
            dev = Dev()

        self.assertTrue(handler_cls.authorized(FakeHandler()))

    # 17 -------------------------------------- task list (Hermes 07)

    def test_17_tasks_list_forwards_validated_query(self):
        self.upstream.response = (200, {"Content-Type": "application/json"}, b'{"tasks": []}')
        self.assertEqual(self.call("GET", "/v1/tasks?status=active&limit=10", token=self.token)[0], 200)
        self.assertEqual(self.upstream.requests[-1]["path"], "/api/tasks/background?status=active&limit=10")
        # default fills status=all&limit=20
        self.assertEqual(self.call("GET", "/v1/tasks", token=self.token)[0], 200)
        self.assertEqual(self.upstream.requests[-1]["path"], "/api/tasks/background?status=all&limit=20")

    def test_18_tasks_list_rejects_bad_status_and_limit(self):
        self.assertEqual(self.call("GET", "/v1/tasks?status=bogus", token=self.token)[0], 400)
        self.assertEqual(self.call("GET", "/v1/tasks?limit=999", token=self.token)[0], 400)
        self.assertEqual(self.call("GET", "/v1/tasks?limit=0", token=self.token)[0], 400)
        self.assertEqual(self.upstream.requests, [])

    # 18 ------------------------------------------- devices (Hermes 07)

    def test_19_devices_list_never_leaks_sha256(self):
        status, body, _ = self.call("GET", "/v1/devices", token=self.token)
        self.assertEqual(status, 200)
        data = json.loads(body)
        ids = [d["id"] for d in data["devices"]]
        self.assertIn("watch-1", ids)
        for d in data["devices"]:
            self.assertEqual(set(d), {"id", "name", "kind", "last_seen", "revoked", "last_seen_persisted"},
                             "device row must not leak token material")

    def test_20_revoke_other_device_then_401(self):
        import hashlib as _hashlib
        token2 = "second-" + os.urandom(8).hex()
        payload = json.loads(self.devices_path.read_text())
        payload["devices"].append({
            "device_id": "watch-2", "name": "other", "kind": "watch",
            "sha256": _hashlib.sha256(token2.encode()).hexdigest(),
            "created_at": 0, "revoked_at": None,
        })
        self.devices_path.write_text(json.dumps(payload), encoding="utf-8")
        os.chmod(self.devices_path, 0o600)

        # rwg2 high #2: only a phone may revoke another device.
        self.assertEqual(self.call("POST", "/v1/devices/watch-2/revoke", b"", token=self.phone_token)[0], 200)
        # the revoked device's token must be rejected everywhere
        self.assertEqual(self.call("GET", "/v1/timeline", token=token2)[0], 401)

    def test_20b_watch_cannot_revoke(self):
        # A watch token must not be able to revoke any device.
        self.assertEqual(self.call("POST", "/v1/devices/phone-1/revoke", b"", token=self.token)[0], 403)

    def test_22_watch_relay_handoff_is_single_use(self):
        challenge = "J" + "A" * 24
        token = "b" * 64
        body = json.dumps({"device_id": "watch-7", "token": token}).encode()
        self.assertEqual(
            self.call("POST", f"/v1/auth/watch-relay/{challenge}", body, token=self.phone_token)[0], 200)
        status, payload, _ = self.call("GET", f"/v1/auth/watch-relay/{challenge}")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload), {"device_id": "watch-7", "token": token})
        self.assertEqual(self.call("GET", f"/v1/auth/watch-relay/{challenge}")[0], 404)

    def test_22b_watch_relay_write_requires_a_phone(self):
        challenge = "J" + "C" * 24
        body = json.dumps({"device_id": "watch-7", "token": "d" * 64}).encode()
        self.assertEqual(self.call("POST", f"/v1/auth/watch-relay/{challenge}", body)[0], 401)
        self.assertEqual(
            self.call("POST", f"/v1/auth/watch-relay/{challenge}", body, token=self.token)[0], 403)

    def test_21_revoke_self_is_400(self):
        self.assertEqual(self.call("POST", "/v1/devices/watch-1/revoke", b"", token=self.token)[0], 400)

    def test_21b_revoke_self_says_why(self):
        status, payload, _ = self.call("POST", "/v1/devices/watch-1/revoke", b"{}", token=self.token)
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(payload).get("error"), "self_revoke_forbidden")

    def test_21c_revoke_other_device_accepts_json_skeleton(self):
        # The iOS client posts "{}"; the gateway must not read that as a body error.
        payload = json.loads(self.devices_path.read_text())
        payload["devices"].append({"device_id": "watch-9", "name": "Apple Watch", "kind": "watch",
                                   "sha256": __import__("hashlib").sha256(b"watch-nine").hexdigest(),
                                   "created_at": 0, "revoked_at": None})
        self.devices_path.write_text(json.dumps(payload))
        self.assertEqual(self.call("POST", "/v1/devices/watch-9/revoke", b"{}", token=self.phone_token)[0], 200)

    # 19 --------------------------------------------- health (Hermes 07)

    def test_22_health_anonymous_ok_authenticated_gets_fields(self):
        status, body, _ = self.call("GET", "/v1/health")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"ok": True})

        status, body, _ = self.call("GET", "/v1/health", token=self.token)
        data = json.loads(body)
        self.assertTrue(data["ok"])
        self.assertEqual(data["gateway_version"], wg.GATEWAY_VERSION)
        self.assertIn("brain_reachable", data)


    # 20 ------------------------------------------- request smuggling (rwg1)

    def test_23_early_error_closes_connection(self):
        import socket
        body = b'{"prompt":"x","attempt_id":"%s"}' % VALID_UUID.encode()
        s = socket.create_connection(("127.0.0.1", self.port), timeout=20)
        try:
            req = (
                b"POST /v1/chat HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                b"\r\n" + body
            )
            s.sendall(req)
            s.settimeout(5)
            # rwg5 #5: read until the socket actually closes; do not assume one
            # recv returns the whole response.
            data = b""
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    break
                data += chunk
            self.assertIn(b" 401 ", data)
            self.assertIn(b"Connection: close", data)
        finally:
            s.close()


    # 21 ----------------------------------- pair-code isolation (rwg1 high #2)

    def test_24_tcp_does_not_serve_pair_code(self):
        # The pair-code page must not exist on the public TCP listener at all.
        self.assertEqual(self.call("GET", "/internal/pair-code")[0], 404)

    def test_25_internal_socket_denies_unverified_peer(self):
        import socket as _socket
        sock_path = Path(self.tmp) / "gateway.sock"
        internal = wg.make_internal_server(self.gateway, str(sock_path))
        threading.Thread(target=internal.serve_forever, daemon=True).start()
        try:
            s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
            try:
                s.connect(str(sock_path))
                s.sendall(b"GET /internal/pair-code HTTP/1.1\r\nHost: localhost\r\n\r\n")
                s.settimeout(5)
                data = b""
                while True:
                    try:
                        chunk = s.recv(65536)
                    except ConnectionResetError:
                        # rwg6: a refused peer can reset the socket before we
                        # read; treat it as a closed connection.
                        break
                    if not chunk:
                        break
                    data += chunk
                # rwg5 medium #3: on Linux the peer is refused before a thread is
                # spawned (immediate close); on macOS it is a 403. Either way the
                # pair-code page must not leak.
                self.assertTrue(b" 403 " in data or data == b"", data)
                self.assertNotIn("iPhone".encode(), data)
            finally:
                s.close()
        finally:
            internal.shutdown()
            internal.server_close()

    @unittest.skipUnless(sys.platform == "linux", "SO_PEERCRED is Linux-only")
    def test_25b_internal_socket_allows_configured_uid(self):
        import socket as _socket
        sock_path = Path(self.tmp) / "gateway.sock"
        os.environ["JARVIS_WATCH_INTERNAL_UID"] = str(os.getuid())
        internal = wg.make_internal_server(self.gateway, str(sock_path))
        threading.Thread(target=internal.serve_forever, daemon=True).start()
        try:
            s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
            try:
                s.connect(str(sock_path))
                s.sendall(b"GET /internal/pair-code HTTP/1.1\r\nHost: localhost\r\n\r\n")
                s.settimeout(5)
                data = b""
                while True:
                    try:
                        chunk = s.recv(65536)
                    except ConnectionResetError:
                        break
                    if not chunk:
                        break
                    data += chunk
                self.assertIn(b" 200 ", data)
                self.assertIn("iPhone".encode(), data)
            finally:
                s.close()
        finally:
            internal.shutdown()
            internal.server_close()
            del os.environ["JARVIS_WATCH_INTERNAL_UID"]

    def test_25c_internal_socket_connection_cap(self):
        # rwg5 medium #3: with all 8 slots held, the next connection is refused
        # without spawning a thread; releasing a slot lets a new one proceed.
        sock_path = Path(self.tmp) / "gateway.sock"
        internal = wg.make_internal_server(self.gateway, str(sock_path))
        held = []
        try:
            for _ in range(8):
                self.assertTrue(internal._slots.acquire(blocking=False))
                held.append(True)
            fake = _RecordingRequest()
            internal.process_request(fake, str(sock_path))
            self.assertNotIn(b"200", fake.sent)
        finally:
            for _ in held:
                internal._slots.release()
            internal.server_close()


    # 22 --------------------------------- path/query edge cases (rwg1 low)

    def test_26_path_confusion_is_rejected(self):
        import socket as _s
        # Raw sockets so the client does not normalise the path for us.
        for bad in ["/v1%2Fchat", "//v1/chat", "/V1/chat", "/v1/chat/", "/v1/../internal/pair-code"]:
            s = _s.create_connection(("127.0.0.1", self.port), timeout=20)
            try:
                req = (
                    f"POST {bad} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                    f"Content-Length: 2\r\nAuthorization: Bearer {self.token}\r\n\r\n{{}}"
                ).encode()
                s.sendall(req)
                s.settimeout(5)
                data = s.recv(65536)
                self.assertNotIn(b" 200 ", data, bad)
                self.assertNotIn(b" 202 ", data, bad)
            finally:
                s.close()

    def test_27_query_string_pollution_is_rejected(self):
        self.assertEqual(self.call("GET", "/v1/tasks?foo=bar", token=self.token)[0], 400)
        self.assertEqual(self.call("GET", "/v1/timeline?foo=bar", token=self.token)[0], 400)
        self.assertEqual(self.call("GET", "/v1/health?x=1")[0], 400)
        # a query on a route that takes none (chat is POST-only, no query)
        body = json.dumps({"prompt": "hi", "attempt_id": VALID_UUID}).encode()
        self.assertEqual(self.call("POST", "/v1/chat?x=1", body, token=self.token)[0], 400)

    def test_28_forged_pair_via_header_is_meaningless_on_tcp(self):
        # The header used to gate /internal/pair-code; it must have no effect now.
        self.assertEqual(self.call("GET", "/internal/pair-code", headers={"X-Watch-Pair-Via": "nginx-auth"})[0], 404)


    # 23 ------------------------------- rwg2 critical/medium regression

    def test_29_auth_failure_limit_is_per_client_ip(self):
        bad = "198.51.100.7"
        status = 0
        for _ in range(wg.AUTH_FAIL_LIMIT + 1):
            status, _, _ = self.call("POST", "/v1/chat", b"{}", token="wrong",
                                     headers={"X-Real-IP": bad})
            if status == 429:
                break
        self.assertEqual(status, 429, "the failing address must be blocked")
        # a different X-Real-IP with a valid token still passes
        ok_status, _, _ = self.call("GET", "/v1/devices", token=self.token,
                                    headers={"X-Real-IP": "203.0.113.9"})
        self.assertEqual(ok_status, 200)

    def test_30_valid_token_is_not_auth_rate_limited(self):
        # health with a valid token must never consume the failure bucket.
        for _ in range(100):
            status, _, _ = self.call("GET", "/v1/health", token=self.token,
                                     headers={"X-Real-IP": "203.0.113.9"})
            self.assertEqual(status, 200)

    def test_31_health_invalid_token_counts_failure(self):
        bad = "198.51.100.8"
        for _ in range(wg.AUTH_FAIL_LIMIT + 1):
            self.call("GET", "/v1/health", token="wrong", headers={"X-Real-IP": bad})
        # after the limit, health answers a bare ok without version/liveness.
        status, body, _ = self.call("GET", "/v1/health", token=self.token, headers={"X-Real-IP": bad})
        self.assertEqual(status, 200)
        self.assertNotIn("gateway_version", json.loads(body))

    def test_32_duplicate_content_length_rejected(self):
        import socket as _s
        body = b'{"prompt":"x","attempt_id":"%s"}' % VALID_UUID.encode()
        s = _s.create_connection(("127.0.0.1", self.port), timeout=20)
        try:
            req = (
                b"POST /v1/chat HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: %d\r\nContent-Length: %d\r\n"
                b"Authorization: Bearer %s\r\n\r\n"
                % (len(body), len(body), self.token.encode())
            ) + body
            s.sendall(req)
            s.settimeout(5)
            self.assertIn(b" 400 ", s.recv(65536))
        finally:
            s.close()

    def test_33_allowed_uid_requires_explicit_config(self):
        import unittest.mock as _mock
        with _mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(wg._allowed_uid_from_env())
        with _mock.patch.dict(os.environ, {"JARVIS_WATCH_INTERNAL_UID": "994"}, clear=True):
            self.assertEqual(wg._allowed_uid_from_env(), 994)
        with _mock.patch.dict(os.environ, {"JARVIS_WATCH_INTERNAL_UID": "not-an-int"}, clear=True):
            self.assertIsNone(wg._allowed_uid_from_env())


    # 24 ------------------------------------- rwg3 regressions

    def test_34_rate_limiter_table_is_bounded(self):
        limiter = wg.RateLimiter()
        for i in range(10000):
            limiter.record_failure(f"198.51.{i // 256}.{i % 256}")
        self.assertLessEqual(len(limiter._failures), wg.RATE_LIMIT_MAX_KEYS)

    def test_34b_device_quota_unaffected_by_failure_flood(self):
        # rwg4 high #1: fill the failure table, then a valid token whose device
        # quota key does not exist yet must still pass (simulates a restart).
        for i in range(10000):
            self.gateway.limiter.record_failure(f"198.51.{i // 256}.{i % 256}")
        status, _, _ = self.call("GET", "/v1/devices", token=self.token,
                                 headers={"X-Real-IP": "203.0.113.9"})
        self.assertEqual(status, 200)

    def test_35_internal_socket_permissions(self):
        import stat as _stat
        sock_path = Path(self.tmp) / "run" / "gateway.sock"
        internal = wg._prepare_internal_socket(self.gateway, str(sock_path))
        try:
            mode = _stat.S_IMODE(os.stat(sock_path).st_mode)
            self.assertEqual(mode, 0o666)
            dirmode = _stat.S_IMODE(os.stat(sock_path.parent).st_mode)
            self.assertEqual(dirmode & 0o777, 0o711)
        finally:
            internal.server_close()

    def test_36_local_route_with_body_closes_connection(self):
        import socket as _s
        s = _s.create_connection(("127.0.0.1", self.port), timeout=20)
        try:
            req = b"GET /v1/health HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 5\r\n\r\nhello"
            s.sendall(req)
            s.settimeout(5)
            data = b""
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    break
                data += chunk
            self.assertIn(b" 400 ", data)
            self.assertIn(b"Connection: close", data)
        finally:
            s.close()

    def test_37_concurrency_cap_refuses_overflow(self):
        # rwg3 medium #4: once all slots are taken, process_request must refuse
        # the next connection without spawning a thread.
        server = self.server  # LimitedThreadingHTTPServer
        held = []
        try:
            for _ in range(64):
                self.assertTrue(server._slots.acquire(blocking=False))
                held.append(True)
            fake = _RecordingRequest()
            server.process_request(fake, ("127.0.0.1", 1))
            self.assertIn(b"503", fake.sent)
        finally:
            for _ in held:
                server._slots.release()


    # 25 ------------------------------------ rwg5 remaining regressions

    def test_41_system_alerts_served_locally_and_incremental(self):
        import system_alerts

        data_dir = Path(self.tmp) / "loop-data"
        data_dir.mkdir()
        a1 = system_alerts.record(data_dir, level="critical", source="model",
                                  message="模型：gemini\n错误：rate_limited", created_at=1000.0)
        a2 = system_alerts.record(data_dir, level="warning", source="gateway",
                                  message="网关失联", created_at=1001.0)

        old = os.environ.get("JARVIS_DATA_ROOT")
        os.environ["JARVIS_DATA_ROOT"] = str(data_dir)
        try:
            status, body, _ = self.call("GET", "/v1/system-alerts", token=self.token)
            self.assertEqual(status, 200)
            alerts = json.loads(body)["alerts"]
            self.assertEqual([x["id"] for x in alerts], [a1["id"], a2["id"]])  # 升序
            self.assertEqual(alerts[0]["level"], "critical")
            self.assertEqual(alerts[0]["created_at"], 1000.0)

            # 增量：since=最新一条 -> 空；since=第一条 -> 只剩第二条
            status, body, _ = self.call("GET", f"/v1/system-alerts?since={a2['id']}", token=self.token)
            self.assertEqual((status, json.loads(body)["alerts"]), (200, []))
            status, body, _ = self.call("GET", f"/v1/system-alerts?since={a1['id']}", token=self.token)
            self.assertEqual([x["id"] for x in json.loads(body)["alerts"]], [a2["id"]])

            # limit 越界被夹紧仍 200；非法查询 400
            self.assertEqual(self.call("GET", "/v1/system-alerts?limit=0", token=self.token)[0], 200)
            self.assertEqual(self.call("GET", "/v1/system-alerts?limit=abc", token=self.token)[0], 400)
            self.assertEqual(self.call("GET", "/v1/system-alerts?foo=1", token=self.token)[0], 400)

            # 未认证 401；账本缺失是空页而非错误
            self.assertEqual(self.call("GET", "/v1/system-alerts")[0], 401)
            os.environ["JARVIS_DATA_ROOT"] = str(Path(self.tmp) / "empty")
            status, body, _ = self.call("GET", "/v1/system-alerts", token=self.token)
            self.assertEqual((status, json.loads(body)["alerts"]), (200, []))

            # 服务端告警完全本地作答，不打上游
            self.assertEqual(self.upstream.requests, [])
        finally:
            if old is None:
                os.environ.pop("JARVIS_DATA_ROOT", None)
            else:
                os.environ["JARVIS_DATA_ROOT"] = old

    def test_42_system_alerts_read_failure_is_503_not_success_empty(self):
        # 读失败（账本路径是个目录 -> read 抛 IsADirectoryError）必须 503，
        # 绝不能回成 200 空页把存储故障藏起来；账本缺失仍是 200 空页。
        data_dir = Path(self.tmp) / "alerts-broken"
        data_dir.mkdir()
        (data_dir / "system-alerts.jsonl").mkdir()  # 让 read 抛真正的读错误

        old = os.environ.get("JARVIS_DATA_ROOT")
        os.environ["JARVIS_DATA_ROOT"] = str(data_dir)
        try:
            status, body, _ = self.call("GET", "/v1/system-alerts", token=self.token)
            self.assertEqual(status, 503)
            payload = json.loads(body)
            self.assertNotIn("alerts", payload)          # 不是「成功空页」
            self.assertEqual(payload.get("error"), "alerts_unavailable")

            # 对照：账本缺失 -> 200 空页（合法，绝不报错）
            os.environ["JARVIS_DATA_ROOT"] = str(Path(self.tmp) / "missing-ledger")
            status, body, _ = self.call("GET", "/v1/system-alerts", token=self.token)
            self.assertEqual((status, json.loads(body)["alerts"]), (200, []))
        finally:
            if old is None:
                os.environ.pop("JARVIS_DATA_ROOT", None)
            else:
                os.environ["JARVIS_DATA_ROOT"] = old

    def test_43_system_alerts_pages_backlog_without_dropping_middle(self):
        # 积压超过一页时，服务端分页按 next_cursor 一页页往后给，中间不丢。
        import system_alerts

        data_dir = Path(self.tmp) / "alerts-backlog"
        data_dir.mkdir()
        recs = [system_alerts.record(data_dir, message=f"m{i}", created_at=float(i))
                for i in range(5)]

        old = os.environ.get("JARVIS_DATA_ROOT")
        os.environ["JARVIS_DATA_ROOT"] = str(data_dir)
        try:
            seen = []
            since = recs[0]["id"]
            for _ in range(10):
                status, body, _ = self.call(
                    "GET", f"/v1/system-alerts?since={since}&limit=2", token=self.token)
                self.assertEqual(status, 200)
                data = json.loads(body)
                seen.extend(x["id"] for x in data["alerts"])
                since = data.get("next_cursor")
                if not since:
                    break
            self.assertEqual(seen, [r["id"] for r in recs[1:]])
        finally:
            if old is None:
                os.environ.pop("JARVIS_DATA_ROOT", None)
            else:
                os.environ["JARVIS_DATA_ROOT"] = old

    def test_38_unknown_method_and_head(self):
        import socket as _s
        for method in (b"PUT", b"PATCH", b"DELETE"):
            s = _s.create_connection(("127.0.0.1", self.port), timeout=20)
            try:
                s.sendall(method + b" /v1/health HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
                s.settimeout(5)
                data = b""
                while True:
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                self.assertNotIn(b" 200 ", data, method)
            finally:
                s.close()
        # HEAD must not be routed to GET
        s = _s.create_connection(("127.0.0.1", self.port), timeout=20)
        try:
            s.sendall(b"HEAD /v1/health HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            s.settimeout(5)
            data = b""
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    break
                data += chunk
            self.assertNotIn(b" 200 ", data)
        finally:
            s.close()

    def test_39_rate_limiter_prunes_expired(self):
        limiter = wg.RateLimiter()
        limiter.record_failure("198.51.100.1")
        # backdate the entry past the window
        limiter._failures["198.51.100.1"] = [time.monotonic() - 61]
        self.assertEqual(limiter.failures("198.51.100.1"), 0)
        self.assertNotIn("198.51.100.1", limiter._failures)
    def test_40_bind_defaults_and_rejects_wildcards(self):
        self.assertEqual(wg._parse_bind("127.0.0.1:8768"), ("127.0.0.1", 8768))
        self.assertEqual(wg._parse_bind("[::1]:8768"), ("::1", 8768))
        self.assertEqual(wg._parse_bind("100.64.0.1:8768"), ("100.64.0.1", 8768))
        for value in ("0.0.0.0:8768", "[::]:8768", "127.0.0.1", "127.0.0.1:65536"):
            with self.assertRaises(ValueError):
                wg._parse_bind(value)


if __name__ == "__main__":
    unittest.main(verbosity=2)
