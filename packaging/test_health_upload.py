"""health_upload_v1 contract tests: ingest, status, batch lookup, deletion.

Contract source: docs/contracts/CLIENT_REPLY_20261111.md §2 (field shapes the
client decodes, which win on conflict) over docs/contracts/
HEALTH_UPLOAD_CONTRACT.md §3-§7.

Every assertion goes through the HTTP surface of watch_gateway; this file
never imports health_upload, so it also runs (and must fail with plain
assertion errors, not import errors) against a baseline watch_gateway.py that
has none of the five health routes.

Run from packaging/: python3 -m pytest test_health_upload.py -q
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import watch_gateway as wg  # noqa: E402

CONTRACT_HEADER = {"X-Jarvis-Contract": "health-upload/1"}
HEART_TYPE = "HKQuantityTypeIdentifierHeartRate"
LIMITS = {"max_records": 500, "max_body_bytes": 1048576,
          "max_client_cursor_bytes": 16384}
MS_Z_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
S_Z_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
CURSOR_RE = re.compile(r"^c-\d{12}$")


def ms_iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + ("%03dZ" % (moment.microsecond // 1000))


class HealthUploadCase(unittest.TestCase):
    """Own base class so the existing gateway tests are not re-collected."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="wg-health-")
        self.state_dir = Path(self.tmp) / "state"
        self.state_dir.mkdir(mode=0o700)
        self.capabilities_path = Path(self.tmp) / "capabilities.json"
        self.health_dir = Path(self.tmp) / "health"
        self.db_path = self.health_dir / "health_upload.sqlite3"
        self.devices_path = Path(self.tmp) / "watch-devices.json"
        self.token = "watch-token-" + os.urandom(8).hex()
        self.phone_token = "phone-token-" + os.urandom(8).hex()
        sha = lambda t: hashlib.sha256(t.encode()).hexdigest()  # noqa: E731
        self.devices_path.write_text(json.dumps({"devices": [
            {"device_id": "watch-1", "name": "watch", "kind": "watch",
             "sha256": sha(self.token), "created_at": 0, "revoked_at": None},
            {"device_id": "phone-1", "name": "phone", "kind": "phone",
             "sha256": sha(self.phone_token), "created_at": 0, "revoked_at": None}]}),
            encoding="utf-8")
        os.chmod(self.devices_path, 0o600)

        self._saved_env = {name: os.environ.get(name) for name in
                           ("JARVIS_WATCH_CAPABILITIES_FILE", "JARVIS_WATCH_HEALTH_DB",
                            "JARVIS_WATCH_RELEASE")}
        os.environ["JARVIS_WATCH_CAPABILITIES_FILE"] = str(self.capabilities_path)
        os.environ["JARVIS_WATCH_HEALTH_DB"] = str(self.db_path)
        os.environ.pop("JARVIS_WATCH_RELEASE", None)
        # Default fixture: health_upload_v1 fully on for every device.
        self.write_capabilities({"schema_version": 1,
                                 "capabilities": {"health_upload_v1": {"state": "on"}}})

        self.gateway = wg.Gateway(
            devices=wg.DeviceStore(str(self.devices_path)),
            pairs=wg.PairCodes(str(self.state_dir)),
            upstream="127.0.0.1:1")
        self.server = wg.make_server(self.gateway, "127.0.0.1:0")
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        for name, value in self._saved_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    # -- helpers ---------------------------------------------------------

    def write_capabilities(self, payload) -> None:
        self.capabilities_path.write_text(json.dumps(payload), encoding="utf-8")

    def call(self, method, path, body=None, token=None, contract=True, raw_body=None):
        headers = dict(CONTRACT_HEADER) if contract else {}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        data = raw_body if raw_body is not None else (
            json.dumps(body).encode("utf-8") if body is not None else None)
        if data is not None:
            headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(self.base + path, data=data, headers=headers,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), dict(exc.headers)

    def status(self, token=None):
        status, body, _ = self.call("GET", "/v1/health/sync-status",
                                    token=token or self.token)
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def now_iso(self) -> str:
        # Millisecond precision. Two seconds ahead of the wall clock so the
        # timestamp is always at or after the collection bound that the first
        # status()/upload call pinned (and still far inside the 5-minute
        # future skew the contract allows).
        return ms_iso(datetime.now(timezone.utc) + timedelta(seconds=2))

    def heart(self, rid=None, value=72, start=None, end=None, unit="count/min"):
        return {"client_record_id": rid or str(uuid.uuid4()),
                "type": HEART_TYPE, "kind": "quantity", "unit": unit,
                "value": value, "start_at": start or self.now_iso(),
                "end_at": end or self.now_iso(),
                "source": {"bundle_id": "com.example.healthkit.probe",
                           "device_ref": "probe-ref-9f3a"}}

    def envelope(self, records, batch_id=None, epoch=None, **extra):
        env = {"schema_version": 1, "batch_id": batch_id or str(uuid.uuid4()),
               "data_epoch": epoch if epoch is not None else self.status()["data_epoch"],
               "sent_at": self.now_iso(), "records": records}
        env.update(extra)
        return env

    def upload(self, env, token=None):
        return self.call("POST", "/v1/health/records", body=env,
                         token=token or self.token)

    def upload_ok(self, env, token=None):
        status, body, _ = self.upload(env, token=token)
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def delete_body(self, expected=1, deletion_id=None):
        return {"schema_version": 1, "deletion_id": deletion_id or str(uuid.uuid4()),
                "scope": "owner", "expected_data_epoch": expected}

    def rows(self, query, params=()):
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        try:
            return conn.execute(query, params).fetchall()
        finally:
            conn.close()

    # 1 ------------------------------------------------------------ switch

    def test_capability_off_closes_all_five_routes_without_db(self):
        # Bodies are built with an explicit epoch so no status() call (which
        # would create the database) happens before the switch is off.
        post_body = json.dumps({
            "schema_version": 1, "batch_id": str(uuid.uuid4()),
            "data_epoch": 1, "sent_at": self.now_iso(),
            "records": [self.heart()]}).encode("utf-8")
        self.write_capabilities({"schema_version": 1, "capabilities": {}})
        uuid_text = str(uuid.uuid4())
        checks = [
            ("GET", "/v1/health/sync-status", None),
            ("POST", "/v1/health/records", post_body),
            ("GET", "/v1/health/batches/" + uuid_text, None),
            ("DELETE", "/v1/health/records",
             json.dumps(self.delete_body()).encode()),
            ("GET", "/v1/health/deletions/" + uuid_text, None),
        ]
        mismatches: list[str] = []
        for method, path, raw in checks:
            status, body, _ = self.call(method, path, raw_body=raw,
                                        token=self.token)
            mismatches.append("%s %s -> %d %s" % (
                method, path, status, body.decode("utf-8", "replace")))
        # One flat assertion (subTest would let a broken parent pass).
        expected = [
            "%s %s -> 404 %s" % (m, p, json.dumps(
                {"error": "capability_disabled", "code": "capability_disabled"}))
            for m, p, _r in checks]
        self.assertEqual(mismatches, expected)
        self.assertFalse(self.db_path.exists())
        self.assertFalse(self.health_dir.exists())

    # 2 ------------------------------------------------------- sync-status

    def test_sync_status_first_call_fields(self):
        payload = self.status()
        # S1 / 2026-11-25: collection_floor_adjustable + backfill_hint are
        # additive (the client decodes by field name, so an older build simply
        # ignores them) - they tell the client that backfilling is possible.
        self.assertEqual(set(payload), {
            "schema_version", "enabled", "data_epoch", "collection_not_before",
            "server_cursor", "last_client_cursor", "last_batch_id",
            "last_accepted_at", "accepted_records", "pending_batches",
            "deletion_state", "ingest_paused", "supported_types_version",
            "collection_floor_adjustable", "backfill_hint",
            "limits"})
        self.assertEqual(payload["schema_version"], 1)
        self.assertTrue(payload["enabled"])
        self.assertEqual(payload["data_epoch"], 1)
        self.assertIs(type(payload["data_epoch"]), int)
        self.assertRegex(payload["collection_not_before"], MS_Z_RE)
        moment = datetime.strptime(payload["collection_not_before"],
                                   "%Y-%m-%dT%H:%M:%S.%fZ").replace(
                                       tzinfo=timezone.utc)
        # 2026-12-01: a new account starts with INITIAL_WINDOW_DAYS (90) of
        # backfill room, so the floor is ~90 days back, not "now".
        age_days = (datetime.now(timezone.utc) - moment).total_seconds() / 86400
        self.assertGreater(age_days, 30)
        self.assertLess(age_days, 100)
        self.assertEqual(payload["server_cursor"], "")
        self.assertIsNone(payload["last_client_cursor"])
        self.assertIsNone(payload["last_batch_id"])
        self.assertIsNone(payload["last_accepted_at"])
        self.assertEqual(payload["accepted_records"], 0)
        self.assertEqual(payload["pending_batches"], 0)
        self.assertEqual(payload["deletion_state"], "none")
        self.assertFalse(payload["ingest_paused"])
        self.assertEqual(payload["supported_types_version"], "2026-11-11.1")
        self.assertEqual(payload["limits"], LIMITS)

    def test_sync_status_requires_contract_header(self):
        status, body, _ = self.call("GET", "/v1/health/sync-status",
                                    token=self.token, contract=False)
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body), {"error": "invalid_request"})

    # 3 --------------------------------------------------------- upload

    def test_upload_receipt_and_conservation(self):
        status = self.status()
        records = [self.heart(value=v) for v in (60, 61, 62)]
        receipt = self.upload_ok(self.envelope(records, client_cursor="cursor-1"))
        self.assertEqual(set(receipt), {
            "schema_version", "batch_id", "state", "replayed", "accepted",
            "duplicates", "rejected", "accepted_at", "server_cursor",
            "data_epoch", "rule_state"})
        self.assertEqual(receipt["schema_version"], 1)
        self.assertEqual(receipt["state"], "committed")
        self.assertFalse(receipt["replayed"])
        self.assertEqual(receipt["accepted"], 3)
        self.assertEqual(receipt["duplicates"], 0)
        self.assertEqual(receipt["rejected"], [])
        self.assertEqual(receipt["accepted"] + receipt["duplicates"]
                         + len(receipt["rejected"]), len(records))
        self.assertRegex(receipt["accepted_at"], S_Z_RE)
        self.assertRegex(receipt["server_cursor"], CURSOR_RE)
        self.assertEqual(receipt["server_cursor"], "c-000000000001")
        self.assertEqual(receipt["data_epoch"], status["data_epoch"])
        self.assertEqual(receipt["rule_state"], "pending")

        after = self.status()
        self.assertEqual(after["accepted_records"], 3)
        self.assertEqual(after["server_cursor"], "c-000000000001")
        self.assertEqual(after["last_client_cursor"], "cursor-1")
        self.assertEqual(after["last_batch_id"], receipt["batch_id"])
        self.assertEqual(after["last_accepted_at"], receipt["accepted_at"])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM upload_records")[0][0], 3)
        # The store owns only upload_* tables (the senses health database
        # owns the plain batches/records names); the index is prefixed too.
        tables = {row[0] for row in self.rows(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        indexes = {row[0] for row in self.rows(
            "SELECT name FROM sqlite_master WHERE type='index'")}
        self.assertEqual(
            tables, {"upload_owner_state", "upload_batches", "upload_records",
                     "upload_deletions", "upload_device_cursor",
                     # life-memory-r1 A4: which nights this store projected
                     # into the senses sleep table (so an owner deletion can
                     # remove exactly those rows). Still an upload_* table.
                     "upload_sleep_nights",
                     # S1 / 2026-11-25: the collection-floor audit ledger. It
                     # keeps the name the brief pinned (owner_state_audit, not
                     # upload_*-prefixed) and is not a senses-owned name
                     # (senses owns batches/events/findings/sleep/points/daily),
                     # so it cannot shadow a hub table; every write to it goes
                     # through lower_collection_not_before().
                     "owner_state_audit"})
        self.assertIn("upload_records_device_epoch", indexes)
        self.assertNotIn("records_device_epoch", indexes)

    def test_accepted_records_is_per_device(self):
        self.upload_ok(self.envelope([self.heart(), self.heart()]))
        self.assertEqual(self.status()["accepted_records"], 2)
        phone = self.status(token=self.phone_token)
        self.assertEqual(phone["accepted_records"], 0)
        self.assertEqual(phone["server_cursor"], "")
        self.upload_ok(self.envelope([self.heart()]), token=self.phone_token)
        self.assertEqual(self.status(token=self.phone_token)["accepted_records"], 1)
        self.assertEqual(self.status()["accepted_records"], 2)

    # 4 ---------------------------------------------------------- replay

    def test_replay_returns_original_receipt_and_writes_nothing(self):
        env = self.envelope([self.heart(value=64)])
        first = self.upload_ok(env)
        counts = (self.rows("SELECT COUNT(*) FROM upload_records")[0][0],
                  self.rows("SELECT COUNT(*) FROM upload_batches")[0][0])
        second = self.upload_ok(env)
        self.assertTrue(second["replayed"])
        expected = dict(first)
        expected["replayed"] = True
        self.assertEqual(second, expected)
        self.assertEqual(
            (self.rows("SELECT COUNT(*) FROM upload_records")[0][0],
             self.rows("SELECT COUNT(*) FROM upload_batches")[0][0]), counts)
        self.assertEqual(self.status()["server_cursor"], "c-000000000001")

    def test_same_batch_id_different_content_is_409(self):
        env = self.envelope([self.heart(value=64)])
        self.upload_ok(env)
        env["records"] = [self.heart(value=65)]
        status, body, _ = self.upload(env)
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(body),
                         {"error": "batch_conflict", "code": "batch_conflict"})
        self.assertEqual(self.rows("SELECT COUNT(*) FROM upload_records")[0][0], 1)

    # 5 -------------------------------------------------- cursor guards

    def test_base_server_cursor_mismatch_is_409_with_bare_body(self):
        first = self.upload_ok(self.envelope([self.heart()]))
        env = self.envelope([self.heart()],
                            base_server_cursor="c-000000000099")
        status, body, _ = self.upload(env)
        self.assertEqual(status, 409)
        self.assertEqual(set(json.loads(body)), {"error", "code"})
        self.assertEqual(json.loads(body)["error"], "cursor_conflict")
        # A matching base cursor is accepted.
        env = self.envelope([self.heart()],
                            base_server_cursor=first["server_cursor"])
        self.upload_ok(env)

    def test_base_server_cursor_on_empty_history_is_conflict(self):
        env = self.envelope([self.heart()], base_server_cursor="c-000000000001")
        status, body, _ = self.upload(env)
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(body)["error"], "cursor_conflict")

    def test_cursorless_batches_are_independent_and_idempotent(self):
        # Pipeline mode (2026-12-01): a batch may omit `base_server_cursor`, so
        # several independent bodies can be queued by the phone and handed to
        # the system background session at once. Arrival order is irrelevant:
        # identity is batch_id and records dedupe by client_record_id.
        first = self.envelope([self.heart(rid="pipe-1")])
        second = self.envelope([self.heart(rid="pipe-2")])
        self.assertNotIn("base_server_cursor", first)
        self.assertNotIn("base_server_cursor", second)
        later = self.upload_ok(second)          # arrives first on purpose
        earlier = self.upload_ok(first)
        self.assertEqual(earlier["accepted"], 1)
        self.assertEqual(later["accepted"], 1)

        replay = self.upload_ok(first)          # identical body: replay, not ingest
        self.assertTrue(replay["replayed"])
        # The replay hands back the original receipt verbatim; the point is
        # that it did not touch the table again.
        self.assertEqual(replay["accepted"], earlier["accepted"])
        counts = dict(self.rows(
            "SELECT client_record_id, COUNT(*) FROM upload_records"
            " WHERE client_record_id IN ('pipe-1','pipe-2')"
            " GROUP BY client_record_id"))
        self.assertEqual(counts, {"pipe-1": 1, "pipe-2": 1})

        status = self.status()
        self.assertTrue(status["server_cursor"])
        self.assertEqual(status["accepted_records"], 2)

    def test_data_epoch_mismatch_is_409(self):
        env = self.envelope([self.heart()], epoch=self.status()["data_epoch"] + 1)
        status, body, _ = self.upload(env)
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(body),
                         {"error": "data_epoch_mismatch", "code": "data_epoch_mismatch"})

    # 6 ------------------------------------------------------ empty batch

    def test_empty_batch_advances_client_cursor(self):
        receipt = self.upload_ok(self.envelope([], client_cursor="cursor-empty"))
        self.assertEqual(receipt["accepted"], 0)
        self.assertEqual(receipt["state"], "committed")
        self.assertEqual(receipt["server_cursor"], "c-000000000001")
        after = self.status()
        self.assertEqual(after["last_client_cursor"], "cursor-empty")
        self.assertEqual(after["last_batch_id"], receipt["batch_id"])
        self.assertEqual(after["accepted_records"], 0)

    # 7 ------------------------------------------------ record rejection

    def test_rejected_records_carry_their_codes(self):
        bound = datetime.strptime(self.status()["collection_not_before"],
                                  "%Y-%m-%dT%H:%M:%S.%fZ").replace(
                                      tzinfo=timezone.utc)
        same_id = str(uuid.uuid4())
        unsupported = self.heart(rid="r-unsupported")
        unsupported["type"] = "HKElectrocardiogramTypeIdentifier"  # in rejected_in_v1
        unsupported["unit"] = "mV"
        records = [
            unsupported,
            self.heart(rid="r-unit", unit="bpm"),
            self.heart(rid="r-range", value=999),
            self.heart(rid="r-past", start=ms_iso(bound - timedelta(hours=1)),
                       end=ms_iso(bound - timedelta(hours=1))),
            self.heart(rid="r-future",
                       end=ms_iso(datetime.now(timezone.utc)
                                  + timedelta(minutes=10))),
            self.heart(rid=same_id, value=72),
            self.heart(rid=same_id, value=73),
        ]
        receipt = self.upload_ok(self.envelope(records))
        codes = {item["index"]: item["code"] for item in receipt["rejected"]}
        self.assertEqual(codes[0], "unsupported_type")
        self.assertEqual(codes[1], "invalid_record")
        self.assertEqual(codes[2], "value_out_of_range")
        self.assertEqual(codes[3], "before_collection_epoch")
        self.assertEqual(codes[4], "future_timestamp")
        self.assertEqual(codes[6], "record_conflict")
        self.assertEqual(receipt["accepted"], 1)
        self.assertEqual(receipt["duplicates"], 0)
        self.assertEqual(receipt["accepted"] + receipt["duplicates"]
                         + len(receipt["rejected"]), len(records))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM upload_records")[0][0], 1)

    def test_more_invalid_records(self):
        same_id = str(uuid.uuid4())
        end_before_start = self.heart(rid="r-order")
        end_before_start["start_at"], end_before_start["end_at"] = \
            end_before_start["end_at"], ms_iso(datetime.now(timezone.utc)
                                               - timedelta(minutes=5))
        no_tz = self.heart(rid="r-naive")
        no_tz["start_at"] = "2026-11-11T12:00:00"  # RFC3339 without a timezone
        records = [
            end_before_start,
            no_tz,
            {"client_record_id": "r-missing", "type": HEART_TYPE,
             "kind": "quantity", "unit": "count/min", "value": 60,
             "start_at": self.now_iso(), "end_at": self.now_iso()},  # no source
            self.heart(rid="r-bool", value=True),
            self.heart(rid="r-unknown-field"),
        ]
        env = self.envelope(records)
        env["records"][4]["surprise"] = 1  # unknown record field
        receipt = self.upload_ok(env)
        codes = {item["index"]: item["code"] for item in receipt["rejected"]}
        for index in range(len(records)):
            self.assertEqual(codes[index], "invalid_record", index)
        self.assertEqual(receipt["accepted"], 0)

    def test_nan_value_is_invalid_record(self):
        env = self.envelope([self.heart(rid="r-nan")])
        # JSON has no NaN; the client would have to emit the bare literal,
        # and json.loads accepts it, so the record gate must reject it.
        raw = json.dumps(env).replace('"value": 72', '"value": NaN').encode()
        status, body, _ = self.call("POST", "/v1/health/records",
                                    raw_body=raw, token=self.token)
        self.assertEqual(status, 200, body)
        receipt = json.loads(body)
        self.assertEqual(receipt["accepted"], 0)
        self.assertEqual(receipt["rejected"][0]["code"], "invalid_record")

    def test_same_id_across_batches(self):
        rid = str(uuid.uuid4())
        record = self.heart(rid=rid, value=70)
        first = self.upload_ok(self.envelope([record]))
        self.assertEqual(first["accepted"], 1)
        dup = self.upload_ok(self.envelope([record]))
        self.assertEqual(dup["duplicates"], 1)
        self.assertEqual(dup["accepted"], 0)
        changed = self.heart(rid=rid, value=71)
        third = self.upload_ok(self.envelope([changed]))
        self.assertEqual(third["rejected"][0]["code"], "record_conflict")
        self.assertEqual(self.rows("SELECT COUNT(*) FROM upload_records")[0][0], 1)

    def test_category_and_workout_records(self):
        records = [
            {"client_record_id": "cat-1", "type": "HKCategoryTypeIdentifierSleepAnalysis",
             "kind": "category", "unit": None, "value": 2,
             "start_at": self.now_iso(), "end_at": self.now_iso(),
             "source": {"bundle_id": "b", "device_ref": "d"}},
            {"client_record_id": "cat-2", "type": "HKCategoryTypeIdentifierAppleStandHour",
             "kind": "category", "unit": None, "value": 1,
             "start_at": self.now_iso(), "end_at": self.now_iso(),
             "source": {"bundle_id": "b", "device_ref": "d"}},
            {"client_record_id": "wk-1", "type": "HKWorkoutTypeIdentifier",
             "kind": "workout", "unit": None,
             "value": {"activity": 52, "duration_s": 1800.0,
                       "energy_kj": 500.0, "distance_m": 5400.0},
             "start_at": self.now_iso(), "end_at": self.now_iso(),
             "source": {"bundle_id": "b", "device_ref": "d"}},
        ]
        receipt = self.upload_ok(self.envelope(records))
        self.assertEqual(receipt["accepted"], 3)
        self.assertEqual(receipt["rejected"], [])
        self.assertEqual(self.status()["accepted_records"], 3)

    def test_category_value_out_of_enum_is_rejected(self):
        record = {"client_record_id": "cat-bad",
                  "type": "HKCategoryTypeIdentifierSleepAnalysis",
                  "kind": "category", "unit": None, "value": 9,
                  "start_at": self.now_iso(), "end_at": self.now_iso(),
                  "source": {"bundle_id": "b", "device_ref": "d"}}
        receipt = self.upload_ok(self.envelope([record]))
        self.assertEqual(receipt["rejected"][0]["code"], "invalid_record")

    # 8 -------------------------------------------------- envelope guards

    def test_unknown_envelope_field_is_400(self):
        env = self.envelope([self.heart()])
        env["extra_field"] = 1
        status, body, _ = self.upload(env)
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body), {"error": "invalid_request"})

    def test_device_id_in_envelope_is_409(self):
        env = self.envelope([self.heart()])
        env["device_id"] = "watch-1"
        status, body, _ = self.upload(env)
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(body),
                         {"error": "device_mismatch", "code": "device_mismatch"})

    def test_wrong_schema_version_is_409(self):
        env = self.envelope([self.heart()])
        env["schema_version"] = 2
        status, body, _ = self.upload(env)
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(body),
                         {"error": "schema_version_unsupported",
                          "code": "schema_version_unsupported"})

    def test_client_cursor_over_16kib_is_400(self):
        env = self.envelope([], client_cursor="x" * 17000)
        status, body, _ = self.upload(env)
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body), {"error": "invalid_request"})

    def test_missing_bearer_is_401(self):
        status, body, _ = self.call("GET", "/v1/health/sync-status")
        self.assertEqual(status, 401)
        self.assertEqual(json.loads(body), {"error": "unauthenticated"})

    # 9 --------------------------------------------------------- limits

    def test_501_records_is_413_with_limit_headers(self):
        records = [self.heart(rid="r-%04d" % i) for i in range(501)]
        status, body, headers = self.upload(self.envelope(records))
        self.assertEqual(status, 413)
        self.assertEqual(json.loads(body),
                         {"error": "too_many_records", "code": "too_many_records"})
        self.assertEqual(headers.get("X-Max-Records"), "500")
        self.assertEqual(headers.get("X-Max-Body-Bytes"), "1048576")
        self.assertEqual(self.rows("SELECT COUNT(*) FROM upload_records")[0][0], 0)

    def test_body_over_1mib_is_413_with_limit_headers(self):
        record = self.heart(rid="r-big")
        record["metadata_digest"] = "x" * (1048576 + 512)
        # Explicit epoch: an envelope() status lookup would create the
        # database before the oversized body is refused.
        raw = json.dumps(self.envelope([record], epoch=1)).encode("utf-8")
        self.assertGreater(len(raw), 1048576)
        status, body, headers = self.call("POST", "/v1/health/records",
                                          raw_body=raw, token=self.token)
        self.assertEqual(status, 413)
        self.assertEqual(json.loads(body),
                         {"error": "body_too_large", "code": "body_too_large"})
        self.assertEqual(headers.get("X-Max-Records"), "500")
        self.assertEqual(headers.get("X-Max-Body-Bytes"), "1048576")
        self.assertFalse(self.db_path.exists())

    # 10 ------------------------------------------------ batch lookup

    def test_batch_lookup_returns_own_receipt_only(self):
        receipt = self.upload_ok(self.envelope([self.heart(value=58)]))
        status, body, _ = self.call("GET", "/v1/health/batches/" + receipt["batch_id"],
                                    token=self.token)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), receipt)
        # Another device gets the same answer shape as an unknown batch.
        status, body, _ = self.call("GET", "/v1/health/batches/" + receipt["batch_id"],
                                    token=self.phone_token)
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body), {"error": "not_found"})
        status, body, _ = self.call("GET", "/v1/health/batches/" + str(uuid.uuid4()),
                                    token=self.token)
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body), {"error": "not_found"})

    # 11 ------------------------------------------------------- deletion

    def test_watch_delete_is_403(self):
        status, body, _ = self.call("DELETE", "/v1/health/records",
                                    body=self.delete_body(), token=self.token)
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(body), {"error": "forbidden"})
        # Nothing was deleted.
        self.upload_ok(self.envelope([self.heart()]))
        status, body, _ = self.call("DELETE", "/v1/health/records",
                                    body=self.delete_body(), token=self.token)
        self.assertEqual(status, 403)
        self.assertEqual(self.status()["accepted_records"], 1)

    def test_phone_delete_zeroes_status_and_bumps_epoch(self):
        self.upload_ok(self.envelope([self.heart(), self.heart()],
                                     client_cursor="c-before"))
        before = self.status()
        deletion_id = str(uuid.uuid4())
        body = self.delete_body(expected=before["data_epoch"], deletion_id=deletion_id)
        status, raw, _ = self.call("DELETE", "/v1/health/records",
                                   body=body, token=self.phone_token)
        self.assertEqual(status, 202, raw)
        receipt = json.loads(raw)
        self.assertEqual(set(receipt), {
            "schema_version", "deletion_id", "state", "deleted_counts",
            "remaining_counts", "completed_at", "collection_not_before",
            "data_epoch", "ingest_paused", "external_delivered_notice_retraction"})
        self.assertEqual(receipt["schema_version"], 1)
        self.assertEqual(receipt["deletion_id"], deletion_id)
        self.assertEqual(receipt["state"], "completed")
        self.assertEqual(receipt["deleted_counts"],
                         {"records": 2, "batches": 1, "device_cursor": 1})
        self.assertEqual(receipt["remaining_counts"],
                         {"records": 0, "batches": 0, "device_cursor": 0})
        self.assertRegex(receipt["completed_at"], S_Z_RE)
        self.assertRegex(receipt["collection_not_before"], MS_Z_RE)
        self.assertEqual(receipt["data_epoch"], before["data_epoch"] + 1)
        self.assertTrue(receipt["ingest_paused"])
        self.assertFalse(receipt["external_delivered_notice_retraction"])

        after = self.status(token=self.phone_token)
        self.assertEqual(after["data_epoch"], before["data_epoch"] + 1)
        self.assertEqual(after["accepted_records"], 0)
        self.assertEqual(after["server_cursor"], "")
        self.assertIsNone(after["last_client_cursor"])
        self.assertIsNone(after["last_batch_id"])
        self.assertIsNone(after["last_accepted_at"])
        self.assertTrue(after["ingest_paused"])
        self.assertEqual(after["deletion_state"], "completed")
        self.assertNotEqual(after["collection_not_before"],
                            before["collection_not_before"])
        # The whole owner namespace went, not just the deleting device.
        watch = self.status()
        self.assertEqual(watch["accepted_records"], 0)
        self.assertEqual(watch["server_cursor"], "")
        # Storage is actually empty.
        self.assertEqual(self.rows("SELECT COUNT(*) FROM upload_records")[0][0], 0)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM upload_batches")[0][0], 0)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM upload_device_cursor")[0][0], 0)

    def test_deletion_lookup_and_replay(self):
        before = self.status()
        deletion_id = str(uuid.uuid4())
        body = self.delete_body(expected=before["data_epoch"], deletion_id=deletion_id)
        status, raw, _ = self.call("DELETE", "/v1/health/records",
                                   body=body, token=self.phone_token)
        self.assertEqual(status, 202)
        receipt = json.loads(raw)
        status, raw2, _ = self.call("GET", "/v1/health/deletions/" + deletion_id,
                                    token=self.phone_token)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw2), receipt)
        status, raw3, _ = self.call("GET", "/v1/health/deletions/" + str(uuid.uuid4()),
                                    token=self.phone_token)
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(raw3), {"error": "not_found"})
        # Replay of the same deletion: 200 with the original terminal receipt.
        status, raw4, _ = self.call("DELETE", "/v1/health/records",
                                    body=body, token=self.phone_token)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw4), receipt)

    def test_deletion_conflict_and_epoch_guard(self):
        before = self.status()
        deletion_id = str(uuid.uuid4())
        body = self.delete_body(expected=before["data_epoch"], deletion_id=deletion_id)
        self.assertEqual(self.call("DELETE", "/v1/health/records",
                                   body=body, token=self.phone_token)[0], 202)
        # Same key, different but valid fingerprint (same fields, different
        # expected epoch): 409, not a replay and not a re-execution.
        status, raw, _ = self.call("DELETE", "/v1/health/records",
                                   body=self.delete_body(
                                       expected=before["data_epoch"] + 1,
                                       deletion_id=deletion_id),
                                   token=self.phone_token)
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(raw),
                         {"error": "deletion_conflict", "code": "deletion_conflict"})
        # (The stale-epoch guard on a fresh key is covered by
        # test_delete_epoch_guard_before_any_deletion; the delete bucket
        # allows only two calls per device per minute.)

    def test_delete_epoch_guard_before_any_deletion(self):
        # No deletion yet: a stale expected_data_epoch is 409 without effects.
        body = self.delete_body(expected=99)
        status, raw, _ = self.call("DELETE", "/v1/health/records",
                                   body=body, token=self.phone_token)
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(raw),
                         {"error": "data_epoch_mismatch", "code": "data_epoch_mismatch"})
        self.assertEqual(self.rows("SELECT COUNT(*) FROM upload_deletions")[0][0], 0)

    # 12 ------------------------------------------------- ingest pause

    def test_pause_blocks_and_phone_resume_unblocks(self):
        self.upload_ok(self.envelope([self.heart()]))
        self.assertEqual(self.call("DELETE", "/v1/health/records",
                                   body=self.delete_body(), token=self.phone_token)[0], 202)
        epoch = self.status()["data_epoch"]
        # Ordinary uploads from either device are refused while paused.
        for token in (self.token, self.phone_token):
            status, raw, _ = self.upload(self.envelope([self.heart()], epoch=epoch),
                                         token=token)
            self.assertEqual(status, 409)
            self.assertEqual(json.loads(raw),
                             {"error": "ingest_paused", "code": "ingest_paused"})
        # The phone lifts the pause with the first accepted record, in the
        # same transaction.
        resume = self.envelope([self.heart()], epoch=epoch, client_cursor="c-resume")
        resume["resume_after_deletion"] = True
        receipt = self.upload_ok(resume, token=self.phone_token)
        self.assertEqual(receipt["accepted"], 1)
        self.assertFalse(self.status()["ingest_paused"])
        # Replaying the resume batch after the pause is gone is a replay,
        # not the 400 a fresh resume flag would earn.
        replay = self.upload_ok(resume, token=self.phone_token)
        self.assertTrue(replay["replayed"])
        # Ordinary watch uploads work again.
        self.upload_ok(self.envelope([self.heart()], epoch=epoch))
        # The resume record is phone-attributed, the new one watch-attributed.
        self.assertEqual(self.status()["accepted_records"], 1)
        self.assertEqual(self.status(token=self.phone_token)["accepted_records"], 1)

    def test_resume_flag_while_unpaused_is_400(self):
        env = self.envelope([self.heart()])
        env["resume_after_deletion"] = True
        status, body, _ = self.upload(env)
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body), {"error": "invalid_request"})

    # 13 ---------------------------------------------------- concurrency

    def test_ten_threads_same_batch_write_once(self):
        env = self.envelope([self.heart(value=v) for v in range(50, 60)])
        raw = json.dumps(env).encode("utf-8")
        barrier = threading.Barrier(10)
        results = []

        def worker():
            barrier.wait()
            # The socketserver's accept backlog is smaller than ten
            # simultaneous connects, so a connection may be reset at
            # connect() time. Retrying the identical batch is exactly the
            # idempotency under test, so it cannot change the single write.
            for attempt in range(6):
                try:
                    results.append(self.call("POST", "/v1/health/records",
                                             raw_body=raw, token=self.token))
                    return
                except (urllib.error.URLError, ConnectionError, BrokenPipeError):
                    time.sleep(0.05 * (attempt + 1))
            results.append((0, b'{"error":"retry_exhausted"}', {}))

        threads = [threading.Thread(target=worker) for _ in range(10)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(len(results), 10)
        receipts = []
        for status, body, _ in results:
            self.assertEqual(status, 200, body)
            receipts.append(json.loads(body))
        fresh = [r for r in receipts if not r["replayed"]]
        self.assertEqual(len(fresh), 1)
        self.assertEqual(fresh[0]["accepted"], 10)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM upload_records")[0][0], 10)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM upload_batches")[0][0], 1)
        after = self.status()
        self.assertEqual(after["accepted_records"], 10)
        self.assertEqual(after["server_cursor"], "c-000000000001")

    # 14 ------------------------------------------------------ privacy

    def test_stderr_carries_no_health_data(self):
        record = self.heart(rid="r-private", value=187)
        captured = io.StringIO()
        real_stderr = sys.stderr
        sys.stderr = captured
        try:
            self.upload_ok(self.envelope([record]))
            self.status()
            self.call("GET", "/v1/health/batches/" + str(uuid.uuid4()),
                      token=self.token)
        finally:
            sys.stderr = real_stderr
        logged = captured.getvalue()
        self.assertIn("route=health_write", logged)  # the audit line exists
        for secret in (HEART_TYPE, "com.example.healthkit.probe", "probe-ref-9f3a",
                       record["start_at"], record["end_at"], "187"):
            self.assertNotIn(secret, logged)

    # 15 -------------------------------------------------- file security

    def test_database_file_and_directory_modes(self):
        self.status()  # creates the database
        self.assertEqual(os.stat(self.db_path).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(self.health_dir).st_mode & 0o777, 0o700)
        self.upload_ok(self.envelope([self.heart()]))
        wal = Path(str(self.db_path) + "-wal")
        if wal.exists():
            self.assertEqual(os.stat(wal).st_mode & 0o777, 0o600)
        # After a deletion the store is vacuumed but the mode stays strict.
        self.assertEqual(self.call("DELETE", "/v1/health/records",
                                   body=self.delete_body(),
                                   token=self.phone_token)[0], 202)
        self.assertEqual(os.stat(self.db_path).st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
