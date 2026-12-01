"""全量红清点：**每个文件一个独立进程**（避免跨文件污染），只报失败数与失败用例名。

用法：python3 scripts/full_red_inventory.py [输出文件]
"""

from __future__ import annotations

import glob
import os
import re
import subprocess
import sys
from pathlib import Path

BASE = Path("/Volumes/扩展硬盘/软件开发/JARVIS")
WORK = BASE / "work/mac-local"
PY = BASE / ".venv/bin/python3"


def main() -> int:
    out_path = Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/red_inventory.txt")
    files = sorted(p for p in glob.glob(str(WORK / "packaging" / "test_*.py")))
    env = dict(os.environ)
    env["TMPDIR"] = "/tmp/jarvis-tests"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    Path("/tmp/jarvis-tests").mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    red = 0
    for path in files:
        name = os.path.basename(path)
        proc = subprocess.run(
            [
                str(PY),
                "-m",
                "pytest",
                "-q",
                "-p",
                "no:cacheprovider",
                "--no-header",
                "--tb=no",
                "-rf",
                name,
            ],
            cwd=str(WORK / "packaging"),
            env=env,
            capture_output=True,
            text=True,
        )
        out = proc.stdout + proc.stderr
        passed = re.search(r"(\d+) passed", out)
        failed = re.search(r"(\d+) failed", out)
        skipped = re.search(r"(\d+) skipped", out)
        n_failed = int(failed.group(1)) if failed else 0
        summary = (
            f"passed={passed.group(1) if passed else '0'} failed={n_failed} "
            f"skipped={skipped.group(1) if skipped else '0'}"
        )
        if n_failed or proc.returncode not in (0, 5):
            red += 1
            lines.append(f"RED {name:<46} {summary}")
            for line in out.splitlines():
                if line.startswith("FAILED"):
                    lines.append("      " + line[:140])
        else:
            lines.append(f"ok  {name:<46} {summary}")
        out_path.write_text("\n".join(lines), encoding="utf-8")
    lines.append("")
    lines.append(f"红文件数 {red} / 总文件 {len(files)}")
    out_path.write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines[-3:]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
