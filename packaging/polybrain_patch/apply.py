#!/usr/bin/env python3
"""Apply the JARVIS PolyBrain source patch to a staged skill tree.

Upstream PolyBrain (GPL-3.0, LatticeAG) is installed from a pristine source tree
into ``<home>/skills_md/polybrain/``.  JARVIS must not edit that tree in place,
so the fixes live here instead and the installer applies them to the *staged*
copy right before ``import_skill`` computes the tree sha256.

Contract:

*   ``PATCHES.json`` is the single source of truth.  Every entry pins the exact
    upstream sha256 it was written against and the exact sha256 of the result.
    A different upstream file (upstream released a new version, or somebody
    hand-edited the source tree) raises ``PatchError`` instead of silently
    overwriting it — the patch must be rebased deliberately.
*   Re-applying is idempotent: a file that already matches ``patched_sha256``
    is left alone.  The installer stays re-runnable.
*   ``apply_to`` works on any directory, so tests can run it on a copy and the
    installer can run it on its staging tree.

Usage:
    python -m packaging.polybrain_patch.apply <staged-skill-dir>
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

PATCH_DIR = Path(__file__).resolve().parent
MANIFEST_PATH = PATCH_DIR / "PATCHES.json"


class PatchError(RuntimeError):
    """Upstream tree does not match what this patch was written against."""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_tree(root: Path) -> str:
    """Stable digest of a directory: sorted relative paths + file bytes.

    Matches ``packaging.skill_markdown``'s intent (content only, no mtimes) so
    the value can be compared with an installed ``record.sha256``.
    """
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        rel = path.relative_to(root).as_posix()
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def load_manifest(path: Path | None = None) -> dict[str, Any]:
    return json.loads((path or MANIFEST_PATH).read_text(encoding="utf-8"))


def apply_to(skill_tree: Path, manifest_path: Path | None = None) -> dict[str, Any]:
    """Apply every patch entry to ``skill_tree``; return a summary dict."""
    tree = Path(skill_tree)
    if not tree.is_dir():
        raise PatchError(f"目标不是目录：{tree}")

    manifest = load_manifest(manifest_path)
    results: list[dict[str, Any]] = []
    for entry in manifest["files"]:
        rel = entry["path"]
        target = tree / rel
        payload = PATCH_DIR / entry["payload"]
        if not payload.is_file():
            raise PatchError(f"补丁载荷缺失：{payload}")
        if sha256_file(payload) != entry["patched_sha256"]:
            raise PatchError(
                f"补丁载荷被改动过：{payload} 的 sha256 与 PATCHES.json 不一致"
            )

        if target.is_file():
            current = sha256_file(target)
            if current == entry["patched_sha256"]:
                results.append({"path": rel, "action": "unchanged"})
                continue
            if entry["mode"] != "replace":
                raise PatchError(f"{rel} 已存在，但补丁期望新建（mode={entry['mode']}）")
            if current != entry["upstream_sha256"]:
                raise PatchError(
                    f"上游文件已变化，拒绝打补丁：{rel}\n"
                    f"  期望 upstream sha256={entry['upstream_sha256']}\n"
                    f"  实际            sha256={current}\n"
                    "  上游可能升级了，请把补丁重做到新版本上并更新 PATCHES.json。"
                )
        elif entry["mode"] == "replace":
            raise PatchError(f"上游文件不存在：{rel}（补丁期望替换它）")

        existed = target.is_file()
        payload_bytes = payload.read_bytes()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload_bytes)
        if sha256_file(target) != entry["patched_sha256"]:  # pragma: no cover - 写入后自检
            raise PatchError(f"写入后 sha256 不匹配：{rel}")
        results.append({"path": rel, "action": "patched" if existed else "created"})

    return {
        "skill": manifest["skill"],
        "version": manifest.get("version", ""),
        "applied": [r for r in results if r["action"] != "unchanged"],
        "unchanged": [r["path"] for r in results if r["action"] == "unchanged"],
    }


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("用法：python -m packaging.polybrain_patch.apply <staged-skill-dir>", file=sys.stderr)
        return 2
    try:
        summary = apply_to(Path(argv[1]))
    except PatchError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv))
