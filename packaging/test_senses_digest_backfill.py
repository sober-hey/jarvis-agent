from __future__ import annotations

import json
from pathlib import Path

from scripts import senses_digest_backfill as backfill


def test_locations_reads_overland_and_v2_once(tmp_path: Path) -> None:
    tracks = tmp_path / "tracks"
    tracks.mkdir()
    batch = {
        "locations": [
            {
                "properties": {"timestamp": "2026-11-02T01:00:00Z"},
                "geometry": {"coordinates": [120.1, 30.2]},
            }
        ],
        "points": [
            {"t": "2026-11-02T02:00:00+00:00", "lat": 31.2, "lon": 121.1},
            {"t": "2026-10-01T02:00:00+00:00", "lat": 0.0, "lon": 0.0},
        ],
    }
    (tracks / "2026-11-02.jsonl").write_text(json.dumps(batch) + "\n", encoding="utf-8")

    rows = backfill.locations(tracks, "2026-11-01")

    assert len(rows) == 2
    assert {(row["lat"], row["lon"]) for row in rows} == {(30.2, 120.1), (31.2, 121.1)}
