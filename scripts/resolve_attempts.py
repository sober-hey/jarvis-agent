#!/usr/bin/env python3
"""列出 / 解除"结果未知"的模型调用占位（launcher-attempts）。

为什么需要它：``task_executor.execute_task`` 每次派活前先写一个占位记录，
默认 ``after_unknown="refuse"``——同一个 task-executions/<配置> 根里只要
留着一个 ``started``/``unknown`` 的占位，之后这条路由上的**每一次**模型任务
都会被拒（"数据根有 N 个结果未知的调用"）。一次崩溃（超时、引擎文件缺失）
就等于把这条路由永久锁死，直到有人核对并清掉。2026-11-13 就是这样把记忆
蒸馏锁了 10 天。

本脚本只做一件事：把占位**标记为已核对**（``state=resolved`` + 备注），
不重发、不伪造结果；这是 chat_launcher.resolve_attempt 提供的语义。

用法：
  resolve_attempts.py --list                    # 打印所有未决占位（默认动作）
  resolve_attempts.py --resolve <id> --note "..."        # 解除一个
  resolve_attempts.py --resolve-all --note "..." --root-name 103406a8  # 按根批量
  resolve_attempts.py --json                    # 机器可读

数据根默认取 JARVIS_HOME/loop-data（可用 --data-root 覆盖）。
"""

from __future__ import annotations

# 脚本直接执行时也要能找到产品包（与 scripts/db_maintenance.py 同一写法）。
import sys as _site_sys
from pathlib import Path as _SitePath

_site_repo = next(
    p for p in _SitePath(__file__).resolve().parents if (p / "packaging/chat_launcher.py").is_file()
)
_site_sys.path.insert(0, str(_site_repo / "packaging"))

import argparse  # noqa: E402 - imports follow the site-path bootstrap above
import json  # noqa: E402 - imports follow the site-path bootstrap above
import os  # noqa: E402 - imports follow the site-path bootstrap above
import time  # noqa: E402 - imports follow the site-path bootstrap above
from pathlib import Path  # noqa: E402 - imports follow the site-path bootstrap above

UNRESOLVED = ("started", "unknown")


def attempt_dirs(data_root: Path) -> list[Path]:
    """主对话根 + 每个 task-executions/<配置> 根下自己的 launcher-attempts。"""
    dirs = [data_root / "launcher-attempts"]
    base = data_root / "task-executions"
    if base.is_dir():
        dirs.extend(sorted(base.glob("*/launcher-attempts")))
    return [d for d in dirs if d.is_dir()]


def scan(data_root: Path) -> list[dict[str, object]]:
    found: list[dict[str, object]] = []
    for directory in attempt_dirs(data_root):
        for path in sorted(directory.glob("*.json")):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                # 读不出来的占位同样会阻塞（unresolved_attempts 记 unreadable）。
                found.append(
                    {
                        "root": str(directory.parent),
                        "attempt_id": path.stem,
                        "state": "unreadable",
                        "age_hours": round((time.time() - path.stat().st_mtime) / 3600, 1),
                        "channel": None,
                    }
                )
                continue
            if not isinstance(record, dict) or record.get("state") not in UNRESOLVED:
                continue
            found.append(
                {
                    "root": str(directory.parent),
                    "attempt_id": str(record.get("attempt_id") or path.stem),
                    "state": record.get("state"),
                    "age_hours": round((time.time() - path.stat().st_mtime) / 3600, 1),
                    "channel": record.get("source_channel"),
                }
            )
    return found


def main(argv: list[str] | None = None) -> int:
    home = Path(os.environ.get("JARVIS_HOME", str(Path.home() / ".jarvis")))
    parser = argparse.ArgumentParser(description="列出/解除结果未知的模型调用占位")
    parser.add_argument("--data-root", type=Path, default=home / "loop-data")
    parser.add_argument("--list", action="store_true", help="只列出（默认动作）")
    parser.add_argument("--resolve", metavar="ATTEMPT_ID", help="解除一个占位")
    parser.add_argument("--resolve-all", action="store_true", help="解除选中的全部占位")
    parser.add_argument(
        "--root-name",
        metavar="PREFIX",
        help="只处理根目录名以此开头的占位（task-executions/<sha> 或 launcher-attempts）",
    )
    parser.add_argument("--note", default="", help="解除备注（写进占位记录，便于日后追溯）")
    parser.add_argument("--json", action="store_true", help="机器可读输出")
    args = parser.parse_args(argv)

    data_root = args.data_root.expanduser().absolute()
    if (args.resolve or args.resolve_all) and not args.note.strip():
        parser.error("解除占位必须用 --note 说明核对结论（例如：引擎未启动，无输出，未重发）")

    found = scan(data_root)
    if args.root_name:
        found = [item for item in found if Path(str(item["root"])).name.startswith(args.root_name)]
    if args.json and not (args.resolve or args.resolve_all):
        print(json.dumps(found, ensure_ascii=False, indent=2))
        return 0
    if not (args.resolve or args.resolve_all):
        if not found:
            print(f"没有未决占位：{data_root}")
            return 0
        print(f"未决占位 {len(found)} 个（{data_root}）：")
        for item in found:
            print(
                f"  {item['attempt_id']}  state={item['state']:<9} "
                f"{item['age_hours']:>7}h  channel={item['channel']}  root={Path(str(item['root'])).name}"
            )
        print(
            "\n核对后：--resolve <id> --note '...'  或  --resolve-all --note '...' [--root-name <前缀>]"
        )
        return 0

    if args.resolve:
        targets = [item for item in found if item["attempt_id"] == args.resolve]
        if not targets:
            print(f"未找到未决占位 {args.resolve}")
            return 2
    else:
        targets = found
    if not targets:
        print("没有需要解除的占位")
        return 0

    import chat_launcher

    failed = 0
    for item in targets:
        root = Path(str(item["root"]))
        try:
            chat_launcher.resolve_attempt(
                root, str(item["attempt_id"]), note=args.note.strip()[:500]
            )
            print(f"已解除 {item['attempt_id']}  root={root.name}")
        except Exception as exc:  # noqa: BLE001 - 单个失败不中断其余
            failed += 1
            print(f"解除失败 {item['attempt_id']}：{type(exc).__name__}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
