"""手动分批回填：把更早的历史 user 消息逐条送进记忆 sweep（限速，绝不一次全量）。

首次 ``JARVIS_MEMORY_BUS_MODE=on`` 上线时，MemoryUpkeep 只会自动回扫最近
``MEMORY_BACKFILL_HOURS``（默认 72）小时，更早历史**不自动回扫**以免一上来就数百次付费
调用连炸。要补更早的历史，用本脚本分批跑：

    PYTHONPATH=packaging:src .venv/bin/python3 scripts/memory_backfill.py --root <DATA_ROOT> \
        --since-hours 720 --batch 50 --sleep 2 --apply

设计要点：
- 只读 mind.db/state.db，写只落在 ``state/memory/memory_index.db`` 的 ``turn_watermark`` 与
  append-only 的 ``mind.db``（正常记忆抽取写入），不改历史消息。
- 每批受 ``--batch`` 条与 ``--cap`` 次模型调用、``--budget`` 秒墙钟三重限速；批间 ``--sleep``。
- 水位逐条持久化：中途 Ctrl-C 也不会丢已处理进度，下次从断点继续。
- 默认 dry-run（不 --apply），只打印计划。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve()
for _candidate in (_HERE.parents[1] / "packaging", _HERE.parents[1] / "src"):
    if str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

import memory_index  # noqa: E402


def _watermark(root: Path) -> int:
    idx = memory_index.open_index(root)
    try:
        row = idx.execute(
            "SELECT last_seq FROM index_cursor WHERE stream='turn_watermark'"
        ).fetchone()
        return int(row[0]) if row else 0
    finally:
        idx.close()


def _write_watermark(root: Path, value: int) -> None:
    idx = memory_index.open_index(root)
    try:
        # 用与 MemoryUpkeep 一致的落盘路径（BEGIN IMMEDIATE + upsert + COMMIT）
        upkeep = memory_index.MemoryUpkeep(root)
        upkeep._persist_watermark(idx, "turn_watermark", value)
    finally:
        idx.close()


def _bounds(root: Path, since_hours: float | None) -> tuple[int, int]:
    """返回 (start_watermark, latest_user_id)。"""
    state = root / "engine-home" / "state.db"
    if not state.exists():
        return 0, 0
    conn = sqlite3.connect(f"file:{state}?mode=ro", uri=True, timeout=5.0)
    try:
        row = conn.execute("SELECT MAX(id) FROM messages WHERE role='user'").fetchone()
        latest = int(row[0]) if row and row[0] is not None else 0
        if since_hours is None or since_hours <= 0:
            start = 0  # 全量历史
        else:
            cutoff = time.time() - since_hours * 3600.0
            row2 = conn.execute(
                "SELECT MIN(id) FROM messages WHERE role='user' AND timestamp >= ?", (cutoff,)
            ).fetchone()
            first = int(row2[0]) if row2 and row2[0] is not None else latest
            start = max(0, first - 1)
    finally:
        conn.close()
    return start, latest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument(
        "--since-hours",
        type=float,
        default=None,
        help="只回填最近 N 小时之前的部分；省略=回填全部历史",
    )
    parser.add_argument("--batch", type=int, default=50, help="每批最多处理消息条数")
    parser.add_argument("--cap", type=int, default=20, help="每批最多轻量模型调用次数")
    parser.add_argument("--budget", type=float, default=60.0, help="每批墙钟预算秒数")
    parser.add_argument("--sleep", type=float, default=2.0, help="批间休眠秒数（限速）")
    parser.add_argument("--max-batches", type=int, default=0, help="最多跑几批（0=直到追平）")
    parser.add_argument("--apply", action="store_true", help="真正执行；否则只打印计划")
    args = parser.parse_args(argv)

    root = Path(args.root)
    start, latest = _bounds(root, args.since_hours)
    current = _watermark(root)
    # 回填需要把水位往回拨到 start（仅当更早）；已比 start 新则从当前继续
    replay_from = min(current, start)
    pending = max(0, latest - replay_from)
    plan = {
        "root": str(root),
        "latest_user_id": latest,
        "current_watermark": current,
        "replay_from": replay_from,
        "messages_to_scan": pending,
        "batch": args.batch,
        "cap": args.cap,
        "budget_s": args.budget,
        "sleep_s": args.sleep,
        "apply": bool(args.apply),
    }
    if not args.apply:
        print(json.dumps({**plan, "dry_run": True}, ensure_ascii=False))
        return 0

    # 限速参数落到本进程模块常量（_scan_turns 直接读 MEMORY_SWEEP_BATCH）
    memory_index.MEMORY_SWEEP_BATCH = max(1, int(args.batch))
    budget_s = max(0.1, float(args.budget))
    cap = max(1, int(args.cap))

    if replay_from < current:
        _write_watermark(root, replay_from)  # 把水位往回拨，从更早处开始补

    upkeep = memory_index.MemoryUpkeep(root)
    batches = 0
    scanned = 0
    while True:
        before = _watermark(root)
        if before >= latest:
            break
        upkeep._model_budget = memory_index._ModelBudget(cap)
        upkeep._budget_deadline = time.monotonic() + budget_s
        try:
            upkeep._scan_turns()
        except KeyboardInterrupt:  # 水位已逐条落盘，安全退出
            break
        after = _watermark(root)
        batches += 1
        scanned += max(0, after - before)
        print(
            json.dumps(
                {
                    "batch": batches,
                    "watermark": after,
                    "latest": latest,
                    "advanced": max(0, after - before),
                },
                ensure_ascii=False,
            )
        )
        if after <= before:
            # 没有推进：多半是模型不可用或已到末批，停下避免空转
            break
        if args.max_batches and batches >= args.max_batches:
            break
        time.sleep(max(0.0, args.sleep))

    # 回填结束后重建一次投影，确保 memory_index/检索面反映新抽取
    try:
        report = memory_index.MemoryIndex(root).sync()
        synced = report.inserted
    except Exception:  # noqa: BLE001 - 投影失败不影响回填结果
        synced = 0
    print(
        json.dumps(
            {
                "done": True,
                "batches": batches,
                "scanned": scanned,
                "watermark": _watermark(root),
                "projected": synced,
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
