"""spend_v1 kill switch: closed by default, and closed before any body read.

Run from packaging/: python3 -m pytest test_spend_gate.py -q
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

SPEND_ID = "spd-" + "a" * 32


class SpendGateCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="wg-spendg-"))
        self.state = self.tmp / "state"
        self.state.mkdir(mode=0o700)
        self.capabilities = self.tmp / "capabilities.json"
        self.capabilities.write_text(json.dumps({"schema_version": 1, "capabilities": {}}))
        self.token = "phone-" + os.urandom(6).hex()
        devices = self.tmp / "devices.json"
        devices.write_text(json.dumps({"devices": [
            {"device_id": "phone-1", "name": "phone", "kind": "phone",
             "sha256": hashlib.sha256(self.token.encode()).hexdigest(),
             "created_at": 0, "revoked_at": None}]}))
        os.chmod(devices, 0o600)
        self._saved = {n: os.environ.get(n) for n in
                       ("JARVIS_WATCH_CAPABILITIES_FILE", "JARVIS_WATCH_SPEND_DB",
                        "JARVIS_WATCH_SPEND_BUDGET_FILE")}
        os.environ["JARVIS_WATCH_CAPABILITIES_FILE"] = str(self.capabilities)
        os.environ["JARVIS_WATCH_SPEND_DB"] = str(self.tmp / "spend" / "s.sqlite3")
        os.environ["JARVIS_WATCH_SPEND_BUDGET_FILE"] = str(self.tmp / "spend" / "budget.json")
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

    def call(self, method, path, body=None, headers=None):
        hdrs = {"Authorization": "Bearer " + self.token}
        hdrs.update(headers or {})
        data = json.dumps(body).encode() if body is not None else None
        if data is not None:
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(self.base + path, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def test_every_spend_route_is_closed_by_default(self) -> None:
        for method, path, body in [
            ("GET", "/v1/spend/requests?status=pending", None),
            ("GET", "/v1/spend/requests/%s" % SPEND_ID, None),
            ("POST", "/v1/spend/requests/%s/challenge" % SPEND_ID, {}),
            ("POST", "/v1/spend/requests/%s/decision" % SPEND_ID,
             {"request_id": str(uuid.uuid4()), "decision": "reject", "reason": "x"}),
            ("GET", "/v1/spend/budget?month=2026-11", None),
            ("GET", "/v1/spend/ledger?month=2026-11", None),
            ("POST", "/v1/spend/keys/challenge", {}),
            ("POST", "/v1/spend/keys", {}),
        ]:
            with self.subTest(route=path):
                status, raw = self.call(method, path, body)
                self.assertEqual(status, 404, raw)
                self.assertEqual(json.loads(raw),
                                 {"error": "capability_disabled", "code": "capability_disabled"})

    def test_closed_before_the_body_is_read_and_no_ledger_is_created(self) -> None:
        status, raw = self.call("POST", "/v1/spend/requests/%s/decision" % SPEND_ID,
                                headers={"Content-Length": "99999999999999999999"})
        self.assertEqual(status, 404, raw)
        self.assertEqual(json.loads(raw).get("code"), "capability_disabled")
        self.assertFalse((self.tmp / "spend").exists(),
                         "the ledger must not be created while the switch is off")


if __name__ == "__main__":
    unittest.main()
