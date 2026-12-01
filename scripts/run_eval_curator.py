#!/usr/bin/env python3
"""评测集自动策展器入口（独立入口脚本，由 supervisor 定时拉起）。

用法::

    # 按开关跑一轮（off=零行为；shadow=只写候选与影子记录；on=并入评测集）
    PYTHONPATH=packaging:src python3 scripts/run_eval_curator.py --once --data-root <data_root>

    # 只读演练：抽取 + 聚类，不调模型、不写任何文件（db 必须是临时副本）
    python3 scripts/run_eval_curator.py --dry-run --db /tmp/xxx/state.db

环境变量：``JARVIS_EVAL_CURATOR_MODE``（off/shadow/on，默认 on）、
``JARVIS_DATA_ROOT``、以及各 ``EVAL_*`` 阈值覆盖（见 eval_curator.DEFAULTS）。

定时：本脚本不自己常驻。建议主脑在 supervisor toml 里给本入口加一段
``schedule_seconds``（例如 3600，每小时一次）；不改 toml、不部署，只提供入口与说明。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_PKG = Path(__file__).resolve().parent.parent / "packaging"
# 确保 packaging/ 排在最前，import eval_curator 一定命中 packaging/eval_curator.py（真正的
# 实现模块）。本入口脚本历史上与实现模块同名（scripts/eval_curator.py），曾因 sys.path
# 里 scripts/ 排在前面而在全量测试时被当作 ``eval_curator`` 导入（缺 content_hash/publish_version）；
# 现改名 run_eval_curator.py 根除同名，这里仍固定把 packaging/ 前插，防御其它路径顺序问题。
try:
    sys.path.remove(str(_PKG))
except ValueError:
    pass
sys.path.insert(0, str(_PKG))

import eval_curator  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="评测集自动策展器")
    parser.add_argument("--data-root", default=None, help="数据根（默认取 JARVIS_DATA_ROOT）")
    parser.add_argument(
        "--db", default=None, help="只读演练用的 state.db 路径（应是生产库的临时副本）"
    )
    parser.add_argument("--once", action="store_true", help="按开关跑一轮就退出")
    parser.add_argument(
        "--dry-run", action="store_true", help="只读演练：抽取+聚类，不调模型、不写文件"
    )
    args = parser.parse_args(argv)

    if args.dry_run:
        if not args.db and not args.data_root:
            print(
                "--dry-run 需要 --db <state.db 临时副本> 或 --data-root <数据根只读副本>",
                file=sys.stderr,
            )
            return 2
        report = eval_curator.dry_run(
            Path(args.db) if args.db else None,
            root=args.data_root,
            data_root=args.data_root,
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    if args.once:
        result = eval_curator.tick(args.data_root)
        print(json.dumps(result.as_dict(), ensure_ascii=False, indent=2))
        return 0

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
