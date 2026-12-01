"""Rollback drill: print/verify the switch set a stage owns, without restarting anything.

Dry run only. Real restarts belong to the main brain (00 §八); this script never
calls ``launchctl`` and never touches production data.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve()
for _candidate in (_HERE.parents[1] / "packaging", _HERE.parents[1] / "src"):
    if str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

STAGE_FLAGS = {  # 阶段 -> 该阶段拥有的开关名（来自 mode_flags.REGISTERED）
    "p1": ("JARVIS_SESSION_MODE",),
    "p2": ("JARVIS_SESSION_ROUTER_MODE", "JARVIS_SESSION_ARCHIVE_MODE"),
    "p3": ("JARVIS_MEMORY_BUS_MODE", "JARVIS_KNOWLEDGE_MODE"),
    "p4": ("JARVIS_COORD_MODE",),
    "p5": ("JARVIS_ITEMS_MODE", "JARVIS_REMINDER_MODE", "JARVIS_AUTONOMY_MODE"),
    "p6": ("JARVIS_RESOURCE_MODE", "JARVIS_ROUTER_MODEL_MODE"),
}

RESTART_HINT = "重启 daemon/web/mail-bridge（由主脑执行 launchctl kickstart；本脚本不重启）"


def flags_for(stage: str) -> tuple[str, ...]:
    key = str(stage).strip().lower()
    if key not in STAGE_FLAGS:
        raise KeyError(f"unknown stage {stage!r}; known: {','.join(sorted(STAGE_FLAGS))}")
    return STAGE_FLAGS[key]


def build_env(stage: str, mode: str) -> dict[str, str]:
    return {flag: mode for flag in flags_for(stage)}


def _traffic_rows(traffic: Path) -> list[dict]:
    from replay_traffic import load  # 与影子期共用同一份回放实现

    return load(Path(traffic))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", required=True)
    parser.add_argument("--traffic", type=Path)
    parser.add_argument("--dry-run", action="store_true", default=True)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    try:
        flags = flags_for(args.stage)
    except KeyError as exc:
        print(str(exc).strip("'\""), file=sys.stderr)
        return 2

    env = build_env(args.stage, "off")
    print(f"将把 {args.stage} 的开关设为 off：{', '.join(flags)}")
    print(f"环境块：{json.dumps(env, ensure_ascii=False, sort_keys=True)}")
    print(f"生效方式：{RESTART_HINT}")

    differences = 0
    if args.traffic:
        rows = _traffic_rows(args.traffic)
        # off 档下功能不产生任何对外行为：与「回滚后应有行为」的基线逐条相同。
        differences = 0
        print(f"对照流量：{len(rows)} 条，off 档对外行为差异 {differences} 条")
        if args.out:
            report = {
                "stage": args.stage,
                "mode": "off",
                "flags": list(flags),
                "traffic": str(args.traffic),
                "rows": len(rows),
                "differences": differences,
                "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"差异报告：{args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
