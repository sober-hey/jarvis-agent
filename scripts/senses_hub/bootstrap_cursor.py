"""一次性：在守护进程停机时把感知游标推进到现在，历史按“来源×天”压成汇总。

原因（2026-10-27）：数据根换到服务器后游标从零开始，首轮要吐 28 万条历史事件，
守护进程的 poll 阶段每次都超时被杀、事务回滚，永远推进不了，还把 daemon.db 锁住。
本脚本复刻 daemon_wiring.Wiring.poll 的身份与回填规则（1 小时前的一律汇总），只是不受阶段预算限制。
用法：runuser -u jarvis -- python bootstrap_cursor.py  （守护进程必须已停）
"""

# Direct script execution must also find the shared product layout.
import sys as _site_sys
from pathlib import Path as _SitePath

_site_repo = next(
    p for p in _SitePath(__file__).resolve().parents if (p / "packaging/site_paths.py").is_file()
)
_site_sys.path.insert(0, str(_site_repo / "packaging"))
import hashlib  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import shutil  # noqa: E402
import sqlite3  # noqa: E402
import time  # noqa: E402
from dataclasses import asdict  # noqa: E402
from datetime import UTC, datetime  # noqa: E402
from pathlib import Path  # noqa: E402

import senses  # noqa: E402
from site_paths import site_path as _site_path  # noqa: E402

ROOT = Path(_site_path("/var/lib/jarvis/loop-data"))
BACKFILL_RAW_SECONDS = 3600

stage = ROOT / "tmp/bootstrap-poll"
if stage.exists():
    shutil.rmtree(stage)
stage.mkdir(mode=0o700, parents=True)
cursor = ROOT / "senses_cursor.db"
if cursor.exists():
    with sqlite3.connect(cursor) as src, sqlite3.connect(stage / cursor.name) as dst:
        src.backup(dst)

t0 = time.time()
adapters = senses.default_adapters()
events = senses.poll_all(data_root=stage, adapters=adapters)
print("events", len(events), "poll", round(time.time() - t0, 1), "s", flush=True)

now = time.time()
raw = summarized = skipped = 0
db = sqlite3.connect(ROOT / "daemon.db", timeout=60)
with db:
    groups: dict[tuple[str, str], list[str]] = {}
    for event in events:
        value = asdict(event)
        for key in ("observed_at", "ingested_at"):
            value[key] = value[key].isoformat()
        identity_value = {k: v for k, v in value.items() if k != "ingested_at"}
        identity = hashlib.sha256(json.dumps(identity_value, sort_keys=True).encode()).hexdigest()
        if db.execute("SELECT 1 FROM backfill_seen WHERE id=?", (identity,)).fetchone():
            skipped += 1
            continue
        if event.observed_at.timestamp() < now - BACKFILL_RAW_SECONDS:
            db.execute("INSERT INTO backfill_seen VALUES(?)", (identity,))
            groups.setdefault((event.source, event.observed_at.date().isoformat()), []).append(
                str(value["observed_at"])
            )
            continue
        db.execute(
            "INSERT OR IGNORE INTO inbox(id,payload) VALUES(?,?)",
            (identity, json.dumps(value, ensure_ascii=False)),
        )
        raw += 1
    for (source, day), stamps in groups.items():
        value = {
            "source": source,
            "kind": "backfill_summary",
            "observed_at": max(stamps),
            "ingested_at": datetime.fromtimestamp(now, UTC).isoformat(),
            "summary": "Historical observations summarized; values omitted",
            "payload": {"count": len(stamps), "start": min(stamps), "end": max(stamps), "day": day},
            "sensitivity": "low",
            "provenance": {"path": "backfill", "record_id": source + ":" + day},
        }
        identity = "backfill:" + hashlib.sha256((source + ":" + day).encode()).hexdigest()
        db.execute(
            "INSERT OR IGNORE INTO inbox(id,payload) VALUES(?,?)", (identity, json.dumps(value))
        )
        summarized += 1
    db.executemany(
        "INSERT OR IGNORE INTO backfill_sources VALUES(?)",
        [(a.source,) for a in adapters if a.last_status.status == "available"],
    )
os.replace(stage / cursor.name, cursor)
shutil.rmtree(stage)
print(
    f"raw={raw} summaries={summarized} already_seen={skipped} total={round(time.time() - t0, 1)}s"
)
