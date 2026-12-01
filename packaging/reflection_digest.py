"""Shrink ``reflections.source_digest`` into a verifiable summary (BRAIN-007 follow-up).

Rows written before 2026-10-26 store ``{"sha256": <digest hash>, "digest": {...}}``
where ``digest`` is the whole day's collected evidence: every selected event's
raw payload text repeated. Measured on the real database (2026-10-28 copy):
``reflections`` holds 7 rows in 996MB, five of them 49MB-204MB each, while
``response`` is 2.5-3.5KB. ``lessons`` is 34 rows.

This module rewrites ``source_digest`` to ``digest-summary-v1``: the sha256 of
the exact original text (so an auditor can prove the summary describes that
row), the digest hash that was already stored, per-source counts, the event-id
samples and the CST day window. The payload text itself is dropped.

Hard rules (also covered by tests):

* ``response``, ``status``, ``error``, ``created_at`` and the whole ``lessons``
  table are byte-identical before and after; the migration raises and rolls
  back if anything else moved.
* Idempotent: rows already in ``digest-summary-v1`` are skipped, so a re-run
  after a crash migrates only what is left.
* Re-entrant/rollback-able: callers pass a backup directory; the caller gets a
  ``VACUUM INTO`` snapshot plus a manifest of the original sha256/size of every
  migrated row before anything is written. Rollback is "restore that file".

The module never touches symlinks and never creates a database that did not
exist: it operates on an explicit path handed in by an operator.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SUMMARY_FORMAT = "digest-summary-v1"
SAMPLE_IDS = 20
CST = timezone(timedelta(hours=8))
_TRACKED_COLUMNS = ("status", "error", "created_at")


class AlreadyMigrated(Exception):
    """Raised when a row's ``source_digest`` is already a summary record."""


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def summarize_source(raw: str, day: str, *, sample: int = SAMPLE_IDS) -> dict[str, Any]:
    """Return the summary record for one row's ``source_digest`` text.

    ``source_sha256`` covers the exact original text, so the summary is
    verifiable against a pre-migration backup row by row. Unknown or empty
    formats raise ``ValueError``; an already-summarized row raises
    ``AlreadyMigrated``.
    """
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("empty source_digest")
    try:
        outer = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"source_digest is not JSON: {exc}") from exc
    if not isinstance(outer, dict):
        raise ValueError("source_digest is not a JSON object")
    if outer.get("format") == SUMMARY_FORMAT:
        raise AlreadyMigrated(day)
    digest = outer.get("digest")
    if not isinstance(digest, dict):
        # BRAIN-007 rows (current production writer, 2026-10-26 onwards) store
        # only {"sha256": <digest hash>, "event_ids": [...]}. They are small but
        # can still list tens of thousands of ids (measured: 138,783 bytes for
        # 2026-10-27), so they get the same summary shape, with the id list
        # replaced by counts/samples.
        ids_only = outer.get("event_ids")
        if isinstance(ids_only, list):
            return _summarize_ids(raw, day, outer, ids_only, sample)
        raise ValueError("source_digest has neither digest nor event_ids")

    events = digest.get("events")
    if not isinstance(events, list):
        raise ValueError("digest.events is not a list")

    ids = [str(event["id"]) for event in events if isinstance(event, dict) and "id" in event]
    kinds: Counter[str] = Counter(
        str(event["kind"]) for event in events if isinstance(event, dict) and event.get("kind")
    )
    conversation = digest.get("conversation")
    conversation = conversation if isinstance(conversation, dict) else {}
    window = _window(day)  # validates `day` early

    return {
        "format": SUMMARY_FORMAT,
        "day": day,
        "source_sha256": _sha256(raw),
        "source_bytes": len(raw.encode("utf-8")),
        "digest_sha256": outer.get("sha256"),
        "event_count": len(events),
        "kind_counts": dict(sorted(kinds.items())),
        "counts": {
            "conversation_events": len(
                [event for event in events if isinstance(event, dict) and event.get("kind") == "conversation"]
            ),
            "conversation_sessions": conversation.get("count"),
            "completed_tasks": len(digest.get("completed_tasks") or []),
            "failed_tasks": len(digest.get("failed_tasks") or []),
            "corrected_memories": len(digest.get("corrected_memories") or []),
            "emotions": len(digest.get("emotions") or []),
            "thoughts": len(digest.get("thoughts") or []),
        },
        # Source events carry no per-event timestamp (verified: the key shapes of
        # every event are {id,kind,summary[,role,text,session_id,data]}), so the
        # only defensible time range is the CST day the digest was collected for.
        "window": window,
        "event_ids": {
            "count": len(ids),
            "first": ids[:sample],
            "last": ids[-sample:] if sample else [],
        },
        "warnings": list(digest.get("warnings") or []),
        "prior_format": "digest-v1",
    }


def _window(day: str) -> dict[str, str]:
    try:
        start = date.fromisoformat(day)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"bad day: {day!r}") from exc
    return {
        "from": datetime.combine(start, datetime.min.time(), CST).isoformat(),
        "to": datetime.combine(start + timedelta(days=1), datetime.min.time(), CST).isoformat(),
        "basis": "cst-day; source events carry no timestamps",
    }


def _summarize_ids(
    raw: str, day: str, outer: dict[str, Any], ids_only: list[Any], sample: int
) -> dict[str, Any]:
    """Summarise a BRAIN-007 row that kept only ``sha256`` + ``event_ids``."""
    ids = [str(value) for value in ids_only]
    kinds: Counter[str] = Counter(value.split(":", 1)[0] for value in ids)
    return {
        "format": SUMMARY_FORMAT,
        "day": day,
        "source_sha256": _sha256(raw),
        "source_bytes": len(raw.encode("utf-8")),
        "digest_sha256": outer.get("sha256"),
        "event_count": len(ids),
        "kind_counts": dict(sorted(kinds.items())),
        "counts": {
            "conversation_events": kinds.get("conversation", 0),
            "conversation_sessions": None,
            "completed_tasks": kinds.get("task", 0),
            "failed_tasks": None,
            "corrected_memories": None,
            "emotions": kinds.get("emotion", 0),
            "thoughts": kinds.get("thought", 0),
        },
        "window": _window(day),
        "event_ids": {
            "count": len(ids),
            "first": ids[:sample],
            "last": ids[-sample:] if sample else [],
        },
        "warnings": [],
        "prior_format": "event-ids-v1",
    }


def _table_rows(conn: sqlite3.Connection, sql: str) -> list[tuple[Any, ...]]:
    return [tuple(row) for row in conn.execute(sql)]


def _fingerprint(conn: sqlite3.Connection) -> dict[str, Any]:
    """Everything the migration promises not to change, hashed."""
    reflections: dict[str, dict[str, Any]] = {}
    for row in conn.execute("SELECT day, status, error, created_at, response FROM reflections"):
        reflections[str(row["day"])] = {
            "status": row["status"],
            "error": row["error"],
            "created_at": row["created_at"],
            "response_sha256": None if row["response"] is None else _sha256(row["response"]),
        }
    lessons = _table_rows(conn, "SELECT * FROM lessons ORDER BY lesson_key")
    return {
        "reflections": reflections,
        "lessons_count": len(lessons),
        "lessons_sha256": _sha256(json.dumps(lessons, ensure_ascii=False, default=str, sort_keys=True)),
    }


def _assert_preserved(before: dict[str, Any], after: dict[str, Any]) -> None:
    if before["lessons_sha256"] != after["lessons_sha256"]:
        raise RuntimeError("lessons table changed during migration; rolled back")
    if before["lessons_count"] != after["lessons_count"]:
        raise RuntimeError("lessons row count changed during migration; rolled back")
    if before["reflections"] != after["reflections"]:
        raise RuntimeError("a protected reflections column changed during migration; rolled back")


def migrate_database(
    db_path: Path | str,
    *,
    backup_dir: Path | str | None = None,
    vacuum: bool = True,
    dry_run: bool = False,
    sample: int = SAMPLE_IDS,
    stamp: str | None = None,
) -> dict[str, Any]:
    """Rewrite every legacy ``source_digest`` in ``db_path`` in place.

    Returns a JSON-serialisable report (sizes, per-row outcome, manifest). When
    ``backup_dir`` is given the pre-migration snapshot and ``manifest.json`` are
    written there *before* the first UPDATE. ``dry_run`` parses and summarises
    but writes nothing.
    """
    path = Path(db_path)
    if not path.is_file():
        raise FileNotFoundError(path)
    if path.is_symlink():
        raise ValueError("refusing to migrate a symlinked database")
    stamp = stamp or datetime.now(CST).strftime("%Y%m%dT%H%M%S")
    report: dict[str, Any] = {
        "database": str(path),
        "before_bytes": path.stat().st_size,
        "dry_run": dry_run,
        "migrated": [],
        "skipped": [],
        "backup": None,
        "manifest": None,
        "bytes_saved": 0,
        "quick_check": None,
    }
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT rowid, day, source_digest FROM reflections ORDER BY day"
        ).fetchall()
        before = _fingerprint(conn)
        updates: list[tuple[int, str, str, dict[str, Any]]] = []
        for row in rows:
            try:
                summary = summarize_source(row["source_digest"], str(row["day"]), sample=sample)
            except AlreadyMigrated:
                report["skipped"].append({"day": row["day"], "reason": "already-summary"})
                continue
            except ValueError as exc:
                report["skipped"].append({"day": row["day"], "reason": str(exc)})
                continue
            text = json.dumps(summary, ensure_ascii=False, sort_keys=True)
            updates.append((int(row["rowid"]), str(row["day"]), text, summary))
        if dry_run:
            for _, day, text, summary in updates:
                report["migrated"].append(
                    {
                        "day": day,
                        "new_bytes": len(text.encode("utf-8")),
                        "old_bytes": summary["source_bytes"],
                        "source_sha256": summary["source_sha256"],
                    }
                )
            return report

        manifest_rows = [
            {
                "day": day,
                "rowid": rowid,
                "source_bytes": summary["source_bytes"],
                "source_sha256": summary["source_sha256"],
                "event_count": summary["event_count"],
            }
            for rowid, day, _, summary in updates
        ]
        if backup_dir is not None and updates:
            target = Path(backup_dir)
            target.mkdir(parents=True, exist_ok=True)
            backup_path = target / f"reflection.db.pre-{stamp}"
            if backup_path.exists():
                raise FileExistsError(backup_path)
            conn.execute("VACUUM INTO ?", (str(backup_path),))
            manifest_path = target / f"manifest-{stamp}.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "format": SUMMARY_FORMAT,
                        "source_database": str(path),
                        "backup": str(backup_path),
                        "created_at": datetime.now(CST).isoformat(),
                        "rows": manifest_rows,
                        "lessons_sha256": before["lessons_sha256"],
                        "reflections_fingerprint": before["reflections"],
                    },
                    ensure_ascii=False,
                    indent=2,
                    sort_keys=True,
                )
                + "\n"
            )
            report["backup"] = str(backup_path)
            report["manifest"] = str(manifest_path)

        with conn:
            for rowid, day, text, summary in updates:
                cursor = conn.execute(
                    "UPDATE reflections SET source_digest=? WHERE rowid=?", (text, rowid)
                )
                if cursor.rowcount != 1:
                    raise RuntimeError(f"row for {day} vanished mid-migration; rolled back")
                report["migrated"].append(
                    {
                        "day": day,
                        "new_bytes": len(text.encode("utf-8")),
                        "old_bytes": summary["source_bytes"],
                        "source_sha256": summary["source_sha256"],
                    }
                )
            # Same transaction: a mismatch raises here, so the context manager
            # rolls the UPDATEs back instead of leaving half a migration applied.
            _assert_preserved(before, _fingerprint(conn))
        if vacuum and updates:
            conn.execute("VACUUM")
        report["quick_check"] = conn.execute("PRAGMA quick_check").fetchone()[0]
    finally:
        conn.close()
    report["after_bytes"] = path.stat().st_size
    report["bytes_saved"] = report["before_bytes"] - report["after_bytes"]
    return report


def verify_manifest(backup_db: Path | str, manifest_path: Path | str) -> dict[str, Any]:
    """Re-prove a finished migration against its pre-migration backup.

    For every manifest row, recompute sha256/size from the backup row and
    compare with the manifest *and* with the summary now stored in the live
    database next to the backup. Any mismatch fails loudly.
    """
    backup = Path(backup_db)
    manifest = json.loads(Path(manifest_path).read_text())
    live_path = Path(manifest["source_database"])
    results: list[dict[str, Any]] = []
    with sqlite3.connect(backup) as old, sqlite3.connect(live_path) as live:
        old.row_factory = sqlite3.Row
        live.row_factory = sqlite3.Row
        for row in manifest["rows"]:
            original = old.execute(
                "SELECT source_digest FROM reflections WHERE day=?", (row["day"],)
            ).fetchone()["source_digest"]
            actual_sha = _sha256(original)
            actual_bytes = len(original.encode("utf-8"))
            stored = json.loads(
                live.execute(
                    "SELECT source_digest FROM reflections WHERE day=?", (row["day"],)
                ).fetchone()["source_digest"]
            )
            ok = (
                actual_sha == row["source_sha256"]
                and actual_bytes == row["source_bytes"]
                and stored.get("source_sha256") == actual_sha
                and stored.get("format") == SUMMARY_FORMAT
            )
            results.append({"day": row["day"], "ok": ok})
    return {"rows": results, "ok": all(item["ok"] for item in results)}


def self_evaluate() -> dict[str, object]:
    """Report this offline migration's static wiring; never opens a database.

    Integration-registry admission/self-audit hook only, not runtime acceptance.
    """

    return {
        "module": "reflection_digest",
        "domain": "offline one-shot reflections.source_digest -> digest-summary-v1 migration",
        "consumers": ["scripts/migrate_reflection_source_digest.py", "tests"],
        "known_limitations": [
            "Never imported by a resident product module; runs only when an operator invokes it.",
            "Rewrites sqlite rows with sha256 proof; writes no mind category or KG node.",
            "Static wiring report only; not proof that a migration ran or is correct.",
        ],
    }
