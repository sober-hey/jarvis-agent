"""Contract tests for deterministic, local-only sensor digests."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from senses.digest import (  # implemented after this contract commit
    DigestBuilder,
    MacDigestAdapter,
    PlaceRegistry,
    build_day_digest,
    haversine_meters,
)
from senses.base import Provenance, SenseEvent


def point(at: datetime, lat: float, lon: float) -> dict[str, object]:
    return {"observed_at": at, "lat": lat, "lon": lon}


class LocationDigestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.start = datetime(2026, 10, 28, 0, tzinfo=UTC)

    def test_stays_trip_and_home_are_semantic_not_raw_points(self) -> None:
        points = [point(self.start + timedelta(minutes=i), 31.2304, 121.4737) for i in range(0, 480, 2)]
        # About 1 km north, then a 40-minute stay, then return home.
        points += [point(self.start + timedelta(hours=8, minutes=i), 31.2304 + i * 0.00009, 121.4737) for i in range(1, 12)]
        points += [point(self.start + timedelta(hours=8, minutes=12 + i), 31.2394, 121.4737) for i in range(40)]
        points += [point(self.start + timedelta(hours=8, minutes=53 + i), 31.2394 - i * 0.00009, 121.4737) for i in range(12)]
        result = DigestBuilder().location(points)
        self.assertEqual(len(result.stays), 2)
        self.assertEqual(len(result.trips), 1)
        self.assertTrue(result.stays[0]["is_home"])
        self.assertGreater(result.trips[0]["distance_meters"], 900)

    def test_thirty_meter_jitter_does_not_make_another_stay(self) -> None:
        points = [point(self.start + timedelta(minutes=i), 31.2304 + (i % 3) * 0.0001, 121.4737) for i in range(10)]
        self.assertEqual(len(DigestBuilder().location(points).stays), 1)

    def test_gap_over_fifteen_minutes_splits_stays(self) -> None:
        points = [point(self.start + timedelta(minutes=i), 31.2304, 121.4737) for i in range(6)]
        points += [point(self.start + timedelta(minutes=22 + i), 31.2304, 121.4737) for i in range(6)]
        self.assertEqual(len(DigestBuilder().location(points).stays), 2)

    def test_haversine_is_meter_scale(self) -> None:
        self.assertGreater(haversine_meters(31.2304, 121.4737, 31.2394, 121.4737), 900)

    def test_registry_reuses_place_id_for_a_new_day_within_one_hundred_meters(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            registry_path = Path(directory) / "digest_places.sqlite3"
            first = [point(self.start + timedelta(minutes=i), 31.2304, 121.4737) for i in range(6)]
            second = [point(self.start + timedelta(days=1, minutes=i), 31.2311, 121.4737) for i in range(6)]
            with PlaceRegistry(registry_path) as registry:
                first_id = DigestBuilder().location(first, registry).stays[0]["place_id"]
            with PlaceRegistry(registry_path) as registry:
                second_id = DigestBuilder().location(second, registry).stays[0]["place_id"]
            self.assertEqual(first_id, second_id)


class HealthDigestTests(unittest.TestCase):
    def test_anomaly_and_normal_baseline(self) -> None:
        base = [{"day": "2026-10-%02d" % day, "resting_heart_rate": 60.0} for day in range(1, 15)]
        result = DigestBuilder().health(base + [{"day": "2026-10-15", "resting_heart_rate": 105.0}])
        self.assertEqual(len(result.anomalies), 1)
        self.assertIn("resting_heart_rate", result.anomalies[0]["metrics"])
        self.assertEqual(DigestBuilder().health(base).anomalies, [])


class MacDigestTests(unittest.TestCase):
    def test_valid_file_becomes_one_digest_and_bad_file_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            good = root / "mac-2026102808.json"
            good.write_text(json.dumps({
                "schema": "mac_digest/1", "host": "mac", "start": "2026-10-28T08:00:00+08:00",
                "end": "2026-10-28T09:00:00+08:00", "active_seconds": 3000, "afk_seconds": 600,
                "apps": [{"app": "Terminal", "seconds": 3000}], "categories": [], "web_domains": [],
                "voice": {"clips": 0, "seconds": 0, "snippets": []},
                "redaction": {"window_titles": "omitted", "urls": "domain_only"},
            }))
            (root / "mac-2026102809.json").write_text("not json")
            adapter = MacDigestAdapter(root)
            events = adapter.read_all()
            self.assertEqual([(e.source, e.kind) for e in events], [("digest:mac", "mac_digest")])
            self.assertEqual(adapter.bad_files, 1)


class DayDigestTests(unittest.TestCase):
    def test_daily_text_merges_sources_and_obeys_utf8_priority_limit(self) -> None:
        start = datetime(2026, 10, 27, 0, tzinfo=UTC)
        stay = {"start": start, "end": start + timedelta(hours=8), "place_id": "place-home"}
        mac = SenseEvent(
            "digest:mac", "mac_digest", start + timedelta(hours=9), start,
            "Mac hourly usage digest.",
            {"active_seconds": 3000, "afk_seconds": 600, "categories": [{"name": "开发", "seconds": 3000}], "apps": [], "voice": {"clips": 1, "seconds": 30}},
            "medium", Provenance("test", "mac-1"),
        )
        text = build_day_digest(
            "2026-10-27", [stay] * 100, [{"from_place_id": "place-home", "to_place_id": "place-work", "distance_meters": 1000, "mode": "walking"}],
            {"steps": 1234, "resting_heart_rate": 60, "sleep": [{}]},
            [{"resting_heart_rate": 105, "baseline_mean": 60, "baseline_stddev": 1}], [mac],
        )
        self.assertLessEqual(len(text.encode("utf-8")), 1500)
        self.assertTrue(text.startswith("地点时间线："))
        self.assertNotIn("电脑使用：", text)  # lower-priority content is cut first

    def test_daily_text_includes_health_trip_and_mac_when_they_fit(self) -> None:
        start = datetime(2026, 10, 27, 0, tzinfo=UTC)
        mac = SenseEvent("digest:mac", "mac_digest", start, start, "Mac hourly usage digest.", {"active_seconds": 60, "afk_seconds": 0, "categories": [], "apps": [], "voice": {"clips": 0, "seconds": 0}}, "medium", Provenance("test", "mac-2"))
        text = build_day_digest("2026-10-27", [], [{"from_place_id": "a", "to_place_id": "b", "distance_meters": 1, "mode": "walking"}], {"steps": 1}, [{"resting_heart_rate": 101, "baseline_mean": 60, "baseline_stddev": 1}], [mac])
        for section in ("健康异常：", "健康汇总：", "出行：", "电脑使用："):
            self.assertIn(section, text)

