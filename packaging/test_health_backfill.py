"""S1 (2026-11-25): the collection floor can be lowered, so history backfills.

Background: upload() refuses every record starting before
collection_not_before (before_collection_epoch) and that floor is pinned at
the first database creation, so a replaced or re-installed phone could never
backfill older HealthKit history. health_upload.lower_collection_not_before()
lowers the floor (only downwards), bumps data_epoch by one so clients
re-reconcile, and writes an owner_state_audit row in the same transaction.

Unlike test_health_upload.py (which only speaks HTTP so it also runs against a
baseline watch_gateway.py), this file pins the new function itself: it is not
reachable through the five health routes, so the store is driven directly -
sync_status()/upload() are exactly the calls the gateway makes on its behalf.
Every wire-level effect (status fields, the record that only lands after the
floor moved) is still asserted through those two calls.

Run from packaging/: python3 -m pytest test_health_backfill.py -q
"""
from __future__ import annotations

import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import health_upload as hu  # noqa: E402

DEVICE = "phone-1"
DEVICE_KIND = "phone"
HEART_TYPE = "HKQuantityTypeIdentifierHeartRate"
MS_Z_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
S_Z_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def ms_iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + ("%03dZ" % (moment.microsecond // 1000))


class HealthBackfillCase(unittest.TestCase):
    """Own base class so no other file's cases are re-collected."""

    def setUp(self) -> None:
        # The path chain must resolve to THIS temp database: a developer shell
        # carrying the production overrides would otherwise redirect the test.
        self._saved_env = {name: os.environ.get(name) for name in
                           (hu.WATCH_HEALTH_DB_ENV, hu.SENSES_HEALTH_DB_ENV)}
        for name in self._saved_env:
            os.environ.pop(name, None)
        self.tmp = tempfile.mkdtemp(prefix="wg-health-backfill-")
        self.state_dir = Path(self.tmp) / "state"
        self.state_dir.mkdir(mode=0o700)
        self.health_dir = self.state_dir / "health"
        self.health_dir.mkdir(mode=0o700)
        self.db_path = self.health_dir / "health_upload.sqlite3"
        self.store = hu.HealthUpload(self.db_path)

    def tearDown(self) -> None:
        for name, value in self._saved_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- helpers ---------------------------------------------------------

    def status(self, store=None) -> dict:
        return (store or self.store).sync_status(DEVICE)

    def floor(self) -> datetime:
        return datetime.strptime(self.status()["collection_not_before"],
                                 "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)

    def heart(self, rid=None, value=72, start=None, end=None) -> dict:
        start = start or ms_iso(datetime.now(timezone.utc)
                                + timedelta(seconds=2))
        end = end or start
        return {"client_record_id": rid or str(uuid.uuid4()),
                "type": HEART_TYPE, "kind": "quantity", "unit": "count/min",
                "value": value, "start_at": start, "end_at": end,
                "source": {"bundle_id": "com.example.healthkit.probe",
                           "device_ref": "probe-ref-9f3a"}}

    def upload(self, records, epoch=None, store=None) -> dict:
        envelope = {"schema_version": 1, "batch_id": str(uuid.uuid4()),
                    "data_epoch": epoch if epoch is not None
                    else self.status(store)["data_epoch"],
                    "sent_at": ms_iso(datetime.now(timezone.utc)),
                    "records": records}
        return (store or self.store).upload(DEVICE, DEVICE_KIND, envelope)

    def rows(self, query, params=()) -> list:
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        try:
            return conn.execute(query, params).fetchall()
        finally:
            conn.close()

    # 1 -------------------------------------------------- backfill lands

    def test_record_before_old_floor_lands_only_after_lowering(self):
        old_floor_iso = self.status()["collection_not_before"]
        start = self.floor() - timedelta(days=30)
        record = self.heart("r-ancient", start=ms_iso(start),
                            end=ms_iso(start + timedelta(minutes=1)))

        # Before: the very same record is refused outright by the pinned floor.
        receipt = self.upload([record])
        self.assertEqual(receipt["accepted"], 0)
        self.assertEqual(receipt["rejected"],
                         [{"index": 0, "code": "before_collection_epoch"}])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM upload_records")[0][0], 0)

        # Lower the floor to one hour before that record, through the new
        # module-level entry point (path form: the gateway passes a path).
        new_floor = start - timedelta(hours=1)
        result = hu.lower_collection_not_before(
            self.db_path, before=ms_iso(new_floor),
            reason="换手机后补 30 天前的历史", actor="sir@local")
        self.assertTrue(result["changed"])
        self.assertEqual(result["collection_not_before"], ms_iso(new_floor))
        self.assertEqual(result["data_epoch"], 2)

        # status carries the new floor, the bumped epoch and the two additive
        # fields that tell the client backfilling is possible at all.
        payload = self.status()
        self.assertEqual(payload["data_epoch"], 2)
        self.assertEqual(payload["collection_not_before"], ms_iso(new_floor))
        self.assertIs(payload["collection_floor_adjustable"], True)
        self.assertIsInstance(payload["backfill_hint"], str)
        self.assertIn("补传", payload["backfill_hint"])

        # An old client that has not re-reconciled gets the existing 409 - the
        # floor change never widens what an unreconciled client may write.
        with self.assertRaises(hu.HealthError) as stale:
            self.upload([record], epoch=1)
        self.assertEqual((stale.exception.status, stale.exception.code),
                         (409, "data_epoch_mismatch"))

        # After re-reconciling (epoch 2), the record that was refused above is
        # accepted.
        receipt = self.upload([record])
        self.assertEqual(receipt["data_epoch"], 2)
        self.assertEqual(receipt["accepted"], 1)
        self.assertEqual(receipt["rejected"], [])
        self.assertEqual(self.rows(
            "SELECT COUNT(*) FROM upload_records WHERE client_record_id=? AND epoch=2",
            ("r-ancient",))[0][0], 1)
        # The floor really moved: the stored bound is the lowered one.
        stored = self.rows("SELECT collection_not_before FROM upload_owner_state")[0][0]
        self.assertEqual(stored, ms_iso(new_floor))
        self.assertNotEqual(stored, old_floor_iso)

    # 2 ----------------------------------------------------- only down

    def test_floor_only_moves_down(self):
        lower_target = self.floor() - timedelta(days=10)
        first = hu.lower_collection_not_before(
            self.store, before=ms_iso(lower_target), reason="补 10 天", actor="sir@local")
        self.assertTrue(first["changed"])
        self.assertEqual(first["data_epoch"], 2)

        # A LATER time is still in the past but must not raise the floor.
        later = lower_target + timedelta(days=7)
        second = hu.lower_collection_not_before(
            self.store, before=ms_iso(later), reason="想把下限抬高一点", actor="sir@local")
        self.assertFalse(second["changed"])
        self.assertEqual(second["collection_not_before"], ms_iso(lower_target))
        self.assertEqual(second["data_epoch"], 2)

        # Same value again: still nothing to do.
        again = hu.lower_collection_not_before(
            self.store, before=ms_iso(lower_target), reason="重复提交", actor="sir@local")
        self.assertFalse(again["changed"])
        self.assertEqual(again["data_epoch"], 2)

        payload = self.status()
        self.assertEqual(payload["collection_not_before"], ms_iso(lower_target))
        self.assertEqual(payload["data_epoch"], 2)
        # Only the one real change is audited.
        self.assertEqual(self.rows("SELECT COUNT(*) FROM owner_state_audit")[0][0], 1)

    # 3 --------------------------------------------- future / bad input

    def test_future_floor_is_refused(self):
        before_floor = self.status()["collection_not_before"]
        with self.assertRaises(hu.HealthError) as ctx:
            hu.lower_collection_not_before(
                self.store,
                before=ms_iso(datetime.now(timezone.utc) + timedelta(days=1)),
                reason="手滑", actor="sir@local")
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(ctx.exception.code, "collection_floor_in_future")
        self.assertIn("未来", ctx.exception.message or "")

        # Nothing moved, nothing audited: the refusal is complete.
        payload = self.status()
        self.assertEqual(payload["collection_not_before"], before_floor)
        self.assertEqual(payload["data_epoch"], 1)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM owner_state_audit")[0][0], 0)

        # A timestamp without a timezone is not a timestamp.
        with self.assertRaises(hu.HealthError) as bad:
            hu.lower_collection_not_before(
                self.store, before="2026-01-01T00:00:00",
                reason="格式不对", actor="sir@local")
        self.assertEqual(bad.exception.status, 400)
        self.assertEqual(bad.exception.code, "invalid_request")

    # 4 ------------------------------------------------- concurrency

    def test_concurrent_lowers_same_target_change_once(self):
        target = self.floor() - timedelta(days=15)
        # Two stores = two connections: the in-process lock serializes only
        # one of them, so the write transaction itself has to do the work.
        second = hu.HealthUpload(self.db_path)
        results: list[dict] = []
        errors: list[BaseException] = []

        def run(store) -> None:
            try:
                results.append(hu.lower_collection_not_before(
                    store, before=ms_iso(target), reason="并发同一次补历史",
                    actor="sir@local"))
            except BaseException as exc:  # noqa: BLE001 - surfaced below
                errors.append(exc)

        threads = [threading.Thread(target=run, args=(self.store,)),
                   threading.Thread(target=run, args=(second,))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(120)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        # Exactly one of the two really changed the value.
        self.assertEqual(sum(1 for r in results if r["changed"]), 1)
        self.assertEqual({r["collection_not_before"] for r in results},
                         {ms_iso(target)})
        payload = self.status()
        self.assertEqual(payload["collection_not_before"], ms_iso(target))
        self.assertEqual(payload["data_epoch"], 2)  # 只加一次，不多算
        self.assertEqual(self.rows("SELECT COUNT(*) FROM owner_state_audit")[0][0], 1)

    def test_concurrent_lowers_keep_the_floor_monotonic(self):
        floor = self.floor()
        earlier = floor - timedelta(days=20)
        later = floor - timedelta(days=5)
        second = hu.HealthUpload(self.db_path)
        results: list[dict] = []
        errors: list[BaseException] = []

        def run(store, target) -> None:
            try:
                results.append(hu.lower_collection_not_before(
                    store, before=ms_iso(target), reason="并发补历史",
                    actor="sir@local"))
            except BaseException as exc:  # noqa: BLE001 - surfaced below
                errors.append(exc)

        threads = [threading.Thread(target=run, args=(self.store, earlier)),
                   threading.Thread(target=run, args=(second, later))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(120)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        changed = sum(1 for r in results if r["changed"])
        self.assertGreaterEqual(changed, 1)  # whichever ordering, one always lands
        payload = self.status()
        # Never rebounds to the later target, and the epoch is only bumped for
        # changes that actually happened (1 + changed, never more).
        self.assertEqual(payload["collection_not_before"], ms_iso(earlier))
        self.assertEqual(payload["data_epoch"], 1 + changed)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM owner_state_audit")[0][0], changed)

    # 5 ---------------------------------------------- root forms accepted

    def test_state_directory_root_resolves_to_the_same_store(self):
        # The gateway holds a state directory; the brief's `root` may be that
        # directory, the database path or a live store - all three must reach
        # the one owner state.
        target = self.floor() - timedelta(days=3)
        by_dir = hu.lower_collection_not_before(
            self.state_dir, before=ms_iso(target), reason="按状态目录调用",
            actor="sir@local")
        self.assertTrue(by_dir["changed"])
        self.assertEqual(by_dir["data_epoch"], 2)
        # The directory form wrote into the same database, not a new one.
        names = sorted(p.name for p in self.health_dir.iterdir()
                       if p.name.startswith("health_upload"))
        self.assertTrue(all(n.startswith("health_upload.sqlite3") for n in names), names)
        payload = self.status()
        self.assertEqual(payload["collection_not_before"], ms_iso(target))
        self.assertEqual(payload["data_epoch"], 2)

    # 6 ------------------------------------------------------- audit row

    def test_audit_row_records_who_why_and_what(self):
        old_floor = self.status()["collection_not_before"]
        target = self.floor() - timedelta(days=7)
        result = hu.lower_collection_not_before(
            self.store, before=ms_iso(target),
            reason="重装后补 7 天历史", actor="sir@local")
        self.assertTrue(result["changed"])

        rows = self.rows(
            "SELECT at, actor, reason, \"before\", \"old\", \"new\","
            " epoch_before, epoch_after FROM owner_state_audit")
        self.assertEqual(len(rows), 1)
        at, actor, reason, asked, old, new, epoch_before, epoch_after = rows[0]
        self.assertRegex(at, S_Z_RE)
        self.assertEqual(actor, "sir@local")
        self.assertEqual(reason, "重装后补 7 天历史")
        self.assertEqual(asked, ms_iso(target))
        self.assertEqual(old, old_floor)
        self.assertEqual(new, result["collection_not_before"])
        self.assertEqual((epoch_before, epoch_after), (1, 2))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
