"""Fusion checks that need both halves: the upload projection and the hub rebuild.

These pin the two integration defects the fused design has to avoid:

* the upload projection must land on the SAME metric names and units the senses
  hub uses (heart_rate, step_count, blood_oxygen_saturation in %, energy in kJ,
  distance in km, speed in km/hr), otherwise the digest and the health rules
  read an unknown metric or a value off by a factor;
* ``hub_ingest.rebuild_daily`` must not delete daily rows it does not own - it
  used to ``DELETE FROM daily WHERE day >= ?`` with no metric filter, which
  wiped every projected HealthKit row on each 5-minute run.

Run from packaging/: python3 -m pytest test_health_fuse_hub.py -q
"""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import health_upload as hu  # noqa: E402

HUB_DIR = HERE.parent / "scripts" / "senses_hub"


def load_hub(name: str):
    """Import scripts/senses_hub/<name>.py without touching its module state."""
    spec = importlib.util.spec_from_file_location("senses_" + name, HUB_DIR / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)          # type: ignore[union-attr]
    return module


class ProjectionMetricCase(unittest.TestCase):
    def test_projection_names_and_units_match_the_hub_registry(self) -> None:
        hub = load_hub("hub_lib")
        mapping = hu.HUB_METRIC_BY_TYPE
        # Every mapped metric that the hub knows must agree on the aggregation the
        # projection assumes; unknown names keep their HealthKit identifier.
        for hk_type, (metric, factor) in mapping.items():
            with self.subTest(hk=hk_type):
                self.assertGreater(factor, 0)
                if metric in hub.REGISTRY:
                    aggs = {"sum": "SUM(qty)", "avg": "AVG(qty)", "min": "MIN(qty)",
                            "max": "MAX(qty)",
                            "count": "COUNT(DISTINCT substr(ts, 1, 13))"}
                    # The hub keeps no daily row for aggregations it does not
                    # rebuild (e.g. "hr" for heart_rate), and the projection
                    # agrees with it: both sides must return the same thing.
                    self.assertEqual(hu._daily_agg_sql(metric), aggs.get(hub.agg_of(metric)))

    def test_core_metrics_use_registry_names(self) -> None:
        expect = {
            "HKQuantityTypeIdentifierHeartRate": "heart_rate",
            "HKQuantityTypeIdentifierRestingHeartRate": "resting_heart_rate",
            "HKQuantityTypeIdentifierStepCount": "step_count",
            "HKQuantityTypeIdentifierOxygenSaturation": "blood_oxygen_saturation",
            "HKQuantityTypeIdentifierActiveEnergyBurned": "active_energy",
            "HKQuantityTypeIdentifierDistanceWalkingRunning": "walking_running_distance",
            "HKQuantityTypeIdentifierWalkingSpeed": "walking_speed",
        }
        for hk, metric in expect.items():
            with self.subTest(hk=hk):
                self.assertEqual(hu.HUB_METRIC_BY_TYPE[hk][0], metric)

    def test_units_are_scaled_into_hub_terms(self) -> None:
        # Percent metrics arrive 0..1 and must be stored as 0..100; energy in
        # kcal becomes kJ; metres become km; m/s becomes km/hr.
        self.assertEqual(hu.HUB_METRIC_BY_TYPE["HKQuantityTypeIdentifierOxygenSaturation"][1], 100.0)
        self.assertAlmostEqual(hu.HUB_METRIC_BY_TYPE["HKQuantityTypeIdentifierActiveEnergyBurned"][1], 4.184)
        self.assertEqual(hu.HUB_METRIC_BY_TYPE["HKQuantityTypeIdentifierDistanceWalkingRunning"][1], 0.001)
        self.assertAlmostEqual(hu.HUB_METRIC_BY_TYPE["HKQuantityTypeIdentifierWalkingSpeed"][1], 3.6)


class RebuildDailyCase(unittest.TestCase):
    def setUp(self) -> None:
        self.hub = load_hub("hub_ingest")
        self.lib = load_hub("hub_lib")
        self.tmp = Path(tempfile.mkdtemp(prefix="hub-fuse-"))
        self.db = self.tmp / "health.db"
        con = sqlite3.connect(str(self.db))
        con.executescript(
            "CREATE TABLE points(metric TEXT NOT NULL, ts TEXT NOT NULL, day TEXT NOT NULL,"
            " qty REAL, vmin REAL, vmax REAL, source TEXT, PRIMARY KEY(metric, ts));"
            "CREATE TABLE daily(day TEXT NOT NULL, metric TEXT NOT NULL, val REAL,"
            " val_min REAL, val_max REAL, n INTEGER, PRIMARY KEY(day, metric));"
            "CREATE TABLE sleep(day TEXT PRIMARY KEY, total REAL, deep REAL, rem REAL);")
        con.commit()
        con.close()

    def _days(self):
        return self.tmp

    def test_rebuild_keeps_projected_rows_it_does_not_own(self) -> None:
        import datetime as dt
        today = dt.date.today()
        day = today.isoformat()
        con = sqlite3.connect(str(self.db))
        # A projected HealthKit metric the hub has no registry name for, plus a
        # registry metric the hub does own.
        con.execute("INSERT INTO points VALUES('body_mass', ?, ?, 70.5, NULL, NULL, 'watch-upload:phone-1')",
                    (day + "T08:00:00Z", day))
        con.execute("INSERT INTO points VALUES('step_count', ?, ?, 900, NULL, NULL, 'watch-upload:phone-1')",
                    (day + "T08:00:00Z", day))
        con.execute("INSERT INTO daily VALUES(?, 'body_mass', 70.5, 70.5, 70.5, 1)", (day,))
        con.commit()
        con.close()

        # Point the helper at this database and rebuild.
        self.lib.HEALTH = str(self.tmp)
        self.lib.DB = str(self.db)
        self.hub.hub = self.lib
        con = sqlite3.connect(str(self.db))
        self.hub.rebuild_daily(con, days=30)
        rows = dict((r[1], r) for r in con.execute("SELECT day, metric, val, n FROM daily"))
        con.close()
        self.assertIn("body_mass", rows, "a metric the hub does not own must survive the rebuild")
        self.assertEqual(rows["body_mass"][3], 1)
        self.assertIn("step_count", rows, "registry metrics are still rebuilt from points")
        self.assertEqual(rows["step_count"][2], 900)   # SUM aggregation
        self.assertEqual(rows["step_count"][3], 1)


if __name__ == "__main__":
    unittest.main()
