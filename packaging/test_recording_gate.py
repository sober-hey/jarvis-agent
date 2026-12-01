"""recording_upload_v1 kill switch: default closed, and closed before any body read.

Run from packaging/: python3 -m pytest test_recording_gate.py -q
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

REC = str(uuid.uuid4())


class RecordingGateCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="wg-recg-"))
        self.state = self.tmp / "state"
        self.state.mkdir(mode=0o700)
        self.capabilities = self.tmp / "capabilities.json"
        self.capabilities.write_text(json.dumps({"schema_version": 1, "capabilities": {}}))
        self.token = "watch-" + os.urandom(6).hex()
        devices = self.tmp / "devices.json"
        devices.write_text(json.dumps({"devices": [
            {"device_id": "watch-1", "name": "watch", "kind": "watch",
             "sha256": hashlib.sha256(self.token.encode()).hexdigest(),
             "created_at": 0, "revoked_at": None}]}))
        os.chmod(devices, 0o600)
        self._saved = {n: os.environ.get(n) for n in
                       ("JARVIS_WATCH_CAPABILITIES_FILE", "JARVIS_WATCH_RECORDINGS_DIR")}
        os.environ["JARVIS_WATCH_CAPABILITIES_FILE"] = str(self.capabilities)
        os.environ["JARVIS_WATCH_RECORDINGS_DIR"] = str(self.tmp / "recordings")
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

    def test_every_recording_route_is_closed_by_default(self) -> None:
        for method, path, body in [
            ("POST", "/v1/recordings", {"recording_id": REC, "total_bytes": 1024,
                                        "total_sha256": "a" * 64, "duration_seconds": 10,
                                        "media_type": "audio/mp4", "media_layout": "single"}),
            ("PUT", "/v1/recordings/%s/chunks/0" % REC, None),
            ("POST", "/v1/recordings/%s/complete" % REC, {"completion_id": str(uuid.uuid4())}),
            ("GET", "/v1/recordings/%s" % REC, None),
            ("DELETE", "/v1/recordings/%s" % REC, None),
        ]:
            with self.subTest(route=path):
                status, raw = self.call(method, path, body)
                self.assertEqual(status, 404, raw)
                self.assertEqual(json.loads(raw),
                                 {"error": "capability_disabled", "code": "capability_disabled"})

    def test_closed_before_the_body_is_read_or_the_store_created(self) -> None:
        # A chunk PUT with a huge Content-Length still answers the switch first.
        status, raw = self.call("PUT", "/v1/recordings/%s/chunks/0" % REC,
                               headers={"Content-Length": "99999999999999999999"})
        self.assertEqual(status, 404, raw)
        self.assertEqual(json.loads(raw).get("code"), "capability_disabled")
        self.assertFalse((self.tmp / "recordings").exists(),
                         "no store may be created while the switch is off")

    def test_legacy_transcription_route_still_works_while_off(self) -> None:
        status, raw = self.call("GET", "/v1/recordings/%s/transcription" % REC)
        self.assertNotEqual(json.loads(raw).get("code"), "capability_disabled", raw)


if __name__ == "__main__":
    unittest.main()
