#!/usr/bin/env python3
"""按感知类别分摊思考轮的 prompt token —— 只读统计，不写任何库。

用法（仓库根）：
    .venv/bin/python scripts/senses_token_report.py --data-root /var/lib/jarvis/loop-data
    .venv/bin/python scripts/senses_token_report.py --since 2026-10-26 --json

为什么要这个脚本：turn-traces 每行记 usage（prompt/completion token）和
messages_bytes，但一条提示里「哪几类感知占了多大份额」过去完全没有记账，于是
「感知烧了多少 token」只能靠猜。现在每轮新增可选字段 ``senses``：

    {"count": 3, "by_kind": {"digest:day": 1, "health": 2},
     "bytes": 2710, "by_kind_bytes": {"digest:day": 1238, "health": 1472}}

口径（估算，不是账单）：
  * 每轮分摊额 = prompt_tokens × senses.bytes / messages_bytes；
  * 类别内再按 by_kind_bytes 占比分配；
  * senses.bytes 统计的是提示里实际出现的感知载体（daemon_pending_senses
    的紧凑条目 + events 里同 id 的规范行，同一感知在一轮提示里序列化两次）；
  * 不含 completion_tokens，也不区分缓存命中/供应商计价差异；
  * 没有 ``senses`` 字段的旧记录整轮计入「未记账」，绝不猜测它带了几条感知；
  * 缺 usage 或缺 messages_bytes 的记录单独计数，不参与分摊。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

TRACE_DIRNAME = "turn-traces"
UNACCOUNTED = "未记账"


def default_data_root() -> Path:
    override = os.environ.get("JARVIS_DATA_ROOT")
    if override:
        return Path(override).expanduser()
    home = os.environ.get("JARVIS_HOME")
    base = Path(home).expanduser() if home else Path.home() / ".jarvis"
    return base / "loop-data" if (base / "loop-data").exists() else base


def trace_files(root: Path) -> list[Path]:
    directory = root / TRACE_DIRNAME
    if not directory.is_dir():
        return []
    return sorted(p for p in directory.glob("*.jsonl") if p.is_file())


def read_records(root: Path) -> list[dict[str, Any]]:
    """Every trace row, deduped by ``id`` (rotated files may overlap)."""
    seen: set[str] = set()
    rows: list[dict[str, Any]] = []
    for path in trace_files(root):
        try:
            handle = path.open("r", encoding="utf-8")
        except OSError:
            continue
        with handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                identity = str(record.get("id") or "")
                if identity:
                    if identity in seen:
                        continue
                    seen.add(identity)
                rows.append(record)
    return rows


def prompt_tokens(record: dict[str, Any]) -> int | None:
    usage = record.get("usage")
    if not isinstance(usage, dict):
        return None
    value = usage.get("prompt_tokens")
    if isinstance(value, (int, float)) and value > 0:
        return int(value)
    return None


def allocate(record: dict[str, Any]) -> tuple[dict[str, float], float] | None:
    """Sense-bytes share of this round's prompt tokens, split by category."""
    usage_tokens = prompt_tokens(record)
    senses = record.get("senses")
    if usage_tokens is None or not isinstance(senses, dict):
        return None
    total_bytes = senses.get("bytes")
    message_bytes = record.get("messages_bytes")
    by_kind_bytes = senses.get("by_kind_bytes")
    if not isinstance(by_kind_bytes, dict):
        by_kind = senses.get("by_kind")
        by_kind_bytes = by_kind if isinstance(by_kind, dict) else {}
    if not isinstance(total_bytes, (int, float)) or total_bytes <= 0:
        return {}, 0.0
    if not isinstance(message_bytes, (int, float)) or message_bytes <= 0:
        return None
    share = min(1.0, float(total_bytes) / float(message_bytes))
    allocated = usage_tokens * share
    split: dict[str, float] = {}
    for category, size in by_kind_bytes.items():
        if not isinstance(size, (int, float)) or size <= 0:
            continue
        split[str(category)] = allocated * (float(size) / float(total_bytes))
    if not split:
        split["unknown"] = allocated
    return split, share


def build_report(
    rows: list[dict[str, Any]], *, phase: str | None, since: str | None
) -> dict[str, Any]:
    totals: dict[str, float] = defaultdict(float)
    rounds: dict[str, int] = defaultdict(int)
    sense_bytes: dict[str, int] = defaultdict(int)
    negligible = 0
    unaccounted_rounds = 0
    unaccounted_tokens = 0
    no_usage = 0
    considered = 0
    for record in rows:
        if phase and record.get("phase") != phase:
            continue
        if since and str(record.get("ts") or "") < since:
            continue
        if prompt_tokens(record) is None:
            no_usage += 1
            continue
        considered += 1
        senses = record.get("senses")
        if not isinstance(senses, dict):
            unaccounted_rounds += 1
            unaccounted_tokens += prompt_tokens(record) or 0
            continue
        result = allocate(record)
        if result is None:
            unaccounted_rounds += 1
            unaccounted_tokens += prompt_tokens(record) or 0
            continue
        split, _share = result
        if not split:
            negligible += 1
            continue
        for category, tokens in split.items():
            totals[category] += tokens
            rounds[category] += 1
        by_kind_bytes = senses.get("by_kind_bytes") or {}
        for category, size in by_kind_bytes.items():
            if isinstance(size, (int, float)):
                sense_bytes[str(category)] += int(size)
    categories = sorted(totals, key=lambda name: totals[name], reverse=True)
    estimated = sum(totals.values())
    return {
        "rounds_considered": considered,
        "rounds_without_usage": no_usage,
        "rounds_zero_sense_bytes": negligible,
        "categories": [
            {
                "category": name,
                "rounds": rounds[name],
                "sense_bytes": sense_bytes.get(name, 0),
                "est_prompt_tokens": round(totals[name]),
            }
            for name in categories
        ],
        "est_prompt_tokens_allocated": round(estimated),
        "unaccounted": {
            "category": UNACCOUNTED,
            "rounds": unaccounted_rounds,
            "prompt_tokens": unaccounted_tokens,
        },
    }


def format_report(report: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append("感知 token 分摊（估算口径，非账单）")
    lines.append(
        f"参与统计的轮次 {report['rounds_considered']}；"
        f"缺 usage {report['rounds_without_usage']}；"
        f"本轮感知字节为 0 {report['rounds_zero_sense_bytes']}；"
        f"未记账 {report['unaccounted']['rounds']} 轮"
    )
    lines.append("")
    header = f"{'类别':<20}{'轮次':>8}{'感知字节':>14}{'估算 prompt token':>20}"
    lines.append(header)
    for item in report["categories"]:
        lines.append(
            f"{item['category']:<20}{item['rounds']:>8}{item['sense_bytes']:>14}"
            f"{item['est_prompt_tokens']:>20}"
        )
    unaccounted = report["unaccounted"]
    lines.append(
        f"{UNACCOUNTED:<20}{unaccounted['rounds']:>8}{'-':>14}{unaccounted['prompt_tokens']:>20}"
    )
    lines.append("")
    lines.append(f"感知分摊合计（估算）：{report['est_prompt_tokens_allocated']} prompt token")
    lines.append(
        "口径：每轮 prompt_tokens ×（senses.bytes / messages_bytes），类别内再按"
        "by_kind_bytes 占比分摊；不含 completion_tokens；没有 senses 字段的旧记录"
        "整轮归入未记账，不做推测。"
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data-root", type=Path, default=None, help="含 turn-traces/ 的数据根")
    parser.add_argument("--phase", default="inner", help="只统计该 phase（默认 inner）")
    parser.add_argument("--all-phases", action="store_true", help="不按 phase 过滤")
    parser.add_argument("--since", default=None, help="只统计 ts >= 该 ISO 时间的记录")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)

    root = args.data_root or default_data_root()
    rows = read_records(root)
    if not rows:
        print(f"没有找到 turn-trace 记录：{root / TRACE_DIRNAME}", file=sys.stderr)
        return 1
    report = build_report(rows, phase=None if args.all_phases else args.phase, since=args.since)
    report["data_root"] = str(root)
    report["generated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
