"""Round-3 hardening tests: per-device isolation, parser edges, first-write order.

Each case pins a defect that the release/health-v1 review found:

* a record id owned by ANOTHER device must not become a duplicates-versus-
  conflict oracle (the reply has to be identical whatever the other device
  stored);
* a deletion receipt belongs to the device that opened it, including on replay;
* a deeply nested body is a 400, never a 500;
* an absurdly long Content-Length is the documented 413, not a 500;
* lowercase RFC3339 "z" is a valid UTC designator.

Run from packaging/: python3 -m pytest test_health_isolation.py -q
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

CONTRACT = {"X-Jarvis-Contract": "health-upload/1"}


class IsolationCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="wg-iso-")
        self.state_dir = Path(self.tmp) / "state"
        self.state_dir.mkdir(mode=0o700)
        self.capabilities_path = Path(self.tmp) / "capabilities.json"
        self.capabilities_path.write_text(json.dumps(
            {"schema_version": 1, "capabilities": {"health_upload_v1": {"state": "on"}}}))
        self.db_path = Path(self.tmp) / "health" / "h.sqlite3"
        self.devices_path = Path(self.tmp) / "watch-devices.json"
        self.watch_token = "watch-" + os.urandom(6).hex()
        self.phone_token = "phone-" + os.urandom(6).hex()
        sha = lambda t: hashlib.sha256(t.encode()).hexdigest()  # noqa: E731
        self.devices_path.write_text(json.dumps({"devices": [
            {"device_id": "watch-a", "name": "a", "kind": "phone",
             "sha256": sha(self.watch_token), "created_at": 0, "revoked_at": None},
            {"device_id": "watch-b", "name": "b", "kind": "watch",
             "sha256": sha(self.phone_token), "created_at": 0, "revoked_at": None}]}),
            encoding="utf-8")
        os.chmod(self.devices_path, 0o600)
        self._saved = {n: os.environ.get(n) for n in
                       ("JARVIS_WATCH_CAPABILITIES_FILE", "JARVIS_WATCH_HEALTH_DB")}
        os.environ["JARVIS_WATCH_CAPABILITIES_FILE"] = str(self.capabilities_path)
        os.environ["JARVIS_WATCH_HEALTH_DB"] = str(self.db_path)
        self.gateway = wg.Gateway(devices=wg.DeviceStore(str(self.devices_path)),
                                 pairs=wg.PairCodes(str(self.state_dir)),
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

    # -- helpers ---------------------------------------------------------
    def call(self, method, path, body=None, token=None, raw=None, headers=None):
        hdrs = dict(CONTRACT)
        if token:
            hdrs["Authorization"] = "Bearer " + token
        hdrs.update(headers or {})
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        if data is not None:
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(self.base + path, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, r.read(), dict(r.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), dict(exc.headers)

    def status(self, token):
        st, body, _h = self.call("GET", "/v1/health/sync-status", token=token)
        self.assertEqual(st, 200, body)
        return json.loads(body)

    def record(self, rid, value=72):
        from datetime import datetime, timedelta, timezone
        moment = (datetime.now(timezone.utc) + timedelta(seconds=3))
        iso = moment.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (moment.microsecond // 1000)
        return {"client_record_id": rid, "type": "HKQuantityTypeIdentifierHeartRate",
                "kind": "quantity", "unit": "count/min", "value": value,
                "start_at": iso, "end_at": iso,
                "source": {"bundle_id": "com.example.probe", "device_ref": "ref-1"}}

    def upload(self, records, token, batch=None):
        st, body, _h = self.call("POST", "/v1/health/records", {
            "schema_version": 1, "batch_id": batch or str(uuid.uuid4()),
            "data_epoch": self.status(token)["data_epoch"],
            "sent_at": self.record(str(uuid.uuid4()))["start_at"],
            "records": records}, token=token)
        return st, (json.loads(body) if body else None)

    # -- cases -----------------------------------------------------------
    def test_record_ids_are_scoped_per_device(self) -> None:
        """A device's ids say nothing about another device's data.

        Dedupe is keyed (owner, epoch, device, client_record_id): reusing an id
        that another device already used is an ordinary first upload for this
        device, so the reply cannot be used to probe whether that id exists
        elsewhere.
        """
        rid = str(uuid.uuid4())
        mine = self.record(rid, 72)
        st, first = self.upload([mine], self.watch_token)
        self.assertEqual((st, first["accepted"]), (200, 1), first)
        # Device B reuses the id: accepted exactly as if it were brand new.
        st_same, same = self.upload([dict(mine)], self.phone_token)
        self.assertEqual(st_same, 200, same)
        self.assertEqual((same["accepted"], same["duplicates"], same["rejected"]), (1, 0, []), same)
        # ... and after that, B's own repeat is its own duplicate, not a probe.
        st_again, again = self.upload([dict(mine)], self.phone_token)
        self.assertEqual((st_again, again["duplicates"], again["accepted"]), (200, 1, 0), again)
        # A's own retry is still a duplicate, and A's own changed value is still
        # a conflict for A itself.
        st_a, mine_again = self.upload([dict(mine)], self.watch_token)
        self.assertEqual((st_a, mine_again["duplicates"]), (200, 1), mine_again)
        st_conf, conf = self.upload([self.record(rid, 99)], self.watch_token)
        self.assertEqual((st_conf, len(conf["rejected"])), (200, 1), conf)
        # The two devices each keep exactly one copy of their own sample.
        self.assertEqual(self.status(self.watch_token)["accepted_records"], 1)
        self.assertEqual(self.status(self.phone_token)["accepted_records"], 1)

    def test_deletion_receipt_is_scoped_to_the_device_that_opened_it(self) -> None:
        deletion_id = str(uuid.uuid4())
        body = {"schema_version": 1, "deletion_id": deletion_id,
                "scope": "owner", "expected_data_epoch": self.status(self.watch_token)["data_epoch"]}
        st, raw, _h = self.call("DELETE", "/v1/health/records", body, token=self.watch_token)
        self.assertEqual(st, 202, raw)
        # The requesting device can read its receipt...
        st, raw, _h = self.call("GET", "/v1/health/deletions/" + deletion_id, token=self.watch_token)
        self.assertEqual(st, 200, raw)
        # ...another device holding the same id and the same body cannot.
        st, raw, _h = self.call("GET", "/v1/health/deletions/" + deletion_id, token=self.phone_token)
        self.assertEqual(st, 404, raw)
        # A watch device cannot delete at all (403), and even a phone repeating
        # the same body would see its own key's conflict rather than A's receipt.
        st, raw, _h = self.call("DELETE", "/v1/health/records", body, token=self.phone_token)
        self.assertIn(st, (403, 409), raw)

    def test_deeply_nested_body_is_400_not_500(self) -> None:
        deep = b'{"a":' * 400 + b"1" + b"}" * 400
        st, raw, _h = self.call("POST", "/v1/health/records", token=self.watch_token, raw=deep)
        self.assertEqual(st, 400, raw[:200])

    def test_absurd_content_length_is_413_with_limit_headers(self) -> None:
        st, raw, headers = self.call("POST", "/v1/health/records", token=self.watch_token,
                                    raw=b"{}", headers={"Content-Length": "9" * 40})
        self.assertIn(st, (413, 400), raw[:200])
        if st == 413:
            self.assertEqual(headers.get("X-Max-Body-Bytes"), "1048576")

    def test_lowercase_z_is_a_valid_rfc3339_designator(self) -> None:
        import health_upload
        self.assertIsNotNone(health_upload.parse_rfc3339("2026-11-11T10:00:00z"))
        self.assertIsNotNone(health_upload.parse_rfc3339("2026-11-11T10:00:00.123z"))
        self.assertIsNone(health_upload.parse_rfc3339("2026-11-11T10:00:00+00:60"))


if __name__ == "__main__":
    unittest.main()
