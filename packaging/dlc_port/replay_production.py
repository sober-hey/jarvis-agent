"""在**只读副本**上回放 dlc-port 的两个闸，只输出统计与脱敏样例。

这个脚本永远不写快照、不落盘任何行、不打印完整缺口正文。它的产出是报告里的
数字：打开缺口闸会在 10-29 起的缺口里拦下多少、误拦多少；外联复核会在 10-27
以来的邮件里拦下几封。

用法（服务器，root 读 0600 快照）::

    PYTHONPATH=/path/to/repo/packaging /opt/jarvis/.venv/bin/python \
        packaging/dlc_port/replay_production.py --snapshot /var/tmp/dlc-snap

    # 需要看几条样例时（先自己确认不含私人内容，再决定要不要写进报告）
    ... --samples 5

口径：
* 缺口窗口从 ``--gap-since``（默认 2026-10-29）起，按 entries.created_at 过滤。
* "误拦"只能给代理指标：被拦的缺口里，有多少后来真的被填上过（有 belief_version）
  或被任何动作引用过。填不上的，说明拦掉的本来也不会被办。
* 外联窗口从 ``--mail-since``（默认 2026-10-27）起，只算 email/both 通道的
  proactive 投递；每一封按**投递那一刻**的缺口池重算（用 append-only 账本回放
  出 as-of 视图），不是拿今天的池子去判昨天的信。
* 新口径引入的扩展词表命中单独计数（upstream / jarvis_ext），因为那是"我们比
  上游多拦的"，必须能单独回答。
"""

from __future__ import annotations

try:
    from site_paths import site_path as _site_path
except ImportError:
    from packaging.site_paths import site_path as _site_path

import argparse
import json
import sqlite3
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from dlc_port import recheck
from dlc_port.gap import is_self_referential
from dlc_port.jarvis_ext import JARVIS_SELF_REFERENCE_RE, is_jarvis_self_referential

WINDOW_START = "2026-10-29T00:00:00+08:00"
MAIL_START = "2026-10-27T00:00:00+08:00"


def connect(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)


def parse(stamp: str) -> datetime:
    moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def gap_rows(db: sqlite3.Connection, since: str) -> list[dict[str, Any]]:
    rows = db.execute(
        "SELECT seq, created_at, payload FROM entries WHERE category='knowledge_gap' "
        "AND created_at>=? ORDER BY seq",
        (since,),
    ).fetchall()
    gaps = []
    for _seq, created_at, payload in rows:
        body = json.loads(payload)
        gaps.append(
            {
                "id": str(body.get("belief_id") or ""),
                "summary": str(body.get("attribute") or ""),
                "reason": str(body.get("reason") or ""),
                "importance": float(body.get("importance") or 0.0),
                "created_at": created_at,
            }
        )
    return gaps


def gap_lifecycle(db: sqlite3.Connection) -> tuple[dict[str, str], dict[str, str]]:
    retired = {
        str(json.loads(payload).get("belief_id") or ""): created_at
        for _seq, created_at, payload in db.execute(
            "SELECT seq, created_at, payload FROM entries WHERE category='gap_retired'"
        ).fetchall()
    }
    filled = {
        str(identity): str(stamp)
        for identity, stamp in db.execute(
            "SELECT belief_id, MAX(obtained_at) FROM belief_versions GROUP BY belief_id"
        ).fetchall()
    }
    return retired, filled


def pool_as_of(
    gaps: list[dict[str, Any]],
    retired: dict[str, str],
    filled: dict[str, str],
    moment: datetime,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """回放出 moment 那一刻的 (open, all, recently_closed)。"""
    all_gaps: list[dict[str, Any]] = []
    for gap in gaps:
        if parse(gap["created_at"]) > moment:
            continue
        row = {
            "id": gap["id"],
            "summary": gap["summary"],
            "status": "open",
            "created_at": gap["created_at"],
            "resolved_at": None,
            "closed_by": "",
            "tension": gap["importance"] * 100.0,
        }
        closed_at = retired.get(gap["id"])
        if closed_at and parse(closed_at) <= moment:
            row["status"] = "resolved"
            row["resolved_at"] = closed_at
            row["closed_by"] = "retired"
        elif gap["id"] in filled and parse(filled[gap["id"]]) <= moment:
            row["status"] = "resolved"
            row["resolved_at"] = filled[gap["id"]]
            row["closed_by"] = "will"
        all_gaps.append(row)
    open_gaps = sorted(
        (row for row in all_gaps if row["status"] == "open"),
        key=lambda row: -float(row["tension"]),
    )
    grace = moment - timedelta(hours=24)
    closed = [
        row
        for row in all_gaps
        if row["status"] == "resolved"
        and row["resolved_at"]
        and grace <= parse(row["resolved_at"]) <= moment
    ]
    return open_gaps, all_gaps, closed


def gap_filter_report(db: sqlite3.Connection, since: str) -> dict[str, Any]:
    gaps = gap_rows(db, since)
    retired, filled = gap_lifecycle(db)
    # 只认 attribute：reason 是解释文字，拿它匹配会把"为何值得查"里的机制词
    # 当成自指。口径与 adapter.gap_decision 完全一致。
    upstream = [gap for gap in gaps if is_self_referential(gap["summary"])]
    extra = [
        gap
        for gap in gaps
        if not is_self_referential(gap["summary"]) and is_jarvis_self_referential(gap["summary"])
    ]
    # 只按机制词硬匹配（含问 Sir 偏好的句子），用来对照"36% 噪声"那个口径。
    broad = [
        gap
        for gap in gaps
        if not is_self_referential(gap["summary"])
        and JARVIS_SELF_REFERENCE_RE.search(gap["summary"])
    ]
    dropped = upstream + extra
    filled_later = [gap for gap in dropped if gap["id"] in filled]
    retired_later = [gap for gap in dropped if gap["id"] in retired]
    still_open = [gap for gap in dropped if gap["id"] not in retired and gap["id"] not in filled]
    return {
        "gaps": len(gaps),
        "upstream_hits": len(upstream),
        "extension_hits": len(extra),
        "broad_mechanism_hits": len(upstream) + len(broad),
        "preference_questions_kept": len(broad) - len(extra),
        "dropped": len(dropped),
        "dropped_pct": round(100.0 * len(dropped) / len(gaps), 1) if gaps else 0.0,
        "kept": len(gaps) - len(dropped),
        "dropped_that_were_filled_later": len(filled_later),
        "dropped_that_were_retired": len(retired_later),
        "dropped_still_open": len(still_open),
        "samples": [
            {
                "attribute": gap["summary"][:40],
                "importance": gap["importance"],
                "code": "upstream" if is_self_referential(gap["summary"]) else "jarvis_ext",
            }
            for gap in dropped[:8]
        ],
    }


def mail_report(db: sqlite3.Connection, mind: sqlite3.Connection, since: str) -> dict[str, Any]:
    gaps = gap_rows(mind, "2020-01-01T00:00:00+00:00")
    retired, filled = gap_lifecycle(mind)
    rows = db.execute(
        "SELECT id, created_at, channel, kind, message_ids, reason FROM deliveries "
        "WHERE created_at>=? AND channel IN ('email','both') ORDER BY created_at",
        (since,),
    ).fetchall()
    decisions: list[dict[str, Any]] = []
    for delivery_id, created_at, channel, kind, message_ids, reason in rows:
        moment = parse(created_at)
        open_gaps, all_gaps, closed = pool_as_of(gaps, retired, filled, moment)
        intent = {"reason": reason or "", "evidence": [], "urgency": "low"}
        for identity in json.loads(message_ids or "[]"):
            payload = db.execute(
                "SELECT payload FROM intents WHERE id=?", (identity,)
            ).fetchone()
            if payload:
                try:
                    intent = json.loads(payload[0])
                except ValueError:
                    pass
                break
        decision = recheck.check_intent(
            intent, open_gaps=open_gaps, all_gaps=all_gaps, recently_closed=closed
        )
        gate = "deliver"
        text = str(decision.get("reason") or "")
        if not decision.get("deliver"):
            if "过期的地址簿" in text:
                gate = "trigger_gone"
            elif "漏网" in text:
                gate = "ghost"
            elif "张力" in text:
                gate = "tension"
            elif "同一件事" in text or "回声" in text:
                gate = "echo"
            else:
                gate = "other"
        decisions.append(
            {
                "gate": gate,
                "delivery": delivery_id,
                "at": created_at,
                "channel": channel,
                "kind": kind,
                "deliver": bool(decision.get("deliver")),
                "reason": str(decision.get("reason") or "")[:160],
                "had_gap_ref": any(str(ref).startswith("gap:") for ref in intent.get("evidence") or []),
            }
        )
    blocked = [row for row in decisions if not row["deliver"]]
    return {
        "mails": len(decisions),
        "with_gap_ref": sum(1 for row in decisions if row["had_gap_ref"]),
        "would_block": len(blocked),
        "by_gate": dict(Counter(row["gate"] for row in blocked)),
        "decisions": decisions,
    }


def pending_report(db: sqlite3.Connection, mind: sqlite3.Connection) -> dict[str, Any]:
    gaps = gap_rows(mind, "2020-01-01T00:00:00+00:00")
    retired, filled = gap_lifecycle(mind)
    now = datetime.now(UTC)
    open_gaps, all_gaps, closed = pool_as_of(gaps, retired, filled, now)
    rows = db.execute(
        "SELECT id, payload FROM intents WHERE status IN ('queued','needs_author')"
    ).fetchall()
    blocked = []
    for identity, payload in rows:
        try:
            intent = json.loads(payload)
        except ValueError:
            continue
        decision = recheck.check_intent(
            intent, open_gaps=open_gaps, all_gaps=all_gaps, recently_closed=closed, now_ms=now.timestamp() * 1000
        )
        if not decision.get("deliver"):
            blocked.append({"intent": identity, "reason": str(decision.get("reason") or "")[:160]})
    return {"pending": len(rows), "would_block": len(blocked), "items": blocked}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--snapshot", default=_site_path("/var/tmp/dlc-snap"))
    parser.add_argument("--gap-since", default=WINDOW_START)
    parser.add_argument("--mail-since", default=MAIL_START)
    parser.add_argument("--samples", type=int, default=0)
    args = parser.parse_args(argv)
    root = Path(args.snapshot)
    mind = connect(root / "mind.db")
    outreach = connect(root / "outreach.db")
    try:
        report = {
            "gap_filter": gap_filter_report(mind, args.gap_since),
            "mail_recheck": mail_report(outreach, mind, args.mail_since),
            "pending_recheck": pending_report(outreach, mind),
        }
    finally:
        mind.close()
        outreach.close()
    if args.samples <= 0:
        for section in report.values():
            section.pop("samples", None)
            section.pop("decisions", None)
            section.pop("items", None)
    else:
        report["gap_filter"]["samples"] = report["gap_filter"]["samples"][: args.samples]
        report["mail_recheck"]["decisions"] = report["mail_recheck"]["decisions"][: args.samples]
        report["pending_recheck"]["items"] = report["pending_recheck"]["items"][: args.samples]
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
