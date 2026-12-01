#!/usr/bin/env python3
"""装完技能后的真实冒烟（Linux）。

用法：
    PYTHONPATH=packaging /usr/bin/python3.11 scripts/smoke_skills_linux.py \
        --home /var/tmp/jarvisdev-skills-home [--repo /opt/jarvis-dev-skills]

做四件事：
1. 走 ToolRouter 的 skill_list，确认四个技能都被索引到；
2. 走 ToolRouter 的 skill_read，读每个技能的 SKILL.md 正文与一个 references 文件；
3. 直接执行 humanities 的 scripts/search.py --list-sources（非沙箱执行，验证脚本没坏）；
4. 造一个只含假密钥的本地 git 仓库，用 gitsec 的 run.sh audit-all 真扫一遍（不需要 token）。

退出码 0 表示全部通过；任何一步不符合预期即非零退出。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess

# 已批准技能目录按整棵树 sha256 校验：运行脚本生成 __pycache__ 就会让技能失效（2026-10-27 实际发生）。
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
import sys
import tempfile
from pathlib import Path

FAILS: list[str] = []


def check(cond: bool, msg: str) -> None:
    print(("  [ok] " if cond else "  [FAIL] ") + msg)
    if not cond:
        FAILS.append(msg)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--home", required=True, type=Path, help="JARVIS_HOME（安装器用的同一个）")
    ap.add_argument(
        "--repo",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="仓库根，用于 import packaging/",
    )
    ap.add_argument("--work", type=Path, default=None, help="临时工作目录（默认自动建）")
    args = ap.parse_args()

    home: Path = args.home.resolve()
    sys.path.insert(0, str(args.repo / "packaging"))
    from tool_router import ToolRouter  # noqa: E402

    (home / "workspace").mkdir(parents=True, exist_ok=True)
    router = ToolRouter(
        allowed_roots=[home / "workspace"],
        data_root=home,
        skills_md_root=home / "skills_md",
    )

    print("== 1. skill_list ==")
    r = router.route("skill_list", {})
    listed = [s["name"] for s in (r.get("result") or {}).get("skills", [])]
    print("  " + json.dumps(listed, ensure_ascii=False))
    for name in ("humanities-thesis", "polybrain", "anatomy", "gitsec"):
        check(name in listed, f"{name} 出现在 skill_list 里")

    print("== 2. skill_read ==")
    for name in ("humanities-thesis", "polybrain", "anatomy", "gitsec"):
        res = router.route("skill_read", {"name": name}).get("result") or {}
        body = res.get("content") or ""
        check(
            res.get("status") == "ok" and len(body) > 500,
            f"{name} 正文可读（status={res.get('status')}, {len(body.encode())} bytes）",
        )
    for name, ref in (
        ("anatomy", "references/webgl.md"),
        ("humanities-thesis", "references/literature-review.md"),
    ):
        res = router.route("skill_read", {"name": name, "path": ref}).get("result") or {}
        check(
            res.get("status") == "ok" and len(res.get("content") or "") > 100, f"{name}/{ref} 可读"
        )
    res = router.route("skill_read", {"name": "no-such-skill"}).get("result") or {}
    check(res.get("status") == "skill_not_found", "未装技能返回 skill_not_found")

    print("== 3. humanities scripts/search.py（直接执行，非 JARVIS 沙箱）==")
    search = home / "skills_md/humanities-thesis/active/scripts/search.py"
    p = subprocess.run(
        [sys.executable, "-B", str(search), "--list-sources"],
        capture_output=True,
        text=True,
        timeout=180,
    )
    tail = (p.stdout or p.stderr).strip().splitlines()
    print("  " + (tail[0] if tail else "<无输出>"))
    check(
        p.returncode == 0 and "已配置" in (p.stdout or ""),
        "search.py --list-sources 正常列出数据源",
    )

    print("== 4. gitsec run.sh 真扫本地仓库（不需要 token）==")
    work = args.work or Path(tempfile.mkdtemp(prefix="skills-smoke-"))
    work.mkdir(parents=True, exist_ok=True)
    repo = work / "localrepo"
    if repo.exists():
        shutil.rmtree(repo)
    (repo / "app").mkdir(parents=True)
    aws_key = "AKIAIOSFODNN7EXAMPLE"  # fake  # AWS 文档示例假密钥，只用于让检测器命中
    # AWS 官方文档里的示例假密钥，检测器应命中
    (repo / "app/config.py").write_text(
        f'AWS_ACCESS_KEY_ID = "{aws_key}"\n'
        'AWS_SECRET_ACCESS_KEY = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=dev@example.invalid",
            "-c",
            "user.name=dev",
            "commit",
            "-qm",
            "fixture",
        ],
        cwd=repo,
        check=True,
    )
    out = work / "gitsec-out"
    if out.exists():
        shutil.rmtree(out)
    p = subprocess.run(
        [
            str(home / "external-tools/gitsec/run.sh"),
            "audit-all",
            "--local-repo",
            str(repo),
            "--out-folder",
            str(out),
            "--format",
            "html",
        ],
        capture_output=True,
        text=True,
        timeout=900,
    )
    log = (p.stdout or "") + (p.stderr or "")
    print(
        "  "
        + " | ".join(part.strip() for part in log.splitlines() if "secrets" in part.lower())[:200]
    )
    reports = sorted(x.name for x in out.glob("*")) if out.exists() else []
    print("  产物：" + str(reports))
    check(p.returncode == 0, "audit-all 退出码 0")
    check(bool(reports), "audit-all 写出报告文件")
    check("Found 2 secrets" in log or "Secret findings: 2" in log, "检出预埋的 2 个假密钥")

    print("\n结果：" + ("全部通过" if not FAILS else f"{len(FAILS)} 项失败"))
    for f in FAILS:
        print("  - " + f)
    return 0 if not FAILS else 1


if __name__ == "__main__":
    raise SystemExit(main())
