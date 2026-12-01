#!/usr/bin/env python3
"""Codex 线路探针：由 systemd timer 每 5 分钟触发，到点才真探。

节奏由状态文件里的 ``next_probe_at`` 决定：available 不探，exhausted/unknown 按
``JARVIS_CODEX_PROBE_MINUTES``（默认 30，下限 5）。锁保证同时只有一个探测。
官方自报的恢复时刻只记录，不参与判断。

用法::

    python -B scripts/codex_line_probe.py [--data-root DIR] [--json]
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
import json  # noqa: E402
import os  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402

from site_paths import site_path as _site_path  # noqa: E402


def _add_siblings() -> None:
    here = Path(__file__).resolve().parent
    for candidate in (here, here.parent, here.parent / "packaging"):
        if (candidate / "codex_line.py").is_file():
            sys.path.insert(0, str(candidate))
            return


def main(argv: list[str] | None = None) -> int:
    _add_siblings()
    import codex_line

    parser = argparse.ArgumentParser(description="Codex line availability probe")
    parser.add_argument(
        "--data-root",
        default=os.environ.get("JARVIS_DATA_ROOT", _site_path("/var/lib/jarvis/loop-data")),
    )
    parser.add_argument("--json", action="store_true", help="print the resulting state as JSON")
    args = parser.parse_args(argv)
    if os.geteuid() == 0:
        print("codex-line probe must run as jarvis, not root", file=sys.stderr)
        return 2

    result = codex_line.probe(args.data_root)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    else:
        print(
            "codex-line state={state} checked={checked} skipped={skipped} next={next_probe_at}".format(
                state=result.get("state"),
                checked=result.get("checked"),
                skipped=result.get("skipped"),
                next_probe_at=result.get("next_probe_at"),
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
