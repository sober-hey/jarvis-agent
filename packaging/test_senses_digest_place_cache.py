"""DigestBuilder.location() / PlaceRegistry 的行为等价与缓存失效测试。

覆盖任务要求：place 注册表进程内缓存 + 空间分桶预筛在 JARVIS_PLACE_CACHE=on
时必须与 JARVIS_PLACE_CACHE=off 的旧实现逐项等价（事件来源的 stays/trips 全等，
含 place_id / 经纬度 / 起止时间），并验证外部写入后缓存必须失效重读。
"""
from __future__ import annotations

import math
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from senses import digest as d  # noqa: E402


def _set_flag(value: str) -> None:
    os.environ["JARVIS_PLACE_CACHE"] = value


class _TempRegistry:
    """在临时目录里开一个 PlaceRegistry，用完清理。"""

    def __init__(self, flag: str):
        self.flag = flag

    def __enter__(self) -> d.PlaceRegistry:
        self._dir = tempfile.TemporaryDirectory()
        _set_flag(self.flag)
        self._path = Path(self._dir.name) / "p.sqlite3"
        self._registry = d.PlaceRegistry(self._path)
        return self._registry.__enter__()

    def __exit__(self, *exc: object) -> None:
        self._registry.__exit__(*exc)
        self._dir.cleanup()


def _synthetic_records() -> list[dict]:
    """合成轨迹：停留点、移动点、跨零点、坐标边界(含反经线)、重复点。"""
    base = datetime(2026, 10, 20, 22, 30, tzinfo=UTC)
    records: list[dict] = []

    def add(offset_s: int, lat: float, lon: float) -> None:
        records.append({"observed_at": base + timedelta(seconds=offset_s), "lat": lat, "lon": lon})

    # 停留簇 1：约 60 个点、30 米内抖动，每 60s 一个
    for k in range(60):
        add(k * 60, 31.2300 + 0.00010 * math.sin(k), 121.4700 + 0.00010 * math.cos(k))
    # 移动段：每步约 200m（>100m），10 个点，间隔 120s
    for k in range(10):
        add(60 * 59 + 120 * (k + 1), 31.2300 + 0.0018 * (k + 1), 121.4700)
    # 跨零点停留簇 2：从 23:40 到次日 00:20（UTC），30 个点、20 米内抖动
    cross_base = datetime(2026, 10, 20, 23, 40, tzinfo=UTC)
    for k in range(30):
        t = cross_base + timedelta(seconds=80 * k)
        records.append({"observed_at": t, "lat": 31.2400 + 0.00008 * math.sin(k), "lon": 121.4800 + 0.00008 * math.cos(k)})
    # 重复点：完全相同的坐标连续出现
    dup_t = datetime(2026, 10, 21, 8, 0, tzinfo=UTC)
    for k in range(15):
        records.append({"observed_at": dup_t + timedelta(seconds=30 * k), "lat": 31.2355, "lon": 121.4755})
    # 坐标边界：赤道原点附近的一个停留簇
    zero_t = datetime(2026, 10, 21, 12, 0, tzinfo=UTC)
    for k in range(12):
        records.append({"observed_at": zero_t + timedelta(seconds=60 * k), "lat": 0.0003 + 0.00002 * k, "lon": 0.0003})
    # 反经线两侧(相距约 11m)的重复簇：检验经度分桶跨 ±180 的环绕
    anti_t = datetime(2026, 10, 21, 18, 0, tzinfo=UTC)
    for k in range(12):
        lon = 179.99995 if k % 2 == 0 else -179.99995
        records.append({"observed_at": anti_t + timedelta(seconds=60 * k), "lat": 0.0, "lon": lon})
    return records


def _polar_resolve_coords() -> list[tuple[float, float]]:
    """极区（lat ±89.7 / ±89.95）经纬抖动坐标，抖动折算成真实的 10–90m 距离。

    经度按 米 / (M_PER_DEG_LAT * cos(lat)) 折算（高纬 1 米经向对应很大经度差），
    纬度按 米 / M_PER_DEG_LAT 折算；这是旧的 89.5 夹紧把经度桶压窄到 <100m 后
    最容易漏匹配的区域。
    """
    coords: list[tuple[float, float]] = []
    # (经向米偏移, 纬向米偏移)：主攻经向桶，纬向只加小抖动
    offsets = (10.0, 30.0, 60.0, 90.0, -30.0, -60.0, 120.0)
    for lat0 in (89.7, -89.7, 89.95, -89.95):
        cos_lat = math.cos(math.radians(abs(lat0)))
        for step in range(6):
            # 相邻基点经向相距约 150m(>100m)，使每个基点范围独立成一个 place
            base_lon = 40.0 + step * (150.0 / (d.M_PER_DEG_LAT * cos_lat))
            for lon_m in offsets:
                for lat_m in (0.0, 15.0, -15.0):
                    coords.append(
                        (
                            round(lat0 + lat_m / d.M_PER_DEG_LAT, 7),
                            round(base_lon + lon_m / (d.M_PER_DEG_LAT * cos_lat), 7),
                        )
                    )
    return coords


def _polar_records() -> list[dict]:
    """极区（lat≈89.95）200+ 点轨迹：多个停留簇，部分相邻簇 <100m、簇间 >15min。"""
    records: list[dict] = []
    t = datetime(2026, 10, 20, 20, 0, tzinfo=UTC)
    lat0 = 89.95
    cos_lat = math.cos(math.radians(lat0))
    # 相邻簇经向间距（米）：65/65/90 三对 <100m（off 会并成一个 place，旧窄桶会拆开）
    plan_m = [0.0, 65.0, 130.0, 220.0, 340.0, 480.0, 640.0, 820.0, 1020.0, 1240.0, 1480.0, 1740.0, 2020.0, 2320.0]
    for offset_m in plan_m:
        base_lon = 30.0 + offset_m / (d.M_PER_DEG_LAT * cos_lat)
        for k in range(16):  # 每簇 16 点、60s 间隔、10–40m 抖动，构成一次停留
            jitter = 10.0 + 3.0 * (k % 11)  # 10–40m
            ang = 2.0 * math.pi * k / 16.0
            records.append(
                {
                    "observed_at": t,
                    "lat": lat0 + jitter * math.sin(ang) / d.M_PER_DEG_LAT,
                    "lon": base_lon + jitter * math.cos(ang) / (d.M_PER_DEG_LAT * cos_lat),
                }
            )
            t += timedelta(seconds=60)
        t += timedelta(seconds=1200)  # 簇间 20min(>15min)，强制拆成不同 stay
    return records


class PlaceCacheEquivalenceTests(unittest.TestCase):
    def test_resolve_sequence_equivalent(self) -> None:
        """对同一串坐标，off 与 on 的 resolve 返回 place_id 序列必须逐项相等。"""
        coords = []
        for k in range(40):
            coords.append((31.2300 + 0.00005 * (k % 5), 121.4700 + 0.00005 * (k % 3)))
        for k in range(20):
            coords.append((31.2400 + 0.0020 * k, 121.4800))  # 逐步 >100m，各自新 place
        coords.append((31.2300, 121.4700))  # 回到起点附近，应复用
        coords.append((0.0, 179.99995))
        coords.append((0.0, -179.99995))  # 反经线另一侧，相距约 11m

        with _TempRegistry("off") as reg_off:
            seq_off = [reg_off.resolve(lat, lon) for lat, lon in coords]
        with _TempRegistry("on") as reg_on:
            seq_on = [reg_on.resolve(lat, lon) for lat, lon in coords]
        self.assertEqual(seq_off, seq_on)

    def test_location_result_equivalent(self) -> None:
        """整份合成轨迹的 stays/trips 必须逐项相等（含 place_id、坐标、时间）。"""
        records = _synthetic_records()
        with _TempRegistry("off") as reg_off:
            res_off = d.DigestBuilder().location(records, reg_off)
        with _TempRegistry("on") as reg_on:
            res_on = d.DigestBuilder().location(records, reg_on)
        self.assertEqual(res_off.stays, res_on.stays)
        self.assertEqual(res_off.trips, res_on.trips)
        # 至少要有停留与移动，避免空集假通过
        self.assertGreater(len(res_off.stays), 0)
        self.assertGreater(len(res_off.trips), 0)

    def test_polar_resolve_sequence_equivalent(self) -> None:
        """极区（lat ±89.7 / ±89.95）100m 内经纬抖动，off/on 的 place_id 序列必须逐项相等。"""
        coords = _polar_resolve_coords()
        with _TempRegistry("off") as reg_off:
            seq_off = [reg_off.resolve(lat, lon) for lat, lon in coords]
        with _TempRegistry("on") as reg_on:
            seq_on = [reg_on.resolve(lat, lon) for lat, lon in coords]
        # 逐项定位首个差异，便于负控时看清是哪条坐标翻面
        for i, (a, b) in enumerate(zip(seq_off, seq_on, strict=True)):
            self.assertEqual(a, b, f"极区 resolve 首个差异 idx={i} coord={coords[i]} off={a} on={b}")
        self.assertEqual(seq_off, seq_on)

    def test_polar_location_result_equivalent(self) -> None:
        """极区 200+ 点轨迹：off/on 的 stays/trips 必须逐项相等，且 stays 非空。"""
        records = _polar_records()
        self.assertGreater(len(records), 200)
        with _TempRegistry("off") as reg_off:
            res_off = d.DigestBuilder().location(records, reg_off)
        with _TempRegistry("on") as reg_on:
            res_on = d.DigestBuilder().location(records, reg_on)
        # 防空集假通过：off 侧必须有真实停留
        self.assertGreater(len(res_off.stays), 0)
        self.assertEqual(res_off.stays, res_on.stays)
        self.assertEqual(res_off.trips, res_on.trips)

    def test_cache_invalidated_by_external_write(self) -> None:
        """place 表被别的连接写入后，缓存必须失效，新 place 立刻可见。"""
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "p.sqlite3"
            # 先落一个已知 place A（外部连接），供缓存预读
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE place (place_id TEXT PRIMARY KEY, lat REAL NOT NULL, lon REAL NOT NULL)")
            conn.execute("INSERT INTO place VALUES (?,?,?)", ("place-A", 31.2300, 121.4700))
            conn.commit()
            conn.close()

            _set_flag("on")
            with d.PlaceRegistry(db) as reg:
                self.assertEqual(reg.resolve(31.2300, 121.4700), "place-A")  # 只读命中，填充缓存
                # 外部连接写入新的 place B 并提交
                conn2 = sqlite3.connect(db)
                conn2.execute("INSERT INTO place VALUES (?,?,?)", ("place-B", 31.2400, 121.4800))
                conn2.commit()
                conn2.close()
                # 若不失效重读，缓存里只有 A，此处会新注册一个 id 而非返回 place-B
                self.assertEqual(reg.resolve(31.2400, 121.4800), "place-B")

    def test_flag_default_is_off(self) -> None:
        old = os.environ.pop("JARVIS_PLACE_CACHE", None)
        try:
            self.assertFalse(d._place_cache_enabled())
        finally:
            if old is not None:
                os.environ["JARVIS_PLACE_CACHE"] = old


if __name__ == "__main__":
    unittest.main()
