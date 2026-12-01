"""``workspace.write``: create, overwrite, append or patch one file.

Rules enforced here (and nowhere softer):

- exactly one relative path inside the job directory; ``paths.Workspace``
  refuses escapes, symlinks, hardlinks and non-regular files before this code
  ever opens anything;
- the previous content is snapshotted *before* the write, so a rollback is
  always a copy away — if the snapshot cannot be taken, nothing is written;
- append and patch require the file to exist; ``create`` requires it to be
  absent; ``overwrite`` accepts both;
- the resulting size is measured against ``max_output_bytes`` before writing,
  and ``Workspace.write`` re-reads and hash-checks what it wrote;
- text only: bytes are decoded as strict UTF-8, so a patch cannot be applied to
  a binary file by accident.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any

from ..contract import allowed_clause
from ..errors import TaskRejected
from ..live import archive_before_replace
from ..outcome import Outcome
from ..paths import split_relpath
from .unified_diff import PatchError, apply_patch

KIND = "workspace.write"

MODES = ("create", "overwrite", "append", "patch")
MAX_SNAPSHOT_NAME = 96
PARAM_KEYS = frozenset({"path", "mode", "content", "patch", "snapshot"})


def validate(params: Mapping[str, Any], *, max_output_bytes: int) -> None:
    unknown = set(params) - PARAM_KEYS
    if unknown:
        raise TaskRejected(
            "invalid_params",
            f"unknown params: {sorted(unknown)}" + allowed_clause(KIND),
        )
    path = params.get("path")
    if not isinstance(path, str) or not path:
        raise TaskRejected("invalid_path", "path is required")
    mode = params.get("mode", "overwrite")
    if mode not in MODES:
        raise TaskRejected("invalid_mode", f"mode must be one of {list(MODES)}")
    try:
        split_relpath(path)
    except TaskRejected as exc:
        # Refuse at submit time so the ledger records the attempt itself.
        raise TaskRejected(exc.code, exc.detail) from exc
    if mode == "patch":
        if not isinstance(params.get("patch"), str) or not params["patch"]:
            raise TaskRejected("invalid_params", "patch mode requires a non-empty patch")
        if "content" in params:
            raise TaskRejected("invalid_params", "patch mode does not accept content")
    else:
        if not isinstance(params.get("content"), str):
            raise TaskRejected("invalid_params", "content must be a string")
        if "patch" in params:
            raise TaskRejected("invalid_params", "patch is only valid with mode=patch")
    snapshot = params.get("snapshot", True)
    if not isinstance(snapshot, bool):
        raise TaskRejected("invalid_params", "snapshot must be a boolean")
    payload = params.get("patch") if mode == "patch" else params.get("content")
    body = payload.encode("utf-8") if isinstance(payload, str) else b""
    if len(body) > max_output_bytes:
        # Refuse at submit time: the ledger then records what was asked for,
        # rather than a size that was quietly clamped.
        raise TaskRejected(
            "max_output_bytes",
            f"payload is {len(body)} bytes, limit is {max_output_bytes}",
        )


def _snapshot_name(job_id: str, path: str, stamp_ms: int) -> str:
    slug = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in path).strip("._") or "file"
    if len(slug) > MAX_SNAPSHOT_NAME:
        slug = slug[-MAX_SNAPSHOT_NAME:]
    return f"snapshots/{job_id}-{stamp_ms}-{slug}.bak"


def run(ctx: Any) -> Outcome:
    params = ctx.params
    path = str(params["path"])
    mode = str(params.get("mode", "overwrite"))
    want_snapshot = bool(params.get("snapshot", True))

    ctx.guard()
    exists = ctx.workspace.exists(path)
    target = ctx.workspace.stat(path) if exists else None
    if mode == "create" and exists:
        raise TaskRejected("target_exists", path)
    if mode in {"append", "patch"} and not exists:
        raise TaskRejected("target_missing", path)

    stats: dict[str, int] = {}
    if mode == "patch":
        source_bytes = ctx.workspace.read(path, max_bytes=ctx.max_output_bytes)
        try:
            patched, stats = apply_patch(source_bytes.decode("utf-8"), str(params["patch"]))
        except UnicodeDecodeError as exc:
            raise TaskRejected("not_text", f"{path} is not UTF-8 text: {exc.reason}") from exc
        except PatchError as exc:
            raise TaskRejected(f"patch_{exc.code}", exc.detail or exc.code) from exc
        payload = patched.encode("utf-8")
        write_mode = "overwrite"
        final_size = len(payload)
    elif mode == "append":
        payload = str(params["content"]).encode("utf-8")
        write_mode = "append"
        final_size = (target.size if target else 0) + len(payload)
    else:
        payload = str(params["content"]).encode("utf-8")
        write_mode = mode  # "create" or "overwrite"
        final_size = len(payload)

    if not payload and write_mode != "append":
        # An empty overwrite is allowed (it truncates), an empty create is a
        # no-op, and an empty append changes nothing: record it as a refusal so
        # the caller does not believe something happened.
        raise TaskRejected("empty_payload", "content is empty")
    if final_size > ctx.max_output_bytes:
        raise TaskRejected("output_too_large", f"{final_size} > {ctx.max_output_bytes}")

    snapshot: dict[str, Any] | None = None
    if want_snapshot and target is not None:
        ctx.guard()
        dest = _snapshot_name(ctx.job_id, path, int(time.time() * 1000))
        try:
            saved = ctx.workspace.snapshot(path, dest)
        except TaskRejected as exc:
            # Refuse rather than write without a rollback copy.
            raise TaskRejected("snapshot_failed", f"{exc.code}: {exc.detail}") from exc
        snapshot = {"path": ctx.workspace.full(dest), "size": saved.size, "sha256": saved.sha256}

    ctx.guard()
    archive = archive_before_replace(ctx.job_dir / path) if ctx.release == "active" else None
    # 先写、后标记副作用：写租约冲突会在 write() 里先抛出（TaskFailure,
    # effect_applied=False），此时尚未 mark_effect，runner 现有失败路径据此把 job
    # 记为可重试失败而非「可能已执行」；真正的底层 I/O 错误仍走 runner 的
    # BaseException 分支，那里按 effect_applied=True 保守处理，不受此顺序影响。
    result = ctx.workspace.write(path, payload, mode=write_mode)
    ctx.mark_effect()
    stats_out: dict[str, Any] = {
        "path": ctx.workspace.full(path),
        "abs_path": str(ctx.job_dir / path),
        "mode": mode,
        "created": result.created,
        "size_before": result.size_before,
        "size_after": result.size_after,
        "sha256_before": result.sha256_before,
        "sha256_after": result.sha256_after,
        "snapshot": snapshot,
        "archive": archive,
    }
    if stats:
        stats_out["patch"] = stats
    return Outcome(result=stats_out, output_bytes=final_size, effect_applied=True)
