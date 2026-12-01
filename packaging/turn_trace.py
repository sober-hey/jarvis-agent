#!/usr/bin/env python3
"""Turn-trace: what each model call actually saw, for post-hoc review (F5).

Storage design adapted from GDDXX-Jarvis's ``src/core/runtime/turn-trace.js``
(MIT): record every model round (messages the model actually received,
its reply, reasoning if any, token usage, timing, outcome), keep it on disk
in a bounded, rotating store, and never let a recording failure touch the
model turn itself.

Recording lives on the PARENT side (chat_launcher.py), not inside the
isolated engine-venv child (chat_entry.py). chat_entry only writes a small,
capped, ephemeral per-call capture file directly under the data root (same
privilege/pattern as its existing ``capture_request``) and hands back a
short opaque reference; chat_launcher reads that file once, applies the
project's existing credential-substring guard plus ``subprocess_env``
redaction, and is the only place that ever appends to the durable,
attempt_id-keyed store this module manages. That split keeps the isolated
child free of any new import and keeps the one authoritative credential
check in the process that already owns the real API key.

Privacy/safety:
  - Storage lives under the private (0700) data root; every trace file is
    0600.
  - A record containing the literal credential string is dropped whole (not
    redacted), and counted via a rate-limited warning -- never partially
    written.
  - Every recorded string also passes through ``subprocess_env.redact_value``
    for defense in depth against any other ambient-looking secret.
  - Per-record size is capped (``MAX_RECORD_BYTES``); oversize records are
    replaced by a small stub noting the drop, never a truncated/corrupt JSON
    line.
  - Total on-disk size is bounded (``MAX_TOTAL_BYTES``) via file rotation,
    and rotated files older than ``retention_days()`` are purged
    opportunistically.
  - ``JARVIS_TURN_TRACE=off`` disables recording entirely (zero writes to
    the durable store). Default is ``shadow``: this records only diagnostic
    metrics (attempt_id, phase, route, timings, token usage, status,
    message count/bytes, credential filter hits) WITHOUT any message content,
    response text, or reasoning text -- satisfying diagnostics while keeping
    user content off disk. ``JARVIS_TURN_TRACE=on`` enables full-content
    recording for complete replay.
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal, cast

import subprocess_env

Report = dict[str, Any]
TraceMode = Literal["off", "shadow", "on"]

_LOG = logging.getLogger(__name__)

ENV_MODE: Final = "JARVIS_TURN_TRACE"
ENV_RETENTION_DAYS: Final = "JARVIS_TURN_TRACE_DAYS"

DEFAULT_RETENTION_DAYS: Final = 7
MAX_RETENTION_DAYS: Final = 365

# Per-record cap (one JSONL line). A record larger than this is replaced by
# a tiny stub noting the drop rather than written truncated/corrupt.
MAX_RECORD_BYTES: Final = 256 * 1024
# Per-field cap applied to big free-text fields (messages content, reply,
# reasoning) before the record-level cap above is even checked.
MAX_FIELD_BYTES: Final = 48 * 1024
# Rotate the active file once it exceeds this; keep total on-disk size
# bounded by deleting the oldest rotated file once the directory as a whole
# exceeds MAX_TOTAL_BYTES.
MAX_FILE_BYTES: Final = 10 * 1024 * 1024
MAX_TOTAL_BYTES: Final = 50 * 1024 * 1024

DIR_NAME: Final = "turn-traces"
CURRENT_NAME: Final = "current.jsonl"
# A judge result that arrives after the turn's own trace row was written is
# appended as a SEPARATE line carrying this ``record_kind``. Readers that
# count model calls (``list_summaries``, cost_ledger) must not treat the
# backfill line as another call: it has ``phase="judge"`` (unpriced) and is
# filtered out of the per-call summary list, while ``get_detail`` keeps it so
# one attempt's whole story stays readable.
RECORD_KIND_JUDGE_BACKFILL: Final = "judge_backfill"
JUDGE_PHASE: Final = "judge"

# Shared literal with chat_entry.py's own ephemeral per-call capture
# directory. chat_entry cannot import this module (isolated child, stdlib
# only), so the name is duplicated there with a comment pointing back here.
RAW_CAPTURE_DIR_NAME: Final = "turn-trace-raw"

_TRACE_ID_PATTERN = re.compile(r"[a-zA-Z0-9_-]{1,80}")

_WARN_INTERVAL_SECONDS: Final = 60.0
_last_warning_at = 0.0
_dropped_for_credential = 0


def _warn(message: str) -> None:
    global _last_warning_at
    now = time.monotonic()
    if now - _last_warning_at >= _WARN_INTERVAL_SECONDS:
        _last_warning_at = now
        _LOG.warning(message)


def mode() -> TraceMode:
    """``shadow`` by default; set ``JARVIS_TURN_TRACE=on`` to record full content, or ``off`` to disable entirely.

    ``shadow`` records only metrics (attempt_id, phase, route, timings, token usage,
    status, message count/bytes, credential filter hits) without any message/reply/reasoning
    content. This satisfies diagnostic needs while keeping user content off disk.
    """
    value = os.environ.get(ENV_MODE, "shadow").strip().lower()
    if value in ("off", "shadow", "on"):
        return value
    _LOG.warning("%s_unknown_value fallback=shadow", ENV_MODE)
    return "shadow"


def retention_days() -> int:
    raw = os.environ.get(ENV_RETENTION_DAYS, "").strip()
    try:
        days = int(raw) if raw else DEFAULT_RETENTION_DAYS
    except ValueError:
        days = DEFAULT_RETENTION_DAYS
    if not 1 <= days <= MAX_RETENTION_DAYS:
        return DEFAULT_RETENTION_DAYS
    return days


def _trace_dir(root: Path) -> Path:
    return root / DIR_NAME


def _private_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.stat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise ValueError("turn-trace directory must be a private 0700 directory")
    return path


def _cap_text(value: object, limit: int = MAX_FIELD_BYTES) -> object:
    if not isinstance(value, str):
        return value
    encoded = value.encode("utf-8", "surrogatepass")
    if len(encoded) <= limit:
        return value
    return encoded[:limit].decode("utf-8", "ignore") + "…[turn_trace_truncated]"


def _cap_messages(value: object) -> object:
    if not isinstance(value, list):
        return value
    items = cast("list[object]", value)
    capped: list[object] = []
    for item in items:
        if isinstance(item, dict) and "content" in item:
            fields = cast("dict[str, object]", item)
            replaced: dict[str, object] = dict(fields)
            replaced["content"] = _cap_text(fields["content"])
            capped.append(replaced)
            continue
        capped.append(cast("object", item))
    return capped


def record(root: Path, entry: Report, *, secret: str | None = None) -> bool:
    """Append one trace record. Never raises; returns whether it was written.

    ``secret`` is the live model API key (or any other credential the
    caller wants hard-guarded): if its literal value appears anywhere in the
    serialized record, the ENTIRE record is dropped (not redacted) and the
    drop is counted. This mirrors chat_launcher's existing
    ``key in stdout``-style substring checks rather than introducing a new
    credential policy.

    In ``shadow`` mode (the default), only metrics are recorded -- no message
    content, response text, or reasoning text. Use ``JARVIS_TURN_TRACE=on``
    to record full content for full replay, or ``off`` to disable entirely.
    """
    global _dropped_for_credential
    current_mode = mode()
    if current_mode == "off":
        return False
    if current_mode == "shadow":
        try:
            return _record_shadow(root, entry)
        except Exception:
            _warn("turn_trace_record_failed")
            return False
    try:
        return _record(root, entry, secret)
    except Exception:
        _warn("turn_trace_record_failed")
        return False


def record_judge_backfill(
    root: Path,
    *,
    attempt_id: str,
    judge: Report,
    secret: str | None = None,
    elapsed_ms: float | None = None,
    source_channel: str | None = None,
) -> bool:
    """Append ONE extra line carrying a late judge result for an existing attempt.

    The turn's own row lands before the classifier answers, so its ``judge``
    field can be missing. Nothing about the original row is rewritten,
    truncated or reordered: this is a fresh append to ``current.jsonl`` (the
    same ``O_APPEND`` writer), tagged ``record_kind="judge_backfill"`` and
    ``phase="judge"`` so it is distinguishable and unpriced. Never raises.

    Returns True only when a new line was actually written.
    """
    if not isinstance(attempt_id, str) or not _TRACE_ID_PATTERN.fullmatch(attempt_id):
        return False
    if not isinstance(judge, dict) or not judge:
        return False
    entry: Report = {
        "attempt_id": attempt_id,
        "record_kind": RECORD_KIND_JUDGE_BACKFILL,
        "phase": JUDGE_PHASE,
        "judge": judge,
    }
    if elapsed_ms is not None:
        entry["elapsed_ms"] = elapsed_ms
    if source_channel is not None:
        entry["source_channel"] = source_channel
    try:
        return record(root, entry, secret=secret)
    except Exception:
        _warn("turn_trace_judge_backfill_failed")
        return False


def is_judge_backfill(entry: Report) -> bool:
    """True for the additive late-judge line (never a model call of its own)."""
    return entry.get("record_kind") == RECORD_KIND_JUDGE_BACKFILL


SENSE_SOURCE_ALIASES: Final = {
    "daemon-summary": "backlog",
    "daemon_backlog": "backlog",
    "daemon-summary:backlog": "backlog",
}


def sense_category(item: object) -> str:
    """Coarse perception category for accounting, from the item's own labels.

    The sense envelope carries both ``kind`` (``day_digest``, ``heart_rate``,
    ``location``...) and ``source`` (``digest:day``, ``health``, ``overland``).
    A source label is the stable producer identity, so it wins when present;
    otherwise the kind is used as-is. Nothing is inferred about payload shape.
    """
    if not isinstance(item, dict):
        return "unknown"
    row = cast("dict[str, Any]", item)
    source = row.get("source")
    if isinstance(source, str) and source:
        return SENSE_SOURCE_ALIASES.get(source, source)
    kind = row.get("kind")
    if isinstance(kind, str) and kind:
        return kind
    return "unknown"


def _json_bytes(value: object) -> int:
    try:
        return len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8"))
    except (TypeError, ValueError):
        return 0


def prompt_senses(prompt: object) -> Report | None:
    """Count the perceptions this prompt actually carries, by category.

    Measured on the exact prompt handed to the model, after the daemon's byte
    budget, so the numbers describe the input that was really paid for rather
    than the queue. Both carriers are counted: the compact
    ``daemon_pending_senses`` items and the canonical ``events`` rows they are
    cited by (the same perception is serialized twice in one prompt).

    Returns None when the prompt is not a daemon round (no
    ``daemon_pending_senses`` key at all), so chat turns and older callers get
    no field. Only counts and byte sizes are returned -- never payload text,
    summary prose or ids -- because a trace must not become a second copy of
    the perceptions.
    """
    context: object = prompt
    if isinstance(prompt, str):
        try:
            context = json.loads(prompt)
        except (ValueError, TypeError):
            return None
    if not isinstance(context, dict):
        return None
    raw = cast("dict[str, Any]", context)
    if "daemon_pending_senses" not in raw:
        return None
    pending = raw.get("daemon_pending_senses")
    if not isinstance(pending, list):
        return None
    canonical: dict[str, object] = {}
    events = raw.get("events")
    if isinstance(events, list):
        for entry in cast("list[object]", events):
            if isinstance(entry, dict) and cast("dict[str, Any]", entry).get("id") is not None:
                canonical[str(cast("dict[str, Any]", entry)["id"])] = entry
    by_kind: dict[str, int] = {}
    by_kind_bytes: dict[str, int] = {}
    total = 0
    for item in cast("list[object]", pending):
        category = sense_category(item)
        size = _json_bytes(item)
        if isinstance(item, dict):
            identity = cast("dict[str, Any]", item).get("id")
            if identity is not None and str(identity) in canonical:
                size += _json_bytes(canonical[str(identity)])
        by_kind[category] = by_kind.get(category, 0) + 1
        by_kind_bytes[category] = by_kind_bytes.get(category, 0) + size
        total += size
    return {
        "count": len(cast("list[object]", pending)),
        "by_kind": dict(sorted(by_kind.items())),
        "bytes": total,
        "by_kind_bytes": dict(sorted(by_kind_bytes.items())),
    }


def _record_shadow(root: Path, entry: Report) -> bool:
    """Record metrics-only entry for shadow mode. Never raises."""
    body: Report = dict(entry)
    body.setdefault("id", uuid.uuid4().hex)
    body.setdefault("ts", datetime.now(UTC).isoformat())
    # Keep only metric fields, drop all content
    allowed = {
        "id", "ts", "attempt_id", "phase", "route_id", "model", "requested_model",
        "provider", "api_mode", "reasoning_effort", "source_channel", "session_id",
        "result_state", "model_request_state", "generation_degraded",
        "timings_ms", "usage", "message_count", "messages_bytes", "truncated", "redacted",
        "elapsed_ms", "no_capture", "judge", "l0", "record_kind", "senses",
    }
    body = {k: v for k, v in body.items() if k in allowed}
    # Add derived metrics
    if "messages" in entry and isinstance(entry["messages"], list):
        body["message_count"] = len(entry["messages"])
        body["messages_bytes"] = len(json.dumps(entry["messages"], ensure_ascii=False).encode("utf-8"))
    # Extract elapsed_ms from timings_ms if not already present (for consistency with _summarize)
    if "elapsed_ms" not in body and "timings_ms" in entry and isinstance(entry["timings_ms"], dict):
        body["elapsed_ms"] = entry["timings_ms"].get("total")
    line = json.dumps(body, ensure_ascii=False, default=str)
    if len(line.encode("utf-8")) > MAX_RECORD_BYTES:
        stub = {
            "id": body.get("id"),
            "ts": body.get("ts"),
            "attempt_id": body.get("attempt_id"),
            "phase": body.get("phase"),
            "oversize_dropped": True,
        }
        line = json.dumps(stub, ensure_ascii=False)
    directory = _private_dir(_trace_dir(root))
    _expire_old_files(directory)
    current = directory / CURRENT_NAME
    fd = os.open(current, os.O_CREAT | os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, line.encode("utf-8") + b"\n")
    finally:
        os.close(fd)
    _rotate_if_needed(directory)
    return True


def _record(root: Path, entry: Report, secret: str | None) -> bool:
    global _dropped_for_credential
    body: Report = dict(entry)
    body.setdefault("id", uuid.uuid4().hex)
    body.setdefault("ts", datetime.now(UTC).isoformat())
    probe = json.dumps(body, ensure_ascii=False, default=str)
    if secret and len(secret) >= 4 and secret in probe:
        _dropped_for_credential += 1
        _warn("turn_trace_dropped_credential_match")
        return False
    if "messages" in body:
        body["messages"] = _cap_messages(body["messages"])
    for field in ("response_text", "reasoning_text"):
        if field in body:
            body[field] = _cap_text(body[field])
    try:
        secrets = subprocess_env.known_credential_values()
        if secrets:
            body = cast(Report, subprocess_env.redact_value(body, secrets))
    except Exception:
        pass  # Defense in depth only; never block the record on this layer.
    line = json.dumps(body, ensure_ascii=False, default=str)
    if len(line.encode("utf-8")) > MAX_RECORD_BYTES:
        stub = {
            "id": body.get("id"),
            "ts": body.get("ts"),
            "attempt_id": body.get("attempt_id"),
            "phase": body.get("phase"),
            "oversize_dropped": True,
        }
        line = json.dumps(stub, ensure_ascii=False)
    directory = _private_dir(_trace_dir(root))
    _expire_old_files(directory)
    current = directory / CURRENT_NAME
    fd = os.open(current, os.O_CREAT | os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, line.encode("utf-8") + b"\n")
    finally:
        os.close(fd)
    _rotate_if_needed(directory)
    return True


def _rotated_files(directory: Path) -> list[Path]:
    try:
        files = [p for p in directory.glob("trace-*.jsonl") if p.is_file()]
    except OSError:
        return []
    return sorted(files, key=lambda p: p.stat().st_mtime)


def _rotate_if_needed(directory: Path) -> None:
    current = directory / CURRENT_NAME
    try:
        size = current.stat().st_size
    except OSError:
        return
    if size > MAX_FILE_BYTES:
        target = directory / f"trace-{int(time.time())}-{uuid.uuid4().hex[:8]}.jsonl"
        try:
            os.replace(current, target)
        except OSError:
            pass
    _enforce_total_budget(directory)


def _enforce_total_budget(directory: Path) -> None:
    current = directory / CURRENT_NAME
    rotated = _rotated_files(directory)

    def total() -> int:
        size = 0
        for path in (current, *rotated):
            try:
                size += path.stat().st_size
            except OSError:
                pass
        return size

    while rotated and total() > MAX_TOTAL_BYTES:
        rotated.pop(0).unlink(missing_ok=True)


def _expire_old_files(directory: Path) -> None:
    cutoff = time.time() - retention_days() * 86400
    for path in _rotated_files(directory):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)
        except OSError:
            pass


def _all_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    return [*_rotated_files(directory), directory / CURRENT_NAME]


def _iter_raw(root: Path) -> Iterator[Report]:
    for path in _all_files(_trace_dir(root)):
        if not path.exists():
            continue
        try:
            text = path.read_text("utf-8")
        except OSError:
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                yield cast(Report, value)


_SUMMARY_FIELDS: Final = (
    "id",
    "ts",
    "attempt_id",
    "phase",
    "route_id",
    "model",
    "requested_model",
    "provider",
    "api_mode",
    "reasoning_effort",
    "source_channel",
    "session_id",
    "result_state",
    "model_request_state",
    "generation_degraded",
    "l0",
)


def _summarize(entry: Report) -> Report:
    out: Report = {name: entry.get(name) for name in _SUMMARY_FIELDS}
    messages = entry.get("messages")
    out["message_count"] = len(cast("list[object]", messages)) if isinstance(messages, list) else 0
    usage = entry.get("usage")
    out["usage"] = usage if isinstance(usage, dict) else None
    timings = entry.get("timings_ms")
    out["elapsed_ms"] = (
        cast("dict[str, object]", timings).get("total") if isinstance(timings, dict) else None
    )
    preview = entry.get("response_text")
    out["preview"] = preview[:200] if isinstance(preview, str) else None
    return out


def list_summaries(
    root: Path, *, limit: int = 80, phase: str | None = None, since: str | None = None
) -> list[Report]:
    """Most-recent-first summaries. Never raises; empty list on any failure."""
    try:
        bounded_limit = max(1, min(int(limit), 500))
    except (TypeError, ValueError):
        bounded_limit = 80
    try:
        items = list(_iter_raw(root))
    except Exception:
        return []
    # A late judge result is an extra line for an attempt that already has its
    # call row: hide it so one turn never looks like two model calls. The
    # detail view keeps it (see get_detail).
    items = [item for item in items if not is_judge_backfill(item)]
    if phase is not None:
        items = [item for item in items if item.get("phase") == phase]
    if since is not None:
        items = [
            item for item in items if isinstance(item.get("ts"), str) and item["ts"] >= since
        ]
    items.sort(key=lambda item: str(item.get("ts", "")), reverse=True)
    return [_summarize(item) for item in items[:bounded_limit]]


def get_detail(root: Path, attempt_id: str) -> list[Report]:
    """Every recorded phase (chat/inner + a possible extraction call) for one attempt.

    Sorted oldest-first so the UI can show the turn's calls in order.
    Returns an empty list for an invalid id or when nothing matches.
    """
    if not _TRACE_ID_PATTERN.fullmatch(attempt_id):
        return []
    try:
        matches = [item for item in _iter_raw(root) if item.get("attempt_id") == attempt_id]
    except Exception:
        return []
    matches.sort(key=lambda item: str(item.get("ts", "")))
    return matches


def purge(root: Path) -> int:
    """Delete every stored and in-flight trace file. Returns the count removed."""
    removed = 0
    for directory in (_trace_dir(root), root / RAW_CAPTURE_DIR_NAME):
        if not directory.is_dir():
            continue
        try:
            entries = list(directory.iterdir())
        except OSError:
            continue
        for path in entries:
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def self_evaluate() -> Report:
    """Describe storage bounds and policy without touching any real data root."""
    checks = {
        "record_cap_positive": MAX_RECORD_BYTES > 0,
        "file_rotation_bounded": MAX_FILE_BYTES < MAX_TOTAL_BYTES,
        "default_retention_bounded": 1 <= DEFAULT_RETENTION_DAYS <= MAX_RETENTION_DAYS,
        "mode_values_closed": mode() in ("off", "shadow", "on"),
    }
    return {
        "module": "turn_trace",
        "domain": "bounded local turn-by-turn model-call trace storage and retrieval",
        "current_version": "JSONL ring-rotated store under the private data root, parent-side only",
        "known_limitations": [
            "Only covers calls that reach chat_entry's per-turn success path; a pre-dispatch "
            "NotDispatched refusal or an unparseable/unknown launcher outcome is not traced.",
            "get_detail/list_summaries do a full scan of the (size-bounded) trace directory; "
            "fine for a single-user local store, not designed for high query volume.",
        ],
        "improvement_directions": [
            "Add an index file if query volume ever justifies it.",
            "Trace pre-dispatch refusals too, as a distinct phase, if that gap matters in "
            "practice.",
        ],
        "last_evaluated_at": datetime.now(UTC).isoformat(),
        "checks": checks,
        "ok": all(checks.values()),
        "mode": mode(),
        "retention_days": retention_days(),
        "dropped_for_credential_match": _dropped_for_credential,
    }


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=None)
    sub = parser.add_subparsers(dest="command", required=True)
    tail_cmd = sub.add_parser("tail", help="Print the most recent trace summaries")
    tail_cmd.add_argument("count", type=int, nargs="?", default=20)
    show_cmd = sub.add_parser("show", help="Print full detail for one attempt_id")
    show_cmd.add_argument("attempt_id")
    sub.add_parser("purge", help="Delete every stored trace file")
    args = parser.parse_args(argv)

    import product_home

    try:
        root = product_home.prepare_root(args.data_dir)
    except Exception as exc:
        print(f"数据目录无效：{exc}")
        return 1

    if args.command == "tail":
        for item in list_summaries(root, limit=max(1, args.count)):
            print(json.dumps(item, ensure_ascii=False))
        return 0
    if args.command == "show":
        entries = get_detail(root, args.attempt_id)
        if not entries:
            print("未找到该 attempt_id 的记录。")
            return 1
        print(json.dumps(entries, ensure_ascii=False, indent=2))
        return 0
    if args.command == "purge":
        removed = purge(root)
        print(f"已清除 {removed} 个文件。")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
