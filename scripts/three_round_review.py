"""三轮评审：每轮一个全新进程，跑同一组文件；任一轮非全绿即不通过。

为什么每轮要独立进程：`subprocess_env.known_credential_values()` 是进程级登记表，
同一个测试在**同一解释器里跑第二遍**会看到上一遍登记过的秘密，从而误报
（payload 里那一长串并不是泄漏，是同一个进程的累加）。评审必须按 CI 的方式跑。
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

BASE = Path("/Volumes/扩展硬盘/软件开发/JARVIS")
WORK = BASE / "work/mac-local"
PY = BASE / ".venv/bin/python3"

FILES = [
    "packaging/test_company_self_evaluate_fixtures.py",
    "packaging/test_ceo.py",
    "packaging/test_anthropic_relay.py",
    "packaging/test_ceo_relay_line.py",
    "packaging/test_bounded_wiring.py",
    "packaging/test_absorb_memory.py",
    "packaging/test_absorb.py",
    "packaging/test_redteam_gate.py",
    "packaging/test_golive_r13.py",
    "packaging/test_golive_r22.py",
    "packaging/test_media_wiring.py",
    "packaging/test_product_config.py",
    "packaging/test_owner_rules_20261122.py",
    "packaging/test_k1_sir_escalation.py",
    "packaging/test_k1_approval_outbox.py",
    "packaging/test_k1_review_wiring.py",
    "packaging/test_k1_review_identity.py",
    "packaging/test_memory_distiller.py",
    "packaging/test_attempt_reconcile.py",
    "packaging/test_senses_digest_cache.py",
]

ROUNDS = 3


def run_round(index: int) -> tuple[bool, str]:
    env = dict(os.environ)
    env["TMPDIR"] = "/tmp/jarvis-tests"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    Path("/tmp/jarvis-tests").mkdir(parents=True, exist_ok=True)
    argv = [
        str(PY),
        "-m",
        "pytest",
        "-q",
        "-p",
        "no:cacheprovider",
        "--no-header",
        "--tb=line",
        *FILES,
    ]
    proc = subprocess.run(argv, cwd=str(WORK), env=env, capture_output=True, text=True)
    out = proc.stdout + proc.stderr
    passed = re.search(r"(\d+) passed", out)
    failed = re.search(r"(\d+) failed", out)
    summary = (
        f"passed={passed.group(1) if passed else '0'} "
        f"failed={failed.group(1) if failed else '0'} exit={proc.returncode}"
    )
    reds = [
        line for line in out.splitlines() if line.startswith("FAILED") or line.startswith("ERROR")
    ]
    ok = proc.returncode == 0
    return ok, summary + ("\n  " + "\n  ".join(reds[:12]) if reds else "")


def main() -> int:
    print(f"评审文件 {len(FILES)} 个，连续 {ROUNDS} 轮")
    green_streak = 0
    for index in range(1, ROUNDS + 1):
        ok, summary = run_round(index)
        print(f"第 {index} 轮：{'全绿 ✅' if ok else '有红 ❌'} {summary}")
        if ok:
            green_streak += 1
        else:
            green_streak = 0
        if green_streak >= ROUNDS:
            print(f"结论：连续 {ROUNDS} 轮全绿，可以放行。")
            return 0
    print(f"结论：未达成连续 {ROUNDS} 轮全绿（当前连续 {green_streak} 轮）。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
