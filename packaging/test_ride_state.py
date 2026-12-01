"""Tests for ride_state: one car, whitelisted fields, no ghosts."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import ride_state as rs


class WriteAndRead(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.dir = Path(self.tmp) / "rides"

    def ride(self, **overrides):
        base = {"ride_id": "didi-abc123", "provider": "didi",
                "status": "arriving", "pickup": "兰天华庭",
                "destination": "鸿泰家园"}
        base.update(overrides)
        return base

    def test_a_written_ride_comes_back(self):
        written = rs.write_ride(self.dir, self.ride())
        self.assertEqual(written["status"], "arriving")
        active = rs.read_active(self.dir)
        self.assertIsNotNone(active)
        self.assertEqual(active["ride_id"], "didi-abc123")
        self.assertEqual(active["destination"], "鸿泰家园")

    def test_the_file_is_private(self):
        rs.write_ride(self.dir, self.ride())
        mode = oct(rs.store_path(self.dir).stat().st_mode)[-3:]
        self.assertEqual(mode, "600")

    def test_no_outbound_links_ever_reach_the_phone(self):
        rs.write_ride(self.dir, self.ride(order_url="https://didi.example/x",
                                          secret_token="abc"))
        active = rs.read_active(self.dir)
        self.assertNotIn("order_url", active)
        self.assertNotIn("secret_token", active)

    def test_every_documented_alias_is_accepted(self):
        for alias in ("created", "dispatching", "driver_assigned", "en_route",
                      "at_pickup", "in_trip", "finished", "canceled"):
            written = rs.write_ride(self.dir, self.ride(status=alias))
            self.assertEqual(written["status"], rs.STATUS_ALIASES[alias], alias)

    def test_an_unknown_status_is_refused(self):
        with self.assertRaises(rs.RideError):
            rs.write_ride(self.dir, self.ride(status="teleporting"))

    def test_negative_eta_is_refused(self):
        with self.assertRaises(rs.RideError):
            rs.write_ride(self.dir, self.ride(eta_seconds=-1))

    def test_progress_is_clamped(self):
        self.assertEqual(rs.write_ride(self.dir, self.ride(progress=3))["progress"], 1.0)
        self.assertEqual(rs.write_ride(self.dir, self.ride(progress=-2))["progress"], 0.0)


class Lifecycle(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp()) / "rides"

    def write(self, **overrides):
        ride = {"ride_id": "didi-1", "status": "riding"}
        ride.update(overrides)
        return rs.write_ride(self.dir, ride)

    def test_no_file_means_no_ride(self):
        self.assertIsNone(rs.read_active(self.dir))

    def test_a_finished_ride_reads_as_no_ride(self):
        for terminal in ("completed", "cancelled", "canceled", "closed"):
            self.write(status=terminal)
            self.assertIsNone(rs.read_active(self.dir), terminal)

    def test_clear_removes_it(self):
        self.write()
        rs.clear_ride(self.dir)
        self.assertIsNone(rs.read_active(self.dir))
        rs.clear_ride(self.dir)  # idempotent

    def test_a_stale_ride_is_not_shown(self):
        self.write()
        later = datetime.now(timezone.utc) + timedelta(
            seconds=rs.STALE_AFTER_SECONDS + 60)
        self.assertIsNone(rs.read_active(self.dir, now=later))

    def test_a_corrupt_file_is_not_fatal(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        rs.store_path(self.dir).write_text("{not json")
        self.assertIsNone(rs.read_active(self.dir))

    def test_the_ride_id_survives_updates(self):
        first = self.write(status="arriving")
        second = self.write(status="riding")
        self.assertEqual(first["ride_id"], second["ride_id"])


if __name__ == "__main__":
    unittest.main()
