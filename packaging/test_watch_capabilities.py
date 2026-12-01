"""P1 capability contract tests: GET /v1/capabilities and the shortcuts_v1 kill switch.

Contract source: docs/contracts/CLIENT_REPLY_20261111.md §1.

Every assertion goes through the HTTP surface of watch_gateway; this file
never imports watch_capabilities, so it also runs (and must fail with plain
assertion errors, not import errors) against a baseline watch_gateway.py
that has no /v1/capabilities route.

Run from packaging/: python3 -m pytest test_watch_capabilities.py -q
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import watch_gateway as wg  # noqa: E402

CAPABILITY_KEYS = ["health_upload_v1", "recording_upload_v1", "approval_reason_v1",
                   "spend_v1", "realtime_bus_v1", "track_upload_v1",
                   "memories_v1", "notifications_v1", "tasks_write_v1",
                   "playback_receipts_v1", "shortcuts_v1"]
# 缺配置（capabilities.json 整个不在，或者该键真的没写）时按 on 读的那一组：
# shortcuts_v1 是历史行为，后 4 个是 2026-11-25 新增、按契约默认开
# （watch_capabilities.DEFAULT_ON_WHEN_UNCONFIGURED）。
DEFAULT_ON_KEYS = {"shortcuts_v1", "memories_v1", "notifications_v1",
                   "tasks_write_v1", "playback_receipts_v1"}
# CLIENT_REPLY_20261111 §1: per-device per-minute budget of the bucket.
CAPABILITIES_LIMIT = 60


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


class _StubStore:
    def __init__(self, hits: list) -> None:
        self.hits = hits

    def get(self, sid):
        self.hits.append("store.get")
        return b"STUB-FILE"


class _StubStudio:
    """Studio stand-in: counts every call; a retired gateway must make zero."""

    def __init__(self) -> None:
        self.calls: list = []
        self.store = _StubStore(self.calls)

    def generate(self, prompt, name=None, corp_id=None):
        self.calls.append("generate")
        return {"name": name or "stub", "file": "v1/shortcuts/files/" + "0" * 32 + ".shortcut",
                "actions": [], "summary": "", "actions_detail": [], "triggers": [],
                "unsupported_capabilities": [], "import_questions": [], "planner": "rules"}

    def health(self):
        self.calls.append("health")
        return {"ok": True, "sign": True, "llm": True, "planner": "rules"}


class CapabilitiesCase(unittest.TestCase):
    """Own base class so the existing gateway tests are not re-collected."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="wg-cap-")
        self.devices_path = Path(self.tmp) / "watch-devices.json"
        self.state_dir = Path(self.tmp) / "state"
        self.state_dir.mkdir(mode=0o700)
        self.capabilities_path = Path(self.tmp) / "capabilities.json"
        self.upstream = FakeUpstream()
        self.token = "test-token-" + os.urandom(8).hex()        # watch-1
        self.phone_token = "phone-token-" + os.urandom(8).hex()  # phone-1
        sha = lambda t: hashlib.sha256(t.encode()).hexdigest()  # noqa: E731
        self.devices_path.write_text(json.dumps({"devices": [
            {"device_id": "watch-1", "name": "test", "kind": "watch", "sha256": sha(self.token),
             "created_at": 0, "revoked_at": None},
            {"device_id": "phone-1", "name": "phone", "kind": "phone", "sha256": sha(self.phone_token),
             "created_at": 0, "revoked_at": None}]}), encoding="utf-8")
        os.chmod(self.devices_path, 0o600)

        self._saved_caps_env = os.environ.get("JARVIS_WATCH_CAPABILITIES_FILE")
        self._saved_release = os.environ.get("JARVIS_WATCH_RELEASE")
        os.environ["JARVIS_WATCH_CAPABILITIES_FILE"] = str(self.capabilities_path)
        os.environ.pop("JARVIS_WATCH_RELEASE", None)

        self.gateway = wg.Gateway(
            devices=wg.DeviceStore(str(self.devices_path)),
            pairs=wg.PairCodes(str(self.state_dir)),
            upstream="127.0.0.1:%d" % self.upstream.port)
        self.server = wg.make_server(self.gateway, "127.0.0.1:0")
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.upstream.close()
        if self._saved_caps_env is None:
            os.environ.pop("JARVIS_WATCH_CAPABILITIES_FILE", None)
        else:
            os.environ["JARVIS_WATCH_CAPABILITIES_FILE"] = self._saved_caps_env
        if self._saved_release is None:
            os.environ.pop("JARVIS_WATCH_RELEASE", None)
        else:
            os.environ["JARVIS_WATCH_RELEASE"] = self._saved_release

    # -- helpers ---------------------------------------------------------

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

    def write_capabilities(self, payload) -> None:
        self.capabilities_path.write_text(json.dumps(payload), encoding="utf-8")

    def snapshot(self, token=None):
        status, body, _ = self.call("GET", "/v1/capabilities", token=token or self.token)
        self.assertEqual(status, 200, body)
        return json.loads(body)

    # 1 ------------------------------------------------------------ auth

    def test_missing_bearer_is_401_and_counts_as_failure(self):
        status, body, _ = self.call("GET", "/v1/capabilities")
        self.assertEqual(status, 401)
        self.assertEqual(json.loads(body), {"error": "unauthenticated"})
        # The failure must land in the auth-failure bucket, like every other
        # authenticated route.
        self.assertGreaterEqual(self.gateway.limiter.failures("127.0.0.1"), 1)

    # 2 --------------------------------------------------------- contract

    def test_reply_matches_contract(self):
        self.write_capabilities({
            "schema_version": 1, "environment": "shadow",
            "capabilities": {"health_upload_v1": {"state": "shadow", "devices": ["watch-1"]}}})
        status, body, headers = self.call("GET", "/v1/capabilities", token=self.token)
        self.assertEqual(status, 200, body)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        text = body.decode("utf-8")
        self.assertNotIn(str(self.tmp), text)  # no filesystem paths in the reply
        payload = json.loads(body)
        self.assertEqual(set(payload),
                         {"schema_version", "environment", "gateway_version",
                          "generated_at", "ttl_seconds", "capabilities"})
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["environment"], "shadow")
        self.assertEqual(payload["gateway_version"], wg.GATEWAY_VERSION)
        self.assertEqual(payload["ttl_seconds"], 300)
        moment = datetime.strptime(payload["generated_at"], "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc)
        self.assertLess(abs((datetime.now(timezone.utc) - moment).total_seconds()), 600)
        caps = payload["capabilities"]
        self.assertEqual(list(caps), CAPABILITY_KEYS)  # 精确集合 + 精确顺序
        self.assertEqual(caps["health_upload_v1"],
                         {"enabled": True, "state": "shadow", "contract": "health-upload/1"})
        self.assertEqual(caps["recording_upload_v1"],
                         {"enabled": False, "state": "off", "contract": "recording-upload/1"})
        self.assertEqual(caps["approval_reason_v1"],
                         {"enabled": False, "state": "off", "contract": "approval-reason/1"})
        self.assertEqual(caps["spend_v1"],
                         {"enabled": False, "state": "off", "contract": "spend/1",
                          "strong_auth_enrolled": False})
        self.assertEqual(caps["realtime_bus_v1"],
                         {"enabled": False, "state": "off", "contract": "realtime-bus/1"})
        self.assertEqual(caps["track_upload_v1"],
                         {"enabled": False, "state": "off", "contract": "track-upload/1"})
        # 2026-11-25 的 4 个新开关：文件里没写它们，按契约读作 on
        self.assertEqual(caps["memories_v1"],
                         {"enabled": True, "state": "on", "contract": "memories/1"})
        self.assertEqual(caps["notifications_v1"],
                         {"enabled": True, "state": "on", "contract": "notifications/1"})
        self.assertEqual(caps["tasks_write_v1"],
                         {"enabled": True, "state": "on", "contract": "tasks-write/1"})
        self.assertEqual(caps["playback_receipts_v1"],
                         {"enabled": True, "state": "on", "contract": "playback-receipts/1"})
        self.assertEqual(caps["shortcuts_v1"], {"enabled": True, "state": "on"})

    def test_gateway_version_appends_release_tag(self):
        try:
            os.environ["JARVIS_WATCH_RELEASE"] = "test-release-9"
            self.assertEqual(self.snapshot()["gateway_version"],
                             wg.GATEWAY_VERSION + "+test-release-9")
            os.environ.pop("JARVIS_WATCH_RELEASE", None)
            self.assertEqual(self.snapshot()["gateway_version"], wg.GATEWAY_VERSION)
        finally:
            os.environ.pop("JARVIS_WATCH_RELEASE", None)

    # 3 ------------------------------------------------------- no extras

    def test_query_string_and_body_are_rejected(self):
        status, body, _ = self.call("GET", "/v1/capabilities?limit=1", token=self.token)
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body), {"error": "invalid_request"})
        status, body, _ = self.call("GET", "/v1/capabilities", b"x", token=self.token)
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body), {"error": "invalid_request"})

    # 4 ---------------------------------------------- absence means safe

    def test_missing_file_keeps_only_the_default_on_set_on(self):
        payload = self.snapshot()
        self.assertEqual(payload["environment"], "production")
        caps = payload["capabilities"]
        for name in CAPABILITY_KEYS:
            expected_on = name in DEFAULT_ON_KEYS
            self.assertEqual(caps[name]["enabled"], expected_on, name)
            self.assertEqual(caps[name]["state"], "on" if expected_on else "off", name)

    def test_broken_file_fails_safe(self):
        off = "off"
        # Any invalid entry in a file that exists poisons the whole file
        # (red team R2): everything off, shortcuts_v1 included, because an
        # operator deployed a config we cannot trust. The "unconfigured
        # keeps shortcuts on" exception only applies to a key that is truly
        # absent, which test_file_change_applies_on_the_next_request covers.
        all_off = {name: off for name in CAPABILITY_KEYS}
        cases = [
            ("bad json", "{not json"),
            ("capabilities not a dict", {"schema_version": 1, "capabilities": []}),
            ("future schema", {"schema_version": 2,
                               "capabilities": {"shortcuts_v1": {"state": "on"}}}),
            ("entry not a dict", {"schema_version": 1,
                                  "capabilities": {"spend_v1": "on"}}),
            ("entry is null", {"schema_version": 1,
                               "capabilities": {"spend_v1": None}}),
            ("unknown state", {"schema_version": 1,
                               "capabilities": {"shortcuts_v1": {"state": "enabled"}}}),
            ("wrong state type", {"schema_version": 1,
                                  "capabilities": {"health_upload_v1": {"state": 5}}}),
            ("wrong devices type", {"schema_version": 1,
                                    "capabilities": {"health_upload_v1":
                                                     {"state": "rollout", "devices": "watch-1"}}}),
        ]
        for label, content in cases:
            with self.subTest(label=label):
                if isinstance(content, str):
                    self.capabilities_path.write_text(content, encoding="utf-8")
                else:
                    self.write_capabilities(content)
                caps = self.snapshot()["capabilities"]
                self.assertEqual(list(caps), CAPABILITY_KEYS)
                for name in CAPABILITY_KEYS:
                    self.assertFalse(caps[name]["enabled"], (label, name))
                    self.assertEqual(caps[name]["state"], "off", (label, name))

    def test_invalid_entry_kills_whole_config_including_shortcuts(self):
        # Red team R2: one invalid known entry - here an unknown state on a
        # non-shortcut capability, with shortcuts_v1 left unconfigured - must
        # turn the whole file untrusted: all five off, shortcut routes 404,
        # and the studio stand-in never called.
        self.write_capabilities({"schema_version": 1, "environment": "production",
                                 "capabilities": {"health_upload_v1": {"state": "live"}}})
        caps = self.snapshot()["capabilities"]
        for name in CAPABILITY_KEYS:
            self.assertFalse(caps[name]["enabled"], name)
            self.assertEqual(caps[name]["state"], "off", name)
        stub = _StubStudio()
        self.gateway.shortcuts = stub
        _, unknown_body, _ = self.call("GET", "/v1/definitely/not/a/route")
        for method, path, body in (("POST", "/v1/shortcuts/generate", b'{"prompt":"x"}'),
                                   ("GET", "/v1/shortcuts/files/" + "1" * 32 + ".shortcut", None),
                                   ("GET", "/v1/shortcuts/health", None)):
            status, resp, _ = self.call(method, path, body, token=self.token)
            self.assertEqual(status, 404, (method, path))
            self.assertEqual(resp, unknown_body, (method, path))
        self.assertEqual(stub.calls, [])

    def test_null_shortcuts_entry_kills_whole_config(self):
        # A present-but-null key is invalid, not unconfigured: the documented
        # shortcuts_v1 exception must not resurrect the old routes.
        self.write_capabilities({"schema_version": 1, "environment": "production",
                                 "capabilities": {"shortcuts_v1": None}})
        caps = self.snapshot()["capabilities"]
        for name in CAPABILITY_KEYS:
            self.assertFalse(caps[name]["enabled"], name)
            self.assertEqual(caps[name]["state"], "off", name)
        stub = _StubStudio()
        self.gateway.shortcuts = stub
        status, _, _ = self.call("POST", "/v1/shortcuts/generate",
                                 b'{"prompt":"x"}', token=self.token)
        self.assertEqual(status, 404)
        status, _, _ = self.call("GET", "/v1/shortcuts/files/" + "1" * 32 + ".shortcut")
        self.assertEqual(status, 404)
        status, _, _ = self.call("GET", "/v1/shortcuts/health")
        self.assertEqual(status, 404)
        self.assertEqual(stub.calls, [])

    def test_invalid_utf8_file_fails_safe_without_500(self):
        # Bytes that are not valid UTF-8 must degrade to all-off at the read
        # stage, not escape as UnicodeDecodeError and surface as a 500.
        self.capabilities_path.write_bytes(b'\xff\xfe{')
        status, body, _ = self.call("GET", "/v1/capabilities", token=self.token)
        self.assertEqual(status, 200, body)
        caps = json.loads(body)["capabilities"]
        for name in CAPABILITY_KEYS:
            self.assertFalse(caps[name]["enabled"], name)
            self.assertEqual(caps[name]["state"], "off", name)
        status, _, _ = self.call("POST", "/v1/shortcuts/generate",
                                 b'{"prompt":"x"}', token=self.token)
        self.assertEqual(status, 404)
        status, _, _ = self.call("GET", "/v1/shortcuts/files/" + "1" * 32 + ".shortcut")
        self.assertEqual(status, 404)
        status, _, _ = self.call("GET", "/v1/shortcuts/health")
        self.assertEqual(status, 404)

    def test_unknown_capability_names_are_ignored(self):
        self.write_capabilities({"schema_version": 1, "environment": "production",
                                 "capabilities": {"future_v9": {"state": "on"},
                                                  "spend_v1": {"state": "on"}}})
        caps = self.snapshot()["capabilities"]
        self.assertEqual(list(caps), CAPABILITY_KEYS)
        self.assertTrue(caps["spend_v1"]["enabled"])
        self.assertNotIn("future_v9", caps)

    def test_unknown_environment_reads_as_production(self):
        self.write_capabilities({"schema_version": 1, "environment": "staging",
                                 "capabilities": {}})
        payload = self.snapshot()
        self.assertEqual(payload["environment"], "production")

    # 5 --------------------------------------------------------- rollout

    def test_rollout_is_device_scoped(self):
        self.write_capabilities({"schema_version": 1, "environment": "production",
                                 "capabilities": {"health_upload_v1":
                                                  {"state": "rollout", "devices": ["watch-1"]}}})
        self.assertTrue(self.snapshot(token=self.token)["capabilities"]["health_upload_v1"]["enabled"])
        self.assertFalse(self.snapshot(token=self.phone_token)["capabilities"]["health_upload_v1"]["enabled"])

    # 6 ---------------------------------------------------- live reload

    def test_file_change_applies_on_the_next_request(self):
        self.write_capabilities({"schema_version": 1,
                                 "capabilities": {"spend_v1": {"state": "off"}}})
        caps = self.snapshot()["capabilities"]
        self.assertFalse(caps["spend_v1"]["enabled"])
        self.assertTrue(caps["shortcuts_v1"]["enabled"])
        self.write_capabilities({"schema_version": 1,
                                 "capabilities": {"spend_v1": {"state": "on"},
                                                  "shortcuts_v1": {"state": "retired"}}})
        caps = self.snapshot()["capabilities"]
        self.assertTrue(caps["spend_v1"]["enabled"])
        self.assertFalse(caps["shortcuts_v1"]["enabled"])
        self.assertEqual(caps["shortcuts_v1"]["state"], "retired")

    # 7 ------------------------------------------ shortcuts_v1 killing

    def test_retired_shortcuts_routes_are_404_and_studio_untouched(self):
        stub = _StubStudio()
        self.gateway.shortcuts = stub
        self.write_capabilities({"schema_version": 1, "environment": "production",
                                 "capabilities": {"shortcuts_v1": {"state": "retired"}}})
        _, unknown_body, _ = self.call("GET", "/v1/definitely/not/a/route")

        status, body, _ = self.call("POST", "/v1/shortcuts/generate",
                                    b'{"prompt":"x"}', token=self.token)
        self.assertEqual(status, 404)
        self.assertEqual(body, unknown_body)  # byte-identical to an unknown path
        status, body, _ = self.call("GET", "/v1/shortcuts/files/" + "1" * 32 + ".shortcut")
        self.assertEqual(status, 404)
        self.assertEqual(body, unknown_body)
        status, body, _ = self.call("GET", "/v1/shortcuts/health")
        self.assertEqual(status, 404)
        self.assertEqual(body, unknown_body)
        self.assertEqual(stub.calls, [])  # no LLM, no signing, no store read

        # Restoring "on" brings all three routes back on the next request.
        self.write_capabilities({"schema_version": 1, "environment": "production",
                                 "capabilities": {"shortcuts_v1": {"state": "on"}}})
        status, body, _ = self.call("POST", "/v1/shortcuts/generate",
                                    b'{"prompt":"x"}', token=self.token)
        self.assertEqual(status, 200, body)
        self.assertEqual(stub.calls, ["generate"])
        status, body, _ = self.call("GET", "/v1/shortcuts/files/" + "1" * 32 + ".shortcut")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"STUB-FILE")
        status, body, _ = self.call("GET", "/v1/shortcuts/health")
        self.assertEqual(status, 200)
        self.assertEqual(stub.calls, ["generate", "store.get", "health"])

    def test_shortcuts_rollout_serves_listed_device_but_not_anonymous(self):
        stub = _StubStudio()
        self.gateway.shortcuts = stub
        self.write_capabilities({"schema_version": 1, "environment": "production",
                                 "capabilities": {"shortcuts_v1":
                                                  {"state": "rollout", "devices": ["watch-1"]}}})
        status, _, _ = self.call("POST", "/v1/shortcuts/generate",
                                 b'{"prompt":"x"}', token=self.token)
        self.assertEqual(status, 200)  # listed device passes
        status, _, _ = self.call("POST", "/v1/shortcuts/generate",
                                 b'{"prompt":"x"}', token=self.phone_token)
        self.assertEqual(status, 404)  # unlisted device is closed
        status, _, _ = self.call("GET", "/v1/shortcuts/health")
        self.assertEqual(status, 404)  # anonymous routes: rollout reads as off
        status, _, _ = self.call("GET", "/v1/shortcuts/files/" + "1" * 32 + ".shortcut")
        self.assertEqual(status, 404)
        self.assertEqual(stub.calls, ["generate"])

    # 8 ------------------------------------------------------- rate limit

    def test_capabilities_bucket_is_rate_limited(self):
        statuses = [self.call("GET", "/v1/capabilities", token=self.token)[0]
                    for _ in range(CAPABILITIES_LIMIT + 1)]
        self.assertEqual(statuses[:CAPABILITIES_LIMIT], [200] * CAPABILITIES_LIMIT)
        self.assertEqual(statuses[CAPABILITIES_LIMIT], 429)
        status, _, headers = self.call("GET", "/v1/capabilities", token=self.token)
        self.assertEqual(status, 429)
        self.assertIn("Retry-After", headers)
        # another device is not affected
        self.assertEqual(self.call("GET", "/v1/capabilities", token=self.phone_token)[0], 200)

    # 9 ------------------------------------------------------ no leakage

    def test_broken_file_diagnostics_never_leak_paths(self):
        self.capabilities_path.write_text("{not json", encoding="utf-8")
        captured = io.StringIO()
        real_stderr = sys.stderr
        sys.stderr = captured
        try:
            status, body, _ = self.call("GET", "/v1/capabilities", token=self.token)
        finally:
            sys.stderr = real_stderr
        self.assertEqual(status, 200)
        self.assertNotIn(str(self.tmp), body.decode("utf-8"))
        self.assertNotIn(str(self.capabilities_path), captured.getvalue())


if __name__ == "__main__":
    unittest.main()
