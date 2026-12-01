#!/usr/bin/env python3
"""生活中枢 · 入库：health/raw 下的 HAE 批次 → SQLite（幂等），入库后把原始批次 gzip 存档。

用法: hub_ingest.py [--days N]    # --days: 只重建最近 N 天的日聚合（默认 30）
"""

from __future__ import annotations

import glob
import gzip
import hashlib
import json
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hub_heart_events  # noqa: E402
import hub_lib as hub  # noqa: E402

AGG_SQL = {
    "sum": "SUM(qty)",
    "avg": "AVG(qty)",
    "min": "MIN(qty)",
    "max": "MAX(qty)",
    "count": "COUNT(DISTINCT substr(ts, 1, 13))",  # 站立小时：按小时去重计数
}


def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def ingest_file(con, path: str, raw: bytes) -> tuple[int, int, int]:
    obj = json.loads(raw)
    if not isinstance(obj, dict):
        raise ValueError("HAE export must be an object")
    data = obj["data"] if "data" in obj else obj
    if not isinstance(data, dict):
        raise ValueError("HAE data must be an object")
    metrics = data.get("metrics") or []
    n_pts = 0
    n_evt = 0
    for m in metrics:
        name = m.get("name")
        pts = m.get("data") or []
        if name == "sleep_analysis":
            for p in pts:
                day = (p.get("date") or "")[:10]
                if not day:
                    continue
                con.execute(
                    "INSERT OR REPLACE INTO sleep(day,sleep_start,sleep_end,total,deep,core,rem,awake,in_bed)"
                    " VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        day,
                        p.get("sleepStart"),
                        p.get("sleepEnd"),
                        p.get("totalSleep"),
                        p.get("deep"),
                        p.get("core"),
                        p.get("rem"),
                        p.get("awake"),
                        p.get("inBed"),
                    ),
                )
                n_pts += 1
            continue
        for p in pts:
            ts = p.get("date")
            if not ts:
                continue
            qty = p.get("qty")
            if qty is None and ("Avg" in p or "Min" in p or "Max" in p):
                qty = p.get("Avg")
            con.execute(
                "INSERT OR REPLACE INTO points(metric,ts,day,qty,vmin,vmax,source) VALUES(?,?,?,?,?,?,?)",
                (name, ts, hub.day_of(ts), qty, p.get("Min"), p.get("Max"), p.get("source")),
            )
            n_pts += 1
    # 事件类导出（心率通知 / 情绪 / 症状 …）：进 events 表，原文另存 extra
    for key in ("notifications", "stateOfMind", "symptoms"):
        items = data.get(key)
        if not isinstance(items, list):
            continue
        for it in items:
            if not isinstance(it, dict):
                continue
            ts = it.get("date") or it.get("startDate") or it.get("timestamp") or ""
            kind = it.get("type") or it.get("kind") or it.get("name") or key
            val = it.get("value") or it.get("qty") or it.get("valence") or it.get("bpm")
            try:
                val = float(val) if val is not None else None
            except (TypeError, ValueError):
                val = None
            try:
                con.execute(
                    "INSERT OR REPLACE INTO events(src,ts,kind,val,extra) VALUES(?,?,?,?,?)",
                    (key, str(ts), str(kind), val, json.dumps(it, ensure_ascii=False)[:800]),
                )
                n_evt += 1
            except Exception:  # noqa: BLE001
                continue
    hub_heart_events.ingest(con, data, raw)
    return len(metrics), n_pts, n_evt


def rebuild_daily(con, days: int = 30) -> None:
    # Rebuild ONLY the metrics this function is responsible for: the REGISTRY
    # names plus sleep_analysis. Earlier this deleted every daily row in the
    # window, which silently wiped the rows the watch health-upload projection
    # maintains for HealthKit metrics that the hub has no name for.
    since = hub.recent_days(days)[-1]
    owned = sorted(set(hub.REGISTRY) | {"sleep_analysis"})
    con.execute(
        "DELETE FROM daily WHERE day >= ? AND metric IN ({})".format(",".join("?" * len(owned))),
        (since, *owned),
    )
    for metric in hub.REGISTRY:
        agg = AGG_SQL.get(hub.agg_of(metric))
        if not agg:
            continue
        con.execute(
            f"INSERT OR REPLACE INTO daily(day,metric,val,val_min,val_max,n) "
            f"SELECT day, ?, {agg}, MIN(qty), MAX(qty), COUNT(*) FROM points "
            f"WHERE metric=? AND day >= ? GROUP BY day",
            (metric, metric, since),
        )
    # 睡眠：totalSleep 直接来自 sleep 表
    con.execute(
        "INSERT OR REPLACE INTO daily(day,metric,val,val_min,val_max,n) "
        "SELECT day,'sleep_analysis',total,deep,rem,1 FROM sleep WHERE day >= ?",
        (since,),
    )
    con.commit()


def main() -> int:
    con = hub.db()
    hub.init(con)
    files = sorted(glob.glob(f"{hub.HEALTH}/raw/*/*.json"))
    new = 0
    pts = 0
    for path in files:
        raw = open(path, "rb").read()
        digest = hashlib.sha256(raw).hexdigest()
        row = con.execute(
            "SELECT 1 FROM batches WHERE file=?", (os.path.basename(path),)
        ).fetchone()
        if row:
            # 已入库：仅把原始批次压档（省空间），不再解析
            gz = path + ".gz"
            if not os.path.exists(gz):
                with gzip.open(gz, "wb") as f:
                    f.write(raw)
                os.unlink(path)
            continue
        try:
            n_metrics, n_pts, n_evt = ingest_file(con, path, raw)
        except Exception as e:  # noqa: BLE001
            print(f"⚠ 解析失败 {os.path.basename(path)}: {type(e).__name__}: {e}")
            continue
        con.execute(
            "INSERT OR REPLACE INTO batches(file,sha,received_at,n_metrics,n_points) VALUES(?,?,?,?,?)",
            (
                os.path.basename(path),
                digest,
                datetime.now().isoformat(timespec="seconds"),
                n_metrics,
                n_pts,
            ),
        )
        con.commit()
        new += 1
        pts += n_pts
        gz = path + ".gz"
        with gzip.open(gz, "wb") as f:
            f.write(raw)
        os.unlink(path)
    rebuild_daily(con)
    if new:
        # 数据确实流进来了：更新新鲜度标记（接收端写的是同形状；这里覆盖 iCloud 补传的情形）
        try:
            with open(f"{hub.HEALTH}/last_seen.json", "w") as f:
                f.write(
                    json.dumps(
                        {"ts": datetime.now().isoformat(timespec="seconds"), "src": "ingest"}
                    )
                )
        except OSError:
            pass
    rows = con.execute("SELECT COUNT(*) FROM points").fetchone()[0]
    days = con.execute("SELECT COUNT(DISTINCT day) FROM points").fetchone()[0]
    print(f"入库完成：新批次 {new} 个（{pts} 点）｜库内 {rows} 点 / {days} 天")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
