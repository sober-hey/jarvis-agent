"""轨迹读取认 v2 协议（life-memory A 包 A1/A2）。

2026-11-23 起手机不再发 Overland 批次，改成 JARVIS 自己的 v2 协议，逐行追加
`{"recv","device","schema":1,"n","points":[{"t","lat","lon","acc","speed","motion"}]}`
（形状照抄 scripts/senses_hub/track_receiver.py 的 _on_track_v2）。轨迹的所有读端
如果只认 `locations`，定位链会整条读空——摘要没有停留、地图工具没有坐标。

Run from packaging/: python3 -m pytest test_track_v2_read.py -q
"""
from __future__ import annotations

import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Iterable

import capabilities
from senses.digest import DigestBuilder, _location_records, _points_from_batch

START = datetime(2026, 11, 23, 6, 0, tzinfo=timezone.utc)
LAT, LON = 34.5807, 105.7248


def v2_point(at: datetime, lat: float = LAT, lon: float = LON, **extra: Any) -> dict[str, Any]:
    return {"t": at.isoformat(timespec="seconds"), "epoch": at.timestamp(),
            "lat": lat, "lon": lon, "acc": 8.0, "speed": None, "motion": "still", **extra}


def v2_batch(points: list[dict[str, Any]], device: str = "iphone-sober") -> dict[str, Any]:
    return {"recv": START.isoformat(timespec="seconds"), "device": device,
            "schema": 1, "n": len(points), "points": points}


def overland_point(at: datetime, lat: float = LAT, lon: float = LON) -> dict[str, Any]:
    return {"properties": {"timestamp": at.isoformat(timespec="seconds")},
            "geometry": {"coordinates": [lon, lat]}}


def write_lines(path: Path, rows: Iterable[object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
                    encoding="utf-8")


def stay_batch() -> dict[str, Any]:
    """一个 10 分钟没挪窝的停留：连续 11 个点、每分钟一个。"""
    return v2_batch([v2_point(START + timedelta(minutes=index), lat=LAT + index * 0.00001)
                     for index in range(11)])


class TrackV2ReadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = TemporaryDirectory(prefix="track-v2-")
        self.addCleanup(self.temporary.cleanup)
        self.tracks = Path(self.temporary.name) / "tracks"
        self.tracks.mkdir(parents=True)

    def test_v2_batch_yields_every_point(self) -> None:
        row = stay_batch()
        write_lines(self.tracks / "2026-11-23.jsonl", [row])
        records = _location_records(self.tracks)
        self.assertEqual(len(records), 11)
        self.assertEqual([record["observed_at"] for record in records],
                         [START + timedelta(minutes=index) for index in range(11)])
        self.assertAlmostEqual(records[0]["lat"], LAT, places=6)
        self.assertAlmostEqual(records[0]["lon"], LON, places=6)
        self.assertEqual(_points_from_batch(row), records)
        # 一行 v2 批次单独解析（增量缓存之外的同一条路径）
        from senses.digest import _records_from_batch

        self.assertEqual(len(_records_from_batch(json.dumps(row))), 11)

    def test_v2_batch_produces_a_stay(self) -> None:
        write_lines(self.tracks / "2026-11-23.jsonl", [stay_batch()])
        result = DigestBuilder().location(_location_records(self.tracks))
        self.assertEqual(len(result.stays), 1)
        stay = result.stays[0]
        self.assertEqual(stay["duration_seconds"], 600)
        self.assertTrue(str(stay["place_id"]).startswith("place-"))

    def test_mixed_batch_reads_both_formats(self) -> None:
        batch = stay_batch()
        batch["locations"] = [overland_point(START - timedelta(minutes=5), LAT + 0.002)]
        write_lines(self.tracks / "2026-11-23.jsonl", [batch])
        records = _location_records(self.tracks)
        self.assertEqual(len(records), 12)
        self.assertEqual(records[0]["observed_at"], START - timedelta(minutes=5))

    def test_bad_point_drops_only_itself(self) -> None:
        points = [v2_point(START),
                  {"t": (START + timedelta(minutes=1)).isoformat(), "lon": LON},  # 缺 lat
                  v2_point(START + timedelta(minutes=2))]
        write_lines(self.tracks / "2026-11-23.jsonl", [v2_batch(points)])
        self.assertEqual(len(_location_records(self.tracks)), 2)

    def test_default_adapters_return_the_latest_v2_coordinate(self) -> None:
        """A2：默认适配器里没有 overland 那层，要退到 digest:location 读 tracks。"""
        rows = [v2_batch([v2_point(START + timedelta(minutes=index)) for index in range(3)]),
                v2_batch([v2_point(START + timedelta(hours=1), lat=LAT + 0.5, lon=LON + 0.5)])]
        write_lines(self.tracks / "2026-11-23.jsonl", rows)
        saved = os.environ.get("JARVIS_SENSES_ROOT")
        os.environ["JARVIS_SENSES_ROOT"] = str(Path(self.temporary.name))
        self.addCleanup(lambda: os.environ.__setitem__("JARVIS_SENSES_ROOT", saved)
                        if saved is not None else os.environ.pop("JARVIS_SENSES_ROOT", None))
        point = capabilities._latest_location(None)
        self.assertIsNotNone(point)
        latitude, longitude, sampled_at = point
        self.assertAlmostEqual(latitude, LAT + 0.5, places=6)
        self.assertAlmostEqual(longitude, LON + 0.5, places=6)
        self.assertEqual(sampled_at, (START + timedelta(hours=1)).isoformat())

    def test_empty_tracks_returns_no_coordinate(self) -> None:
        saved = os.environ.get("JARVIS_SENSES_ROOT")
        os.environ["JARVIS_SENSES_ROOT"] = str(Path(self.temporary.name))
        self.addCleanup(lambda: os.environ.__setitem__("JARVIS_SENSES_ROOT", saved)
                        if saved is not None else os.environ.pop("JARVIS_SENSES_ROOT", None))
        self.assertIsNone(capabilities._latest_location(None))


    def test_v2_batch_through_the_overland_adapter_does_not_crash(self) -> None:
        """复审阻断项 B1：LocationAdapter.poll 的 v2 分支曾必抛 ValueError。

        _points_from_batch 返回的 observed_at 已是 datetime，那里又调了一次
        parse_time（对非 str 直接 raise），而该分支没有 try —— 任何启用
        overland 适配器的调用都会崩。
        """
        from senses.base import CursorStore
        from senses.location import LocationAdapter

        write_lines(self.tracks / "2026-11-23.jsonl", [stay_batch()])
        adapter = LocationAdapter(self.tracks)
        store = CursorStore(self.tracks.parent / "cursor.json")
        events = adapter.poll(store)          # 不许抛
        self.assertEqual(len(events), 11, [event.payload for event in events][:3])
        self.assertEqual(events[0].payload["precision"], "meter")
        self.assertEqual(events[0].observed_at, START)

if __name__ == "__main__":  # pragma: no cover
    unittest.main()
