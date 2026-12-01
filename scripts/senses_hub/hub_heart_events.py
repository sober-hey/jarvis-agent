"""HAE official heart notification archive and read-only summary; never alerts.

Natural key = canonical UTC start/end + numeric threshold (or missing).
There is no upstream ID: same-window notifications may collapse, while changed
window endpoints remain distinct. Measurement arrays do not define identity;
rolling exports/supplemental samples update full raw without incrementing events.
ingested_at is receipt/ingestion time, NOT sample time or export coverage.
Unknown types/units are retained, never diagnosed. Sentinel integration:
NOT_IMPLEMENTED (hub_watch does not consume these tables).
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import UTC, date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

KEY = "heartRateNotifications"
TABLES = ("heart_notification_events", "heart_notification_exports")


def _date(value):
    if not isinstance(value, str):
        raise ValueError("timestamp must be a string")
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        parsed = datetime.strptime(value, "%Y-%m-%d %H:%M:%S %z")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timezone required")
    return parsed.astimezone(UTC)


def _entry(item):
    if not isinstance(item, dict):
        raise ValueError("entry must be an object")
    if not isinstance(item.get("heartRate"), list) or not isinstance(
        item.get("heartRateVariation"), list
    ):
        raise ValueError("required measurement arrays")
    start, end = _date(item.get("start")), _date(item.get("end"))
    if end < start:
        raise ValueError("end before start")
    threshold = None
    token = None
    if "threshold" in item:
        threshold = item["threshold"]
        if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
            raise ValueError("threshold must be numeric")
        if not math.isfinite(threshold) or threshold <= 0:
            raise ValueError("threshold must be finite positive")
        token = str(Decimal(str(threshold)).normalize())
    start, end = start.isoformat(), end.isoformat()
    key = hashlib.sha256(
        json.dumps([start, end, token], separators=(",", ":")).encode()
    ).hexdigest()
    return key, start, end, threshold, json.dumps(item, ensure_ascii=False)


def ingest(con, data, raw):
    """Archive a distinct raw receipt inside caller transaction; no commit/send."""
    con.execute(
        "CREATE TABLE IF NOT EXISTS heart_notification_events ("
        "event_key TEXT PRIMARY KEY,start TEXT,end TEXT,threshold REAL,raw TEXT)"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS heart_notification_exports ("
        "batch_sha TEXT PRIMARY KEY,ingested_at TEXT,status TEXT,item_count INTEGER,rejected_count INTEGER)"
    )
    digest = hashlib.sha256(raw).hexdigest()
    if con.execute(
        "SELECT 1 FROM heart_notification_exports WHERE batch_sha=?", (digest,)
    ).fetchone():
        return
    valid, rejected = [], 0
    if KEY not in data:
        status = "key_missing"
    elif not isinstance(data[KEY], list):
        status, rejected = "malformed_export", 1
    elif not data[KEY]:
        status = "empty_export_received"
    else:
        for item in data[KEY]:
            try:
                valid.append(_entry(item))
            except (ValueError, TypeError, OverflowError):
                rejected += 1
        status = (
            "partial_export"
            if valid and rejected
            else "events_received"
            if valid
            else "malformed_export"
        )
    for entry in valid:
        con.execute(
            "INSERT INTO heart_notification_events(event_key,start,end,threshold,raw) VALUES(?,?,?,?,?) "
            "ON CONFLICT(event_key) DO UPDATE SET raw=excluded.raw",
            entry,
        )
    con.execute(
        "INSERT OR IGNORE INTO heart_notification_exports VALUES(?,?,?,?,?)",
        (digest, datetime.now(UTC).isoformat(), status, len(valid), rejected),
    )


def heart_events_summary(con, day):
    """Read only, including when tables are absent. Day is Shanghai start date."""
    date.fromisoformat(day)
    result = dict(
        day=day,
        status="no_export_evidence",
        total_receipts=0,
        selected_day_count=0,
        latest_ingestion_status=None,
        latest_ingested_at=None,
        empty_export_receipts=0,
        valid_spans=[],
        coverage="unknown",
        notification_occurrence="unknown",
        sentinel="NOT_IMPLEMENTED",
    )
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if TABLES[1] in tables:
        result["total_receipts"] = con.execute(
            "SELECT count(*) FROM heart_notification_exports"
        ).fetchone()[0]
        latest = con.execute(
            "SELECT status,ingested_at FROM heart_notification_exports ORDER BY ingested_at DESC,rowid DESC LIMIT 1"
        ).fetchone()
        if latest:
            result["latest_ingestion_status"], result["latest_ingested_at"] = latest
        result["empty_export_receipts"] = con.execute(
            "SELECT count(*) FROM heart_notification_exports WHERE status='empty_export_received'"
        ).fetchone()[0]
    if TABLES[0] in tables:
        for key, start, end in con.execute(
            "SELECT event_key,start,end FROM heart_notification_events ORDER BY start,event_key"
        ):
            s, e = _date(start), _date(end)
            if s.astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat() == day:
                result["valid_spans"].append(
                    dict(event_key=key, start=start, end=end, seconds=(e - s).total_seconds())
                )
    result["selected_day_count"] = len(result["valid_spans"])
    if result["selected_day_count"]:
        result.update(status="events_received", notification_occurrence="recorded_unclassified")
    elif result["empty_export_receipts"]:
        result["status"] = "empty_export_received"
    return result


def render(summary):
    lines = [
        f"累计去重接收批次 {summary['total_receipts']}；所选日 {summary['day']} 记录 {summary['selected_day_count']} 条（Asia/Shanghai，按 start 日期）。",
        f"最新入库状态：{summary['latest_ingestion_status'] or 'no_export_evidence'}；入库时间：{summary['latest_ingested_at'] or 'unknown'}（不是采样时间）。",
    ]
    if summary["selected_day_count"]:
        lines.append("心率通知记录尚未分类；不推断病因、通知类型或阈值是否正确。")
        for span in summary["valid_spans"]:
            lines.append(
                f"记录有效时间跨度：{span['start']} → {span['end']}（{span['seconds']:g} 秒）；不是连续异常持续时长。"
            )
    else:
        lines.append(
            "是否发生心率通知：unknown（未知）；所选日缺少原始通知导出证据，不能判断正常。"
        )
    if summary["empty_export_receipts"]:
        lines.append("已收到明确空数组，但导出范围未知；不能据此认定所选日或全天无通知。")
    lines.append("导出覆盖范围未知，不能声称覆盖全天；本层只归档与摘要，不提供告警或秒级保障。")
    lines.append("当前哨兵消费通知：NOT_IMPLEMENTED（hub_watch 尚未接入）。")
    return "\n".join(lines)
