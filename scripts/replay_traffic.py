"""Stand-in replayer for frozen traffic: feed rows to a handler in time order.

Used by the shadow period and by ``scripts/rollback_drill.py``. It never sends a
message and never writes the execution ledgers; the handler must be read-only.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from pathlib import Path


def load(traffic: Path) -> list[dict]:
    """Read a JSONL traffic file; blank lines are skipped."""
    rows: list[dict] = []
    for line in Path(traffic).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        rows.append(json.loads(line))
    return rows


def replay(traffic: Path, *, handler: Callable[[dict], object] | None = None) -> list[dict]:
    """Feed every row to ``handler`` in ascending ``timestamp`` order."""
    handler = handler or (lambda row: None)
    rows = sorted(load(traffic), key=lambda row: float(row.get("timestamp") or 0))
    out: list[dict] = []
    for row in rows:
        result = handler(row)
        out.append(
            {
                "msg_id": row.get("msg_id") or row.get("id"),
                "timestamp": row.get("timestamp"),
                "result": result,
            }
        )
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--traffic", type=Path, required=True)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    out = replay(args.traffic)
    text = "\n".join(json.dumps(item, ensure_ascii=False) for item in out)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8")
    print(f"replayed {len(out)} rows")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
