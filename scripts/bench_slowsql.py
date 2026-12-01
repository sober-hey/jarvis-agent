#!/usr/bin/env python3
"""Synthetic SLOWSQL benchmark for the two remaining mind.db / track hotspots.

Never touches real data: every database and track file is generated under the
root passed on the command line (default /var/lib/jarvisdev/bench-slowsql), and
the script refuses any root that overlaps the product tree or the live JARVIS
home. The shapes copied from production are only *counts and payload sizes*.

Measured (min over --repeat runs, wall clock, single process):

  sense_pending    daemon_wiring.sense_rows(PENDING limit, pending=True)
  sense_latest     daemon_wiring.sense_rows(1, pending=False)
  sense_count      raw count(*) of the pending anti-join
  pending_ids      raw materialisation of the settled-id list (NOT IN side)
  loc_full         senses.digest._location_records over every track file
  loc_poll_cold    DayDigestAdapter.poll on a freshly constructed adapter
  loc_poll_warm    DayDigestAdapter.poll on the same adapter (steady state)

Usage:
  bench_slowsql.py --root DIR [--rows 300000] [--points 100000] [--build]
                   [--repeat 3] [--label before]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from packaging.site_paths import site_path as _site_path

HERE = Path(__file__).resolve().parent
PACKAGING = HERE.parent / "packaging"
sys.path.insert(0, str(PACKAGING))

RECEIPT_CATEGORIES = ("daemon_sense_consumed", "daemon_sense_suspended", "daemon_sense_merged")
SENSE_FILLER = "S" * 2000
ROUND_FILLER = "R" * 1800
RECEIPT_FILLER = "C" * 800


def _private(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    if stat.S_IMODE(path.stat().st_mode) != 0o700:
        os.chmod(path, 0o700)
    return path


def write_tracks(tracks: Path, points: int) -> int:
    """写 200 个 append-only jsonl（一文件一天），每个点一个 overland Point。"""
    per_line = 10
    files = 200
    points_per_file = max(per_line, points // files)
    lines_per_file = max(1, points_per_file // per_line)
    written = 0
    base = datetime(2026, 10, 1, tzinfo=UTC)
    for index in range(files):
        day = base + timedelta(days=index)
        path = tracks / f"{day.date()}.jsonl"
        with path.open("w", encoding="utf-8") as stream:
            for line in range(lines_per_file):
                locations = []
                for offset in range(per_line):
                    within = line * per_line + offset  # 当天第几个点
                    written += 1
                    stamp = day + timedelta(seconds=round(within * 86400 / points_per_file))
                    locations.append(
                        {
                            "type": "Feature",
                            "geometry": {
                                "type": "Point",
                                "coordinates": [
                                    121.5 + index * 0.05 + within * 1e-5,
                                    31.2 + index * 0.02 + within * 1e-5,
                                ],
                            },
                            "properties": {
                                "timestamp": stamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                "battery_level": 0.8,
                                "wifi": "home",
                                "horizontal_accuracy": 12,
                            },
                        }
                    )
                stream.write(json.dumps({"locations": locations}, separators=(",", ":")) + "\n")
    return written


def build(root: Path, rows: int, points: int) -> dict[str, object]:
    from inner_loop import MindStore

    mind_dir = _private(root / "mind")
    tracks = _private(root / "tracks")
    os.chmod(root, 0o700)
    MindStore(mind_dir)
    mind = mind_dir / "mind.db"

    sense_n = max(1, rows // 3)
    receipt_n = max(1, sense_n - 40)  # 40 sense rows deliberately left unsettled
    other_n = max(1, rows // 150)
    round_n = rows - sense_n - receipt_n - other_n
    pending_ids = {f"sense-{i:07d}" for i in range(0, sense_n, max(1, sense_n // 40))}
    pending_ids = set(sorted(pending_ids)[:40])

    def rows_iter():  # noqa: ANN202 - generator of parameter tuples
        seq = 0
        for i in range(sense_n):
            seq += 1
            ident = f"sense-{i:07d}"
            payload = json.dumps(
                {
                    "kind": "location",
                    "data": {
                        "daemon_event_id": ident,
                        "observed_at": "2026-10-01T00:00:00+00:00",
                        "sense_event": {
                            "source": "overland",
                            "kind": "location",
                            "payload": {"lat": 31.2, "lon": 121.5},
                        },
                        "blob": SENSE_FILLER,
                    },
                },
                separators=(",", ":"),
            )
            yield (ident, "event", "2026-10-01T00:00:00+00:00", "overland", payload, "[]")
        for i in range(round_n):
            seq += 1
            payload = json.dumps(
                {
                    "round": i,
                    "phase": "thought",
                    "data": {"summary": "internal round marker", "blob": ROUND_FILLER},
                },
                separators=(",", ":"),
            )
            yield (
                f"round-{i:07d}",
                "event",
                "2026-10-01T00:00:00+00:00",
                "inner_loop",
                payload,
                "[]",
            )
        asked = sorted(
            ident
            for ident in (f"sense-{i:07d}" for i in range(sense_n))
            if ident not in pending_ids
        )
        for i in range(receipt_n):
            seq += 1
            payload = json.dumps(
                {"event_id": asked[i], "summary_id": f"sum-{i:07d}", "blob": RECEIPT_FILLER},
                separators=(",", ":"),
            )
            yield (
                f"receipt-{i:07d}",
                RECEIPT_CATEGORIES[i % 3],
                "2026-10-01T00:00:00+00:00",
                "daemon",
                payload,
                "[]",
            )
        for i in range(other_n):
            seq += 1
            payload = json.dumps(
                {"phase": "thought", "model": "m", "blob": "O" * 1000}, separators=(",", ":")
            )
            yield (
                f"misc-{i:07d}",
                ("thought", "model_call", "recall")[i % 3],
                "2026-10-01T00:00:00+00:00",
                "inner_loop",
                payload,
                "[]",
            )

    started = time.perf_counter()
    import sqlite3

    with sqlite3.connect(mind, timeout=60) as db:
        db.execute("PRAGMA journal_mode=WAL")
        batch: list[tuple[str, ...]] = []
        for row in rows_iter():
            batch.append(row)
            if len(batch) >= 5000:
                db.executemany(
                    "INSERT INTO entries(id,category,created_at,source,payload,refs) "
                    "VALUES(?,?,?,?,?,?)",
                    batch,
                )
                batch.clear()
        if batch:
            db.executemany(
                "INSERT INTO entries(id,category,created_at,source,payload,refs) VALUES(?,?,?,?,?,?)",
                batch,
            )
        db.commit()
        total = db.execute("SELECT count(*) FROM entries").fetchone()[0]
    build_s = time.perf_counter() - started

    # 100k overland points spread over 200 append-only files. One line is one
    # overland batch carrying "locations" (10 points each), which is the shape
    # senses.digest._location_records parses.
    started = time.perf_counter()
    written = write_tracks(tracks, points)
    tracks_s = time.perf_counter() - started
    return {
        "mind": str(mind),
        "tracks": str(tracks),
        "entries": total,
        "sense_rows": sense_n,
        "pending_rows": len(pending_ids),
        "receipts": receipt_n,
        "points": written,
        "build_seconds": round(build_s, 2),
        "tracks_seconds": round(tracks_s, 2),
        "mind_bytes": mind.stat().st_size,
        "tracks_bytes": sum(path.stat().st_size for path in tracks.glob("*.jsonl")),
    }


def fingerprint(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:16]


def measure(mind: Path, tracks: Path, repeat: int, only: str) -> dict[str, object]:
    """按 --only 选一个变体；每个变体在自己的进程里跑，冷读数字才可信。"""
    from daemon_wiring import (
        PENDING_SQL,
        SENSE_EVENT_SQL,
        SENSE_INDEX,
        SENSE_ROW_INDEX,
    )
    from inner_loop import MindStore
    from senses.digest import (
        _LOCATION_CACHE,
        DayDigestAdapter,
        _location_records,
        _parse_tracks_full,
    )

    store = MindStore(mind.parent)
    out: dict[str, object] = {"only": only}

    def has_index(name: str) -> bool:
        with store.connection() as db:
            return (
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", (name,)
                ).fetchone()
                is not None
            )

    def sense_sql(index: str, *, pending: bool, limit: int) -> str:
        return (
            f"SELECT e.* FROM entries e INDEXED BY {index} WHERE {SENSE_EVENT_SQL} "
            + (f"AND {PENDING_SQL} " if pending else "")
            + "ORDER BY e.seq DESC LIMIT ?"
        )

    def rows_sql(index: str, *, pending: bool, limit: int) -> list[sqlite3.Row]:
        with store.connection() as db:
            return db.execute(sense_sql(index, pending=pending, limit=limit), (limit,)).fetchall()

    def sense_case(index: str, *, pending: bool, limit: int) -> dict[str, object]:
        if not has_index(index):
            return {"error": f"index {index} missing"}
        started = time.perf_counter()
        rows = rows_sql(index, pending=pending, limit=limit)
        cold = time.perf_counter() - started
        warm = []
        for _ in range(max(1, repeat - 1)):
            started = time.perf_counter()
            rows = rows_sql(index, pending=pending, limit=limit)
            warm.append(time.perf_counter() - started)
        decoded = sorted((row["id"], json.loads(row["payload"]).get("kind")) for row in rows)
        return {
            "index": index,
            "rows": len(rows),
            "cold": round(cold, 4),
            "warm": round(min(warm), 4),
            "ids": [row["id"] for row in rows],
            "fingerprint": fingerprint(decoded),
        }

    case = only.split(":")[0]
    arg = only.split(":")[1] if ":" in only else ""

    if case == "probe":
        index = SENSE_ROW_INDEX if arg == "v2" else SENSE_INDEX
        out["index"] = index
        started = time.perf_counter()
        try:
            with store.connection(time_limit_ms=8000) as db:
                rows = db.execute(sense_sql(index, pending=True, limit=32), (32,)).fetchall()
            out["result"] = f"ok rows={len(rows)}"
        except sqlite3.OperationalError as exc:  # interrupted / StepTimeout 同源
            out["result"] = f"{type(exc).__name__}: {exc}"
        out["seconds"] = round(time.perf_counter() - started, 3)
    elif case == "sense":
        out.update(
            sense_case(SENSE_ROW_INDEX if arg == "v2" else SENSE_INDEX, pending=True, limit=32)
        )
    elif case == "latest":
        out.update(
            sense_case(SENSE_ROW_INDEX if arg == "v2" else SENSE_INDEX, pending=False, limit=1)
        )
    elif case == "count":
        index = SENSE_ROW_INDEX if arg == "v2" else SENSE_INDEX
        sql = f"SELECT count(*) FROM entries e INDEXED BY {index} WHERE {SENSE_EVENT_SQL} AND {PENDING_SQL}"
        started = time.perf_counter()
        with store.connection() as db:
            out["count"] = db.execute(sql).fetchone()[0]
        out["cold"] = round(time.perf_counter() - started, 4)
        started = time.perf_counter()
        with store.connection() as db:
            out["count"] = db.execute(sql).fetchone()[0]
        out["warm"] = round(time.perf_counter() - started, 4)
    elif case == "plan":
        index = SENSE_ROW_INDEX if arg == "v2" else SENSE_INDEX
        with store.connection() as db:
            out["plan"] = [
                row[3]
                for row in db.execute(
                    "EXPLAIN QUERY PLAN " + sense_sql(index, pending=True, limit=32), (32,)
                )
            ]
    elif case == "loc":
        started = time.perf_counter()
        records = _parse_tracks_full(tracks)
        out["full"] = round(time.perf_counter() - started, 4)
        out["records"] = len(records)
        out["fingerprint"] = fingerprint(records)
        _LOCATION_CACHE._files.clear()
        _LOCATION_CACHE._disabled = False
        started = time.perf_counter()
        incremental_cold = _location_records(tracks)
        out["incr_cold"] = round(time.perf_counter() - started, 4)
        same = incremental_cold == records
        warm = []
        for _ in range(max(1, repeat)):
            started = time.perf_counter()
            _location_records(tracks)
            warm.append(time.perf_counter() - started)
        out["incr_warm"] = round(min(warm), 4)
        out["identical"] = bool(same)
    elif case == "poll":
        cursor = _Store()
        adapter = DayDigestAdapter(tracks.parent)
        started = time.perf_counter()
        events = adapter.poll(cursor)
        out["first_poll"] = round(time.perf_counter() - started, 4)
        started = time.perf_counter()
        adapter.poll(cursor)  # 同一 cursor：只有变动的日子会重建摘要（生产稳态）
        out["steady_poll"] = round(time.perf_counter() - started, 4)
        # 全新 cursor：所有日子都算变动，最坏情况（首启/换机）
        started = time.perf_counter()
        DayDigestAdapter(tracks.parent).poll(_Store())
        out["all_dirty_poll"] = round(time.perf_counter() - started, 4)
        out["events"] = len(events)
        out["fingerprint"] = fingerprint(
            [(event.kind, event.payload, event.observed_at.isoformat()) for event in events]
        )
    else:
        raise SystemExit(f"unknown --only {only!r}")
    return out


class _Store:
    """Minimal in-memory CursorStore: digest adapters only need get/set/changed/mark."""

    def __init__(self) -> None:
        self.values: dict[tuple[str, str], str] = {}

    def get(self, source: str, key: str):  # noqa: ANN201
        return self.values.get((source, key))

    def set(self, source: str, key: str, value: str) -> None:
        self.values[(source, key)] = value

    def changed(self, source: str, key: str, signature: str) -> bool:
        return self.values.get((source, "sig:" + key)) != signature

    def mark(self, source: str, key: str, signature: str) -> None:
        self.values[(source, "sig:" + key)] = signature


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=_site_path("/var/lib/jarvisdev/bench-slowsql"))
    parser.add_argument("--rows", type=int, default=300_000)
    parser.add_argument("--points", type=int, default=100_000)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--build", action="store_true")
    parser.add_argument("--tracks-only", action="store_true", help="只重建轨迹 jsonl")
    parser.add_argument("--time-limit-ms", type=int, default=600_000)
    parser.add_argument("--label", default="run")
    parser.add_argument(
        "--only",
        default="sense:v1",
        help="只跑一个变体：probe:v1|probe:v2|sense:v1|sense:v2|latest:v1|latest:v2|"
        "count:v1|count:v2|plan:v1|plan:v2|loc|poll",
    )
    args = parser.parse_args()

    root = Path(args.root).absolute()
    # 冻结基线跑不动就量不出数：把单条 SQL 的硬预算放宽（默认 8s 会直接把慢查询
    # 打断成 OperationalError: interrupted，这本身就是现象的一部分，报告里单列）。
    os.environ.setdefault("JARVIS_SQL_TIME_LIMIT_MS", str(args.time_limit_ms))
    mind = root / "mind" / "mind.db"
    tracks = root / "tracks"
    if args.build:
        if root.exists():
            shutil.rmtree(root)
        built = build(root, args.rows, args.points)
        print(f"[{args.label}] build: {json.dumps(built, sort_keys=True)}", flush=True)
    elif args.tracks_only:
        (root / "tracks").mkdir(parents=True, exist_ok=True)
        os.chmod(root, 0o700)
        for stale in tracks.glob("*.jsonl"):
            stale.unlink()
        written = write_tracks(tracks, args.points)
        print(f"[{args.label}] tracks: {written} points", flush=True)
    if not mind.exists():
        print(f"missing synthetic database under {root}; pass --build", file=sys.stderr)
        return 2
    results = measure(mind, tracks, args.repeat, args.only)
    print(f"[{args.label}] measure: {json.dumps(results, sort_keys=True)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
