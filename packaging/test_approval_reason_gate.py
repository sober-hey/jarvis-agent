"""approval_reason_v1 kill switch: ordering and default-closed behaviour.

The history route lives in the mobile_approvals bucket, whose dispatch branch
reads the request body before any handler runs. The switch therefore has to be
consulted in the dispatch layer itself, before that read.

Run from packaging/: python3 -m pytest test_approval_reason_gate.py -q
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import watch_gateway as wg  # noqa: E402


class ApprovalReasonGateCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="wg-argate-"))
        self.state = self.tmp / "state"
        self.state.mkdir(mode=0o700)
        self.capabilities = self.tmp / "capabilities.json"
        self.write_capabilities({})
        self.token = "phone-" + os.urandom(6).hex()
        devices = self.tmp / "devices.json"
        devices.write_text(json.dumps({"devices": [
            {"device_id": "phone-1", "name": "phone", "kind": "phone",
             "sha256": hashlib.sha256(self.token.encode()).hexdigest(),
             "created_at": 0, "revoked_at": None}]}))
        os.chmod(devices, 0o600)
        self._saved = {n: os.environ.get(n) for n in ("JARVIS_WATCH_CAPABILITIES_FILE",)}
        os.environ["JARVIS_WATCH_CAPABILITIES_FILE"] = str(self.capabilities)
        self.gateway = wg.Gateway(devices=wg.DeviceStore(str(devices)),
                                  pairs=wg.PairCodes(str(self.state)),
                                  upstream="127.0.0.1:1")
        self.server = wg.make_server(self.gateway, "127.0.0.1:0")
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        for name, value in self._saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def write_capabilities(self, capabilities) -> None:
        self.capabilities.write_text(json.dumps(
            {"schema_version": 1, "environment": "production",
             "capabilities": capabilities}), encoding="utf-8")

    def call(self, path, body=None):
        headers = {"Authorization": "Bearer " + self.token}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def test_history_is_disabled_by_default(self) -> None:
        status, raw = self.call("/v1/mobile-approvals/apr-%s/decisions" % ("a" * 32))
        self.assertEqual(status, 404, raw)
        self.assertEqual(json.loads(raw),
                         {"error": "capability_disabled", "code": "capability_disabled"})

    def test_switch_on_reaches_the_bridge(self) -> None:
        self.write_capabilities({"approval_reason_v1": {"state": "on"}})
        status, raw = self.call("/v1/mobile-approvals/apr-%s/decisions" % ("a" * 32))
        self.assertNotEqual(json.loads(raw).get("code"), "capability_disabled", raw)


if __name__ == "__main__":
    unittest.main()
