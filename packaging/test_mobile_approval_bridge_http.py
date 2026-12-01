"""Real localhost HTTP coverage for mobile approval routes."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

import watch_gateway as wg
from mobile_approval_bridge import BridgeError, MobileApprovalBridge


class MobileHTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.devices = root / "devices.json"
        self.token = "watch-http-token"
        self.devices.write_text(json.dumps({"devices": [{
            "device_id": "watch-1", "name": "test", "kind": "watch",
            "sha256": hashlib.sha256(self.token.encode()).hexdigest(),
            "created_at": 0, "revoked_at": None,
        }]}))
        os.chmod(self.devices, 0o600)
        self.bridge = MobileApprovalBridge(root / "data", policy_root=root / "data", device_lookup=None)
        self.item_id = "apr-" + "a" * 32
        self.view = {
            "kind": "execution_approval", "id": self.item_id, "revision": 1,
            "digest": "sha256:" + "b" * 64, "summary": "safe test approval",
            "details": {"handoff_required": False}, "status": "pending",
            "expires_at": None, "allowed_actions": ["approve", "reject"],
            "requires_strong_auth": False, "receipt": None,
            "human": {"what": "测试", "why": "测试原因", "if_approve": "通过", "if_reject": "拒绝", "advice": "建议"},
            "task_state": {"phase": "waiting_approval", "summary": "测试",
                           "steps_done": [], "steps_pending": [],
                           "unknown_effects": False, "unknown_reason": None,
                           "decided_by": None, "decided_at": None, "authority": "sir"},
        }
        self.server = wg.make_server(
            wg.Gateway(devices=wg.DeviceStore(str(self.devices)), pairs=wg.PairCodes(str(root / "pairs")),
                       upstream="127.0.0.1:1", mobile_approvals=self.bridge),
            "127.0.0.1:0",
        )
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:" + str(self.server.server_address[1])

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def call(self, method, path, payload=None, token=True):
        data = None if payload is None else json.dumps(payload).encode()
        headers = {}
        if token:
            headers["Authorization"] = "Bearer " + self.token
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    def test_list_detail_decision_receipt_and_replay_are_device_authenticated(self):
        with patch.object(self.bridge, "list_items", return_value=[self.view]), patch.object(self.bridge, "detail", return_value=self.view), patch.object(self.bridge, "_apply", return_value={"status": "rejected", "effect": "none"}):
            status, body = self.call("GET", "/v1/mobile-approvals")
            self.assertEqual(status, 200)
            self.assertEqual(body["approvals"][0]["kind"], "execution_approval")
            status, body = self.call("GET", "/v1/mobile-approvals/" + self.item_id)
            self.assertEqual(status, 200)
            self.assertEqual(set(body), {"kind", "id", "revision", "digest", "summary", "details", "status", "expires_at", "allowed_actions", "requires_strong_auth", "receipt", "task_state", "human"})
            payload = {"request_id": "http-1", "decision": "reject", "revision": 1, "digest": self.view["digest"]}
            status, first = self.call("POST", "/v1/mobile-approvals/" + self.item_id + "/decision", payload)
            status2, second = self.call("POST", "/v1/mobile-approvals/" + self.item_id + "/decision", payload)
            self.assertEqual((status, status2), (200, 200))
            self.assertEqual(first, second)
            status, receipt = self.call("GET", "/v1/mobile-approval-decisions/http-1")
            self.assertEqual((status, receipt), (200, first))
            conflict = {**payload, "decision": "approve"}
            status, body = self.call("POST", "/v1/mobile-approvals/" + self.item_id + "/decision", conflict)
            self.assertEqual((status, body["error"]), (409, "request_id_payload_conflict"))

    def test_already_decided_409_carries_machine_readable_decision(self):
        payload = {"request_id": "http-409", "decision": "approve",
                   "revision": 1, "digest": self.view["digest"]}
        error = BridgeError(409, "already_decided", data={
            "decision": "reject", "decided_by": "sir",
            "decided_at": "2026-11-23T08:10:11Z", "current_revision": 2,
        })
        with patch.object(self.bridge, "decide", side_effect=error):
            status, body = self.call("POST", "/v1/mobile-approvals/" + self.item_id + "/decision", payload)
        self.assertEqual(status, 409)
        self.assertEqual(body["code"], "already_decided")
        self.assertEqual(body["decision"], "reject")
        self.assertEqual(body["decided_by"], "sir")
        self.assertEqual(body["decided_at"], "2026-11-23T08:10:11Z")
        self.assertEqual(body["current_revision"], 2)

    def test_missing_or_revoked_device_and_strict_payload_are_refused(self):
        status, _ = self.call("GET", "/v1/mobile-approvals", token=False)
        self.assertEqual(status, 401)
        with patch.object(self.bridge, "detail", return_value=self.view):
            status, body = self.call("POST", "/v1/mobile-approvals/" + self.item_id + "/decision", {"request_id": "x", "decision": "reject"})
            self.assertEqual((status, body["error"]), (400, "invalid_request"))
            status, body = self.call("GET", "/v1/mobile-approvals/apr-" + "A" * 32)
            self.assertEqual((status, body["error"]), (404, "not_found"))
        data = json.loads(self.devices.read_text())
        data["devices"][0]["revoked_at"] = 1
        self.devices.write_text(json.dumps(data))
        os.chmod(self.devices, 0o600)
        status, _ = self.call("GET", "/v1/mobile-approvals")
        self.assertEqual(status, 401)


if __name__ == "__main__":
    unittest.main()
