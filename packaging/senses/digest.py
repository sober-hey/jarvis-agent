"""Deterministic, local-only semantic digests for personal sensor stores.

This module deliberately reads the audit stores directly.  It never calls a
model and its output contains no raw GPS points, window titles or URLs.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import threading
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, cast

from .base import Adapter, CursorStore, LOCAL_ZONE, Payload, Provenance, SenseEvent, digest, parse_time, source_database

EARTH_METERS = 6_371_000.0
STAY_RADIUS_METERS = 100.0
STAY_SECONDS = 5 * 60
GAP_SECONDS = 15 * 60
# 每度纬度对应的米数（球面，与 haversine_meters 使用的 EARTH_METERS 同源）。
M_PER_DEG_LAT = EARTH_METERS * math.pi / 180.0
# 极区经度桶的纬度上界。只在 |lat| >= 该值时才夹紧，取值满足：
#   1) cos 仍为正；即使到 90°，_lon_cell 里的 max(cos_b, 1e-6) 也兜底不除零；
#   2) 该纬度处 n_cells 已收敛为 1（整圈一个经度桶），任何两点必落同桶，
#      绝不会把桶宽压到 100m 以下。
# 之前用 89.5 会把桶宽在 lat=89.95 处压到约 10m，破坏「桶号相差 ≤1 必覆盖
# 100m 邻居」的保守前提，导致极区 100m 内的点被拆成不同 place。用 89.9999
# 是因为 89.9999° 的 cos≈1.75e-6，经度桶已覆盖整圈（n_cells=1）。
_POLAR_LAT_CAP = 89.9999


def _place_cache_enabled() -> bool:
    """place 注册表优化总开关：JARVIS_PLACE_CACHE=on|off，缺省 off。

    off 时走与旧实现逐字节相同的老路径（每次 resolve 全表 SELECT、每次候选
    比对全量 haversine）；on 时启用进程内 place 缓存 + 空间分桶预筛。
    """
    return os.environ.get("JARVIS_PLACE_CACHE", "off").strip().lower() in ("on", "1", "true", "yes")


def haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """WGS-84 great-circle distance; sufficient for the 100 m decision gate."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi, dlambda = phi2 - phi1, math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * EARTH_METERS * math.asin(math.sqrt(a))


def _place_id(lat: float, lon: float) -> str:
    # 3 decimals is intentionally the externally visible location precision.
    return "place-" + hashlib.sha256(f"{lat:.3f},{lon:.3f}".encode()).hexdigest()[:12]


def _lat_step() -> float:
    return STAY_RADIUS_METERS / M_PER_DEG_LAT


def _lon_cell(lat_bound: float) -> tuple[float, int]:
    """给定纬度绝对值上界，返回经度分桶的 (每桶度数, 绕地球一圈的桶数)。

    桶宽取到在 |lat| <= lat_bound 的所有点上都 >= STAY_RADIUS_METERS 的实地宽度，
    于是「经纬桶号相差不超过 1」一定覆盖所有 100m 内的邻居（保守、不会漏）。
    """
    cos_b = math.cos(math.radians(min(abs(lat_bound), _POLAR_LAT_CAP)))
    lon_step = STAY_RADIUS_METERS / (M_PER_DEG_LAT * max(cos_b, 1e-6))
    n_cells = max(1, int(round(360.0 / lon_step)))
    return lon_step, n_cells



def _mode(distance: float, seconds: float) -> str:
    speed = distance / seconds if seconds else 0.0
    if speed < 2.5:
        return "walking"
    if speed < 7.0:
        return "cycling"
    return "vehicle"


@dataclass
class LocationResult:
    stays: list[dict[str, Any]]
    trips: list[dict[str, Any]]


@dataclass
class HealthResult:
    hourly: list[dict[str, Any]]
    daily: list[dict[str, Any]]
    anomalies: list[dict[str, Any]]


class PlaceRegistry:
    """Small local registry which keeps place IDs stable across digest runs."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.connection: sqlite3.Connection | None = None
        # 进程内缓存（仅当 JARVIS_PLACE_CACHE=on 时使用）。
        self._places: list[tuple[str, float, float]] | None = None
        self._grid: dict[tuple[int, int], list[int]] = {}
        self._lat_step = _lat_step()
        self._lon_step = 0.0
        self._n_cells = 1
        self._lat_bound = 0.0
        self._cell_bound = 0.0
        self._sig: tuple[int, int, int] | None = None

    def __enter__(self) -> PlaceRegistry:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.connection = sqlite3.connect(self.path)
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS place (place_id TEXT PRIMARY KEY, lat REAL NOT NULL, lon REAL NOT NULL)"
        )
        return self

    def __exit__(self, *unused: object) -> None:
        assert self.connection is not None
        self.connection.commit()
        self.connection.close()
        self.connection = None

    def resolve(self, lat: float, lon: float) -> str:
        """Reuse an existing 100m place, or register a deterministic new one."""
        assert self.connection is not None
        if not _place_cache_enabled():
            return self._resolve_uncached(lat, lon)
        return self._resolve_cached(lat, lon)

    def _resolve_uncached(self, lat: float, lon: float) -> str:
        # 旧实现：每次全表重读 + 逐行 haversine。JARVIS_PLACE_CACHE=off 时原样保留。
        assert self.connection is not None
        matches = [
            (str(row[0]), float(row[1]), float(row[2]))
            for row in self.connection.execute("SELECT place_id, lat, lon FROM place")
        ]
        nearby = [item for item in matches if haversine_meters(lat, lon, item[1], item[2]) <= STAY_RADIUS_METERS]
        if nearby:
            return min(nearby, key=lambda item: (haversine_meters(lat, lon, item[1], item[2]), item[0]))[0]
        return self._register(lat, lon)

    def _resolve_cached(self, lat: float, lon: float) -> str:
        self._ensure_cache(lat)
        assert self._places is not None
        lat_step = self._lat_step
        lon_step = self._lon_step
        n_cells = self._n_cells
        cy = math.floor(lat / lat_step)
        cx = math.floor(lon / lon_step) % n_cells
        best: tuple[float, str] | None = None
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                key = (cy + dy, (cx + dx) % n_cells)
                for idx in self._grid.get(key, ()):
                    pid, pla, plo = self._places[idx]
                    dist = haversine_meters(lat, lon, pla, plo)
                    if dist <= STAY_RADIUS_METERS:
                        cand = (dist, pid)
                        if best is None or cand < best:
                            best = cand
        if best is not None:
            return best[1]
        return self._register(lat, lon)

    # --- 缓存 / 空间索引维护 -------------------------------------------------
    def _stat_sig(self) -> tuple[int, int, int] | None:
        try:
            st = os.stat(self.path)
        except OSError:
            return None
        return (st.st_ino, st.st_mtime_ns, st.st_size)

    def _ensure_cache(self, lat: float) -> None:
        # 按 db 文件 inode+mtime+size 失效：文件被别的进程写入后必须重读。
        sig = self._stat_sig()
        if self._places is None or sig != self._sig:
            self._reload()
        if abs(lat) > self._lat_bound:
            self._lat_bound = abs(lat)
            # 经度桶宽按「向上取整到整度」的保守边界计算：同一度数带内的
            # 新点不会触发重建，桶只会更宽（更保守，绝不漏匹配），把逐点
            # 重建的 O(n²) 收进常数次。
            needed = min(float(math.floor(self._lat_bound) + 1), _POLAR_LAT_CAP)
            if needed > self._cell_bound:
                self._cell_bound = needed
                self._rebuild_grid()

    def _reload(self) -> None:
        assert self.connection is not None
        rows = self.connection.execute("SELECT place_id, lat, lon FROM place").fetchall()
        self._places = [(str(r[0]), float(r[1]), float(r[2])) for r in rows]
        bound = 0.0
        for _, pla, _plo in self._places:
            if abs(pla) > bound:
                bound = abs(pla)
        self._lat_bound = bound
        self._cell_bound = min(float(math.floor(bound) + 1), _POLAR_LAT_CAP)
        self._rebuild_grid()
        self._sig = self._stat_sig()

    def _rebuild_grid(self) -> None:
        assert self._places is not None
        self._lat_step = _lat_step()
        self._lon_step, self._n_cells = _lon_cell(self._cell_bound)
        grid: dict[tuple[int, int], list[int]] = {}
        lat_step = self._lat_step
        lon_step = self._lon_step
        n_cells = self._n_cells
        for idx, (_, pla, plo) in enumerate(self._places):
            key = (math.floor(pla / lat_step), math.floor(plo / lon_step) % n_cells)
            grid.setdefault(key, []).append(idx)
        self._grid = grid

    def _register(self, lat: float, lon: float) -> str:
        assert self.connection is not None
        ident = _place_id(lat, lon)
        # Rounded hashes are stable in practice, but retain deterministic suffixes
        # if two distinct coordinates ever share one externally visible hash.
        suffix = 1
        candidate = ident
        while self.connection.execute("SELECT 1 FROM place WHERE place_id=?", (candidate,)).fetchone():
            suffix += 1
            candidate = f"{ident}-{suffix}"
        self.connection.execute("INSERT INTO place(place_id, lat, lon) VALUES(?,?,?)", (candidate, lat, lon))
        if _place_cache_enabled() and self._places is not None:
            # 自己刚插入的 place 立刻进内存索引，后续 resolve 直接可见，无需重读全表。
            idx = len(self._places)
            self._places.append((candidate, lat, lon))
            if abs(lat) > self._lat_bound:
                self._lat_bound = abs(lat)
            needed = min(float(math.floor(self._lat_bound) + 1), _POLAR_LAT_CAP)
            if needed > self._cell_bound:
                self._cell_bound = needed
                self._rebuild_grid()
            else:
                key = (math.floor(lat / self._lat_step), math.floor(lon / self._lon_step) % self._n_cells)
                self._grid.setdefault(key, []).append(idx)
            # 刷新文件签名，避免本次自己写入导致的 mtime/size 变化被误判为外部改动。
            self._sig = self._stat_sig()
        return candidate



class DigestBuilder:
    """Pure calculations, intentionally usable by backfill and unit tests."""

    def location(self, records: Iterable[dict[str, Any]], registry: PlaceRegistry | None = None) -> LocationResult:
        points = sorted(records, key=lambda p: p["observed_at"])
        normalized = [
            {"at": p["observed_at"], "lat": float(p["lat"]), "lon": float(p["lon"])}
            for p in points
        ]
        stays: list[dict[str, Any]] = []
        i = 0
        # Li et al. sliding window: candidate anchor remains p[i]; a point over
        # radius closes the window, while a >15 min gap is never bridged.
        while i < len(normalized):
            j = i + 1
            while j < len(normalized):
                if (normalized[j]["at"] - normalized[j - 1]["at"]).total_seconds() > GAP_SECONDS:
                    break
                if haversine_meters(normalized[i]["lat"], normalized[i]["lon"], normalized[j]["lat"], normalized[j]["lon"]) > STAY_RADIUS_METERS:
                    break
                j += 1
            if j - i >= 2 and (normalized[j - 1]["at"] - normalized[i]["at"]).total_seconds() >= STAY_SECONDS:
                chunk = normalized[i:j]
                lat = sum(p["lat"] for p in chunk) / len(chunk)
                lon = sum(p["lon"] for p in chunk) / len(chunk)
                stays.append({"start": chunk[0]["at"], "end": chunk[-1]["at"], "lat": lat, "lon": lon})
                i = j
            else:
                i += 1
        # Connected components at 100m, min_samples=1.  Component labels are
        # deterministic from the rounded centroid so events remain idempotent.
        components: list[list[int]] = []
        unseen = set(range(len(stays)))
        fast = _place_cache_enabled()
        cell_y: list[int] = []
        cell_x: list[int] = []
        n_cells = 1
        if fast:
            # 预筛：把「100m 内」的判定拆成廉价的整数桶比较，先排除绝大多数
            # 不可能相邻的点对，只对桶相邻的点对调用 haversine。桶宽保证
            # 100m 内的点一定落在相邻桶，所以判定结果与逐对 haversine 完全一致。
            lat_step = _lat_step()
            lat_bound = 0.0
            for s in stays:
                if abs(s["lat"]) > lat_bound:
                    lat_bound = abs(s["lat"])
            lon_step, n_cells = _lon_cell(lat_bound)
            cell_y = [math.floor(s["lat"] / lat_step) for s in stays]
            cell_x = [math.floor(s["lon"] / lon_step) % n_cells for s in stays]
        while unseen:
            todo, component = [unseen.pop()], []
            while todo:
                index = todo.pop(); component.append(index)
                if fast:
                    cy = cell_y[index]
                    cx = cell_x[index]
                    near = []
                    for other in unseen:
                        dy = cell_y[other] - cy
                        if dy < -1 or dy > 1:
                            continue
                        dx = cell_x[other] - cx
                        if dx < 0:
                            dx = -dx
                        if dx > 1 and n_cells - dx > 1:
                            continue
                        if haversine_meters(stays[index]["lat"], stays[index]["lon"], stays[other]["lat"], stays[other]["lon"]) <= STAY_RADIUS_METERS:
                            near.append(other)
                else:
                    near = [other for other in unseen if haversine_meters(stays[index]["lat"], stays[index]["lon"], stays[other]["lat"], stays[other]["lon"]) <= STAY_RADIUS_METERS]
                for other in near:
                    unseen.remove(other); todo.append(other)
            components.append(component)
        home: str | None = None
        night_seconds: dict[str, float] = defaultdict(float)
        for component in components:
            lat = sum(stays[n]["lat"] for n in component) / len(component)
            lon = sum(stays[n]["lon"] for n in component) / len(component)
            ident = registry.resolve(lat, lon) if registry is not None else _place_id(lat, lon)
            for n in component:
                stays[n]["place_id"] = ident
                stays[n]["lat"], stays[n]["lon"] = round(stays[n]["lat"], 3), round(stays[n]["lon"], 3)
                cursor = stays[n]["start"]
                while cursor < stays[n]["end"]:
                    following = min(cursor.replace(hour=22, minute=0, second=0, microsecond=0) + timedelta(days=1), stays[n]["end"])
                    if cursor.hour >= 22 or cursor.hour < 7:
                        night_seconds[ident] += (following - cursor).total_seconds()
                    cursor = min(cursor + timedelta(hours=1), stays[n]["end"])
        if night_seconds:
            home = max(night_seconds, key=night_seconds.get)
        for stay in stays:
            stay["is_home"] = stay["place_id"] == home
            stay["duration_seconds"] = int((stay["end"] - stay["start"]).total_seconds())
            stay["place_name"] = None
        trips: list[dict[str, Any]] = []
        for left, right in zip(stays, stays[1:]):
            if left["place_id"] == right["place_id"]:
                continue
            seconds = (right["start"] - left["end"]).total_seconds()
            if seconds <= 0:
                continue
            distance = haversine_meters(left["lat"], left["lon"], right["lat"], right["lon"])
            trips.append({"start": left["end"], "end": right["start"], "from_place_id": left["place_id"], "to_place_id": right["place_id"], "duration_seconds": int(seconds), "distance_meters": round(distance), "average_speed_mps": round(distance / seconds, 2), "mode": _mode(distance, seconds)})
        return LocationResult(stays, trips)

    def health(self, rows: Iterable[dict[str, Any]]) -> HealthResult:
        daily = list(rows)
        baseline = [float(row["resting_heart_rate"]) for row in daily[-15:-1] if row.get("resting_heart_rate") is not None]
        anomalies: list[dict[str, Any]] = []
        if baseline and daily:
            mean = sum(baseline) / len(baseline)
            variance = sum((item - mean) ** 2 for item in baseline) / len(baseline)
            latest = daily[-1]
            value = latest.get("resting_heart_rate")
            if value is not None and (float(value) > 100 or float(value) < 40 or abs(float(value) - mean) > 2.5 * math.sqrt(variance)):
                anomalies.append({"day": latest["day"], "metrics": ["resting_heart_rate"], "resting_heart_rate": float(value), "baseline_mean": round(mean, 2), "baseline_stddev": round(math.sqrt(variance), 2)})
        return HealthResult([], daily, anomalies)


def _truncate_utf8(text: str, limit: int) -> str:
    """Bound text by encoded bytes without emitting an invalid UTF-8 sequence."""
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    marker = "…"
    available = max(0, limit - len(marker.encode("utf-8")))
    return encoded[:available].decode("utf-8", errors="ignore") + marker


def build_day_digest(
    day: object,
    stays: Iterable[dict[str, Any]],
    trips: Iterable[dict[str, Any]],
    health_daily: dict[str, Any] | None,
    anomalies: Iterable[dict[str, Any]],
    mac_events: Iterable[SenseEvent],
    *,
    ongoing_stay: dict[str, Any] | None = None,
) -> str:
    """Fact-only daily text, appended in the required truncation priority."""
    parts: list[str] = []
    timeline = []
    for stay in stays:
        end = "至今" if stay is ongoing_stay else stay["end"].astimezone(LOCAL_ZONE).strftime("%H:%M")
        timeline.append(f"{stay['start'].astimezone(LOCAL_ZONE).strftime('%H:%M')}-{end} {stay['place_id']}")
    if timeline:
        parts.append("地点时间线：" + "；".join(timeline))
    anomaly_items = [
        f"静息心率{item.get('resting_heart_rate')}（基线{item.get('baseline_mean')}±{item.get('baseline_stddev')}）"
        for item in anomalies
    ]
    if anomaly_items:
        parts.append("健康异常：" + "；".join(anomaly_items))
    if health_daily:
        values = []
        if "steps" in health_daily:
            values.append(f"步数{round(float(health_daily['steps']))}")
        if health_daily.get("resting_heart_rate") is not None:
            values.append(f"静息心率{health_daily['resting_heart_rate']}")
        if health_daily.get("sleep"):
            values.append(f"睡眠{len(health_daily['sleep'])}段")
        if values:
            parts.append("健康汇总：" + "，".join(values))
    trip_items = [
        f"{item['from_place_id']}→{item['to_place_id']} {item['distance_meters']}米/{item['mode']}"
        for item in trips
    ]
    if trip_items:
        parts.append("出行：" + "；".join(trip_items))
    active = afk = voice_seconds = clips = 0
    labels: dict[str, int] = defaultdict(int)
    for event in mac_events:
        payload = event.payload
        active += int(payload.get("active_seconds", 0))
        afk += int(payload.get("afk_seconds", 0))
        voice = payload.get("voice", {})
        if isinstance(voice, dict):
            voice_seconds += int(voice.get("seconds", 0))
            clips += int(voice.get("clips", 0))
        for item in payload.get("categories", []) or payload.get("apps", []):
            if isinstance(item, dict) and isinstance(item.get("seconds"), (int, float)):
                label = item.get("name", item.get("app"))
                if isinstance(label, list) and all(isinstance(value, str) for value in label):
                    label = "/".join(label)
                if isinstance(label, str):
                    labels[label] += int(item["seconds"])
    if active or afk or labels or voice_seconds:
        mac = [f"活跃{round(active / 60)}分", f"离开{round(afk / 60)}分"]
        if labels:
            mac.append("主要：" + "、".join(name for name, _seconds in sorted(labels.items(), key=lambda pair: (-pair[1], pair[0]))[:3]))
        if voice_seconds or clips:
            mac.append(f"录音{clips}段/{round(voice_seconds / 60)}分")
        parts.append("电脑使用：" + "；".join(mac))
    result = ""
    for part in parts:
        separator = "\n" if result else ""
        remaining = 1500 - len(result.encode("utf-8")) - len(separator.encode("utf-8"))
        if remaining <= 0:
            break
        result += separator + _truncate_utf8(part, remaining)
        if len(result.encode("utf-8")) >= 1500:
            break
    return result


class MacDigestAdapter(Adapter):
    """Validate hourly, already-redacted Mac digests; malformed files never emit."""

    source = "digest:mac"

    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.bad_files = 0
        # 每小时一个文件、永不过期：每轮 poll 都重读全部文件会把 15 秒的 poll 预算
        # 吃光（11-22 当天 784 次 StepTimeout 全死在 read_all 里）。按 (mtime,size)
        # 缓存解析结果，稳态只剩 stat，新文件才解析；None 表示已知坏文件。
        self._cache: dict[str, tuple[int, int, "SenseEvent | None"]] = {}

    def read_all(self) -> list[SenseEvent]:
        events: list[SenseEvent] = []
        if not self.path.is_dir():
            self._cache.clear()
            return events
        seen: set[str] = set()
        bad = 0
        for path in sorted(self.path.glob("mac-*.json")):
            key = str(path)
            seen.add(key)
            try:
                info = path.stat()
                stamp = (info.st_mtime_ns, info.st_size)
            except OSError:
                self._cache.pop(key, None)
                bad += 1
                continue
            cached = self._cache.get(key)
            if cached is not None and cached[:2] == stamp:
                if cached[2] is None:
                    bad += 1
                else:
                    events.append(cached[2])
                continue
            try:
                row = json.loads(path.read_text())
                if not isinstance(row, dict) or row.get("schema") != "mac_digest/1":
                    raise ValueError()
                for key_name in (
                    "host", "start", "end", "active_seconds", "afk_seconds", "apps",
                    "categories", "web_domains", "voice", "redaction",
                ):
                    if key_name not in row:
                        raise ValueError()
                if any(len(row[key_name]) > 15 for key_name in ("apps", "categories", "web_domains")):
                    raise ValueError()
                start, end = parse_time(row["start"]), parse_time(row["end"])
                if end <= start:
                    raise ValueError()
                payload = {
                    key_name: row[key_name]
                    for key_name in (
                        "host", "start", "end", "active_seconds", "afk_seconds", "apps",
                        "categories", "web_domains", "voice", "redaction",
                    )
                }
                event = SenseEvent(
                    self.source,
                    "mac_digest",
                    end,
                    datetime.now(UTC),
                    "Mac hourly usage digest.",
                    payload,
                    "medium",
                    Provenance(str(path), path.stem),
                )
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                self._cache[key] = (*stamp, None)
                bad += 1
                continue
            self._cache[key] = (*stamp, event)
            events.append(event)
        for gone in [key for key in self._cache if key not in seen]:
            self._cache.pop(gone, None)
        self.bad_files = bad
        return events

    def poll(self, store: CursorStore, since: datetime | None = None) -> list[SenseEvent]:
        self.begin()
        events: list[SenseEvent] = []
        for event in self.read_all():
            signature = digest([event.observed_at.isoformat(), event.payload])
            self.emit(events, event, store, event.provenance.record_id, signature, since)
        self.last_status.bad_rows = self.bad_files
        return events


class LocationDigestAdapter(Adapter):
    source = "digest:location"
    def poll(self, store: CursorStore, since: datetime | None = None) -> list[SenseEvent]:
        self.begin()
        records: list[dict[str, Any]] = []
        try:
            if not self.path.is_dir(): return self.unavailable()
            for path in sorted(self.path.glob("*.jsonl")):
                for _line, batch in self.lines(path, store):
                    parsed = _points_from_batch(batch)
                    # 坏点计数按「批里给了几个、解析出几个」的差算，两种格式都算。
                    given = batch.get("locations") if isinstance(batch, dict) else None
                    fresh = batch.get("points") if isinstance(batch, dict) else None
                    expected = (len(given) if isinstance(given, list) else 0) + (
                        len(fresh) if isinstance(fresh, list) else 0
                    )
                    self.last_status.bad_rows += max(0, expected - len(parsed))
                    records.extend(parsed)
            with PlaceRegistry(self.path.parent / "digest_places.sqlite3") as registry:
                result = DigestBuilder().location(records, registry)
            events: list[SenseEvent] = []
            # The final stay may still be in progress, so only a subsequently
            # departed stay is a standalone event.  It still appears in day_digest.
            for stay in result.stays[:-1]:
                payload = {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in stay.items()}
                ident = "stay:" + digest([payload["start"], payload["end"], payload["place_id"]])
                event = self.event("place_stay", stay["end"], "Stayed at a known place.", payload, ident, sensitivity="medium")
                self.emit(events, event, store, ident, digest(payload), since)
            for trip in result.trips:
                payload = {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in trip.items()}
                ident = "trip:" + digest([payload["start"], payload["end"], payload["from_place_id"], payload["to_place_id"]])
                event = self.event("trip", trip["end"], "Travelled between two places.", payload, ident, sensitivity="medium")
                self.emit(events, event, store, ident, digest(payload), since)
            return events
        except OSError: return self.unavailable()


class HealthDigestAdapter(Adapter):
    source = "digest:health"
    def poll(self, store: CursorStore, since: datetime | None = None) -> list[SenseEvent]:
        self.begin()
        hourly: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
        daily: dict[str, dict[str, Any]] = defaultdict(dict)
        try:
            with source_database(self.path) as db:
                for row in db.execute("SELECT metric,ts,qty,vmin,vmax FROM points"):
                    try:
                        at, metric, value = parse_time(row["ts"]), str(row["metric"]), float(row["qty"])
                    except (ValueError, TypeError): self.last_status.bad_rows += 1; continue
                    hour, day = at.strftime("%Y-%m-%dT%H:00:00Z"), at.astimezone(LOCAL_ZONE).date().isoformat()
                    if metric == "step_count": hourly[hour]["steps"].append(value)
                    elif metric in {"heart_rate", "resting_heart_rate"}: hourly[hour][metric].append(value)
                    if metric == "step_count": daily[day]["steps"] = daily[day].get("steps", 0.0) + value
                    elif metric == "resting_heart_rate": daily[day]["resting_heart_rate"] = value
                try:
                    for row in db.execute("SELECT day,sleep_start,sleep_end FROM sleep"):
                        daily[str(row["day"])].setdefault("sleep", []).append({"start": parse_time(row["sleep_start"]).isoformat(), "end": parse_time(row["sleep_end"]).isoformat()})
                except sqlite3.Error: pass
            events: list[SenseEvent] = []
            for hour, metrics in hourly.items():
                payload: dict[str, Any] = {"hour": hour}
                for metric, values in metrics.items():
                    if metric == "steps": payload[metric] = round(sum(values))
                    else: payload[metric] = {"mean": round(sum(values) / len(values), 2), "min": min(values), "max": max(values)}
                at = parse_time(hour); ident = "health-hour:" + digest(payload)
                self.emit(events, self.event("health_hourly", at, "Hourly health summary.", payload, ident, sensitivity="high"), store, ident, digest(payload), since)
            daily_rows = [{"day": day, **values} for day, values in sorted(daily.items())]
            health = DigestBuilder().health(daily_rows)
            for payload in health.daily:
                at = parse_time(payload["day"] + "T23:59:59+00:00"); ident = "health-day:" + digest(payload)
                self.emit(events, self.event("health_daily", at, "Daily health summary.", payload, ident, sensitivity="high"), store, ident, digest(payload), since)
            for payload in health.anomalies:
                at = parse_time(payload["day"] + "T23:59:59+00:00"); ident = "health-anomaly:" + digest(payload)
                self.emit(events, self.event("health_anomaly", at, "Resting heart-rate anomaly.", payload, ident, sensitivity="high"), store, ident, digest(payload), since)
            return events
        except (OSError, sqlite3.Error): return self.unavailable()


# 轨迹文件是 append-only 的：overland 按批追加，一行一批（一批可含多个点）。
# 旧实现每次 poll 都把 *.jsonl 全量 read_text() 再逐行 json.loads，历史攒到
# 十万点、上百个文件时单次解析几十 MB，撞上 JARVIS_SQL_TIME_LIMIT_MS 就是
# OperationalError: interrupted / StepTimeout。改成按文件记住
# (inode, size, mtime, 字节偏移) 的增量解析：没动过的文件零解析，变长的文件
# 只解析新增字节，单次读取切 4 MiB 一批；文件末尾不完整的半行留到下次再拼。
LOCATION_READ_CHUNK_BYTES = 4 * 1024 * 1024
LOCATION_CACHE_RECORD_LIMIT = 1_000_000
# 有些文件系统（ext3/overlay 上的 jiffies 时钟）mtime 粒度是毫秒级，同一毫秒内
# 等长改写会看不出变化；等长改写又是唯一无法用 size 发现的情况。所以对「size 没
# 变」的文件额外比对文件尾 256 字节（一次 seek+read，200 个文件也就几十 KB），
# 尾部一变就整份重读，绝不把旧内容当成新内容用。
LOCATION_TAIL_BYTES = 256


def _points_from_batch(batch: object) -> list[dict[str, Any]]:
    """一个轨迹批次 -> 轨迹点 [{observed_at, lat, lon}]。

    2026-11-23 起手机不再发 Overland 协议，改成 JARVIS v2
    （`{"schema":1,"device":…,"points":[{"t","lat","lon","acc",…}]}`，见
    scripts/senses_hub/track_receiver.py）；同一批里两种格式都解析，于是新旧
    客户端、补传的历史文件混在一起也不会读成空。坏点只丢这一个点，不丢整批。
    """
    records: list[dict[str, Any]] = []
    if not isinstance(batch, dict):
        return records
    locations = batch.get("locations")
    for raw in locations if isinstance(locations, list) else []:
        try:
            props, geometry = raw["properties"], raw["geometry"]
            coordinates = geometry["coordinates"]
            records.append(
                {
                    "observed_at": parse_time(props["timestamp"]),
                    "lat": float(coordinates[1]),
                    "lon": float(coordinates[0]),
                }
            )
        except (KeyError, TypeError, ValueError, IndexError):
            continue
    points = batch.get("points")
    for raw in points if isinstance(points, list) else []:
        try:
            records.append(
                {
                    "observed_at": parse_time(raw["t"]),
                    "lat": float(raw["lat"]),
                    "lon": float(raw["lon"]),
                }
            )
        except (KeyError, TypeError, ValueError, IndexError):
            continue
    return records


def _records_from_batch(text: str) -> list[dict[str, Any]]:
    """把一行轨迹批次解析成轨迹点。

    与旧实现同义：一行坏掉只丢这一行；合法 JSON 但不是对象（不是批次）也按
    坏行处理，避免一行脏数据把整个 poll 打断。
    """
    try:
        batch = json.loads(text)
    except json.JSONDecodeError:
        return []
    return _points_from_batch(batch)


def _parse_tracks_full(tracks: Path) -> list[dict[str, Any]]:
    """全量口径（旧实现原样保留：无效缓存时的降级路径 + 测试对照物）。"""
    records: list[dict[str, Any]] = []
    for path in sorted(tracks.glob("*.jsonl")):
        for text in path.read_text(errors="replace").splitlines():
            records.extend(_records_from_batch(text))
    return records


class _TrackState:
    """单个轨迹文件的解析游标。"""

    __slots__ = ("inode", "size", "mtime_ns", "offset", "records", "carry", "tail")

    def __init__(self, inode: int, size: int, mtime_ns: int, offset: int, records: list[dict[str, Any]], carry: bytes, tail: bytes = b"") -> None:
        self.inode = inode
        self.size = size
        self.mtime_ns = mtime_ns
        self.offset = offset
        self.records = records
        self.carry = carry
        self.tail = tail


class LocationCache:
    """按目录缓存轨迹点的增量解析结果（进程内，线程安全）。"""

    def __init__(self) -> None:
        self._files: dict[tuple[str, str], _TrackState] = {}
        self._disabled = False
        self._lock = threading.Lock()

    def records(self, tracks: Path) -> list[dict[str, Any]]:
        root = str(tracks.resolve())
        with self._lock:
            if self._disabled:
                return _parse_tracks_full(tracks)
            merged: list[dict[str, Any]] = []
            alive: set[tuple[str, str]] = set()
            for path in sorted(tracks.glob("*.jsonl")):
                key = (root, path.name)
                try:
                    info = path.stat()
                except OSError:
                    continue
                alive.add(key)
                state = self._files.get(key)
                try:
                    if (
                        state is not None
                        and state.inode == info.st_ino
                        and state.size == info.st_size
                        and state.mtime_ns == info.st_mtime_ns
                    ):
                        try:
                            tail = self._tail_of(path, info.st_size)
                        except OSError:
                            tail = None
                        if tail is not None and tail == state.tail:
                            pass  # 没动过：零 IO、零 json.loads
                        else:  # 等长改写（mtime 粒度看不出）：整份重读
                            state = self._consume(_TrackState(info.st_ino, 0, 0, 0, [], b""), path, info, flush_tail=True)
                    elif state is not None and state.inode == info.st_ino and info.st_size > state.size:
                        state = self._consume(state, path, info, flush_tail=False)
                    else:  # 新文件，或换过 inode / 变短：整份重读
                        state = self._consume(_TrackState(info.st_ino, 0, 0, 0, [], b""), path, info, flush_tail=True)
                except OSError:
                    state = None
                if state is None:
                    continue
                self._files[key] = state
                merged.extend(state.records)
            for stale in [k for k in self._files if k[0] == root and k not in alive]:
                del self._files[stale]
            if len(merged) > LOCATION_CACHE_RECORD_LIMIT:
                # 历史长到不值得常驻内存：退回全量口径（输出一样，只是慢一次），
                # 避免缓存把守护进程内存吃穿。
                self._disabled = True
                self._files = {k: v for k, v in self._files.items() if k[0] != root}
                return _parse_tracks_full(tracks)
            return merged

    @staticmethod
    def _consume(state: _TrackState, path: Path, info: Any, flush_tail: bool) -> _TrackState:
        records = list(state.records)
        carry = state.carry
        offset = state.offset
        with path.open("rb") as handle:
            handle.seek(offset)
            while offset < info.st_size:
                chunk = handle.read(min(LOCATION_READ_CHUNK_BYTES, info.st_size - offset))
                if not chunk:
                    break
                offset += len(chunk)
                parts = (carry + chunk).split(b"\n")
                carry = parts.pop()
                for raw in parts:
                    records.extend(_records_from_batch(raw.decode("utf-8", errors="replace")))
        if flush_tail and carry:
            # 全量重载时文件末尾可能没有换行：按旧口径把最后一行也算进来。
            parsed = _records_from_batch(carry.decode("utf-8", errors="replace"))
            if parsed:
                records.extend(parsed)
                carry = b""
            else:
                # 解析不出的尾部残片很可能正写到一半：把读数退回到残片起点、丢掉
                # carry，下次连同新增字节一起重新解析。否则这一段会被永久跳过，
                # 而旧全量口径在文件补全后是能读到它的——那就是静默丢点。
                offset -= len(carry)
                carry = b""
        with path.open("rb") as handle:
            handle.seek(max(0, info.st_size - LOCATION_TAIL_BYTES))
            tail = handle.read(info.st_size - max(0, info.st_size - LOCATION_TAIL_BYTES))
        return _TrackState(info.st_ino, info.st_size, info.st_mtime_ns, offset, records, carry, tail)

    @staticmethod
    def _tail_of(path: Path, size: int) -> bytes:
        """文件尾 LOCATION_TAIL_BYTES 字节，用来识别 mtime 粒度看不出的等长改写。"""
        start = max(0, size - LOCATION_TAIL_BYTES)
        with path.open("rb") as handle:
            handle.seek(start)
            return handle.read(size - start)


_LOCATION_CACHE = LocationCache()


def _location_records(tracks: Path) -> list[dict[str, Any]]:
    """轨迹点记录（按文件名、再按行序）。增量解析，只读上次之后新增的字节。"""
    return _LOCATION_CACHE.records(tracks)


def _health_daily_rows(path: Path) -> list[dict[str, Any]]:
    daily: dict[str, dict[str, Any]] = defaultdict(dict)
    with source_database(path) as db:
        for row in db.execute("SELECT metric,ts,qty FROM points"):
            at, metric, value = parse_time(row["ts"]), str(row["metric"]), float(row["qty"])
            day = at.astimezone(LOCAL_ZONE).date().isoformat()
            if metric == "step_count":
                daily[day]["steps"] = daily[day].get("steps", 0.0) + value
            elif metric == "resting_heart_rate":
                daily[day]["resting_heart_rate"] = value
        try:
            for row in db.execute("SELECT day,sleep_start,sleep_end FROM sleep"):
                daily[str(row["day"])].setdefault("sleep", []).append({"start": parse_time(row["sleep_start"]).isoformat(), "end": parse_time(row["sleep_end"]).isoformat()})
        except sqlite3.Error:
            pass
    return [{"day": day, **values} for day, values in sorted(daily.items())]


REPORT_DIRNAME = "digests/reports"
REPORT_STATE_DIRNAME = "digests/reports/.state"
# A day is only finalized once its raw inputs have been quiet for this long.
# Trajectory backfill keeps rewriting stay boundaries for ~8h after midnight;
# finalizing at 23:55 and then "revising" every 30 minutes is a revision storm,
# not convergence. Silence is counted from the last observed input change
# (seeded at the end of the day when a day is first seen, so an already-finished
# day is finalizable immediately), which makes a night of trickle produce one
# record and folds a late point in only after it settles.
REPORT_SETTLE_SECONDS = 6 * 3600.0
# Backstop: even with the settle gate, one day may not be re-cut without bound.
# Revisions beyond this are held and marked "backfill_pending".
REPORT_MAX_REVISIONS = 2
# Once the revision cap is reached, only this much additional silence justifies
# one closing record.
REPORT_FINAL_SETTLE_SECONDS = 24 * 3600.0


def _report_clock() -> float:
    return time.time()


def day_report_path(root: Path, day: str) -> Path:
    return root / REPORT_DIRNAME / f"{day}.json"


def read_day_report(root: Path, day: str) -> dict[str, Any] | None:
    """Read one finalized daily report by date; None when it is not final yet.

    This is the read side the thinking loop uses instead of receiving every
    day's text as a perception: the index event lists the dates, and this
    returns that day's text, revision and content hash.
    """
    return DayReportStore(root).load(day)


class DayInputTracker:
    """Persisted "has this day's raw input stopped changing?" ledger.

    One small JSON per day under ``digests/reports/.state``, deliberately
    separate from the report: deciding "is this settled?" must never rewrite
    the finalized text or bump its revision. Writes happen only when the
    fingerprint changes, so a quiet day costs no I/O at all.
    """

    def __init__(self, root: Path) -> None:
        self.root = root

    def path(self, day: str) -> Path:
        return self.root / REPORT_STATE_DIRNAME / f"{day}.json"

    def load(self, day: str) -> dict[str, Any] | None:
        try:
            raw: object = json.loads(self.path(day).read_text("utf-8"))
        except (OSError, ValueError):
            return None
        return cast("dict[str, Any]", raw) if isinstance(raw, dict) else None

    def _write(self, day: str, body: dict[str, Any]) -> None:
        path = self.path(day)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(body, ensure_ascii=False, sort_keys=True))
        os.replace(tmp, path)

    def observe(
        self, day: str, input_sha256: str, *, now: float, day_end_epoch: float
    ) -> dict[str, Any]:
        """Record this poll's fingerprint and return the settle verdict.

        First sight of a day seeds ``changed_at`` at min(now, day_end): a day
        that ended hours ago is already settled (its backfill can finalize at
        once), while today's data keeps moving until midnight and counts as
        settled only REPORT_SETTLE_SECONDS after the last real change.
        """
        state = self.load(day)
        if state is None:
            # First sight: a day that already ended is settled at once; today's
            # day only counts as settled after real silence past its end.
            state = {
                "day": day,
                "sha": input_sha256,
                "changed_at_epoch": min(float(now), float(day_end_epoch)),
            }
            self._write(day, state)
        elif state.get("sha") != input_sha256:
            # A real change restarts the clock at the observation time, not at
            # the (past) end of the day: that is what prevents a backfilled
            # day from being re-cut on every poll.
            state = {"day": day, "sha": input_sha256, "changed_at_epoch": float(now)}
            self._write(day, state)
        changed_at = float(state.get("changed_at_epoch") or 0.0)
        silent = max(0.0, now - changed_at)
        return {
            "changed_at_epoch": changed_at,
            "silent_seconds": silent,
            "settled": silent >= REPORT_SETTLE_SECONDS,
            "final_settled": silent >= REPORT_FINAL_SETTLE_SECONDS,
        }


class DayReportStore:
    """One immutable record per (day, revision), written atomically at 0600.

    ``input_sha256`` fingerprints the raw inputs the text was derived from,
    so "did the underlying data really change?" is answerable without
    comparing prose. ``content_sha256`` fingerprints the finalized text, which
    is what an auditor or the thinking loop cites. ``index_ident`` records the
    identity of the index event that last carried this report: finalize writes
    the file before the event is emitted, so without that marker a crash in
    between would leave a final report that can never be indexed (the next poll
    sees an unchanged fingerprint and skips it).
    """

    def __init__(self, root: Path, *, clock: Any = _report_clock) -> None:
        self.root = root
        self.clock = clock

    def path(self, day: str) -> Path:
        return day_report_path(self.root, day)

    def load(self, day: str) -> dict[str, Any] | None:
        try:
            raw = self.path(day).read_text("utf-8")
        except (OSError, ValueError):
            return None
        try:
            value: object = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(value, dict):
            return None
        return cast("dict[str, Any]", value)

    def _write(self, day: str, body: dict[str, Any]) -> None:
        path = self.path(day)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(body, ensure_ascii=False, sort_keys=True))
        os.replace(tmp, path)

    def index(self) -> list[dict[str, Any]]:
        """Available reports, oldest first; metadata only, never the text."""
        directory = self.root / REPORT_DIRNAME
        try:
            paths = sorted(directory.glob("*.json"))
        except OSError:
            return []
        out: list[dict[str, Any]] = []
        for path in paths:
            try:
                raw: object = json.loads(path.read_text("utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(raw, dict) or "day" not in raw:
                continue
            value = cast("dict[str, Any]", raw)
            out.append(
                {
                    "day": value["day"],
                    "revision": value.get("revision", 1),
                    "content_sha256": value.get("content_sha256"),
                    "revised": bool(value.get("revised")),
                }
            )
        return out

    def unindexed(self) -> list[dict[str, Any]]:
        """Reports written before their index event, with no carrying ident.

        Only reports that never got a marker are returned. A report whose
        marker names an older index event is already covered: every index
        event lists every report, so the newer event included it too.
        """
        out: list[dict[str, Any]] = []
        for entry in self.index():
            body = self.load(str(entry["day"]))
            if body is not None and not body.get("index_ident"):
                out.append(body)
        return out

    def mark_indexed(self, days: list[str], ident: str) -> int:
        """Record that the index event ``ident`` carried these reports.

        Called only after emit() returned, which is itself after the cursor
        store persisted the signature. A crash between emit() and this write is
        harmless: the next scan recomputes the same ident and emit() dedupes by
        signature, so no duplicate event is produced.
        """
        marked = 0
        for day in days:
            body = self.load(day)
            if body is None or str(body.get("index_ident") or "") == ident:
                continue
            body["index_ident"] = ident
            self._write(day, body)
            marked += 1
        return marked

    def finalize(
        self,
        day: str,
        *,
        text: str,
        payload: dict[str, Any],
        input_sha256: str,
        changed_at_epoch: float,
        final_settled: bool = False,
    ) -> tuple[dict[str, Any], bool]:
        """Return (report, changed). ``changed`` is True only for a new record.

        Unchanged input => no write, no emission. Changed input before the
        settle gate => no write yet (late points are folded in together once
        the night stops moving). A day may be revised at most
        REPORT_MAX_REVISIONS times; past the cap the report is marked
        ``backfill_pending`` and only one closing record is written once the
        inputs have been quiet for REPORT_FINAL_SETTLE_SECONDS.
        """
        existing = self.load(day)
        now = float(self.clock())
        if existing is not None:
            if str(existing.get("input_sha256")) == input_sha256:
                return existing, False
            if now - float(changed_at_epoch) < REPORT_SETTLE_SECONDS:
                return existing, False
            if existing.get("final"):
                # A final record is the day's one closing statement: a later
                # backfill is noted (so it is not silently lost), but it never
                # mints another revision or index event. Without this guard the
                # revision counter kept climbing one step per quiet 24h window
                # forever -- the cap was only a rate limit, not a limit.
                if not existing.get("backfill_pending"):
                    marked = dict(existing)
                    marked["backfill_pending"] = True
                    marked["pending_input_sha256"] = input_sha256
                    self._write(day, marked)
                    return marked, False
                return existing, False
            revision = int(existing.get("revision") or 1)
            if revision > REPORT_MAX_REVISIONS and not final_settled:
                if not existing.get("backfill_pending"):
                    marked = dict(existing)
                    marked["backfill_pending"] = True
                    marked["pending_input_sha256"] = input_sha256
                    self._write(day, marked)
                    return marked, False
                return existing, False
            revision += 1
            revised = True
            final = revision > REPORT_MAX_REVISIONS + 1
        else:
            revision, revised, final = 1, False, False
        body = {
            "day": day,
            "revision": revision,
            "revised": revised,
            "final": final,
            "input_sha256": input_sha256,
            "content_sha256": digest(text),
            "finalized_at": datetime.fromtimestamp(now, UTC).isoformat(),
            "finalized_at_epoch": now,
            "text": text,
            "payload": payload,
        }
        self._write(day, body)
        return body, True


class DayDigestAdapter(Adapter):
    """Build one daily fact summary after the three source-specific adapters.

    历史问题（2026-10-30 只读核查）：这里每轮都按当前原始数据重算每个已结束日
    的摘要，再用 ``digest(day, text)`` 当身份。轨迹点补传会不断改变停留点边界，
    于是同一个 10-28 在一夜里被重新"发现" 95 次（10-29 是 101 次），每次都作为
    新感知进入队列，思考反复读同一天的内容却永远等不到"同一个输入"。

    现在一天结束后只定稿一次，内容写入 ``digests/reports/<day>.json``（含内容
    哈希、输入指纹、修订号）。只有底层输入指纹真的变了（补传/补算）且过了冷却
    窗口才产出修订版，并标明 revised。思考队列里不再出现逐日内容，只保留一条
    "有哪些日期的报告可查" 的索引事件；需要内容时按日期读报告。
    """

    source = "digest:day"
    # A crash-recovery scan for "finalized but never indexed" reports is the
    # only reason to read the report directory when nothing changed, so it is
    # rate-limited instead of running on every 15s poll.
    INDEX_RECOVERY_INTERVAL_SECONDS = 300.0

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.root = root
        self.reports = DayReportStore(root)
        self.inputs = DayInputTracker(root)
        self._last_index_scan: float | None = None

    def _index_scan_due(self, now: float) -> bool:
        last = self._last_index_scan
        if last is not None and now - last < self.INDEX_RECOVERY_INTERVAL_SECONDS:
            return False
        self._last_index_scan = now
        return True

    def poll(self, store: CursorStore, since: datetime | None = None) -> list[SenseEvent]:
        self.begin()
        try:
            tracks = self.root / "tracks"
            if not tracks.is_dir():
                return self.unavailable()
            with PlaceRegistry(self.root / "digest_places.sqlite3") as registry:
                location = DigestBuilder().location(_location_records(tracks), registry)
            try:
                health = DigestBuilder().health(_health_daily_rows(self.root / "health/health.db"))
            except (OSError, sqlite3.Error, ValueError, TypeError):
                health = HealthResult([], [], [])
            mac = MacDigestAdapter(self.root / "digests/mac").read_all()
            # The report clock, not wall time: tests and replays must be able to
            # drive the day boundary and the settle window together.
            now_epoch = float(self.reports.clock())
            now = datetime.fromtimestamp(now_epoch, LOCAL_ZONE)
            today = now.date()
            days = {stay["start"].astimezone(LOCAL_ZONE).date() for stay in location.stays}
            days.update(datetime.fromisoformat(str(row["day"])).date() for row in health.daily)
            days.update(event.observed_at.astimezone(LOCAL_ZONE).date() for event in mac)
            events: list[SenseEvent] = []
            finalized: list[dict[str, Any]] = []
            for day in sorted(days):
                if day > today or (
                    day == today and now.time() < datetime.strptime("23:55", "%H:%M").time()
                ):
                    continue
                stays = [stay for stay in location.stays if stay["start"].astimezone(LOCAL_ZONE).date() == day]
                day_trips = [trip for trip in location.trips if trip["start"].astimezone(LOCAL_ZONE).date() == day]
                health_daily = next((row for row in health.daily if row["day"] == day.isoformat()), None)
                anomalies = [row for row in health.anomalies if row["day"] == day.isoformat()]
                mac_events = [event for event in mac if event.observed_at.astimezone(LOCAL_ZONE).date() == day]
                ongoing = location.stays[-1] if location.stays and location.stays[-1]["end"].astimezone(LOCAL_ZONE).date() == day and day == today else None
                text = build_day_digest(day, stays, day_trips, health_daily, anomalies, mac_events, ongoing_stay=ongoing)
                payload = {"day": day.isoformat(), "text": text, "location_stays": len(stays), "trips": len(day_trips), "mac_hours": len(mac_events), "health_anomalies": len(anomalies)}
                # Everything the text is derived from, canonicalised: a late
                # track point or a new mac file changes this fingerprint, and
                # that is the only thing that can produce a revision.
                inputs = {
                    "stays": stays,
                    "trips": day_trips,
                    "health": health_daily,
                    "anomalies": anomalies,
                    "mac": [
                        {
                            "start": event.payload.get("start"),
                            "end": event.payload.get("end"),
                            "active": event.payload.get("active_seconds"),
                        }
                        for event in mac_events
                    ],
                }
                input_sha = digest(json.dumps(inputs, sort_keys=True, default=str))
                # Backfill keeps rewriting stay boundaries for hours after
                # midnight. Writing a record on every observed change is a
                # revision storm (16+ index events a night); the report is only
                # cut once the inputs have been quiet for REPORT_SETTLE_SECONDS,
                # and a revision is capped afterwards.
                settle = self.inputs.observe(
                    day.isoformat(),
                    input_sha,
                    now=now_epoch,
                    day_end_epoch=datetime.combine(
                        day + timedelta(days=1), datetime.min.time(), LOCAL_ZONE
                    ).timestamp(),
                )
                if not settle["settled"]:
                    continue
                report, changed = self.reports.finalize(
                    day.isoformat(),
                    text=text,
                    payload=payload,
                    input_sha256=input_sha,
                    changed_at_epoch=float(settle["changed_at_epoch"]),
                    final_settled=bool(settle["final_settled"]),
                )
                if changed:
                    finalized.append(report)
            # Emit when a record changed, and (rate-limited) when a report was
            # written before its index event and the process died in between:
            # its input fingerprint is unchanged, so finalize() can never
            # notice it, and without this scan the day would never be indexed.
            pending_index = list(finalized)
            if not pending_index and self._index_scan_due(now_epoch):
                pending_index = self.reports.unindexed()
            if pending_index:
                # ONE index event for the whole batch. The thinking loop learns
                # which dates are readable and at which revision; the daily
                # content itself never enters the perception queue again.
                entries = self.reports.index()
                index_payload: Payload = {
                    "count": len(entries),
                    # Flat scalars only (Payload contract). The model gets the
                    # dates it can ask for and the hashes of what changed; the
                    # daily text stays on disk.
                    "days": ",".join(str(entry["day"]) for entry in entries[-60:]),
                    "new": ",".join(
                        f"{report['day']}@r{int(report['revision'])}"
                        f"#{str(report['content_sha256'])[:12]}"
                        for report in pending_index
                    ),
                    "report_dir": REPORT_DIRNAME,
                }
                newest = max(float(report["finalized_at_epoch"]) for report in pending_index)
                ident = "index:" + digest(json.dumps(entries, sort_keys=True))
                event = self.event(
                    "day_report_index",
                    datetime.fromtimestamp(newest, UTC),
                    "Daily digests finalized; full text stored per day.",
                    index_payload,
                    ident,
                    sensitivity="low",
                )
                self.emit(events, event, store, ident, digest(index_payload), since)
                # Only after emit(): a crash before this write re-emits the
                # same ident next scan and the cursor store dedupes it.
                self.reports.mark_indexed(
                    [str(report["day"]) for report in pending_index], ident
                )
            return events
        except OSError:
            return self.unavailable()
