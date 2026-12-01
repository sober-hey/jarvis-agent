"""SQLite-backed suppression of repetitive housekeeping entries."""
from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Mapping
from typing import Any


def enabled() -> bool:
    return os.environ.get("JARVIS_MEMORY_STOP_GROWTH", "on").lower() != "off"


_VOLATILE_KEYS = frozenset({"id", "event_id", "observation_id"})
# Point IDs are only volatile on the observation envelope: the event payload,
# its ``data`` object and the ``data.sense_event`` record. Business objects
# nested deeper keep their own ``id`` so distinct records never collapse.
_VOLATILE_PATHS = frozenset({(), ("data",), ("data", "sense_event")})


def _stable_payload(value: Any, path: tuple[str, ...] = ()) -> Any:
    """Canonicalize an observation, excluding volatile point IDs on the envelope only."""
    if isinstance(value, dict):
        return {
            key: _stable_payload(item, path + (key,))
            for key, item in sorted(value.items())
            if not (path in _VOLATILE_PATHS and key in _VOLATILE_KEYS)
        }
    if isinstance(value, list):
        return [_stable_payload(item, path + ("[]",)) for item in value]
    return value


def origin_key(origin: sqlite3.Row | Mapping[str, Any] | None, belief: str) -> str | None:
    if origin is None or not isinstance(belief, str) or not belief.strip():
        return None
    try:
        payload = json.loads(origin["payload"])
        category = origin["category"]
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    if not isinstance(payload, dict) or not isinstance(category, str):
        return None
    data = payload.get("data")
    sense = data.get("sense_event") if isinstance(data, dict) else None
    if not isinstance(sense, dict) or any(
        not isinstance(sense.get(name), str) or not sense.get(name).strip()
        for name in ("source", "kind")
    ):
        return None
    # v2 prefix makes old truncated keys non-matching during an upgrade.
    identity = {
        "belief": belief,
        "category": origin["category"],
        "payload": _stable_payload(payload),
    }
    try:
        source = origin["source"]
    except (KeyError, IndexError):
        source = None
    if source is not None:
        identity["source"] = source
    try:
        return "v2:" + json.dumps(identity, ensure_ascii=False, sort_keys=True,
                                   separators=(",", ":"), allow_nan=False)
    except ValueError:
        return None  # NaN/Infinity parsed from a damaged row: no key, never an exception


def prepare_origins(db: sqlite3.Connection) -> None:
    db.executescript("""
        CREATE TABLE IF NOT EXISTS memory_origin_keys_v1 (
            semantic_key TEXT PRIMARY KEY, receipt_id TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS memory_origin_handled_v1 (
            origin_id TEXT PRIMARY KEY, belief_id TEXT NOT NULL, receipt_id TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS memory_origin_cursor_v1 (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1), seq INTEGER NOT NULL
        );
        INSERT OR IGNORE INTO memory_origin_cursor_v1 VALUES(1,0);
    """)


def sync_origins(db: sqlite3.Connection) -> None:
    """Seed from the immutable ledger, including receipts made with suppression off."""
    cutoff = db.execute("SELECT seq FROM memory_origin_cursor_v1 WHERE singleton=1").fetchone()[0]
    rows = db.execute(
        "SELECT r.seq,r.id,r.payload,r.source,o.category,o.payload AS origin_payload,o.source AS origin_source FROM entries r "
        "LEFT JOIN entries o ON o.id=CASE WHEN json_valid(r.payload) THEN json_extract(r.payload,'$.origin_id') END "
        "WHERE r.category='belief_origin' AND r.seq>? ORDER BY r.seq", (cutoff,))
    for row in rows:
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            payload = None  # one unreadable receipt must not stall the catalog
        if isinstance(payload, dict) and payload.get("status") == "historical_or_duplicate":
            origin = {"category": row["category"], "payload": row["origin_payload"],
                      "source": row["origin_source"]} if row["origin_payload"] else None
            key = origin_key(origin, payload.get("belief_id"))
            if key:
                db.execute("INSERT OR IGNORE INTO memory_origin_keys_v1 VALUES(?,?)", (key, row["id"]))
        cutoff = row["seq"]
    db.execute("UPDATE memory_origin_cursor_v1 SET seq=? WHERE singleton=1", (cutoff,))


def historical_receipt(db: sqlite3.Connection, origin: str, belief: str) -> str | None:
    """Return the representative receipt and remember this exact processed origin."""
    row = db.execute("SELECT category,payload,source FROM entries WHERE id=?", (origin,)).fetchone()
    key = origin_key(row, belief)
    if not key:
        return None
    receipt = db.execute(
        "SELECT receipt_id FROM memory_origin_keys_v1 WHERE semantic_key=?", (key,)).fetchone()
    if not receipt:
        return None
    # One small acknowledgement per processed event preserves pending semantics;
    # these derived rows must not be discarded without rebuilding pending state.
    db.execute("INSERT OR IGNORE INTO memory_origin_handled_v1 VALUES(?,?,?)", (origin, belief, receipt[0]))
    return receipt[0]


def remember_origin(db: sqlite3.Connection, origin: str, belief: str, receipt: str) -> None:
    row = db.execute("SELECT category,payload,source FROM entries WHERE id=?", (origin,)).fetchone()
    key = origin_key(row, belief)
    if key:
        db.execute("INSERT OR IGNORE INTO memory_origin_keys_v1 VALUES(?,?)", (key, receipt))


def previous_scan(db: sqlite3.Connection, payload: Mapping[str, Any], source: str,
                  refs: list[str]) -> dict[str, Any] | None:
    row = db.execute("SELECT * FROM entries WHERE category='context_scan' ORDER BY seq DESC LIMIT 1").fetchone()
    if row is None or row["source"] != source:
        return None
    try:
        old_refs = json.loads(row["refs"])
        old = json.loads(row["payload"])
    except (TypeError, ValueError):
        return None  # an unreadable previous scan never suppresses a new one
    if old_refs != refs or not isinstance(old, dict):
        return None

    def canonical(value: Mapping[str, Any]) -> str:
        return json.dumps({k: v for k, v in value.items() if k != "round"},
                          sort_keys=True, ensure_ascii=False, allow_nan=False)

    try:
        if canonical(old) != canonical(payload):
            return None
    except ValueError:
        return None  # non-finite numbers in either side: never suppress, never raise
    return {"id": row["id"], "category": row["category"], "created_at": row["created_at"],
            "source": row["source"], "payload": old, "refs": old_refs}


def self_evaluate() -> dict[str, object]:
    """Report this module's declared suppression policy; never opens a database."""
    return {
        "module": "memory_growth",
        "domain": "semantic-key suppression of repetitive belief_origin receipts and "
                  "adjacent identical context scans",
        "current_version": "1.0.0",
        "checks": {
            "default_on_with_env_escape": enabled(),
            "origin_key_requires_belief_category_kind_source": origin_key(
                {"category": "event", "payload": '{"kind":"tick","data":{"sense_event":'
                                                '{"source":"sample","kind":"sample"}}}'},
                "belief",
            )
            is not None,
            "origin_key_rejects_missing_sense_source": origin_key(
                {"category": "event", "payload": '{"kind":"tick","data":{}}'}, "belief"
            )
            is None,
        },
        "known_limitations": [
            "Suppression keys live in derived mind tables (memory_origin_keys_v1, "
            "memory_origin_handled_v1, memory_origin_cursor_v1); dropping them without a "
            "rebuild re-opens historical acknowledgements for one round per catalog.",
            "The key covers belief id, origin category, payload kind, sense source and sense "
            "kind; payload identity otherwise includes all fields except volatile id, event_id "
            "and observation_id values, so differing stable fields do not collapse.",
            "Context-scan suppression only compares the immediately previous scan row with the "
            "same source and refs; it is not a global dedupe of historical scans.",
            "No knowledge-graph projection and no resident caller of its own: curiosity and "
            "daemon_wiring own the runtime wiring.",
        ],
        "improvement_directions": [
            "Project the semantic key and handled-origin markers so a rebuild can be verified "
            "against the immutable ledger instead of memory.",
            "Measure a full retention window on production data before claiming a steady-state "
            "growth bound.",
        ],
    }
