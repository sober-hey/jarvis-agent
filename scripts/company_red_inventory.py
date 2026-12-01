"""公司流水线相关测试的红清点：每文件独立进程，增量写结果。"""

from __future__ import annotations

import glob
import os
import re
import subprocess
import sys
from pathlib import Path

BASE = Path("/Volumes/扩展硬盘/软件开发/JARVIS")
PKG = BASE / "work/mac-local/packaging"
PY = BASE / ".venv/bin/python3"
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/red_company.txt")

PATTERNS = ("test_golive_*.py", "test_redteam_*.py", "test_ceo*.py", "test_company_*.py")


def main() -> int:
    env = dict(os.environ)
    env["TMPDIR"] = "/tmp/jarvis-tests"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    Path("/tmp/jarvis-tests").mkdir(parents=True, exist_ok=True)
    files = sorted({p for pattern in PATTERNS for p in glob.glob(str(PKG / pattern))})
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
            cwd=str(PKG),
            env=env,
            capture_output=True,
            text=True,
        )
        out = proc.stdout + proc.stderr
        failed = re.search(r"(\d+) failed", out)
        passed = re.search(r"(\d+) passed", out)
        skipped = re.search(r"(\d+) skipped", out)
        n_failed = int(failed.group(1)) if failed else 0
        summary = (
            f"passed={passed.group(1) if passed else '0'} failed={n_failed} "
            f"skipped={skipped.group(1) if skipped else '0'}"
        )
        if n_failed or proc.returncode not in (0, 5):
            red += 1
            lines.append(f"RED {name:<42} {summary}")
            for line in out.splitlines():
                if line.startswith("FAILED"):
                    lines.append("      " + line[:150])
        else:
            lines.append(f"ok  {name:<42} {summary}")
        OUT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    lines.append(f"红文件 {red} / 共 {len(files)}")
    OUT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(lines[-1])
    return 0


if __name__ == "__main__":
    sys.exit(main())
