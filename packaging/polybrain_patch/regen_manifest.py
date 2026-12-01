#!/usr/bin/env python3
"""Regenerate ``packaging/polybrain_patch/PATCHES.json`` from the payload files.

Run after editing ``orchestrate.py`` or ``polybrain_evidence.py``:

    python packaging/polybrain_patch/regen_manifest.py

The manifest is the single source of truth for the installer: it pins the
pristine upstream sha256 (from ``upstream/orchestrate.py``) and the sha256 of
every file the patch writes.
"""

from __future__ import annotations

import hashlib
import json
import pathlib

HERE = pathlib.Path(__file__).resolve().parent
MANIFEST = HERE / "PATCHES.json"

SUMMARIES = {
    "scripts/orchestrate.py": (
        "超时保留已产出内容并标记 INCOMPLETE；研究/构建全空或全超时则失败退出写 FAILED.json，不再空跑合成；"
        "合成在核查之前执行，前置核查对象为研究阶段原始输出；toolsets 通过 -t 显式传给 hermes；"
        "prompt 走 --query-file（不再经 shell）；搜索/抓取改为编排器预取本地证据包。"
    ),
    "scripts/polybrain_evidence.py": (
        "JARVIS 新增模块：证据预取。复用 JARVIS packaging/search.py 的后端选择"
        "（有 key 用 DeepSeek Search/Fetch，否则 360/搜狗），把来源抓成本地快照供研究员阅读。"
    ),
}


def sha256_file(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> int:
    files = [
        {
            "path": "scripts/orchestrate.py",
            "mode": "replace",
            "payload": "orchestrate.py",
            "upstream_fixture": "upstream/orchestrate.py",
            "upstream_sha256": sha256_file(HERE / "upstream" / "orchestrate.py"),
            "patched_sha256": sha256_file(HERE / "orchestrate.py"),
            "summary": SUMMARIES["scripts/orchestrate.py"],
        },
        {
            "path": "scripts/polybrain_evidence.py",
            "mode": "create",
            "payload": "polybrain_evidence.py",
            "upstream_sha256": "",
            "patched_sha256": sha256_file(HERE / "polybrain_evidence.py"),
            "summary": SUMMARIES["scripts/polybrain_evidence.py"],
        },
    ]
    manifest = {
        "skill": "polybrain",
        "version": "jarvis-1",
        "upstream": {
            "project": "PolyBrain",
            "author": "LatticeAG",
            "license": "GPL-3.0",
            "entry": "scripts/orchestrate.py",
        },
        "files": files,
    }
    MANIFEST.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for entry in files:
        print(f"{entry['mode']:8s} {entry['path']}  {entry['patched_sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
