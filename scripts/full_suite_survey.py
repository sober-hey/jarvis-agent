"""全量测试清点：一个进程跑完整套，只输出"通过/失败"与失败用例清单。

用途：拿到确定的全量红清单（同一进程跑一遍就是 CI 的方式，不做重复登记）。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

BASE = Path("/Volumes/扩展硬盘/软件开发/JARVIS")
WORK = BASE / "work/mac-local"
PY = BASE / ".venv/bin/python3"


def main() -> int:
    env = dict(os.environ)
    env["TMPDIR"] = "/tmp/jarvis-tests"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    Path("/tmp/jarvis-tests").mkdir(parents=True, exist_ok=True)
    argv = [
        str(PY),
        "-m",
        "pytest",
        "packaging",
        "-q",
        "-p",
        "no:cacheprovider",
        "--no-header",
        "--tb=no",
        "-rf",
    ]
    proc = subprocess.run(argv, cwd=str(WORK), env=env, capture_output=True, text=True)
    out = proc.stdout + proc.stderr
    failed = [line for line in out.splitlines() if line.startswith("FAILED")]
    errors = [line for line in out.splitlines() if line.startswith("ERROR")]
    tail = [
        line
        for line in out.splitlines()
        if " passed" in line or " failed" in line or " error" in line
    ]
    files = sorted({line.split("::")[0].replace("FAILED ", "").strip() for line in failed + errors})
    print("SUMMARY:", tail[-1] if tail else "?")
    print("RED_FILES:", len(files))
    for name in files:
        print("  ", name)
    print("FAILED_COUNT:", len(failed))
    for line in failed + errors:
        print(line)
    return 0 if proc.returncode == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
