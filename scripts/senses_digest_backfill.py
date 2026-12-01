#!/usr/bin/env python3
"""Backfill deterministic semantic sensor digests; dry-run unless --apply."""

from __future__ import annotations

# Direct script execution must also find the shared product layout.
import sys as _site_sys
from pathlib import Path as _SitePath

for _cand in (
    _SitePath(__file__).resolve().parent,
    _SitePath(__file__).resolve().parent.parent / "packaging",
):
    if (_cand / "site_paths.py").exists() and str(_cand) not in _site_sys.path:
        _site_sys.path.insert(0, str(_cand))

import argparse  # noqa: E402 - imports follow the site-path bootstrap above
import hashlib  # noqa: E402 - imports follow the site-path bootstrap above
import json  # noqa: E402 - imports follow the site-path bootstrap above
import os  # noqa: E402 - imports follow the site-path bootstrap above
import sys  # noqa: E402 - imports follow the site-path bootstrap above
import tempfile  # noqa: E402 - imports follow the site-path bootstrap above
from datetime import datetime  # noqa: E402 - imports follow the site-path bootstrap above
from pathlib import Path  # noqa: E402 - imports follow the site-path bootstrap above

from site_paths import site_path as _site_path  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "packaging"))
from inner_loop import MindStore  # noqa: E402
from senses.base import LOCAL_ZONE, CursorStore  # noqa: E402
from senses.digest import (  # noqa: E402
    DigestBuilder,
    HealthDigestAdapter,
    MacDigestAdapter,
    PlaceRegistry,
    _points_from_batch,
    build_day_digest,
)


def locations(tracks: Path, since: str) -> list[dict[str, object]]:
    result: list[dict[str, object]] = []
    for path in sorted(tracks.glob("*.jsonl")):
        for text in path.read_text(errors="replace").splitlines():
            try:
                batch = json.loads(text)
            except json.JSONDecodeError:
                continue
            # Overland 与 v2 两种批次都走产品同一解析器，避免格式分叉和重复计数。
            for record in _points_from_batch(batch):
                at = record["observed_at"]
                if at.astimezone(LOCAL_ZONE).date().isoformat() >= since:
                    result.append(record)
    return result


def deterministic_id(kind: str, payload: dict[str, object]) -> str:
    return (
        "digest-backfill:"
        + kind
        + ":"
        + hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(os.environ.get("JARVIS_HOME", _site_path("/var/lib/jarvis"))),
    )
    parser.add_argument("--since", default="2026-10-14")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    senses_root = args.root / "senses"
    with PlaceRegistry(senses_root / "digest_places.sqlite3") as registry:
        result = DigestBuilder().location(locations(senses_root / "tracks", args.since), registry)
    rows: list[tuple[str, str, dict[str, object], str]] = []
    for stay in result.stays:
        payload = {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in stay.items()}
        rows.append(("place_stay", "digest:location", payload, payload["end"]))
    for trip in result.trips:
        payload = {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in trip.items()}
        rows.append(("trip", "digest:location", payload, payload["end"]))
    by_day: dict[str, list[dict[str, object]]] = {}
    for stay in result.stays:
        by_day.setdefault(stay["start"].astimezone(LOCAL_ZONE).date().isoformat(), []).append(stay)
    health_daily: dict[str, dict[str, object]] = {}
    anomalies: dict[str, list[dict[str, object]]] = {}
    # Reuse the production health aggregation with a disposable cursor.
    health_path = senses_root / "health/health.db"
    if health_path.exists():
        with tempfile.TemporaryDirectory() as temporary:
            with CursorStore(Path(temporary) / "cursor.db") as cursor:
                for event in HealthDigestAdapter(health_path).poll(cursor):
                    rows.append(
                        (
                            event.kind,
                            event.source,
                            dict(event.payload),
                            event.observed_at.isoformat(),
                        )
                    )
                    if event.kind == "health_daily":
                        health_daily[str(event.payload["day"])] = dict(event.payload)
                    elif event.kind == "health_anomaly":
                        anomalies.setdefault(str(event.payload["day"]), []).append(
                            dict(event.payload)
                        )
    mac_events = MacDigestAdapter(senses_root / "digests/mac").read_all()
    all_days = set(by_day) | set(health_daily) | set(anomalies)
    all_days.update(
        event.observed_at.astimezone(LOCAL_ZONE).date().isoformat() for event in mac_events
    )
    for day in sorted(all_days):
        stays = by_day.get(day, [])
        day_trips = [
            trip
            for trip in result.trips
            if trip["start"].astimezone(LOCAL_ZONE).date().isoformat() == day
        ]
        day_mac = [
            event
            for event in mac_events
            if event.observed_at.astimezone(LOCAL_ZONE).date().isoformat() == day
        ]
        text = build_day_digest(
            day, stays, day_trips, health_daily.get(day), anomalies.get(day, []), day_mac
        )
        rows.append(
            (
                "day_digest",
                "digest:day",
                {
                    "day": day,
                    "text": text,
                    "location_stays": len(stays),
                    "trips": len(day_trips),
                    "mac_hours": len(day_mac),
                    "health_anomalies": len(anomalies.get(day, [])),
                },
                day + "T23:55:00+00:00",
            )
        )
    print(
        f"would write {len(rows)} deterministic digest events"
        + ("" if args.apply else " (dry-run)")
    )
    if not args.apply:
        return 0
    mind = MindStore(args.root)
    written = 0
    for kind, source, payload, observed_at in rows:
        identity = deterministic_id(kind, {"at": observed_at, **payload})
        if mind.exists("event", where={"data.daemon_event_id": identity}):
            continue
        mind.ingest(
            "tool_result",
            {
                "daemon_event_id": identity,
                "sense_event": {
                    "source": source,
                    "kind": kind,
                    "observed_at": observed_at,
                    "payload": payload,
                    "summary": "Historical semantic digest",
                    "backfill": True,
                },
            },
            source=source,
        )
        written += 1
    print(f"wrote {written} events")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
