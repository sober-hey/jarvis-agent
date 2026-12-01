#!/usr/bin/env python3
"""存量补发：给已经停在 waiting_sir 的后台任务各补一封确认邮件。

本功能上线之前停下的任务没有发过通知，Sir 不会知道它们还在等；这个脚本就是
补那一次。它和守护进程里的通知走同一个幂等占位（task_effects 里 kind=sir_notice
按 任务+版本+state_seq 去重），所以：

* 已经发过当轮通知的任务不会再发（重复跑是安全的）；
* 和守护进程同时跑也不会各发一封；
* 只排草稿，不直接发信 —— 真正送达仍由 mail_bridge 按 Message-ID 去重后发出。
* dry-run 的待补发数按当前 (revision, state_seq) 尚未 committed 统计；
  planned/failed 占位也计入，但本脚本不会清除占位或承诺自动重试成功。
* 写草稿须由数据目录属主运行；异属主 dry-run 仅以只读模式打开现有账本。

Stop nothing, start nothing, change no task state: the script only writes outbox
drafts plus one 'sir_notice' event per pause.

用法：
    python scripts/sir_notice_backfill.py                 # 用 JARVIS_DATA_ROOT
    python scripts/sir_notice_backfill.py --data-root /var/lib/jarvis/loop-data
    python scripts/sir_notice_backfill.py --dry-run        # 只报有多少条要补
"""

from __future__ import annotations

# Direct script execution must also find the shared product layout.
import sys as _site_sys
from pathlib import Path as _SitePath

_site_repo = next(
    p for p in _SitePath(__file__).resolve().parents if (p / "packaging/site_paths.py").is_file()
)
_site_sys.path.insert(0, str(_site_repo / "packaging"))
import argparse  # noqa: E402
import hashlib  # noqa: E402
import os  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402

from site_paths import site_path as _site_path  # noqa: E402

PACKAGING = Path(__file__).resolve().parents[1] / "packaging"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="给停在 waiting_sir 的任务补发确认邮件")
    parser.add_argument(
        "--data-root",
        default=os.environ.get("JARVIS_DATA_ROOT", _site_path("/var/lib/jarvis/loop-data")),
    )
    parser.add_argument("--dry-run", action="store_true", help="只统计要补几条，不写草稿")
    args = parser.parse_args(argv)

    sys.path.insert(0, str(PACKAGING))
    import task_workers

    root = Path(args.data_root)
    if not args.dry_run:
        try:
            owner = root.stat().st_uid
        except OSError as exc:
            print(f"无法检查数据目录属主：{root}（{type(exc).__name__}）", file=sys.stderr)
            return 2
        if owner != os.geteuid():
            print(
                f"数据目录属主 uid={owner} 与当前有效 uid={os.geteuid()} 不符，拒绝生成草稿。",
                file=sys.stderr,
            )
            return 2
    ledger = task_workers.open_ledger(root, readonly=args.dry_run)
    with ledger.connection() as db:
        waiting = db.execute(
            "SELECT task_id,revision,state_seq FROM tasks "
            "WHERE lane='background' AND state='waiting_sir' ORDER BY updated_at"
        ).fetchall()
        pending = 0
        for row in waiting:
            suffix = f"{row['revision']}:{row['state_seq']}"
            key = hashlib.sha256(
                f"{row['task_id']}|{row['revision']}|sir_notice|{suffix}".encode()
            ).hexdigest()
            if (
                db.execute(
                    "SELECT 1 FROM task_effects WHERE effect_key=? "
                    "AND kind='sir_notice' AND state='committed'",
                    (key,),
                ).fetchone()
                is None
            ):
                pending += 1
    if task_workers.sir_address() is None:
        print("没有配 JARVIS_SIR_EMAIL，或 JARVIS_SIR_CONFIRM_MAIL 是关的：一封都不补。")
        return 2
    if args.dry_run:
        written = []
    else:
        written = task_workers.notify_paused_tasks(ledger, root, backfill=True)
    print(f"waiting_sir={len(waiting)} 待补发={pending} 补发草稿={len(written)} 数据目录={root}")
    for path in written:
        print("  ", path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
