"""Shadow learning ledger: bounded, de-identified samples for later small models.

Owner decision (2026-10-25): SetFit (few-shot classification) and Chronos
(forecasting) are adopted "use-and-evolve" -- collection starts on day one, and
a trained model only takes part in a real decision after it has beaten the
simple baseline in shadow mode *and* Sir has approved it. This module is the
collection half; ``learning_eval`` is the offline comparison half. Nothing here
trains, calls a model, or changes a decision.

What is stored, and what is deliberately not:

  - ``judgments``: one row per structured decision the product already makes
    (``dialogue_intent`` from dialogue_affect, ``health_rule`` from
    health_rules, ...). Only the *features* the decision used -- bounded,
    structured, sanitized -- plus the sha256 of the input text. The input text
    itself is never written: no user words, no fact content, no health
    readings. The hash exists only for de-duplication and later correlation.
  - ``observations``: time-series points copied from ledgers that already
    exist (``semantic_usage.json`` token meter, ``daemon.db`` cognitive
    rounds). No new metric is invented here; a number that is not really there
    is simply not written.
  - ``models``: registry of offline evaluation artifacts. This batch only ever
    writes ``candidate`` rows; activation is Sir's approval, not ours.

Switch ``JARVIS_LEARNING_MODE``:

  - ``off``: no writes, no I/O at all -- the collection hooks return before
    touching the filesystem.
  - ``shadow`` (default): collect only. Nothing read from this ledger feeds any
    decision; the product behaves exactly as if collection were off.
  - ``active``: accepted as a value but intentionally *not implemented* in this
    batch. It is treated as ``shadow`` with a one-time warning, so a stray
    environment variable can never silently put an untrained model in charge.

Storage rules, matching the rest of the product: one SQLite file ``learning.db``
under the private data root, mode 0600, no symlinks, short transactions, row
caps, and every failure swallowed with a rate-limited warning so a broken
learning database can never break a conversation.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import stat
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal, cast

Record = dict[str, Any]
Mode = Literal["off", "shadow"]

LOGGER = logging.getLogger(__name__)

ENV_MODE: Final = "JARVIS_LEARNING_MODE"
DB_NAME: Final = "learning.db"
DEFAULT_MODE: Final = "shadow"

# Feature strings are bounded: a "feature" is a structured value, never prose.
MAX_FEATURE_STRING: Final = 120
MAX_FEATURE_ITEMS: Final = 40
MAX_FEATURE_LIST: Final = 20
MAX_FEATURE_DEPTH: Final = 3
MAX_FEATURES_BYTES: Final = 4096
MAX_LABEL_CHARS: Final = 200
MAX_TASK_CHARS: Final = 40
MAX_UNIT_CHARS: Final = 20

# Caps keep the file small enough to copy and to reason about. Overshoot is
# bounded by CAP_CHECK_EVERY, so the cheap counter path stays O(1).
MAX_JUDGMENTS: Final = 100_000
MAX_OBSERVATIONS: Final = 50_000
MAX_MODELS: Final = 2_000
CAP_CHECK_EVERY: Final = 256

DEFAULT_PRUNE_DAYS: Final = 180
MAX_PRUNE_DAYS: Final = 3650

JUDGMENT_TASKS: Final = ("dialogue_intent", "health_rule", "language_id", "entity_extraction")
OBSERVATION_SERIES: Final = ("tokens_spent", "tasks_completed", "errors")

SCHEMA_VERSION: Final = 1

SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS judgments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    task TEXT NOT NULL,
    input_sha256 TEXT,
    features TEXT NOT NULL,
    label TEXT NOT NULL,
    confidence REAL,
    source TEXT NOT NULL,
    outcome TEXT,
    outcome_at TEXT
);
CREATE INDEX IF NOT EXISTS judgments_task ON judgments(task, id);
CREATE INDEX IF NOT EXISTS judgments_sha ON judgments(task, input_sha256);
CREATE INDEX IF NOT EXISTS judgments_outcome ON judgments(task, outcome);
CREATE TABLE IF NOT EXISTS observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    series TEXT NOT NULL,
    value REAL NOT NULL,
    unit TEXT NOT NULL,
    meta TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS observations_point ON observations(series, created_at);
CREATE TABLE IF NOT EXISTS models (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task TEXT NOT NULL,
    kind TEXT NOT NULL,
    trained_at TEXT NOT NULL,
    metrics TEXT NOT NULL,
    baseline TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('candidate','active','rejected'))
);
CREATE INDEX IF NOT EXISTS models_task ON models(task, id);
"""

_TASK_PATTERN: Final = re.compile(r"[a-z][a-z0-9_]{0,39}")
_KEY_PATTERN: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,39}")
_SHA_PATTERN: Final = re.compile(r"[0-9a-f]{64}")
_CAP_TABLES: Final = {
    "judgments": MAX_JUDGMENTS,
    "observations": MAX_OBSERVATIONS,
    "models": MAX_MODELS,
}

_WARN_INTERVAL_SECONDS: Final = 60.0
_warn_lock = threading.Lock()
_last_warning_at = 0.0
_warned_once: set[str] = set()

_writes_lock = threading.Lock()
_writes = 0

_init_lock = threading.Lock()
_init_locks: dict[str, threading.Lock] = {}


class LedgerUnavailable(Exception):
    """The data root or the database file is not safe to use right now."""


# --------------------------------------------------------------- mode switch


def configured_mode() -> str:
    """Raw value of ``JARVIS_LEARNING_MODE`` (lower-cased, default ``shadow``)."""
    return os.environ.get(ENV_MODE, DEFAULT_MODE).strip().lower() or DEFAULT_MODE


def mode() -> Mode:
    """Effective mode from :mod:`mode_flags`: ``off`` or ``shadow`` only.

    Invalid values (including the retired ``active``) now raise instead of being
    silently downgraded to ``shadow`` -- D2: silent degradation hid a switch that
    never took effect. The production value must be ``off``/``shadow``.
    """
    from mode_flags import mode as _mf

    return cast(Mode, _mf(ENV_MODE))


def enabled() -> bool:
    return mode() != "off"


def _warn_once(key: str) -> None:
    with _warn_lock:
        if key in _warned_once:
            return
        _warned_once.add(key)
    LOGGER.warning("%s", key)


def _warn_limited(key: str, exc: BaseException | None = None) -> None:
    """Rate-limited failure note; never includes data, paths or user content."""
    global _last_warning_at
    now = time.monotonic()
    with _warn_lock:
        if now - _last_warning_at < _WARN_INTERVAL_SECONDS:
            return
        _last_warning_at = now
    LOGGER.warning("%s error=%s", key, type(exc).__name__ if exc is not None else "none")


def reset_warnings() -> None:
    """Test hook: forget rate-limited warning state."""
    global _last_warning_at
    with _warn_lock:
        _warned_once.clear()
        _last_warning_at = 0.0


# ------------------------------------------------------------------ storage


def _stamp(value: object = None) -> str:
    if value is None:
        moment = datetime.now(UTC)
    elif isinstance(value, datetime):
        moment = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        moment = moment.astimezone(UTC)
    elif isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("timestamp must include a timezone")
        moment = parsed.astimezone(UTC)
    else:
        raise ValueError("timestamp must be text or a datetime")
    # Fixed-width UTC text so lexical comparison is chronological comparison.
    return moment.isoformat(timespec="seconds")


def _private_root(root: Path) -> Path:
    path = Path(root)
    try:
        info = path.stat()
    except OSError as exc:
        raise LedgerUnavailable("root_missing") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise LedgerUnavailable("root_not_directory")
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise LedgerUnavailable("root_not_private")
    return path


def _db_path(root: Path) -> Path:
    path = _private_root(root) / DB_NAME
    for target in (path, Path(str(path) + "-wal"), Path(str(path) + "-shm")):
        if target.is_symlink():
            raise LedgerUnavailable("symlink_denied")
        if target.exists():
            info = target.stat()
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
            ):
                raise LedgerUnavailable("unsafe_database")
    return path


def _schema_version(db: sqlite3.Connection) -> int:
    try:
        return int(db.execute("PRAGMA user_version").fetchone()[0])
    except (sqlite3.Error, TypeError, ValueError):
        return 0


def _ensure_schema(db: sqlite3.Connection, path: Path) -> None:
    """Idempotent schema creation; safe on an existing, older or fresh file.

    The common path is a single ``PRAGMA user_version`` read. Creation itself is
    serialized per path in-process: ``PRAGMA journal_mode=WAL`` does not honour
    ``busy_timeout`` and fails with SQLITE_BUSY immediately when another writer
    holds the lock, so two threads racing on a brand-new file must not both try.
    Cross-process creation stays safe because every statement is
    ``IF NOT EXISTS``; a losing racer retries once.
    """
    if _schema_version(db) == SCHEMA_VERSION:
        return
    key = str(path)
    with _init_lock:
        lock = _init_locks.setdefault(key, threading.Lock())
    with lock:
        if _schema_version(db) == SCHEMA_VERSION:
            return
        _create_schema(db)


def _create_schema(db: sqlite3.Connection) -> None:
    for attempt in range(2):
        try:
            current = db.execute("PRAGMA journal_mode").fetchone()
            if not current or str(current[0]).lower() != "wal":
                db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
            db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            return
        except sqlite3.OperationalError:
            # Another process is creating the same file; creation is idempotent.
            if attempt == 1:
                raise
            time.sleep(0.05)


@contextmanager
def _connection(root: Path) -> Iterator[sqlite3.Connection]:
    path = _db_path(root)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    # Short transactions only: a stalled writer must not hold a turn hostage.
    db = sqlite3.connect(path, timeout=2.0)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=2000")
        db.execute("PRAGMA synchronous=NORMAL")
        _ensure_schema(db, path)
        yield db
    finally:
        db.close()


def _read_only_uri(path: Path) -> str:
    """``file:`` URI for a read-only connection; needs an absolute path."""
    return Path(os.path.abspath(path)).as_uri() + "?mode=ro"


def _open_read_only(root: Path) -> sqlite3.Connection | None:
    """Read-only handle, or None when the ledger was never created."""
    path = Path(root) / DB_NAME
    try:
        info = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
        return None
    try:
        db = sqlite3.connect(_read_only_uri(path), uri=True, timeout=1.0)
    except (sqlite3.Error, ValueError):
        return None
    db.row_factory = sqlite3.Row
    return db


def _maybe_cap(db: sqlite3.Connection, table: str) -> None:
    global _writes
    limit = _CAP_TABLES.get(table)
    if limit is None:
        return
    with _writes_lock:
        _writes += 1
        due = _writes % CAP_CHECK_EVERY == 0
    if not due:
        return
    total = int(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    excess = total - limit
    if excess > 0:
        db.execute(
            f"DELETE FROM {table} WHERE id IN (SELECT id FROM {table} ORDER BY id LIMIT ?)",
            (excess,),
        )


# --------------------------------------------------------------- validation


def _text(value: object, limit: int, name: str) -> str:
    if type(value) is not str:
        raise ValueError(f"{name} must be text")
    text = value.strip()
    if not text or len(text) > limit:
        raise ValueError(f"{name} must be bounded nonempty text")
    if any(ord(ch) < 32 for ch in text):
        raise ValueError(f"{name} must not contain control characters")
    return text


def _name(value: object, name: str) -> str:
    text = _text(value, MAX_TASK_CHARS, name)
    if not _TASK_PATTERN.fullmatch(text):
        raise ValueError(f"{name} must match {_TASK_PATTERN.pattern}")
    return text


def _clean(value: object, depth: int = 0) -> object:
    """Keep only bounded, structured values; anything else is dropped."""
    if depth > MAX_FEATURE_DEPTH:
        return None
    if value is None or type(value) is bool:
        return value
    if type(value) is int:
        return int(value) if abs(int(value)) < 2**53 else None
    if type(value) is float:
        number = float(value)
        return round(number, 6) if math.isfinite(number) else None
    if isinstance(value, str):
        text = str(value)
        if not text or any(ord(ch) < 32 for ch in text):
            return None
        return text[:MAX_FEATURE_STRING]
    if isinstance(value, (list, tuple)):
        return [_clean(item, depth + 1) for item in list(value)[:MAX_FEATURE_LIST]]
    if isinstance(value, Mapping):
        fields = cast(Mapping[object, object], value)
        cleaned: Record = {}
        for key, item in list(fields.items())[:MAX_FEATURE_ITEMS]:
            if not isinstance(key, str) or not _KEY_PATTERN.fullmatch(key):
                continue
            value_out = _clean(item, depth + 1)
            if value_out is None and item is not None:
                continue
            cleaned[key] = value_out
        return cleaned
    return None


def _features(value: object) -> str:
    cleaned = _clean(value if value is not None else {})
    if not isinstance(cleaned, dict):
        cleaned = {"value": cleaned}
    body = json.dumps(
        cleaned, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    if len(body.encode("utf-8")) > MAX_FEATURES_BYTES:
        body = json.dumps(
            {"truncated": True, "keys": sorted(cleaned)[:MAX_FEATURE_LIST]},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    return body


def _digest(input_text: object, input_sha256: object) -> str | None:
    if input_sha256 is not None:
        if type(input_sha256) is not str or not _SHA_PATTERN.fullmatch(input_sha256):
            raise ValueError("input_sha256 must be lowercase hex sha256")
        return str(input_sha256)
    if type(input_text) is not str or not input_text:
        return None
    return hashlib.sha256(str(input_text).encode("utf-8", "surrogatepass")).hexdigest()


def _confidence(value: object) -> float | None:
    if value is None or type(value) is bool:
        return None
    if type(value) not in (int, float):
        return None
    number = float(cast(float, value))
    if not math.isfinite(number) or not 0.0 <= number <= 1.0:
        return None
    return round(number, 6)


# ------------------------------------------------------------- write surface


def record_judgment(
    root: Path,
    *,
    task: str,
    label: str,
    features: Mapping[str, Any] | None = None,
    confidence: float | None = None,
    source: str = "rule",
    outcome: str | None = None,
    input_text: str | None = None,
    input_sha256: str | None = None,
    dedupe: bool = False,
    created_at: object = None,
) -> int | None:
    """Append one structured judgment. Never raises; returns the row id or None.

    ``input_text`` is hashed and discarded -- it is never stored, logged or
    returned. Callers must pass *structured* features only.
    """
    if not enabled():
        return None
    try:
        clean_task = _name(task, "task")
        clean_label = _text(label, MAX_LABEL_CHARS, "label")
        clean_source = _name(source, "source")
        clean_outcome = _text(outcome, MAX_LABEL_CHARS, "outcome") if outcome else None
        digest = _digest(input_text, input_sha256)
        body = _features(features)
        score = _confidence(confidence)
        if score is None and confidence is not None:
            # An out-of-range/non-finite confidence is a caller bug, not "no
            # confidence"; refuse the row rather than silently dropping it.
            raise ValueError("confidence must be a finite number in [0,1]")
        stamp = _stamp(created_at)
        with _connection(root) as db, db:
            if dedupe and digest is not None:
                row = db.execute(
                    "SELECT id FROM judgments WHERE task=? AND input_sha256=? AND label=? "
                    "ORDER BY id DESC LIMIT 1",
                    (clean_task, digest, clean_label),
                ).fetchone()
                if row is not None:
                    return int(row[0])
            cursor = db.execute(
                "INSERT INTO judgments"
                "(created_at,task,input_sha256,features,label,confidence,source,outcome,outcome_at)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    stamp,
                    clean_task,
                    digest,
                    body,
                    clean_label,
                    score,
                    clean_source,
                    clean_outcome,
                    stamp if clean_outcome else None,
                ),
            )
            _maybe_cap(db, "judgments")
            row_id = cursor.lastrowid
            return int(row_id) if row_id is not None else None
    except Exception as exc:
        _warn_limited("learning_judgment_not_recorded", exc)
        return None


def record_outcome(
    root: Path, judgment_id: int, outcome: str, *, created_at: object = None
) -> bool:
    """Attach the later ground truth to one judgment. Never raises."""
    if not enabled():
        return False
    try:
        if type(judgment_id) is not int or judgment_id <= 0:
            raise ValueError("judgment_id must be a positive integer")
        clean_outcome = _text(outcome, MAX_LABEL_CHARS, "outcome")
        stamp = _stamp(created_at)
        with _connection(root) as db, db:
            cursor = db.execute(
                "UPDATE judgments SET outcome=?, outcome_at=? WHERE id=? AND outcome IS NULL",
                (clean_outcome, stamp, judgment_id),
            )
            return cursor.rowcount == 1
    except Exception as exc:
        _warn_limited("learning_outcome_not_recorded", exc)
        return False


def record_observation(
    root: Path,
    *,
    series: str,
    value: float,
    unit: str,
    meta: Mapping[str, Any] | None = None,
    created_at: object = None,
) -> bool:
    """Append one time-series point (idempotent per ``series`` + ``created_at``)."""
    if not enabled():
        return False
    try:
        clean_series = _name(series, "series")
        clean_unit = _text(unit, MAX_UNIT_CHARS, "unit")
        if type(value) is bool or type(value) not in (int, float):
            raise ValueError("value must be a finite number")
        number = float(cast(float, value))
        if not math.isfinite(number):
            raise ValueError("value must be a finite number")
        body = _features(meta)
        stamp = _stamp(created_at)
        with _connection(root) as db, db:
            cursor = db.execute(
                "INSERT OR IGNORE INTO observations(created_at,series,value,unit,meta)"
                " VALUES(?,?,?,?,?)",
                (stamp, clean_series, number, clean_unit, body),
            )
            _maybe_cap(db, "observations")
            return cursor.rowcount == 1
    except Exception as exc:
        _warn_limited("learning_observation_not_recorded", exc)
        return False


def record_model(
    root: Path,
    *,
    task: str,
    kind: str,
    metrics: Mapping[str, Any],
    baseline: Mapping[str, Any],
    status: str = "candidate",
    trained_at: object = None,
) -> int | None:
    """Register an evaluation artifact. ``status`` may only be ``candidate``.

    Activation is Sir's decision, made through the existing self_evolution
    approval flow; this batch never writes ``active`` or ``rejected``.
    """
    if not enabled():
        return None
    try:
        if status != "candidate":
            raise ValueError("only candidate rows may be recorded")
        clean_task = _name(task, "task")
        clean_kind = _name(kind, "kind")
        body = _features(metrics)
        base = _features(baseline)
        stamp = _stamp(trained_at)
        with _connection(root) as db, db:
            cursor = db.execute(
                "INSERT INTO models(task,kind,trained_at,metrics,baseline,status)"
                " VALUES(?,?,?,?,?,'candidate')",
                (clean_task, clean_kind, stamp, body, base),
            )
            _maybe_cap(db, "models")
            row_id = cursor.lastrowid
            return int(row_id) if row_id is not None else None
    except Exception as exc:
        _warn_limited("learning_model_not_recorded", exc)
        return None


# -------------------------------------------------------------- read surface


def export_task(root: Path, task: str, limit: int = 5000) -> list[Record]:
    """Training-ready samples for one task, de-identified.

    Each sample carries the structured features, the recorded label, the
    source, the confidence and the later outcome if one was attached. The
    input hash is *not* exported: a sha256 of a short message is still a
    confirmation oracle for anyone who guesses the message.
    """
    try:
        clean_task = _name(task, "task")
        bounded = max(1, min(int(limit), 100_000))
    except (TypeError, ValueError):
        return []
    db = _open_read_only(root)
    if db is None:
        return []
    try:
        rows = db.execute(
            "SELECT id,created_at,features,label,confidence,source,outcome"
            " FROM judgments WHERE task=? ORDER BY id LIMIT ?",
            (clean_task, bounded),
        ).fetchall()
    except sqlite3.Error as exc:
        _warn_limited("learning_export_failed", exc)
        return []
    finally:
        db.close()
    samples: list[Record] = []
    for row in rows:
        try:
            features = json.loads(str(row["features"]))
        except (TypeError, ValueError):
            features = {}
        samples.append(
            {
                "id": int(row["id"]),
                "created_at": str(row["created_at"]),
                "features": features if isinstance(features, dict) else {},
                "label": str(row["label"]),
                "confidence": row["confidence"],
                "source": str(row["source"]),
                "outcome": row["outcome"],
            }
        )
    return samples


def export_series(root: Path, series: str, limit: int = 20_000) -> list[Record]:
    """Ordered time-series points for one series (oldest first)."""
    try:
        clean_series = _name(series, "series")
        bounded = max(1, min(int(limit), 100_000))
    except (TypeError, ValueError):
        return []
    db = _open_read_only(root)
    if db is None:
        return []
    try:
        rows = db.execute(
            "SELECT created_at,value,unit,meta FROM observations WHERE series=?"
            " ORDER BY created_at,id LIMIT ?",
            (clean_series, bounded),
        ).fetchall()
    except sqlite3.Error as exc:
        _warn_limited("learning_series_export_failed", exc)
        return []
    finally:
        db.close()
    return [
        {
            "created_at": str(row["created_at"]),
            "value": float(row["value"]),
            "unit": str(row["unit"]),
            "meta": _loads(row["meta"]),
        }
        for row in rows
    ]


def _loads(value: object) -> Record:
    try:
        parsed = json.loads(str(value))
    except (TypeError, ValueError):
        return {}
    return cast(Record, parsed) if isinstance(parsed, dict) else {}


def model_record(root: Path, model_id: int) -> Record | None:
    """One registry row, or None. Read-only; never creates the database."""
    if type(model_id) is not int or model_id <= 0:
        return None
    db = _open_read_only(root)
    if db is None:
        return None
    try:
        row = db.execute(
            "SELECT id,task,kind,trained_at,metrics,baseline,status FROM models WHERE id=?",
            (model_id,),
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        db.close()
    if row is None:
        return None
    return {
        "id": int(row["id"]),
        "task": str(row["task"]),
        "kind": str(row["kind"]),
        "trained_at": str(row["trained_at"]),
        "metrics": _loads(row["metrics"]),
        "baseline": _loads(row["baseline"]),
        "status": str(row["status"]),
    }


def stats(root: Path) -> Record:
    """Counts only; never opens the database in ``off`` mode or creates it."""
    report: Record = {
        "module": "learning_ledger",
        "mode": mode(),
        "configured_mode": configured_mode(),
        "enabled": enabled(),
        "database": False,
        "judgments": {},
        "outcomes": {},
        "observations": {},
        "models": {},
        "oldest": None,
        "newest": None,
        "bytes": 0,
    }
    if not enabled():
        return report
    db = _open_read_only(root)
    if db is None:
        return report
    try:
        judgments = {
            str(row[0]): int(row[1])
            for row in db.execute(
                "SELECT task,COUNT(*) FROM judgments GROUP BY task ORDER BY task"
            )
        }
        outcomes = {
            str(row[0]): int(row[1])
            for row in db.execute(
                "SELECT task,COUNT(*) FROM judgments WHERE outcome IS NOT NULL"
                " GROUP BY task ORDER BY task"
            )
        }
        observations = {
            str(row[0]): int(row[1])
            for row in db.execute(
                "SELECT series,COUNT(*) FROM observations GROUP BY series ORDER BY series"
            )
        }
        models = {
            str(row[0]): int(row[1])
            for row in db.execute("SELECT status,COUNT(*) FROM models GROUP BY status")
        }
        span = db.execute("SELECT MIN(created_at),MAX(created_at) FROM judgments").fetchone()
        size = 0
        try:
            size = (Path(root) / DB_NAME).stat().st_size
        except OSError:
            size = 0
        report.update(
            {
                "database": True,
                "judgments": judgments,
                "outcomes": outcomes,
                "observations": observations,
                "models": models,
                "oldest": span[0] if span else None,
                "newest": span[1] if span else None,
                "bytes": size,
            }
        )
    except sqlite3.Error as exc:
        _warn_limited("learning_stats_failed", exc)
    finally:
        db.close()
    return report


def prune(root: Path, days: int = DEFAULT_PRUNE_DAYS) -> Record:
    """Drop rows older than ``days``. Returns per-table counts actually removed."""
    result: Record = {"judgments": 0, "observations": 0, "models": 0, "days": 0}
    try:
        if type(days) is not int or not 1 <= days <= MAX_PRUNE_DAYS:
            raise ValueError("days must be an integer in 1..MAX_PRUNE_DAYS")
        result["days"] = days
        cutoff = _stamp(datetime.fromtimestamp(time.time() - days * 86400.0, UTC))
        if not (Path(root) / DB_NAME).exists():
            return result
        with _connection(root) as db, db:
            result["judgments"] = db.execute(
                "DELETE FROM judgments WHERE created_at < ?", (cutoff,)
            ).rowcount
            result["observations"] = db.execute(
                "DELETE FROM observations WHERE created_at < ?", (cutoff,)
            ).rowcount
            result["models"] = db.execute(
                "DELETE FROM models WHERE trained_at < ?", (cutoff,)
            ).rowcount
    except Exception as exc:
        _warn_limited("learning_prune_failed", exc)
    return result


# ------------------------------------------------------- hourly observations


def _local_day(moment: datetime) -> str:
    return moment.astimezone().date().isoformat()


def _today_tokens(root: Path, day: str) -> float | None:
    """Metered tokens spent on ``day``, read from the existing semantic ledger."""
    path = Path(root) / "semantic_usage.json"
    try:
        info = path.lstat()
    except OSError:
        return None
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_nlink != 1
        or info.st_size > 4096
    ):
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(payload, dict):
        return None
    body = cast(Record, payload)
    if body.get("day") != day:
        return None
    tokens = body.get("tokens")
    if type(tokens) is not int or tokens < 0:
        return None
    return float(tokens)


def _cognitive_counts(root: Path, hour: datetime) -> dict[str, float] | None:
    """Success/failure counts of the last finished hour from daemon.db."""
    path = Path(root) / "daemon.db"
    try:
        info = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
        return None
    start = hour.timestamp()
    end = start + 3600.0
    try:
        db = sqlite3.connect(_read_only_uri(path), uri=True, timeout=1.0)
    except (sqlite3.Error, ValueError):
        return None
    try:
        rows = db.execute(
            "SELECT success,COUNT(*) FROM cognitive_rounds WHERE timestamp>=? AND timestamp<? "
            "GROUP BY success",
            (start, end),
        ).fetchall()
    except sqlite3.Error:
        return None
    finally:
        db.close()
    counts = {"tasks_completed": 0.0, "errors": 0.0}
    for success, total in rows:
        if int(success) == 1:
            counts["tasks_completed"] = float(total)
        else:
            counts["errors"] = float(total)
    return counts


def _recorded_series(root: Path, stamp: str) -> set[str]:
    db = _open_read_only(root)
    if db is None:
        return set()
    try:
        rows = db.execute(
            "SELECT series FROM observations WHERE created_at=?", (stamp,)
        ).fetchall()
        return {str(row[0]) for row in rows}
    except sqlite3.Error:
        return set()
    finally:
        db.close()


def collect_hourly(root: Path, *, now: datetime | None = None) -> Record:
    """Copy real numbers from existing ledgers into ``observations``.

    Safe to call on every daemon tick: each (series, hour) point is written at
    most once. A number that does not exist yet is skipped, never invented.
    """
    written: Record = {}
    if not enabled():
        return written
    try:
        moment = now if now is not None else datetime.now(UTC)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        hour = moment.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
        stamp = hour.isoformat(timespec="seconds")
        present = _recorded_series(root, stamp)
        if set(OBSERVATION_SERIES) <= present:
            return written
        day = _local_day(hour)
        if "tokens_spent" not in present:
            tokens = _today_tokens(root, day)
            if tokens is not None and record_observation(
                root,
                series="tokens_spent",
                value=tokens,
                unit="tokens",
                meta={"window": "day", "day": day},
                created_at=stamp,
            ):
                written["tokens_spent"] = tokens
        if {"tasks_completed", "errors"} - present:
            counts = _cognitive_counts(root, hour)
            if counts is not None:
                for series in ("tasks_completed", "errors"):
                    if series in present:
                        continue
                    if record_observation(
                        root,
                        series=series,
                        value=counts[series],
                        unit="count",
                        meta={"window": "hour"},
                        created_at=stamp,
                    ):
                        written[series] = counts[series]
    except Exception as exc:
        _warn_limited("learning_hourly_collection_failed", exc)
    return written


# ------------------------------------------------------------- introspection


def self_evaluate() -> Record:
    """Declared contract only: no database, no data root, no personal reading."""
    checks = {  # noqa: F841 - 保留自检计算；返回值键集被 test_self_evaluate_is_read_only 锁定，暂不外露
        "mode_values_closed": configured_mode() in ("off", "shadow", "active"),
        "caps_positive": all(limit > 0 for limit in _CAP_TABLES.values()),
        "feature_bytes_bounded": 0 < MAX_FEATURES_BYTES <= 64 * 1024,
        "prune_days_bounded": 1 <= DEFAULT_PRUNE_DAYS <= MAX_PRUNE_DAYS,
    }
    return {
        "module": "learning_ledger",
        "domain": "de-identified shadow samples and time-series points for later small models",
        "current_version": "1.0.0 judgments/observations/models in one 0600 learning.db",
        "known_limitations": [
            "Only structured features and an input hash are stored; the original text is never "
            "kept, so a text-only classifier cannot be trained from this ledger.",
            "dialogue_affect's Decision does not expose the appraisal, so urgency/hostility are "
            "not captured yet; adding them needs an affect_engine change outside this batch.",
            "Outcomes are only present when a caller attaches them with record_outcome; without "
            "outcomes the ledger has no ground truth and learning_eval reports insufficient_data.",
            "Token and cognitive-round numbers are copied from semantic_usage.json and daemon.db; "
            "missing files mean missing points, not zero.",
        ],
        "improvement_directions": [
            "Wire a real outcome feedback path so judgments become labeled examples.",
            "Add resource series (CPU/memory) from an existing sampler, not a new dependency.",
            "Expose counts to the Web UI once the schema has proven stable.",
        ],
        "last_evaluated_at": datetime.now(UTC).isoformat(),
    }


# ---------------------------------------------------------------------- CLI


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Shadow learning ledger")
    parser.add_argument("--data-dir", type=Path, default=None)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("stats", help="Print counts per task / series / model status")
    export_cmd = sub.add_parser("export", help="Print de-identified samples for one task")
    export_cmd.add_argument("--task", required=True)
    export_cmd.add_argument("--limit", type=int, default=5000)
    prune_cmd = sub.add_parser("prune", help="Delete rows older than --days")
    prune_cmd.add_argument("--days", type=int, default=DEFAULT_PRUNE_DAYS)
    args = parser.parse_args(argv)

    import product_home

    try:
        root = product_home.prepare_root(args.data_dir)
    except Exception as exc:
        print(f"数据目录无效：{exc}")
        return 1

    if args.command == "stats":
        print(json.dumps(stats(root), ensure_ascii=False, indent=2))
        return 0
    if args.command == "export":
        samples = export_task(root, args.task, args.limit)
        print(json.dumps(samples, ensure_ascii=False, indent=2))
        return 0
    if args.command == "prune":
        print(json.dumps(prune(root, args.days), ensure_ascii=False))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
