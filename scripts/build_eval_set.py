"""Build the frozen evaluation set from a read-only copy of the timeline database.

Reads Sir's (role='user') messages from the last N days, redacts phone numbers,
emails and key-shaped strings, and writes JSONL. Never writes the source DB.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

#: 待确认参数 评测集规模，见方案附录 A（初值 400）
EVAL_SESSION_SIZE = 400
#: 待确认参数 开发集/保留集切分，见方案附录 A（初值 8:2）
DEV_RATIO = 0.8

_PHONE = re.compile(r"1[3-9]\d{9}")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z][A-Za-z0-9.-]*\.[A-Za-z]{2,}")
_KEYISH = re.compile(r"\b(sk|pk|rk)-[A-Za-z0-9]{8,}\b|\b[0-9a-f]{32,}\b", re.IGNORECASE)

REDACTED = "<redacted>"


def redact(text: str) -> str:
    text = _PHONE.sub(REDACTED, text)
    text = _EMAIL.sub(REDACTED, text)
    return _KEYISH.sub(REDACTED, text)


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def extract(src_db: Path, *, days: int = 90, out: Path) -> dict[str, int]:
    """Extract Sir's messages from the last ``days`` and write ``out`` (JSONL)."""
    since = time.time() - days * 86400
    db = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True, timeout=5.0)
    db.row_factory = sqlite3.Row
    try:
        rows = db.execute(
            "SELECT id, timestamp, role, content, display_metadata FROM messages "
            "WHERE role='user' AND timestamp >= ? ORDER BY timestamp",
            (since,),
        ).fetchall()
    finally:
        db.close()
    out.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    written = 0
    with out.open("w", encoding="utf-8") as handle:
        for row in rows:
            text = row["content"] or ""
            try:
                metadata = json.loads(row["display_metadata"] or "{}")
            except Exception:
                metadata = {}
            record = {
                "msg_id": f"m{row['id']}",
                "timestamp": float(row["timestamp"]),
                "role": row["role"],
                "source_channel": metadata.get("source_channel") or "web",
                "content_hash": content_hash(text),
                "content": redact(text),
            }
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
            written += 1
    return {"rows": written, "source": len(rows)}


def split(raw: Path, *, dev: Path, reserve: Path, ratio: float = DEV_RATIO) -> dict[str, int]:
    """Split raw rows into a developer set and a permission-restricted reserve set."""
    rows = [
        json.loads(line) for line in raw.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    cut = max(1, int(len(rows) * ratio)) if rows else 0
    dev.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    reserve.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _write(dev, rows[:cut], 0o600)
    _write(reserve, rows[cut:], 0o600)
    return {"dev": cut, "reserve": len(rows) - cut}


def _write(path: Path, rows: list[dict[str, Any]], mode: int) -> None:
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
    path.chmod(mode)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--src", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--days", type=int, default=90)
    parser.add_argument("--split", action="store_true")
    args = parser.parse_args(argv)
    counts = extract(args.src, days=args.days, out=args.out)
    print(json.dumps(counts, ensure_ascii=False))
    if args.split:
        print(
            json.dumps(
                split(
                    args.out,
                    dev=args.out.with_name("dev.jsonl"),
                    reserve=args.out.with_name("reserve.jsonl"),
                ),
                ensure_ascii=False,
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
