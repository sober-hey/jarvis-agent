"""生活中枢 · 核心库：路径、SQLite 存储、指标登记表、通用工具。

设计依据（2026-10-14 调研 GitHub 同类系统后定）：
- 原始批次不可变 + SQLite 作为可重建的派生库（garmin-local-mcp / pemr 的做法）
- 指标登记表：中文名 / 单位 / 日聚合方式 / 层级 core|secondary（healthlog 的做法，控制噪声）
- 统计口径：稳健基线（28 天中位数 + MAD）、异常须跨指标互证（healthlog 的 corroboration）
"""

from __future__ import annotations

import math
import os
import sqlite3
from datetime import datetime, timedelta

HUB = os.environ.get("SENSES_ROOT", "/Volumes/扩展硬盘/hermes")
LIFELOG = f"{HUB}/lifelog"
HEALTH = f"{HUB}/health"
TRACKS = f"{HUB}/tracks"
DB = f"{HEALTH}/health.db"
LOGS = os.environ.get("SENSES_LOG_DIR", "/Volumes/扩展硬盘/hermes/.hermes/logs")

# metric -> (中文名, 单位, 日聚合, 层级)
REGISTRY: dict[str, tuple[str, str, str, str]] = {
    "sleep_analysis": ("睡眠", "h", "sleep", "core"),
    "apple_sleeping_wrist_temperature": ("睡眠腕温", "°C", "avg", "core"),
    "resting_heart_rate": ("静息心率", "bpm", "min", "core"),
    "heart_rate_variability": ("HRV", "ms", "avg", "core"),
    "heart_rate": ("心率", "bpm", "hr", "core"),
    "respiratory_rate": ("呼吸频率", "次/分", "avg", "core"),
    "blood_oxygen_saturation": ("血氧", "%", "avg", "core"),
    "step_count": ("步数", "步", "sum", "core"),
    "active_energy": ("活动能量", "kJ", "sum", "core"),
    "apple_exercise_time": ("锻炼时长", "min", "sum", "core"),
    "time_in_daylight": ("日照时长", "min", "sum", "secondary"),
    "physical_effort": ("身体负荷", "kcal/hr·kg", "avg", "secondary"),
    "basal_energy_burned": ("基础代谢", "kJ", "sum", "secondary"),
    "apple_stand_hour": ("站立小时", "h", "count", "secondary"),
    "apple_stand_time": ("站立时间", "min", "sum", "secondary"),
    "walking_running_distance": ("步行距离", "km", "sum", "secondary"),
    "walking_speed": ("步行速度", "km/hr", "avg", "secondary"),
    "walking_step_length": ("步长", "cm", "avg", "secondary"),
    "walking_asymmetry_percentage": ("步态不对称", "%", "avg", "secondary"),
    "walking_double_support_percentage": ("双支撑相", "%", "avg", "secondary"),
    "walking_heart_rate_average": ("步行心率", "bpm", "avg", "secondary"),
    "vo2_max": ("最大摄氧量", "ml/kg·min", "max", "secondary"),
    "environmental_audio_exposure": ("环境噪音", "dBASPL", "avg", "secondary"),
    "headphone_audio_exposure": ("耳机音量", "dBASPL", "avg", "secondary"),
}

SLEEP_NEED_H = 8.0  # 成年人 26–64 参考值起点（可调）
BASELINE_DAYS = 28  # 稳健基线窗口
RECENT_DAYS = 14  # 只在最近这些天报异常（healthlog 做法）


def cn(metric: str) -> str:
    return REGISTRY.get(metric, (metric, "", "avg", "secondary"))[0]


def agg_of(metric: str) -> str:
    return REGISTRY.get(metric, (metric, "", "avg", "secondary"))[2]


def tier_of(metric: str) -> str:
    return REGISTRY.get(metric, (metric, "", "avg", "secondary"))[3]


def db() -> sqlite3.Connection:
    os.makedirs(HEALTH, exist_ok=True)
    con = sqlite3.connect(DB, timeout=30)
    con.execute("PRAGMA journal_mode=WAL")
    return con


SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
  file TEXT PRIMARY KEY, sha TEXT, received_at TEXT, n_metrics INTEGER, n_points INTEGER);
CREATE TABLE IF NOT EXISTS points (
  metric TEXT NOT NULL, ts TEXT NOT NULL, day TEXT NOT NULL,
  qty REAL, vmin REAL, vmax REAL, source TEXT,
  PRIMARY KEY (metric, ts));
CREATE INDEX IF NOT EXISTS points_day ON points(day, metric);
CREATE TABLE IF NOT EXISTS sleep (
  day TEXT PRIMARY KEY, sleep_start TEXT, sleep_end TEXT,
  total REAL, deep REAL, core REAL, rem REAL, awake REAL, in_bed REAL);
CREATE TABLE IF NOT EXISTS daily (
  day TEXT NOT NULL, metric TEXT NOT NULL, val REAL, val_min REAL, val_max REAL, n INTEGER,
  PRIMARY KEY (day, metric));
CREATE TABLE IF NOT EXISTS findings (
  day TEXT NOT NULL, kind TEXT NOT NULL, metric TEXT, severity REAL, note TEXT, computed_at TEXT,
  PRIMARY KEY (day, kind, metric));
CREATE TABLE IF NOT EXISTS events (
  src TEXT NOT NULL, ts TEXT NOT NULL, kind TEXT NOT NULL, val REAL, extra TEXT,
  PRIMARY KEY (src, ts, kind));
"""


def init(con: sqlite3.Connection) -> None:
    con.executescript(SCHEMA)
    con.commit()


# ---------------------------------------------------------------- 小工具
def day_of(ts: str) -> str:
    """'2026-10-08 00:01:57 +0800' -> '2026-10-08'"""
    return ts.strip()[:10]


def median(xs: list[float]) -> float | None:
    xs = sorted(v for v in xs if v is not None and not math.isnan(v))
    if not xs:
        return None
    n = len(xs)
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2


def mad(xs: list[float], med: float | None = None) -> float | None:
    xs = [v for v in xs if v is not None and not math.isnan(v)]
    if len(xs) < 3:
        return None
    med = med if med is not None else median(xs)
    devs = [abs(v - med) for v in xs]
    m = median(devs)
    return None if m is None else m * 1.4826  # 归一化到 σ 尺度


def robust_z(value: float, med: float, mad_sigma: float) -> float | None:
    if mad_sigma is None or mad_sigma <= 0:
        return None
    return (value - med) / mad_sigma


def recent_days(n: int, end: str | None = None) -> list[str]:
    end_d = datetime.strptime(end, "%Y-%m-%d") if end else datetime.now()
    return [(end_d - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(n)]
