#!/usr/bin/env python3
"""影子期线上对比汇总（只读 learning_ledger）。

数据来源：packaging/entity_extractor.py 的 shadow_run() 在每次蒸馏批次里
记录一条 task="entity_extraction"、label="compared" 的 judgment，features 为
compare() 的返回值：

    gliner_available, current_count, gliner_count, overlap_count,
    gliner_only_count, current_only_count, gliner_label_histogram

本脚本只读，不写库、不改配置、不触发 GLiNER 推理。原文在 ledger 里只存
sha256，因此**线上无法判断"GLiNER 独有的实体是否正确"**——正确性只能用
金标集（scripts/entity_eval.py）衡量。这一点在输出里明确写出来，不假装算得出。

用法：
    cd /opt/jarvis-dev
    PYTHONPATH=packaging /opt/jarvis/packaging/runtime/engine-venv/bin/python3 \
        scripts/entity_ledger_report.py --data-root /var/lib/jarvis --json-out /tmp/x.json
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import stat
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
PACKAGING = REPO / "packaging"
if str(PACKAGING) not in sys.path:
    sys.path.insert(0, str(PACKAGING))

TASK = "entity_extraction"
COUNTERS = (
    "current_count",
    "gliner_count",
    "overlap_count",
    "gliner_only_count",
    "current_only_count",
)


def probe_ledger(root: Path) -> tuple[str | None, str]:
    """返回 (问题描述|None, db 路径)。只 stat/连接只读句柄，不创建文件。"""
    try:
        import learning_ledger
    except Exception as exc:
        return f"import learning_ledger 失败: {type(exc).__name__}", str(root)
    path = Path(root) / learning_ledger.DB_NAME
    try:
        info = path.lstat()
    except OSError:
        return f"ledger 库文件不存在: {path}", str(path)
    if not stat.S_ISREG(info.st_mode):
        return f"ledger 路径不是普通文件: {path}", str(path)
    # root 可以只读别人的台账（verdict 定时器以 root 运行）；非 root 时仍要求
    # 属主一致，避免越权读取他人学习台账。
    if os.geteuid() != 0 and info.st_uid != os.getuid():
        return (
            f"ledger 归属 uid={info.st_uid}，当前 uid={os.getuid()}，"
            "学习台账的只读导出要求属主一致",
            str(path),
        )
    if info.st_nlink != 1:
        return f"ledger 有 {info.st_nlink} 个硬链接，拒绝读取", str(path)
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1.0)
        try:
            db.execute("SELECT 1 FROM judgments LIMIT 1").fetchall()
        finally:
            db.close()
    except sqlite3.Error as exc:
        return f"ledger 无法只读打开: {type(exc).__name__}: {exc}", str(path)
    return None, str(path)


def _int(value: Any) -> int:
    return value if type(value) is int else 0


def aggregate(
    records: list[dict[str, Any]], *, since: str | None, until: str | None
) -> dict[str, Any]:
    rows = []
    for record in records:
        created = str(record.get("created_at", ""))[:10]
        if since and created < since:
            continue
        if until and created > until:
            continue
        rows.append(record)

    totals = {key: 0 for key in COUNTERS}
    histogram: dict[str, int] = {}
    per_day: dict[str, dict[str, Any]] = {}
    available = unavailable = 0
    empty_both = 0
    for record in rows:
        features = record.get("features") or {}
        if not isinstance(features, dict):
            features = {}
        is_available = features.get("gliner_available") is True
        if is_available:
            available += 1
        else:
            unavailable += 1
        counts = {key: _int(features.get(key)) for key in COUNTERS}
        for key, value in counts.items():
            totals[key] += value
        # 只在 GLiNER 真的跑过时才谈"两边都没抽到"；GLiNER 不可用的批次
        # 计数天然为 0，混进来会把"没跑"误报成"没抽出"。
        if is_available and counts["current_count"] == 0 and counts["gliner_count"] == 0:
            empty_both += 1
        label_hist = features.get("gliner_label_histogram")
        if isinstance(label_hist, dict):
            for label, count in label_hist.items():
                if isinstance(label, str):
                    histogram[label] = histogram.get(label, 0) + _int(count)
        day = str(record.get("created_at", ""))[:10] or "未知"
        bucket = per_day.setdefault(day, {"batches": 0, **{key: 0 for key in COUNTERS}})
        bucket["batches"] += 1
        for key, value in counts.items():
            bucket[key] += value

    def ratio(numerator: int, denominator: int) -> float | None:
        return round(numerator / denominator, 4) if denominator else None

    summary = {
        "batches": len(rows),
        "gliner_available_batches": available,
        "gliner_unavailable_batches": unavailable,
        "batches_without_any_entity": empty_both,
        "totals": totals,
        "ratios": {
            "overlap_of_gliner": ratio(totals["overlap_count"], totals["gliner_count"]),
            "overlap_of_current": ratio(totals["overlap_count"], totals["current_count"]),
            "gliner_only_of_gliner": ratio(totals["gliner_only_count"], totals["gliner_count"]),
            "current_only_of_current": ratio(totals["current_only_count"], totals["current_count"]),
        },
        "label_histogram": dict(sorted(histogram.items(), key=lambda kv: -kv[1])),
        "per_day": dict(sorted(per_day.items())),
    }
    return {"summary": summary, "records": rows}


def render_markdown(result: dict[str, Any]) -> str:
    lines = ["## 线上影子期汇总（learning_ledger，只读）", ""]
    if result["status"] != "ok":
        lines.append(f"- 跳过（{result['reason']}）")
        return "\n".join(lines)
    summary = result["summary"]
    totals = summary["totals"]
    lines += [
        f"- 数据根：`{result['data_root']}`",
        f"- 批次：{summary['batches']}（GLiNER 可用 {summary['gliner_available_batches']}，"
        f"不可用 {summary['gliner_unavailable_batches']}）",
        f"- 两边都没抽出实体的批次：{summary['batches_without_any_entity']}",
        "",
        "| 指标 | 数量 |",
        "|---|---|",
        f"| 蒸馏器实体总数 | {totals['current_count']} |",
        f"| GLiNER 实体总数 | {totals['gliner_count']} |",
        f"| 两者共有 | {totals['overlap_count']} |",
        f"| GLiNER 独有 | {totals['gliner_only_count']} |",
        f"| 蒸馏器独有 | {totals['current_only_count']} |",
        "",
    ]
    ratios = summary["ratios"]
    lines += ["| 比例 | 值 |", "|---|---|"]
    for key in (
        "overlap_of_gliner",
        "overlap_of_current",
        "gliner_only_of_gliner",
        "current_only_of_current",
    ):
        value = ratios.get(key)
        lines.append(f"| {key} | {'n/a' if value is None else value} |")
    lines += ["", "| GLiNER 标签 | 次数 |", "|---|---|"]
    if summary["label_histogram"]:
        for label, count in summary["label_histogram"].items():
            lines.append(f"| {label} | {count} |")
    else:
        lines.append("| （无） | 0 |")
    lines += ["", "| 日期 | 批次 | 蒸馏器实体 | GLiNER 实体 | 共有 | GLiNER 独有 | 蒸馏器独有 |"]
    lines.append("|" + "---|" * 7)
    for day, bucket in summary["per_day"].items():
        lines.append(
            f"| {day} | {bucket['batches']} | {bucket['current_count']} | "
            f"{bucket['gliner_count']} | {bucket['overlap_count']} | "
            f"{bucket['gliner_only_count']} | {bucket['current_only_count']} |"
        )
    lines += [
        "",
        "> 局限：ledger 只存原文 sha256 和计数，**线上无法判断 GLiNER 独有实体是否正确**。",
        "> 本表只给数量、重叠与标签分布；正确性门槛用金标集结果（entity_eval.py）。",
    ]
    return "\n".join(lines)


def build(
    data_root: Path | None, *, since: str | None, until: str | None, limit: int
) -> dict[str, Any]:
    if data_root is None:
        return {
            "status": "skipped",
            "reason": "未提供产品数据根（--data-root）",
            "data_root": None,
            "summary": None,
            "markdown": render_markdown(
                {"status": "skipped", "reason": "未提供产品数据根（--data-root）"}
            ),
        }
    problem, db_path = probe_ledger(Path(data_root))
    if problem:
        return {
            "status": "skipped",
            "reason": problem,
            "data_root": str(data_root),
            "db_path": db_path,
            "summary": None,
            "markdown": render_markdown({"status": "skipped", "reason": problem}),
        }
    import learning_ledger

    records = learning_ledger.export_task(Path(data_root), TASK, limit=limit)
    aggregated = aggregate(records, since=since, until=until)
    result = {
        "status": "ok",
        "data_root": str(data_root),
        "db_path": db_path,
        "task": TASK,
        "since": since,
        "until": until,
        **aggregated,
    }
    result["markdown"] = render_markdown(result)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="影子期 entity_extraction 对比汇总（只读）")
    parser.add_argument("--data-root", type=Path, default=None)
    parser.add_argument("--since", default=None, help="起始日期 YYYY-MM-DD（含）")
    parser.add_argument("--until", default=None, help="结束日期 YYYY-MM-DD（含）")
    parser.add_argument("--limit", type=int, default=20000)
    parser.add_argument("--json-out", type=Path, default=None)
    parser.add_argument("--markdown-out", type=Path, default=None)
    args = parser.parse_args(argv)

    result = build(args.data_root, since=args.since, until=args.until, limit=args.limit)
    print(result["markdown"])
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nJSON: {args.json_out}")
    if args.markdown_out:
        args.markdown_out.parent.mkdir(parents=True, exist_ok=True)
        args.markdown_out.write_text(result["markdown"], encoding="utf-8")
        print(f"Markdown: {args.markdown_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
