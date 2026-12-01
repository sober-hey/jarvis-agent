"""health_upload <-> senses health.db fusion tests.

The upload store must fuse into the existing senses health database
(data/senses/health/health.db: tables points/daily/batches owned by
senses_hub) instead of keeping its own private copy of the data:

 1. the store's own tables are prefixed upload_* (upload_batches,
    upload_records, upload_deletions, upload_owner_state,
    upload_device_cursor + the upload_records_device_epoch index) so the
    senses batches table is never touched or renamed; a legacy database
    that still carries the old names is migrated in place, losing no rows.
 2. the database path resolves through JARVIS_SENSES_HEALTH_DB (fused
    library), below the gateway's existing JARVIS_WATCH_HEALTH_DB override,
    falling back to the pre-fusion <state>/health/health_upload.sqlite3.
 3. accepted quantity records are projected into points
    (source='watch-upload:<device>') and daily (the hub_ingest.py
    aggregation semantics) inside the very same transaction: a projection
    failure rolls the whole batch back; category/workout records are never
    projected.
 4. an owner deletion also removes the watch-upload points and recomputes
    (or deletes) the affected daily rows, leaving senses-owned rows alone.
 5. a write lock held by another connection answers 503, never 500 and
    never a partial write.

The fixture database is built with the production DDL (identical to
scripts/senses_hub/hub_lib.py SCHEMA). Every assertion goes through the
HTTP surface of watch_gateway unless it has to look at the database files.

Run from packaging/: python3 -m pytest test_health_fuse.py -q
"""
from __future__ import annotations

import hashlib
import json
import os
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
import health_upload as hu  # noqa: E402

CONTRACT_HEADER = {"X-Jarvis-Contract": "health-upload/1"}
# A registry metric whose aggregation the hub actually rebuilds: heart_rate uses
# the "hr" aggregation, for which hub_ingest keeps no daily row at all, so a
# step_count fixture is what shows the daily projection end to end.
HEART_TYPE = "HKQuantityTypeIdentifierStepCount"
# The projection stores the senses_hub metric name, not the HealthKit identifier.
HEART_METRIC = "step_count"
SLEEP_TYPE = "HKCategoryTypeIdentifierSleepAnalysis"
# Exact production DDL of the senses health database
# (scripts/senses_hub/hub_lib.py SCHEMA / data/senses/health/health.db).
SENSES_DDL = """
CREATE TABLE batches (
  file TEXT PRIMARY KEY, sha TEXT, received_at TEXT, n_metrics INTEGER, n_points INTEGER);
CREATE TABLE points (
  metric TEXT NOT NULL, ts TEXT NOT NULL, day TEXT NOT NULL,
  qty REAL, vmin REAL, vmax REAL, source TEXT,
  PRIMARY KEY (metric, ts));
CREATE INDEX points_day ON points(day, metric);
CREATE TABLE sleep (
  day TEXT PRIMARY KEY, sleep_start TEXT, sleep_end TEXT,
  total REAL, deep REAL, core REAL, rem REAL, awake REAL, in_bed REAL);
CREATE TABLE daily (
  day TEXT NOT NULL, metric TEXT NOT NULL, val REAL, val_min REAL, val_max REAL, n INTEGER,
  PRIMARY KEY (day, metric));
CREATE TABLE findings (
  day TEXT NOT NULL, kind TEXT NOT NULL, metric TEXT, severity REAL, note TEXT, computed_at TEXT,
  PRIMARY KEY (day, kind, metric));
CREATE TABLE events (
  src TEXT NOT NULL, ts TEXT NOT NULL, kind TEXT NOT NULL, val REAL, extra TEXT,
  PRIMARY KEY (src, ts, kind));
"""
# The pre-fusion upload store schema (baseline table names), used to build
# a legacy database for the rename migration test.
LEGACY_DDL = """
CREATE TABLE owner_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    epoch INTEGER NOT NULL,
    collection_not_before TEXT NOT NULL,
    ingest_paused INTEGER NOT NULL DEFAULT 0,
    deletion_state TEXT NOT NULL DEFAULT 'none'
);
CREATE TABLE batches (
    device TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    batch_id TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    receipt_json TEXT NOT NULL,
    committed_at TEXT NOT NULL,
    client_cursor TEXT,
    PRIMARY KEY (device, epoch, batch_id)
);
CREATE TABLE records (
    owner TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    device TEXT NOT NULL,
    client_record_id TEXT NOT NULL,
    content_digest TEXT NOT NULL,
    type TEXT NOT NULL,
    kind TEXT NOT NULL,
    unit TEXT,
    value_json TEXT NOT NULL,
    start_at TEXT NOT NULL,
    end_at TEXT NOT NULL,
    source_bundle TEXT NOT NULL,
    source_device_ref TEXT NOT NULL,
    metadata_digest TEXT,
    batch_id TEXT NOT NULL,
    PRIMARY KEY (owner, epoch, device, client_record_id)
);
CREATE INDEX records_device_epoch ON records (device, epoch);
CREATE TABLE deletions (
    owner TEXT NOT NULL,
    deletion_id TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    state TEXT NOT NULL,
    counts_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    completed_at TEXT,
    epoch_before INTEGER NOT NULL,
    epoch_after INTEGER NOT NULL,
    PRIMARY KEY (owner, deletion_id)
);
CREATE TABLE device_cursor (
    device TEXT PRIMARY KEY,
    epoch INTEGER NOT NULL,
    server_seq INTEGER NOT NULL,
    last_client_cursor TEXT,
    last_batch_id TEXT,
    last_accepted_at TEXT
);
"""


def ms_iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + ("%03dZ" % (moment.microsecond // 1000))


def make_senses_db(path: Path) -> None:
    """Create an empty database with the production senses DDL, 0600/0700."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(SENSES_DDL)
        conn.commit()
        conn.execute("PRAGMA journal_mode=WAL")
    finally:
        conn.close()
    os.chmod(path, 0o600)


class HealthFuseCase(unittest.TestCase):
    """Gateway + fused senses database; assertions read the database files."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="wg-health-fuse-")
        self.state_dir = Path(self.tmp) / "state"
        self.state_dir.mkdir(mode=0o700)
        self.capabilities_path = Path(self.tmp) / "capabilities.json"
        self.senses_dir = Path(self.tmp) / "senses" / "health"
        self.db_path = self.senses_dir / "health.db"
        make_senses_db(self.db_path)
        # The pre-fusion standalone path the gateway defaults to: it must
        # never be created once the store resolves to the fused database.
        self.legacy_db = self.state_dir / "health" / "health_upload.sqlite3"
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
                            "JARVIS_SENSES_HEALTH_DB", "JARVIS_WATCH_RELEASE")}
        os.environ["JARVIS_WATCH_CAPABILITIES_FILE"] = str(self.capabilities_path)
        os.environ.pop("JARVIS_WATCH_HEALTH_DB", None)
        os.environ["JARVIS_SENSES_HEALTH_DB"] = str(self.db_path)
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
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), dict(exc.headers)

    def status(self, token=None):
        status, body, _ = self.call("GET", "/v1/health/sync-status",
                                    token=token or self.token)
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def now_iso(self) -> str:
        return ms_iso(datetime.now(timezone.utc) + timedelta(seconds=2))

    def heart(self, rid=None, value=72, start=None, end=None, unit="count"):
        return {"client_record_id": rid or str(uuid.uuid4()),
                "type": HEART_TYPE, "kind": "quantity", "unit": unit,
                "value": value, "start_at": start or self.now_iso(),
                "end_at": end or self.now_iso(),
                "source": {"bundle_id": "com.example.healthkit.probe",
                           "device_ref": "probe-ref-9f3a"}}

    def sleep(self, rid=None, value=1):
        moment = self.now_iso()
        return {"client_record_id": rid or str(uuid.uuid4()),
                "type": SLEEP_TYPE, "kind": "category",
                "value": value, "start_at": moment, "end_at": moment,
                "source": {"bundle_id": "com.example.healthkit.probe",
                           "device_ref": "probe-ref-9f3a"}}

    def two_hearts_same_day(self):
        """Two quantity records of one metric on the same UTC day."""
        first = self.now_iso()
        second = ms_iso(datetime.now(timezone.utc) + timedelta(seconds=3))
        return [self.heart(rid="rid-fuse-1", value=70, start=first, end=first),
                self.heart(rid="rid-fuse-2", value=80, start=second, end=second)]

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

    def delete_ok(self, token=None):
        status, body, _ = self.call("DELETE", "/v1/health/records",
                                   body=self.delete_body(
                                       expected=self.status()["data_epoch"]),
                                   token=token or self.phone_token)
        self.assertIn(status, (200, 202), body)
        return json.loads(body)

    def rows(self, query, params=()):
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        try:
            return conn.execute(query, params).fetchall()
        finally:
            conn.close()

    def one(self, query, params=()):
        return self.rows(query, params)[0][0]

    def table_columns(self, name):
        return [row[1] for row in self.rows("PRAGMA table_info(%s)" % name)]

    def table_names(self):
        return {row[0] for row in self.rows(
            "SELECT name FROM sqlite_master WHERE type='table'")}

    def seed_senses_rows(self) -> None:
        """Senses-owned history that must survive every upload and deletion."""
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        try:
            conn.execute("INSERT INTO points(metric,ts,day,qty,vmin,vmax,source)"
                         " VALUES ('heart_rate','2026-11-11 10:00:00','2026-11-11',"
                         " 60.0, NULL, NULL, 'hub')")
            conn.execute("INSERT INTO daily(day,metric,val,val_min,val_max,n)"
                         " VALUES ('2026-11-11','heart_rate',60.0,60.0,60.0,1)")
            conn.execute("INSERT INTO batches(file,sha,received_at,n_metrics,n_points)"
                         " VALUES ('seed.json','deadbeef','2026-11-11T00:00:00',1,1)")
            conn.commit()
        finally:
            conn.close()

    # 1 ------------------------------------------- projection into points

    def test_quantity_upload_projects_points_and_daily(self):
        records = self.two_hearts_same_day()
        receipt = self.upload_ok(self.envelope(records))
        self.assertEqual(receipt["accepted"], 2)
        day = records[0]["start_at"][:10]

        # points: one row per accepted quantity record, watch-upload source.
        points = self.rows("SELECT metric,ts,day,qty,vmin,vmax,source FROM points"
                           " ORDER BY ts")
        self.assertEqual(len(points), 2)
        self.assertEqual([row[0] for row in points], [HEART_METRIC, HEART_METRIC])
        self.assertEqual([row[1] for row in points],
                         [r["start_at"] for r in records])
        self.assertTrue(all(row[2] == day for row in points))
        self.assertEqual([row[3] for row in points], [70, 80])
        self.assertTrue(all(row[4] is None and row[5] is None for row in points))
        self.assertEqual({row[6] for row in points}, {"watch-upload:watch-1"})

        # daily: hub aggregation over points of that (day, metric). step_count
        # aggregates with SUM, so val is the day's total and n the sample count.
        daily = self.rows("SELECT day,metric,val,val_min,val_max,n FROM daily")
        self.assertEqual(daily, [(day, HEART_METRIC, 150.0, 70.0, 80.0, 2)])

        # The store's own tables carry the same batch.
        self.assertEqual(self.one("SELECT COUNT(*) FROM upload_records"), 2)
        self.assertEqual(self.one("SELECT COUNT(*) FROM upload_batches"), 1)

        # The senses batches table is untouched: still empty, columns intact.
        self.assertEqual(self.one("SELECT COUNT(*) FROM batches"), 0)
        self.assertEqual(self.table_columns("batches"),
                         ["file", "sha", "received_at", "n_metrics", "n_points"])
        self.assertEqual(self.table_columns("points"),
                         ["metric", "ts", "day", "qty", "vmin", "vmax", "source"])
        self.assertEqual(self.table_columns("daily"),
                         ["day", "metric", "val", "val_min", "val_max", "n"])

        # Both families of tables coexist; the store created only its own.
        self.assertIn("upload_records", self.table_names())
        self.assertIn("upload_batches", self.table_names())
        self.assertIn("batches", self.table_names())
        self.assertNotIn("records", self.table_names())
        self.assertNotIn("owner_state", self.table_names())

        # The env override routed the store to the fused database; the
        # pre-fusion standalone database was never created.
        self.assertFalse(self.legacy_db.exists())

    def test_replay_and_duplicates_never_rewrite_points(self):
        records = self.two_hearts_same_day()
        env = self.envelope(records)
        first = self.upload_ok(env)
        replay = self.upload_ok(env)
        self.assertTrue(replay["replayed"])
        # A second, fresh batch with the very same records: duplicates, and
        # the projection must not write anything for them.
        self.assertEqual(self.upload_ok(self.envelope(records))["duplicates"], 2)
        self.assertEqual(self.one("SELECT COUNT(*) FROM points"), 2)
        self.assertEqual(self.one(
            "SELECT n FROM daily WHERE metric=?", (HEART_METRIC,)), 2)
        self.assertEqual(self.one("SELECT COUNT(*) FROM upload_batches"), 2)
        self.assertEqual(first["accepted"], 2)

    def test_category_records_are_not_projected(self):
        receipt = self.upload_ok(self.envelope([self.sleep()]))
        self.assertEqual(receipt["accepted"], 1)
        self.assertEqual(self.one("SELECT COUNT(*) FROM points"), 0)
        self.assertEqual(self.one("SELECT COUNT(*) FROM daily"), 0)
        self.assertEqual(self.one("SELECT COUNT(*) FROM upload_records"), 1)
        self.assertEqual(self.one("SELECT COUNT(*) FROM batches"), 0)

    def test_workout_records_are_not_projected(self):
        record = {"client_record_id": "rid-fuse-w1",
                  "type": "HKWorkoutTypeIdentifier", "kind": "workout",
                  "value": {"activity": 52, "duration_s": 1800,
                            "energy_kj": 500.0, "distance_m": 5000.0},
                  "start_at": self.now_iso(), "end_at": self.now_iso(),
                  "source": {"bundle_id": "com.example.healthkit.probe",
                             "device_ref": "probe-ref-9f3a"}}
        receipt = self.upload_ok(self.envelope([record]))
        self.assertEqual(receipt["accepted"], 1)
        self.assertEqual(self.one("SELECT COUNT(*) FROM points"), 0)
        self.assertEqual(self.one("SELECT COUNT(*) FROM daily"), 0)
        self.assertEqual(self.one("SELECT COUNT(*) FROM upload_records"), 1)

    # 2 ------------------------------------ projection failure is atomic

    def test_projection_failure_rolls_back_whole_batch(self):
        # A real SQL failure inside the projection: a BEFORE INSERT trigger
        # on daily aborts the daily upsert mid-transaction.
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        try:
            conn.execute(
                "CREATE TRIGGER daily_inject_fail BEFORE INSERT ON daily "
                "BEGIN SELECT RAISE(ABORT, 'injected projection failure'); END")
            conn.commit()
        finally:
            conn.close()
        status, body, _ = self.upload(self.envelope(self.two_hearts_same_day()))
        self.assertIn(status, (200, 503), body)
        self.assertNotEqual(status, 200, "projection failure must fail the batch")
        # Not half a record anywhere: no upload rows, no points, no daily.
        self.assertEqual(self.one("SELECT COUNT(*) FROM upload_records"), 0)
        self.assertEqual(self.one("SELECT COUNT(*) FROM upload_batches"), 0)
        self.assertEqual(self.one("SELECT COUNT(*) FROM upload_device_cursor"), 0)
        self.assertEqual(self.one("SELECT COUNT(*) FROM points"), 0)
        self.assertEqual(self.one("SELECT COUNT(*) FROM daily"), 0)
        # And the client can retry cleanly once the fault is gone.
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        try:
            conn.execute("DROP TRIGGER daily_inject_fail")
            conn.commit()
        finally:
            conn.close()
        receipt = self.upload_ok(self.envelope(self.two_hearts_same_day()))
        self.assertEqual(receipt["accepted"], 2)
        self.assertEqual(self.one("SELECT COUNT(*) FROM points"), 2)

    # 3 ------------------------------------------------- deletion cleanup

    def test_deletion_cleans_points_and_daily_but_not_senses_rows(self):
        self.seed_senses_rows()
        records = self.two_hearts_same_day()
        self.upload_ok(self.envelope(records))
        self.assertEqual(self.one("SELECT COUNT(*) FROM points"), 3)
        self.assertEqual(self.one("SELECT COUNT(*) FROM daily"), 2)

        receipt = self.delete_ok()
        self.assertEqual(receipt["state"], "completed")

        # The owner namespace is gone, upload_* tables all zero.
        self.assertEqual(self.one("SELECT COUNT(*) FROM upload_records"), 0)
        self.assertEqual(self.one("SELECT COUNT(*) FROM upload_batches"), 0)
        self.assertEqual(self.one("SELECT COUNT(*) FROM upload_device_cursor"), 0)

        # watch-upload points are gone with it.
        self.assertEqual(
            self.one("SELECT COUNT(*) FROM points WHERE source LIKE 'watch-upload:%'"), 0)
        # daily rows that belonged only to watch-upload points were deleted.
        self.assertEqual(self.one(
            "SELECT COUNT(*) FROM daily WHERE metric=?", (HEART_METRIC,)), 0)
        self.assertEqual(self.one("SELECT COUNT(*) FROM daily"), 1)

        # Senses-owned history is untouched.
        self.assertEqual(self.one(
            "SELECT COUNT(*) FROM points WHERE source='hub'"), 1)
        seeded = self.rows("SELECT day,metric,val,val_min,val_max,n FROM daily")
        self.assertEqual(seeded, [("2026-11-11", "heart_rate", 60.0, 60.0, 60.0, 1)])
        self.assertEqual(self.one(
            "SELECT COUNT(*) FROM batches"), 1)
        self.assertEqual(self.rows(
            "SELECT file,sha,received_at,n_metrics,n_points FROM batches"),
            [("seed.json", "deadbeef", "2026-11-11T00:00:00", 1, 1)])
        # Deletion receipts stay untouched by the recompute.
        self.assertEqual(self.one("SELECT COUNT(*) FROM upload_deletions"), 1)

    def test_foreign_point_at_the_same_instant_is_never_overwritten(self):
        """points is PK(metric, ts) and shared: a hub sample at the same instant
        must win, and the later deletion must not remove it."""
        records = self.two_hearts_same_day()
        ts = records[0]["start_at"]
        day = ts[:10]
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        try:
            conn.execute("INSERT INTO points(metric,ts,day,qty,vmin,vmax,source)"
                         " VALUES (?,?,?,?,NULL,NULL,'hub')",
                         (HEART_METRIC, ts, day, 12345.0))
            conn.commit()
        finally:
            conn.close()
        self.upload_ok(self.envelope(records))
        hub_row = self.rows("SELECT metric,ts,day,qty,source FROM points"
                            " WHERE source='hub'")
        self.assertEqual(hub_row, [(HEART_METRIC, ts, day, 12345.0, "hub")],
                         "the hub sample must survive the projection")
        receipt = self.delete_ok()
        self.assertEqual(receipt["state"], "completed")
        self.assertEqual(self.rows("SELECT source FROM points"), [("hub",)])

    def test_same_named_index_of_another_table_is_never_dropped(self):
        """The shared database may hold an index called records_device_epoch on
        a table we do not own; the legacy-rename cleanup must leave it alone."""
        # A legacy-shaped store in a database that also has a foreign table with
        # an identically named index.
        legacy = Path(self.tmp) / "legacy" / "h.sqlite3"
        legacy.parent.mkdir(mode=0o700)
        conn = sqlite3.connect(str(legacy))
        try:
            conn.executescript(
                "CREATE TABLE batches(device TEXT, epoch INT, batch_id TEXT,"
                " request_digest TEXT, receipt_json TEXT, committed_at TEXT, client_cursor TEXT,"
                " PRIMARY KEY(device, epoch, batch_id));"
                "CREATE TABLE foreign_table(id INTEGER PRIMARY KEY, note TEXT);"
                "CREATE INDEX records_device_epoch ON foreign_table(note);")
            conn.commit()
        finally:
            conn.close()
        os.chmod(legacy, 0o600)          # the store refuses a world-readable file
        saved = os.environ.get("JARVIS_SENSES_HEALTH_DB")
        os.environ["JARVIS_SENSES_HEALTH_DB"] = str(legacy)
        try:
            store = hu.HealthUpload(legacy)
            store.sync_status("watch-1")     # forces the connect + migration
        finally:
            if saved is None:
                os.environ.pop("JARVIS_SENSES_HEALTH_DB", None)
            else:
                os.environ["JARVIS_SENSES_HEALTH_DB"] = saved
        conn = sqlite3.connect(str(legacy))
        try:
            rows = conn.execute(
                "SELECT tbl_name FROM sqlite_master WHERE type='index' AND name=?",
                ("records_device_epoch",)).fetchall()
        finally:
            conn.close()
        self.assertEqual(rows, [("foreign_table",)],
                         "an index belonging to another table must not be dropped")

    def test_deletion_recompute_keeps_daily_rows_of_other_sources(self):
        # A senses point of the SAME (day, metric) as the watch-upload
        # points: the deletion removes only the watch-upload row, and daily
        # is recomputed from what is left (not deleted blindly).
        records = self.two_hearts_same_day()
        day = records[0]["start_at"][:10]
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        try:
            conn.execute("INSERT INTO points(metric,ts,day,qty,vmin,vmax,source)"
                         " VALUES (?, ?, ?, 50.0, NULL, NULL, 'hub')",
                         (HEART_METRIC, day + " 09:00:00", day))
            conn.commit()
        finally:
            conn.close()
        self.upload_ok(self.envelope(records))
        self.assertEqual(self.one("SELECT COUNT(*) FROM points"), 3)
        receipt = self.delete_ok()
        self.assertEqual(receipt["state"], "completed")
        self.assertEqual(self.one(
            "SELECT COUNT(*) FROM points WHERE source LIKE 'watch-upload:%'"), 0)
        self.assertEqual(self.rows(
            "SELECT day,metric,val,val_min,val_max,n FROM daily"),
            [(day, HEART_METRIC, 50.0, 50.0, 50.0, 1)])
        self.assertEqual(self.one(
            "SELECT COUNT(*) FROM points WHERE source='hub'"), 1)

    # 4 ------------------------------------------------------- concurrency

    def test_write_lock_held_by_other_connection_is_503(self):
        status = self.status()  # pin the epoch and initialize the store
        holder = sqlite3.connect(str(self.db_path), timeout=5,
                                 isolation_level=None)
        started = time.monotonic()
        try:
            holder.execute("BEGIN IMMEDIATE")
            upload_status, body, _ = self.upload(
                self.envelope(self.two_hearts_same_day(),
                              epoch=status["data_epoch"]))
            elapsed = time.monotonic() - started
        finally:
            try:
                holder.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            holder.close()
        self.assertEqual(upload_status, 503, body)
        self.assertEqual(json.loads(body)["code"], "health_unavailable")
        # It waited for the write lock (busy_timeout), not failed instantly
        # with a 500.
        self.assertGreaterEqual(elapsed, 5.0)
        # No partial write anywhere.
        self.assertEqual(self.one("SELECT COUNT(*) FROM upload_records"), 0)
        self.assertEqual(self.one("SELECT COUNT(*) FROM upload_batches"), 0)
        self.assertEqual(self.one("SELECT COUNT(*) FROM upload_device_cursor"), 0)
        self.assertEqual(self.one("SELECT COUNT(*) FROM points"), 0)
        self.assertEqual(self.one("SELECT COUNT(*) FROM daily"), 0)
        # The next upload once the lock is free succeeds.
        self.assertEqual(self.upload_ok(
            self.envelope(self.two_hearts_same_day()))["accepted"], 2)

    # 5 -------------------------------------- legacy table name migration

    def test_legacy_tables_are_renamed_in_place(self):
        legacy_dir = Path(self.tmp) / "legacy" / "health"
        legacy_dir.mkdir(mode=0o700, parents=True)
        legacy_db = legacy_dir / "health_upload.sqlite3"
        conn = sqlite3.connect(str(legacy_db))
        try:
            conn.executescript(LEGACY_DDL)
            receipt = {"schema_version": 1, "batch_id": "b-legacy", "state": "committed",
                       "replayed": False, "accepted": 1, "duplicates": 0, "rejected": [],
                       "accepted_at": "2026-11-10T00:00:00Z", "server_cursor": "c-000000000001",
                       "data_epoch": 7, "rule_state": "pending"}
            conn.execute("INSERT INTO owner_state (id, epoch,"
                         " collection_not_before, ingest_paused, deletion_state)"
                         " VALUES (1, 7, '2026-11-10T00:00:00.000Z', 0, 'none')")
            conn.execute("INSERT INTO records (owner, epoch, device,"
                         " client_record_id, content_digest, type, kind, unit,"
                         " value_json, start_at, end_at, source_bundle,"
                         " source_device_ref, metadata_digest, batch_id)"
                         " VALUES ('owner', 7, 'watch-1', 'rid-legacy', 'digest',"
                         " ?, 'quantity', 'count/min', '72',"
                         " '2026-11-10T10:00:00.000Z', '2026-11-10T10:00:01.000Z',"
                         " 'com.example.healthkit.probe', 'probe-ref', NULL, 'b-legacy')",
                         (HEART_TYPE,))
            conn.execute("INSERT INTO batches (device, epoch, batch_id,"
                         " request_digest, receipt_json, committed_at, client_cursor)"
                         " VALUES ('watch-1', 7, 'b-legacy', 'digest', ?,"
                         " '2026-11-10T00:00:00Z', 'cursor-1')",
                         (json.dumps(receipt),))
            conn.execute("INSERT INTO device_cursor (device, epoch, server_seq,"
                         " last_client_cursor, last_batch_id, last_accepted_at)"
                         " VALUES ('watch-1', 7, 1, 'cursor-1', 'b-legacy',"
                         " '2026-11-10T00:00:00Z')")
            conn.commit()
        finally:
            conn.close()
        os.chmod(legacy_db, 0o600)

        saved = {name: os.environ.get(name) for name in
                 ("JARVIS_WATCH_HEALTH_DB", "JARVIS_SENSES_HEALTH_DB")}
        os.environ.pop("JARVIS_WATCH_HEALTH_DB", None)
        os.environ.pop("JARVIS_SENSES_HEALTH_DB", None)
        try:
            store = hu.HealthUpload(legacy_db)
            snapshot = store.sync_status("watch-1")
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

        # The migration renamed every legacy table, keeping every row.
        check = sqlite3.connect(str(legacy_db), timeout=10)
        try:
            names = {row[0] for row in check.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            indexes = {row[0] for row in check.execute(
                "SELECT name FROM sqlite_master WHERE type='index'")}
            counts = {name: check.execute(
                "SELECT COUNT(*) FROM upload_%s" % name).fetchone()[0]
                for name in ("records", "batches", "device_cursor")}
            epoch = check.execute(
                "SELECT epoch FROM upload_owner_state WHERE id=1").fetchone()[0]
        finally:
            check.close()
        self.assertEqual(counts, {"records": 1, "batches": 1, "device_cursor": 1})
        self.assertEqual(epoch, 7)
        self.assertEqual(snapshot["data_epoch"], 7)
        self.assertEqual(snapshot["accepted_records"], 1)
        self.assertEqual(snapshot["last_client_cursor"], "cursor-1")
        for old in ("owner_state", "batches", "records", "deletions", "device_cursor"):
            self.assertNotIn(old, names, "legacy table %s must be renamed" % old)
        self.assertIn("upload_records", names)
        self.assertIn("upload_deletions", names)
        self.assertIn("upload_records_device_epoch", indexes)
        self.assertNotIn("records_device_epoch", indexes)

    def test_senses_batches_table_is_never_renamed(self):
        # The fused fixture carries a senses batches table whose columns do
        # not match the upload batches schema: the migration must leave it
        # alone and create upload_batches beside it (covered by the
        # projection tests) - here the shapes and the pre-seeded row stay.
        self.seed_senses_rows()
        self.status()
        self.assertEqual(self.table_columns("batches"),
                         ["file", "sha", "received_at", "n_metrics", "n_points"])
        self.assertEqual(self.one("SELECT COUNT(*) FROM batches"), 1)
        names = self.table_names()
        self.assertIn("batches", names)
        self.assertIn("upload_batches", names)

    # 6 --------------------------------------------- path resolution chain

    def test_db_path_resolution_chain(self):
        # 1. the gateway's own override (JARVIS_WATCH_HEALTH_DB) wins.
        with_watch = dict(os.environ)
        with_watch["JARVIS_WATCH_HEALTH_DB"] = "/explicit/watch.db"
        with_watch["JARVIS_SENSES_HEALTH_DB"] = "/explicit/senses.db"
        # 2. the fused library (JARVIS_SENSES_HEALTH_DB).
        with_senses = dict(os.environ)
        with_senses.pop("JARVIS_WATCH_HEALTH_DB", None)
        with_senses["JARVIS_SENSES_HEALTH_DB"] = "/explicit/senses.db"
        # 3. the pre-fusion standalone default.
        plain = dict(os.environ)
        plain.pop("JARVIS_WATCH_HEALTH_DB", None)
        plain.pop("JARVIS_SENSES_HEALTH_DB", None)
        old = os.environ
        try:
            os.environ = with_watch
            self.assertEqual(str(hu.HealthUpload("/default/db").path),
                             "/explicit/watch.db")
            os.environ = with_senses
            self.assertEqual(str(hu.HealthUpload("/default/db").path),
                             "/explicit/senses.db")
            os.environ = plain
            self.assertEqual(str(hu.HealthUpload("/default/db").path),
                             "/default/db")
        finally:
            os.environ = old


if __name__ == "__main__":
    unittest.main()
