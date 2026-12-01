"""health_upload_v1 rework-R2 tests: the verified red-team defects of r1
and of the R2 review round (R2-2).

Fixes under test (all inside health_upload.py, no gateway changes):

R2 (baseline 6c368c5d):
 1. huge ints (10**400) overflow math.isfinite -> per-record invalid_record,
    never a crashed batch; same for workout duration_s/energy_kj/distance_m.
 2. RFC3339 strings whose UTC conversion overflows the calendar
    (0001-01-01T00:00:00+00:01, 9999-12-31T23:59:59-00:01) -> invalid_record
    (or 400 for sent_at), never a crashed batch.
 3. db/-wal/-shm are pre-created 0600 with open(O_CREAT|O_EXCL|O_NOFOLLOW)
    before SQLite opens them: no file of this store is ever created under
    the process umask and no os.umask() switching happens at all.
 4. a symlink on any of the four paths (db, -wal, -shm, -journal) is
    refused with 503 and the link target is never touched.
 5. a failed schema initialization is closed and discarded, never cached;
    the next request re-initializes and succeeds.

R2-2 (baseline 2a209795, the four-way integrated candidate):
 6. workout activity must be an actual HKWorkoutActivityType rawValue, and
    duration_s/energy_kj/distance_m are capped (24 h / 50000 kJ / 1e6 m):
    over-limit values are per-record value_out_of_range.
 7. the store works through one directory descriptor (O_DIRECTORY|
    O_NOFOLLOW) with dir_fd-relative opens only; a directory swapped onto
    the path during the check window or right before sqlite3.connect
    cannot redirect file creation, and no store file is ever opened by a
    full path.
 8. a deletion whose wal_checkpoint(TRUNCATE) reports busy (mocked, or a
    real concurrent reader) returns 503 delete_incomplete and is never
    marked completed; the identical retry finishes it once the reader is
    gone.
 9. a completed deletion leaves no trace of the stored records in the raw
    bytes of the db, -wal, -shm or -journal files (VACUUM alone is not
    proof: its rewrite lives in the WAL until a verified checkpoint).
10. an unfinished deletion that a later deletion or a resume has
    superseded answers 409 deletion_key_expired on replay instead of
    wiping the newer epoch's data.

Every assertion goes through the HTTP surface of watch_gateway; the file
must fail with assertion errors (never import errors) on the baselines.

Run from packaging/: python3 -m pytest test_health_upload_r2.py -q
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import watch_gateway as wg  # noqa: E402
import health_upload as hu  # noqa: E402  (exists on the R2 baseline too)

CONTRACT_HEADER = {"X-Jarvis-Contract": "health-upload/1"}
HEART_TYPE = "HKQuantityTypeIdentifierHeartRate"
HUGE = 10 ** 400
MIN_EDGE = "0001-01-01T00:00:00+00:01"   # UTC conversion lands in year 0
MAX_EDGE = "9999-12-31T23:59:59-00:01"   # UTC conversion lands in year 10000


def ms_iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + ("%03dZ" % (moment.microsecond // 1000))


class HealthUploadR2Case(unittest.TestCase):
    """Own base class so the existing gateway tests are not re-collected."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="wg-health-r2-")
        self.state_dir = Path(self.tmp) / "state"
        self.state_dir.mkdir(mode=0o700)
        self.capabilities_path = Path(self.tmp) / "capabilities.json"
        self.health_dir = Path(self.tmp) / "health"
        self.db_path = self.health_dir / "health_upload.sqlite3"
        self.devices_path = Path(self.tmp) / "watch-devices.json"
        self.token = "watch-token-" + os.urandom(8).hex()
        self.phone_token = "phone-token-" + os.urandom(8).hex()
        self.phone2_token = "phone2-token-" + os.urandom(8).hex()
        sha = lambda t: hashlib.sha256(t.encode()).hexdigest()  # noqa: E731
        self.devices_path.write_text(json.dumps({"devices": [
            {"device_id": "watch-1", "name": "watch", "kind": "watch",
             "sha256": sha(self.token), "created_at": 0, "revoked_at": None},
            {"device_id": "phone-1", "name": "phone", "kind": "phone",
             "sha256": sha(self.phone_token), "created_at": 0, "revoked_at": None},
            {"device_id": "phone-2", "name": "phone2", "kind": "phone",
             "sha256": sha(self.phone2_token), "created_at": 0, "revoked_at": None}]}),
            encoding="utf-8")
        os.chmod(self.devices_path, 0o600)

        self._saved_env = {name: os.environ.get(name) for name in
                           ("JARVIS_WATCH_CAPABILITIES_FILE", "JARVIS_WATCH_HEALTH_DB",
                            "JARVIS_WATCH_RELEASE")}
        os.environ["JARVIS_WATCH_CAPABILITIES_FILE"] = str(self.capabilities_path)
        os.environ["JARVIS_WATCH_HEALTH_DB"] = str(self.db_path)
        os.environ.pop("JARVIS_WATCH_RELEASE", None)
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

    def call(self, method, path, body=None, token=None, raw_body=None):
        headers = dict(CONTRACT_HEADER)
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

    def call_or_conn_error(self, method, path, body=None, token=None, raw_body=None):
        """A crashed handler (no HTTP response) becomes 'conn-error' so the
        assertion below stays an assertion failure, not a test error."""
        try:
            return self.call(method, path, body=body, token=token, raw_body=raw_body)
        except (urllib.error.URLError, ConnectionError, BrokenPipeError):
            return "conn-error", b"", {}

    def status(self, token=None):
        status, body, _ = self.call("GET", "/v1/health/sync-status",
                                    token=token or self.token)
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def now_iso(self) -> str:
        return ms_iso(datetime.now(timezone.utc) + timedelta(seconds=2))

    def heart(self, rid=None, value=72, start=None, end=None):
        return {"client_record_id": rid or str(uuid.uuid4()),
                "type": HEART_TYPE, "kind": "quantity", "unit": "count/min",
                "value": value, "start_at": start or self.now_iso(),
                "end_at": end or self.now_iso(),
                "source": {"bundle_id": "com.example.healthkit.probe",
                           "device_ref": "probe-ref-9f3a"}}

    def workout(self, rid, duration=1800.0, energy=500.0, distance=5400.0,
                activity=52):
        return {"client_record_id": rid, "type": "HKWorkoutTypeIdentifier",
                "kind": "workout", "unit": None,
                "value": {"activity": activity, "duration_s": duration,
                          "energy_kj": energy, "distance_m": distance},
                "start_at": self.now_iso(), "end_at": self.now_iso(),
                "source": {"bundle_id": "b", "device_ref": "d"}}

    def delete_body(self, expected=1, deletion_id=None):
        return {"schema_version": 1, "deletion_id": deletion_id or str(uuid.uuid4()),
                "scope": "owner", "expected_data_epoch": expected}

    def envelope(self, records, epoch=1, **extra):
        env = {"schema_version": 1, "batch_id": str(uuid.uuid4()),
               "data_epoch": epoch, "sent_at": self.now_iso(),
               "records": records}
        env.update(extra)
        return env

    def upload_raw(self, env, token=None):
        # The raw path keeps huge ints as exact JSON integers.
        return self.call("POST", "/v1/health/records",
                         raw_body=json.dumps(env).encode("utf-8"),
                         token=token or self.token)

    def upload_ok(self, env, token=None):
        status, body, _ = self.upload_raw(env, token=token)
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def rows(self, query, params=()):
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        try:
            return conn.execute(query, params).fetchall()
        finally:
            conn.close()

    def captured_stderr(self):
        buffer = io.StringIO()
        real = sys.stderr
        sys.stderr = buffer
        return buffer, real

    # 1 ------------------------------------------- huge ints (quantity)

    def test_huge_integer_quantity_is_invalid_record(self):
        records = [self.heart(rid="r-huge", value=HUGE),
                   self.heart(rid="r-ok", value=75)]
        buffer, real = self.captured_stderr()
        try:
            status, body, _ = self.upload_raw(self.envelope(records))
        finally:
            sys.stderr = real
        self.assertEqual(status, 200, body)
        receipt = json.loads(body)
        self.assertEqual(receipt["accepted"], 1)
        self.assertEqual(receipt["duplicates"], 0)
        self.assertEqual(receipt["rejected"], [{"index": 0, "code": "invalid_record"}])
        self.assertEqual(receipt["accepted"] + receipt["duplicates"]
                         + len(receipt["rejected"]), len(records))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM upload_records")[0][0], 1)
        # A value no float can hold is health data: it never reaches stderr.
        logged = buffer.getvalue()
        self.assertIn("route=health_write", logged)
        for secret in ("r-huge", str(HUGE), str(HUGE)[1:20]):
            self.assertNotIn(secret, logged)

    def test_huge_integer_workout_fields_are_invalid_record(self):
        records = [self.workout("w-duration", duration=HUGE),
                   self.workout("w-energy", energy=HUGE),
                   self.workout("w-distance", distance=HUGE),
                   self.workout("w-ok")]
        status, body, _ = self.upload_raw(self.envelope(records))
        self.assertEqual(status, 200, body)
        receipt = json.loads(body)
        self.assertEqual(receipt["accepted"], 1)
        self.assertEqual(receipt["rejected"], [
            {"index": 0, "code": "invalid_record"},
            {"index": 1, "code": "invalid_record"},
            {"index": 2, "code": "invalid_record"}])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM upload_records")[0][0], 1)

    # 2 --------------------------------------- calendar-edge timestamps

    def test_datetime_utc_overflow_is_invalid_record(self):
        records = [self.heart(rid="r-min", start=MIN_EDGE, end=MIN_EDGE),
                   self.heart(rid="r-max", start=MAX_EDGE, end=MAX_EDGE),
                   self.heart(rid="r-ok")]
        buffer, real = self.captured_stderr()
        try:
            status, body, _ = self.upload_raw(self.envelope(records))
        finally:
            sys.stderr = real
        self.assertEqual(status, 200, body)
        receipt = json.loads(body)
        self.assertEqual(receipt["accepted"], 1)
        self.assertEqual(receipt["rejected"], [
            {"index": 0, "code": "invalid_record"},
            {"index": 1, "code": "invalid_record"}])
        self.assertEqual(receipt["accepted"] + receipt["duplicates"]
                         + len(receipt["rejected"]), len(records))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM upload_records")[0][0], 1)
        logged = buffer.getvalue()
        self.assertIn("route=health_write", logged)
        for secret in ("r-min", "r-max", MIN_EDGE, MAX_EDGE):
            self.assertNotIn(secret, logged)

    def test_sent_at_utc_overflow_is_400(self):
        env = self.envelope([self.heart()])
        env["sent_at"] = MAX_EDGE
        status, body, _ = self.call_or_conn_error("POST", "/v1/health/records",
                                                  raw_body=json.dumps(env).encode("utf-8"),
                                                  token=self.token)
        self.assertEqual(status, 400, body)
        self.assertEqual(json.loads(body), {"error": "invalid_request"})

    # 3 --------------------- files created 0600, no umask, no chmod needed

    def test_store_files_are_0600_with_umask_022_and_chmod_disabled(self):
        # The store must not depend on chmod or on umask flipping: with a
        # permissive process umask and os.chmod neutralized, every file of
        # the store still has to appear 0600 because it was created that way.
        saved_umask = os.umask(0o022)
        real_chmod = os.chmod
        os.chmod = lambda *args, **kwargs: None
        try:
            self.status()
            self.upload_ok(self.envelope([self.heart()]))
        finally:
            os.chmod = real_chmod
            current = os.umask(saved_umask)
        self.assertEqual(current, 0o022)  # nobody re-set the process umask
        self.assertEqual(os.stat(self.health_dir).st_mode & 0o777, 0o700)
        for suffix in ("", "-wal", "-shm"):
            path = Path(str(self.db_path) + suffix)
            self.assertTrue(path.exists(), suffix)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600, suffix)

    def test_requests_do_not_change_process_umask(self):
        saved = os.umask(0o027)
        try:
            self.status()
            self.upload_ok(self.envelope([self.heart()]))
        finally:
            current = os.umask(saved)
        self.assertEqual(current, 0o027)

    def test_store_never_calls_os_umask(self):
        # os.umask() is process-global state and unsafe to flip from request
        # threads; the store must create its files without touching it. With
        # os.umask poisoned, every store operation still has to succeed and
        # the files still have to be 0600.
        def poisoned(*_args, **_kwargs):
            raise AssertionError("os.umask() must never be called by the store")

        real_umask = os.umask
        os.umask = poisoned
        try:
            status, body, _ = self.call_or_conn_error(
                "GET", "/v1/health/sync-status", token=self.token)
            self.assertEqual(status, 200, body)
            status, body, _ = self.call_or_conn_error(
                "POST", "/v1/health/records",
                raw_body=json.dumps(self.envelope([self.heart()])).encode("utf-8"),
                token=self.token)
            self.assertEqual(status, 200, body)
        finally:
            os.umask = real_umask
        for suffix in ("", "-wal", "-shm"):
            path = Path(str(self.db_path) + suffix)
            self.assertTrue(path.exists(), suffix)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600, suffix)

    # 4 ----------------------------------------- symlink refusal (503)

    def _assert_sidecar_symlink_refused(self, suffix: str) -> None:
        self.health_dir.mkdir(mode=0o700)
        victim = Path(self.tmp) / ("victim-%s.txt" % (suffix or "db"))
        content = ("victim-contents-%s\n" % (suffix or "db")).encode("utf-8")
        victim.write_bytes(content)
        os.chmod(victim, 0o644)
        os.symlink(victim, str(self.db_path) + suffix)
        status, body, _ = self.call("GET", "/v1/health/sync-status",
                                    token=self.token)
        self.assertEqual(status, 503, body)
        self.assertEqual(json.loads(body),
                         {"error": "health_unavailable", "code": "health_unavailable"})
        # The link target is untouched: same permissions, same contents, and
        # the store refused to create or open anything else.
        self.assertEqual(os.stat(victim).st_mode & 0o777, 0o644)
        self.assertEqual(victim.read_bytes(), content)
        # The refusal happened before the store created or opened anything:
        # none of the other three paths came into existence (lexists, so a
        # planted symlink on the path under test does not count as created).
        for other in ("", "-wal", "-shm"):
            if other == suffix:
                continue
            self.assertFalse(os.path.lexists(str(self.db_path) + other), other)

    def test_precreated_wal_symlink_is_refused_and_target_untouched(self):
        self._assert_sidecar_symlink_refused("-wal")

    def test_precreated_shm_symlink_is_refused_and_target_untouched(self):
        self._assert_sidecar_symlink_refused("-shm")

    def test_precreated_journal_symlink_is_refused_and_target_untouched(self):
        self._assert_sidecar_symlink_refused("-journal")

    def test_db_symlink_is_refused_and_target_untouched(self):
        self._assert_sidecar_symlink_refused("")

    # 5 ----------------------- failed initialization is not published

    def test_init_failure_then_next_request_recovers(self):
        original = hu.HealthUpload._init_schema
        state = {"failed": False}

        def flaky(self_, conn):
            if not state["failed"]:
                state["failed"] = True
                raise sqlite3.OperationalError("injected one-shot failure")
            return original(self_, conn)

        hu.HealthUpload._init_schema = flaky
        try:
            status, body, _ = self.call("GET", "/v1/health/sync-status",
                                        token=self.token)
            self.assertEqual(status, 503, body)
            self.assertEqual(json.loads(body),
                             {"error": "health_unavailable", "code": "health_unavailable"})
        finally:
            hu.HealthUpload._init_schema = original
        # The failed connection was closed and never cached: the next
        # request re-initializes and works.
        payload = self.status()
        self.assertEqual(payload["data_epoch"], 1)
        self.assertEqual(payload["accepted_records"], 0)
        receipt = self.upload_ok(self.envelope([self.heart()]))
        self.assertEqual(receipt["accepted"], 1)
        self.assertEqual(self.status()["accepted_records"], 1)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM upload_records")[0][0], 1)

    # 6 --------------------------- R2-2: workout whitelist and caps

    def test_workout_activity_must_be_a_healthkit_raw_value(self):
        # HKWorkoutActivityType has no case 0, skips 81, and ends its
        # contiguous run at 80 (then 82/83/84 and the 3000 catch-all).
        records = [self.workout("w-a0", activity=0),
                   self.workout("w-a81", activity=81),
                   self.workout("w-a85", activity=85),
                   self.workout("w-neg", activity=-1),
                   self.workout("w-big", activity=123456),
                   self.workout("w-ok1", activity=1),
                   self.workout("w-ok80", activity=80),
                   self.workout("w-ok82", activity=82),
                   self.workout("w-ok84", activity=84),
                   self.workout("w-ok3000", activity=3000)]
        status, body, _ = self.upload_raw(self.envelope(records))
        self.assertEqual(status, 200, body)
        receipt = json.loads(body)
        self.assertEqual(receipt["accepted"], 5)
        self.assertEqual(receipt["rejected"], [
            {"index": 0, "code": "invalid_record"},
            {"index": 1, "code": "invalid_record"},
            {"index": 2, "code": "invalid_record"},
            {"index": 3, "code": "invalid_record"},
            {"index": 4, "code": "invalid_record"}])
        self.assertEqual(self.rows(
            "SELECT COUNT(*) FROM upload_records WHERE kind='workout'")[0][0], 5)

    def test_workout_duration_energy_distance_caps(self):
        records = [self.workout("w-dur-ok", duration=86400.0),
                   self.workout("w-dur-over", duration=86400.5),
                   self.workout("w-en-ok", energy=50000.0),
                   self.workout("w-en-over", energy=50000.5),
                   self.workout("w-di-ok", distance=1000000.0),
                   self.workout("w-di-over", distance=1000000.5),
                   self.workout("w-dur-neg", duration=-1.0),
                   self.workout("w-en-neg", energy=-1.0)]
        status, body, _ = self.upload_raw(self.envelope(records))
        self.assertEqual(status, 200, body)
        receipt = json.loads(body)
        self.assertEqual(receipt["accepted"], 3)
        self.assertEqual(receipt["rejected"], [
            {"index": 1, "code": "value_out_of_range"},
            {"index": 3, "code": "value_out_of_range"},
            {"index": 5, "code": "value_out_of_range"},
            {"index": 6, "code": "invalid_record"},
            {"index": 7, "code": "invalid_record"}])

    # 7 --------------------------- R2-2: dir_fd, no path-based opens

    def test_store_files_are_only_opened_through_the_directory_fd(self):
        # No store file may ever be opened by its full path: those opens are
        # exactly the ones a parent-directory symlink swap would redirect.
        names = {self.db_path.name + s for s in ("", "-wal", "-shm", "-journal")}
        real_open = os.open
        seen = []

        def recording_open(path, flags, mode=0o777, *, dir_fd=None, **kwargs):
            if dir_fd is None and os.path.basename(os.fspath(path)) in names:
                seen.append(os.fspath(path))
            return real_open(path, flags, mode, dir_fd=dir_fd, **kwargs)

        os.open = recording_open
        try:
            self.status()
            self.upload_ok(self.envelope([self.heart()]))
        finally:
            os.open = real_open
        self.assertEqual(seen, [])

    def test_directory_swap_during_check_cannot_redirect_creation(self):
        # The check window of the old lstat-then-open sequence: right after
        # the store stat'ed the directory, it is swapped for a symlink to a
        # victim directory. File creation must not follow the swap. (The
        # directory pre-exists so the baseline actually reaches the lstat
        # check instead of the first-use mkdir.)
        self.health_dir.mkdir(mode=0o700)
        victim = Path(self.tmp) / "victim-dir-swap"
        victim.mkdir(mode=0o700)
        parent = str(self.health_dir)
        real_lstat = os.lstat
        swapped = []

        def swapping_lstat(path, *args, **kwargs):
            info = real_lstat(path, *args, **kwargs)
            if not swapped and os.fspath(path) == parent:
                swapped.append(True)
                os.rename(parent, parent + ".real")
                os.symlink(victim, parent)
            return info

        os.lstat = swapping_lstat
        try:
            status, body, _ = self.call_or_conn_error(
                "GET", "/v1/health/sync-status", token=self.token)
        finally:
            os.lstat = real_lstat
        self.assertEqual(status, 200, body)
        # Nothing was created in the swapped-in victim directory, and the
        # database lives in the real directory (renamed away or not).
        self.assertEqual(os.listdir(victim), [])
        created = [Path(loc) / self.db_path.name
                   for loc in (parent, parent + ".real")
                   if (Path(loc) / self.db_path.name).exists()]
        self.assertTrue(created, "database file was created somewhere")

    def test_directory_swap_before_sqlite_open_is_refused(self):
        self.status()
        self.upload_ok(self.envelope([self.heart()]))
        # Simulate a lost connection (the state after a failed schema
        # initialization or any other discard): the next request re-runs the
        # full _connect sequence, including sqlite3.connect.
        self.gateway.health._conn = None
        # Swap the directory for a symlink right before SQLite opens.
        victim = Path(self.tmp) / "victim-connect"
        victim.mkdir(mode=0o700)
        real_dir = Path(str(self.health_dir) + ".real")
        real_connect = sqlite3.connect
        parent = str(self.health_dir)

        def swapping_connect(*args, **kwargs):
            os.rename(parent, real_dir)
            os.symlink(victim, parent)
            return real_connect(*args, **kwargs)

        sqlite3.connect = swapping_connect
        try:
            status, body, _ = self.call("GET", "/v1/health/sync-status",
                                        token=self.token)
        finally:
            sqlite3.connect = real_connect
        self.assertEqual(status, 503, body)
        self.assertIsNone(self.gateway.health._conn)
        # Whatever SQLite created in the victim stayed schema-less: no
        # records table ever appeared outside the real store directory.
        victim_db = victim / self.db_path.name
        if victim_db.exists():
            conn = real_connect(str(victim_db))
            try:
                tables = [r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")]
            finally:
                conn.close()
            self.assertNotIn("records", tables)
            self.assertNotIn("upload_records", tables)
        # Restore the real directory: the store recovers, the data is intact.
        # Depending on how far the connect got, the swap happened (parent is a
        # symlink) or the store refused before SQLite was reached (parent is
        # still the original directory and nothing was moved).
        if os.path.islink(parent):
            os.unlink(parent)
            os.rename(real_dir, parent)
        elif os.path.isdir(real_dir):
            os.rmdir(real_dir)
        payload = self.status()
        self.assertEqual(payload["data_epoch"], 1)
        self.assertEqual(payload["accepted_records"], 1)

    # 8 ------------------- R2-2: busy checkpoint is not completion

    def test_deletion_with_busy_checkpoint_returns_503_not_completed(self):
        # wal_checkpoint(TRUNCATE) does not raise when blocked: it reports
        # busy in its result row. A deletion must not be marked completed
        # over an untruncated WAL (connection factory applied from the start
        # so the store's own connection reports the busy row).
        class FakeRow:
            def __init__(self, row):
                self._row = row

            def fetchone(self):
                return self._row

        class BusyCheckpointConnection(sqlite3.Connection):
            def execute(self, sql, *args, **kwargs):
                if "wal_checkpoint" in sql:
                    return FakeRow((1, 2, 1))
                return super().execute(sql, *args, **kwargs)

        real_connect = sqlite3.connect

        def factory(*args, **kwargs):
            kwargs.setdefault("factory", BusyCheckpointConnection)
            return real_connect(*args, **kwargs)

        sqlite3.connect = factory
        try:
            self.status()
            self.upload_ok(self.envelope([self.heart(), self.heart()]))
            status, body, _ = self.call("DELETE", "/v1/health/records",
                                        body=self.delete_body(),
                                        token=self.phone_token)
        finally:
            sqlite3.connect = real_connect
        self.assertEqual(status, 503, body)
        self.assertEqual(json.loads(body),
                         {"error": "delete_incomplete", "code": "delete_incomplete"})
        # Retryable, never completed.
        self.assertEqual(self.rows("SELECT state FROM upload_deletions")[0][0], "failed")

    def test_deletion_with_active_reader_does_not_complete(self):
        self.upload_ok(self.envelope([self.heart(value=91), self.heart(value=92)]))
        before = self.status()
        body = self.delete_body(expected=before["data_epoch"])
        reader = sqlite3.connect(str(self.db_path), timeout=10)
        try:
            reader.execute("BEGIN")
            reader.execute("SELECT COUNT(*) FROM upload_records").fetchone()
            status, raw, _ = self.call("DELETE", "/v1/health/records",
                                       body=body, token=self.phone_token)
            self.assertEqual(status, 503, raw)
            self.assertEqual(json.loads(raw)["code"], "delete_incomplete")
            self.assertEqual(
                self.rows("SELECT state FROM upload_deletions")[0][0], "failed")
        finally:
            reader.execute("ROLLBACK")
            reader.close()
        # Once the reader is gone, the identical retry completes (202/200
        # both mean the deletion finished now; the state must be terminal).
        status, raw, _ = self.call("DELETE", "/v1/health/records",
                                   body=body, token=self.phone_token)
        self.assertIn(status, (200, 202), raw)
        receipt = json.loads(raw)
        self.assertEqual(receipt["state"], "completed")
        self.assertEqual(self.rows("SELECT COUNT(*) FROM upload_records")[0][0], 0)

    # 9 ------------------- R2-2: physical erasure of stored values

    def test_completed_deletion_leaves_no_marker_in_db_or_wal(self):
        marker = "ZZ-MARKER-" + uuid.uuid4().hex
        record = self.heart(rid="r-marker")
        record["source"] = {"bundle_id": marker, "device_ref": "ref-" + marker}
        self.upload_ok(self.envelope([record, self.heart()]))
        status, body, _ = self.call("DELETE", "/v1/health/records",
                                    body=self.delete_body(),
                                    token=self.phone_token)
        self.assertEqual(status, 202, body)
        self.assertEqual(json.loads(body)["state"], "completed")
        # The raw bytes of every store file must be free of the stored
        # value: logical COUNT(*) zero is not proof of physical deletion,
        # and a VACUUM without a verified checkpoint leaves the old pages
        # in the main database file.
        for suffix in ("", "-wal", "-shm", "-journal"):
            path = Path(str(self.db_path) + suffix)
            if path.exists():
                self.assertNotIn(marker.encode("utf-8"), path.read_bytes(), suffix)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM upload_records")[0][0], 0)

    # 10 ------------------- R2-2: superseded deletion keys expire

    def test_stale_failed_deletion_cannot_delete_new_epoch_data(self):
        self.upload_ok(self.envelope([self.heart()]))
        before = self.status()
        deletion_a = self.delete_body(expected=before["data_epoch"])
        # Make deletion A fail after its transaction committed: the count
        # verification reports a leftover row on its (second) call only.
        original = hu.HealthUpload._row_counts
        calls = []

        def lying(self_, conn):
            calls.append(1)
            if len(calls) == 2:
                return {"records": 1, "batches": 0, "device_cursor": 0}
            return original(self_, conn)

        hu.HealthUpload._row_counts = lying
        try:
            status, body, _ = self.call("DELETE", "/v1/health/records",
                                        body=deletion_a, token=self.phone_token)
            self.assertEqual(status, 503, body)
            self.assertEqual(json.loads(body)["code"], "delete_incomplete")
        finally:
            hu.HealthUpload._row_counts = original
        # A second deletion on the next epoch succeeds (phone-2: the delete
        # bucket allows two calls per device per minute).
        status, body, _ = self.call("DELETE", "/v1/health/records",
                                    body=self.delete_body(
                                        expected=before["data_epoch"] + 1),
                                    token=self.phone2_token)
        self.assertEqual(status, 202, body)
        # The phone resumes collection and uploads fresh records.
        resume = self.envelope([self.heart()], epoch=before["data_epoch"] + 2)
        resume["resume_after_deletion"] = True
        receipt = self.upload_ok(resume, token=self.phone_token)
        self.assertEqual(receipt["accepted"], 1)
        self.assertFalse(self.status()["ingest_paused"])
        # accepted_records is per device: the phone uploaded the record.
        self.assertEqual(self.status(token=self.phone_token)["accepted_records"], 1)
        # Replaying deletion A must not wipe the new epoch's data: the key
        # is expired, 409, and nothing is deleted.
        status, body, _ = self.call("DELETE", "/v1/health/records",
                                    body=deletion_a, token=self.phone_token)
        self.assertEqual(status, 409, body)
        self.assertEqual(json.loads(body),
                         {"error": "deletion_key_expired",
                          "code": "deletion_key_expired"})
        after = self.status(token=self.phone_token)
        self.assertEqual(after["data_epoch"], before["data_epoch"] + 2)
        self.assertEqual(after["accepted_records"], 1)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM upload_records")[0][0], 1)
        # And the deletion ledger recorded no second execution of A.
        self.assertEqual(
            self.rows("SELECT state FROM upload_deletions WHERE deletion_id=?",
                      (deletion_a["deletion_id"],))[0][0], "failed")


if __name__ == "__main__":
    unittest.main()
