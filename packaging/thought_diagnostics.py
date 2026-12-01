"""Opt-in capture of rejected thought responses (diagnostics only).

The ledger records *why* a thought response was rejected, never the model text,
so a rejection reason such as ``Relevance belief outside current candidates``
cannot be traced back to what the model actually wrote. This module closes that
gap without changing any validation decision:

* it is inert unless ``<data root>/thought-diagnostics.flag`` exists, so a
  default install writes nothing and the failure path stays as cheap as before;
* it appends one JSON line per rejection to
  ``<data root>/rejected-thoughts.jsonl`` and keeps only the newest
  :data:`MAX_RECORDS` lines, so a long-running daemon cannot grow the file;
* every failure inside this module is swallowed: diagnostics must never turn a
  rejected round into a crashed round.

The captured text is model output, not user data, and is stored beside the mind
ledger with owner-only permissions. Nothing here is read by the runtime: it is
review material for humans.
"""

from __future__ import annotations

import fcntl
import json
import os
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from product_home import safe_absolute

FLAG_NAME = "thought-diagnostics.flag"
LOG_NAME = "rejected-thoughts.jsonl"
MAX_RECORDS = 200
# One response larger than this is already far outside any accepted shape; the
# head and tail are what identify a malformed envelope or a missing delimiter.
MAX_TEXT_CHARS = 65536
MAX_IDS = 80


def flag_path(root: Path) -> Path:
    return safe_absolute(root / FLAG_NAME)


def log_path(root: Path) -> Path:
    return safe_absolute(root / LOG_NAME)


def enabled(root: Path) -> bool:
    """True only when the operator created the flag file inside a safe root."""
    try:
        return flag_path(root).is_file()
    except (OSError, ValueError):
        return False


def _ids(rows: Iterable[Any], key: str) -> dict[str, Any]:
    values: list[str] = []
    for raw in rows:
        if isinstance(raw, Mapping):
            row = cast(Mapping[str, Any], raw)
            value = row.get(key)
            if isinstance(value, str):
                values.append(value)
    return {"values": values[:MAX_IDS], "total": len(values)}


def summarise_context(context: Mapping[str, Any]) -> dict[str, Any]:
    """Keep the identifying ids a rejection can be judged against, nothing else.

    The request view can be tens of kilobytes of instructions and prose; only the
    ids decide whether a model invented a reference or merely echoed a row the
    runtime advertised as background.
    """
    cached: list[list[Any]] = []
    for raw in context.get("cached_relevance", []):
        if isinstance(raw, Mapping):
            row = cast(Mapping[str, Any], raw)
            cached.append([row.get("belief_id"), row.get("capability_id")])
    return {
        "relevance_candidates": _ids(context.get("relevance_candidates", []), "belief_id"),
        "beliefs": _ids(context.get("beliefs", []), "belief_id"),
        "capabilities": _ids(context.get("capabilities", []), "id"),
        "unresolved_questions": _ids(context.get("unresolved_questions", []), "question_id"),
        "cached_relevance": {"values": cached[:MAX_IDS], "total": len(cached)},
        "context_omitted": dict(context.get("context_omitted", {})),
    }


def record_rejection(
    root: Path,
    *,
    call_id: str,
    round_number: int,
    field: str,
    error_type: str,
    reason: str,
    text: str,
    context: Mapping[str, Any] | None = None,
) -> bool:
    """Append one rejection record; return whether it was written."""
    payload: dict[str, Any] = {
        "ts": datetime.now(UTC).isoformat(timespec="seconds"),
        "call_id": call_id,
        "round": round_number,
        "field": field,
        "error_type": error_type,
        "reason": reason[:200],
        "text_chars": len(text),
        "text": text[:MAX_TEXT_CHARS],
        "truncated": len(text) > MAX_TEXT_CHARS,
    }
    if context is not None:
        payload["context"] = summarise_context(context)
    return append(root, payload)


def append(root: Path, payload: Mapping[str, Any]) -> bool:
    if not enabled(root):
        return False
    try:
        path = log_path(root)
        line = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode() + b"\n"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            os.write(fd, line)
            os.fsync(fd)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        _trim(path, MAX_RECORDS)
        return True
    except (OSError, ValueError, TypeError):
        return False


def _trim(path: Path, keep: int) -> None:
    """Ring-buffer the capture file: keep the newest ``keep`` lines."""
    try:
        with open(path, "rb") as handle:
            lines = handle.readlines()
    except OSError:
        return
    if len(lines) <= keep:
        return
    temporary = path.with_name(path.name + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, b"".join(lines[-keep:]))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(temporary, path)


def self_evaluate() -> dict[str, object]:
    """Static description only; reads no flag file, log, clock or model."""
    return {
        "module": "thought_diagnostics",
        "flag": FLAG_NAME,
        "log": LOG_NAME,
        "max_records": MAX_RECORDS,
        "mode": "append-only ring buffer; the runtime never reads it back",
        "failures": "swallowed (OSError/ValueError/TypeError -> False)",
    }
