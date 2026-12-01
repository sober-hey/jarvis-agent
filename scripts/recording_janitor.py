#!/usr/bin/env python3
"""录音残件清扫器（2026-11-23）。

为什么要有它：一段录音传到一半断了，库里的状态会永远停在 "uploading"。
`recording_upload` 自带过期清扫（`_expire_if_due`），但它只在**客户端下次来访**
时顺带触发；客户端不来了，这条路就永远没人管 —— 2026-11-23 就抓到一段
15.6 分钟的录音，清单 47 段、盘上只有 6 段，在库里挂了 6 小时没人管。

而且 `_expire_if_due` 的做法是**先删分段文件再标 expired**，对"永远等不到的残件"
等于直接销毁证据。所以本脚本刻意做成：

  · 只拷贝，不删除。残件原样抄进 `<root>/kept/<device>/<recording_id>/`。
  · 不改动 recordings 表的状态机（不动 state/stage/expires_at），
    只在同一库里新建一张 `janitor_flags` 表做"已标记残件"的记账。
  · 默认 dry-run；加 --apply 才真的抄文件和记账。

用法：
  python3 recording_janitor.py --dry-run            # 只报告，不动手（默认）
  python3 recording_janitor.py --apply              # 抄残件 + 记账
  python3 recording_janitor.py --apply --stale-hours 2
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import time
from datetime import UTC
from pathlib import Path

DEFAULT_ROOT = os.environ.get("JARVIS_WATCH_STATE_DIR") or "/var/lib/jarvis-watch"


def _root_of(data_watch: str) -> Path:
    return Path(data_watch) / "recordings"


def _db(root: Path) -> Path:
    return root / "recordings.sqlite3"


def _age_hours(stamp: object) -> float | None:
    """updated_at 可能是 RFC3339 字符串，也可能不存在。"""
    text = str(stamp or "").strip()
    if not text:
        return None
    try:
        from datetime import datetime

        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        return max(0.0, (datetime.now(UTC) - moment).total_seconds() / 3600.0)
    except Exception:  # noqa: BLE001
        return None


def _locate(root: Path, recording_id: str) -> list[Path]:
    """盘上的目录是 chunks/<设备指纹>/<录音id>，设备指纹不是 device_id。

    2026-11-23 实测：按 <device_id> 去找会一个文件都找不到（误判成"没有可救的"），
    所以这里横着扫一层，把同名录音id的目录都收拢。
    """
    out: list[Path] = []
    chunks = root / "chunks"
    if not chunks.is_dir():
        return out
    for device_dir in chunks.iterdir():
        if not device_dir.is_dir():
            continue
        candidate = device_dir / recording_id
        if candidate.is_dir():
            out.append(candidate)
    return out


def _pieces(paths: list[Path]) -> tuple[int, int]:
    """返回 (文件数, 总字节)。"""
    count = size = 0
    for rec_dir in paths:
        if not rec_dir.is_dir():
            continue
        for path in rec_dir.rglob("*"):
            if path.is_file():
                count += 1
                try:
                    size += path.stat().st_size
                except OSError:
                    pass
    return count, size


def _ensure_table(con: sqlite3.Connection) -> None:
    con.execute(
        "CREATE TABLE IF NOT EXISTS janitor_flags("
        "device TEXT, recording_id TEXT, flagged_at TEXT, reason TEXT,"
        " pieces INTEGER, bytes INTEGER, kept_path TEXT,"
        " PRIMARY KEY(device, recording_id))"
    )


def sweep(data_watch: str, stale_hours: float, apply: bool) -> int:
    root = _root_of(data_watch)
    db = _db(root)
    if not db.exists():
        print(f"录音库不存在：{db}")
        return 0
    keep_root = root / "kept"
    con = sqlite3.connect(str(db), timeout=10)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "SELECT device, recording_id, state, updated_at, created_at, chunk_count"
            " FROM recordings"
            " WHERE state IN ('uploading','uploaded')"
        ).fetchall()
        stuck = []
        for row in rows:
            age = _age_hours(row["updated_at"] or row["created_at"])
            if age is None or age < stale_hours:
                continue
            stuck.append(row)
        if not stuck:
            print(f"没有卡住的录音（阈值 {stale_hours:.1f} 小时）")
            return 0
        if apply:
            _ensure_table(con)
        total_saved = 0
        for row in stuck:
            device, rid = row["device"], row["recording_id"]
            src_dirs = _locate(root, rid)
            pieces, nbytes = _pieces(src_dirs)
            age = _age_hours(row["updated_at"] or row["created_at"]) or 0.0
            target = keep_root / device / rid
            line = (
                f"残件 {device}/{rid}：状态={row['state']}，已停 {age:.1f} 小时，"
                f"盘上 {pieces} 个文件 / {nbytes / 1048576.0:.1f} MB"
                f"（清单说 {row['chunk_count']} 段）"
            )
            if pieces == 0:
                print(line + " → 盘上没有可救的文件，只记账")
                kept = ""
            elif target.is_dir():
                kept = str(target)
                print(line + f" → 已经抄过：{kept}")
            elif not apply:
                kept = str(target)
                print(line + f" → 【dry-run】会抄到 {kept}（{len(src_dirs)} 个目录）")
            else:
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    for one in src_dirs:
                        shutil.copytree(one, target / one.parent.name, dirs_exist_ok=True)
                    kept = str(target)
                    total_saved += nbytes
                    print(line + f" → 已抄到 {kept}（原文件一个没删）")
                except OSError as exc:
                    kept = ""
                    print(line + f" → 抄写失败：{exc}")
            if apply:
                con.execute(
                    "INSERT OR REPLACE INTO janitor_flags"
                    "(device, recording_id, flagged_at, reason, pieces, bytes, kept_path)"
                    " VALUES(?,?,?,?,?,?,?)",
                    (
                        device,
                        rid,
                        time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                        "upload_stalled",
                        pieces,
                        nbytes,
                        kept,
                    ),
                )
        known = {
            row["recording_id"]
            for row in con.execute("SELECT recording_id FROM recordings").fetchall()
        }
        orphans = []
        chunks_dir = root / "chunks"
        if chunks_dir.is_dir():
            for device_dir in chunks_dir.iterdir():
                if not device_dir.is_dir():
                    continue
                for rec_dir in device_dir.iterdir():
                    if rec_dir.is_dir() and rec_dir.name not in known:
                        n, b = _pieces([rec_dir])
                        orphans.append({"dir": str(rec_dir), "files": n, "bytes": b})
        for item in orphans:
            print(
                f"孤儿目录（盘上有、库里没有）：{item['dir']}，{item['files']} 个文件 / "
                f"{item['bytes'] / 1048576.0:.1f} MB —— 只报告，不动"
            )
        if apply:
            con.commit()
        report = {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "stale_hours": stale_hours,
            "applied": apply,
            "stuck": [
                {
                    "device": r["device"],
                    "recording_id": r["recording_id"],
                    "state": r["state"],
                    "age_hours": round(_age_hours(r["updated_at"] or r["created_at"]) or 0.0, 1),
                    "chunk_count": r["chunk_count"],
                }
                for r in stuck
            ],
            "kept_bytes": total_saved,
            "orphan_dirs": orphans,
        }
        try:
            (root / "janitor-report.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except OSError:
            pass
        tail = f"已抄 {total_saved / 1048576.0:.1f} MB" if apply else "dry-run 未动手"
        print(f"本轮共 {len(stuck)} 个残件；{tail}")
        return len(stuck)
    finally:
        con.close()


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="录音残件清扫器：只抄不删，不改状态机")
    ap.add_argument("--data-watch", default=DEFAULT_ROOT, help="data-watch 目录（含 recordings/）")
    ap.add_argument("--stale-hours", type=float, default=6.0, help="多久没动算残件（小时）")
    ap.add_argument("--apply", action="store_true", help="真的抄文件并记账（默认只报告）")
    ap.add_argument("--dry-run", action="store_true", help="显式 dry-run（默认行为）")
    args = ap.parse_args(argv[1:])
    apply = bool(args.apply) and not bool(args.dry_run)
    n = sweep(args.data_watch, args.stale_hours, apply)
    return 0 if n >= 0 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
