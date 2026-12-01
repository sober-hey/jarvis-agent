"""approval_reason_v1: reject reasons and the per-item decision history.

Contract: docs/contracts/SPEND_APPROVAL_CONTRACT.md §1 (server answer of
2026-11-10), narrowed by the client-confirmed rules for this rollout:

- ``reason`` rides only on ``decision=reject``; ``approve`` carrying it is a
  400 ``reason_not_allowed``.  It participates in the bridge payload_digest
  (same request_id, different reason -> 409 ``request_id_payload_conflict``)
  and is echoed by the receipt as ``reason`` (the text as submitted) plus
  ``reason_sha256`` (sha256 hex of the trimmed, NFC-normalized UTF-8 text).
- ``GET v1/mobile-approvals/{id}/decisions`` returns every stored decision for
  one item, newest first, behind an opaque cursor.

Prior art folded into the choices here:

- Cursor pagination: the opaque base64 position token used by Slack
  (https://api.slack.com/apis/pagination) and Google AIP-158.  The token
  encodes the (created_at, request_id) sort key so equal timestamps stay
  unambiguous, and ``next_cursor`` is null exactly when no further page
  exists.
- NFC normalization of user text: W3C Character Model
  (https://www.w3.org/TR/charmod-norm/) - normalize for comparison and
  digests, keep the original for display; NFC because typed text is almost
  always already in that form.
- SQLite column addition: PRAGMA table_info check + ALTER TABLE ADD COLUMN
  (SQLite has no ADD COLUMN IF NOT EXISTS); see
  https://sqlite.org/lang_altertable.html and
  https://stackoverflow.com/questions/3604310/.

Nothing in this module writes user content to stderr; the gateway log line
stays device/route/status/ms.
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import sqlite3
import unicodedata
from contextlib import closing
from pathlib import Path
from typing import Any

# Contract §1: 1-500 codepoints after trim + NFC; control characters are not
# allowed except the newline.
REASON_MAX_CODEPOINTS = 500

# Decision-history pagination window (client-confirmed rules).
HISTORY_DEFAULT_LIMIT = 20
HISTORY_MAX_LIMIT = 50
MAX_CURSOR_CHARS = 512
# R3: bound the digits of a cursor integer anchor before any float
# conversion.  Anchors are Unix timestamps (about 10 digits); 30 digits
# stays far inside double range, while a forged 310-digit JSON integer
# still fits in a legally short token and must be refused up front.
MAX_ANCHOR_DIGITS = 30

# Receipt projection shared by the bridge and the history route: the client
# decodes exactly these fields, ``reason``/``reason_sha256`` last so the
# historical eleven-field order is unchanged ahead of them.
RECEIPT_FIELDS: tuple[str, ...] = (
    "request_id", "decision", "kind", "id", "revision", "digest",
    "accepted_at", "completed_at", "status", "effect", "error_code",
    "reason", "reason_sha256",
)

# The two decision tables both gain reason/reason_sha256 (contract §1).
_DECISION_TABLES = ("mobile_approval_requests", "mobile_approval_item_claims")
_REASON_COLUMNS = ("reason", "reason_sha256")


class ReasonError(Exception):
    """A refusal that maps to a documented status/code pair (bridge-shaped)."""

    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status, self.code = status, code


def normalize_reason(value: Any) -> tuple[str, str]:
    """Validate a reject reason; return (normalized text, sha256 hex).

    Pipeline (client-confirmed): strip leading/trailing whitespace, NFC,
    non-empty, 1-500 codepoints, no control characters except ``\\n``.
    ``reason_sha256`` is the sha256 hex of the normalized UTF-8 bytes, so the
    digest is stable across equivalent input spellings.
    """
    if not isinstance(value, str):
        raise ReasonError(400, "invalid_reason")
    text = unicodedata.normalize("NFC", value.strip())
    if not text or len(text) > REASON_MAX_CODEPOINTS:
        raise ReasonError(400, "invalid_reason")
    for char in text:
        # Cc is the plain "control character" reading of the contract; the
        # newline is the documented exception.  Surrogates (Cs) cannot be
        # encoded to UTF-8, so they are refused before they reach storage.
        # Format characters (Cf) stay allowed: ZWJ sequences are how emoji
        # families are typed.
        if char != "\n" and unicodedata.category(char) in ("Cc", "Cs"):
            raise ReasonError(400, "invalid_reason")
    return text, hashlib.sha256(text.encode("utf-8")).hexdigest()


# -- history pagination -----------------------------------------------------


def _parse_limit(value: Any) -> int:
    if value is None:
        return HISTORY_DEFAULT_LIMIT
    if isinstance(value, bool):
        raise ReasonError(400, "invalid_request")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str):
        # R3: str.isdigit() admits Unicode digits that int() refuses (the
        # superscript two) or reads as a different value (Arabic-Indic
        # nine), and an overlong digit string hits the interpreter's
        # integer string conversion limit.  The whitelist is ASCII decimal
        # digits with a short length bound, and the conversion is guarded
        # anyway, so every bad limit is a 400 invalid_request.
        if not value.isascii() or not value.isdigit() or len(value) > 4:
            raise ReasonError(400, "invalid_request")
        try:
            number = int(value)
        except ValueError:
            raise ReasonError(400, "invalid_request") from None
    else:
        raise ReasonError(400, "invalid_request")
    if not 1 <= number <= HISTORY_MAX_LIMIT:
        raise ReasonError(400, "invalid_request")
    return number


def encode_cursor(created_at: float, request_id: str) -> str:
    """Opaque position token: the (created_at, request_id) sort key."""
    raw = json.dumps({"a": created_at, "r": request_id},
                     separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(token: Any) -> tuple[float, str]:
    if not isinstance(token, str) or not token or len(token) > MAX_CURSOR_CHARS:
        raise ReasonError(400, "invalid_request")
    try:
        padded = token + "=" * (-len(token) % 4)
        payload: Any = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
    except (ValueError, UnicodeError):
        raise ReasonError(400, "invalid_request") from None
    anchor: Any = None
    anchor_id: Any = None
    if isinstance(payload, dict):
        anchor, anchor_id = payload.get("a"), payload.get("r")
    if (not isinstance(payload, dict) or set(payload) != {"a", "r"}
            or isinstance(anchor, bool)
            or not isinstance(anchor, (int, float))
            or not isinstance(anchor_id, str)
            or not anchor_id or len(anchor_id) > 128):
        raise ReasonError(400, "invalid_request")
    # A lone surrogate ({"r": "\ud800"}) decodes as a str and then blows up
    # when SQLite binds it; anything that is not valid UTF-8 is refused here.
    try:
        anchor_id.encode("utf-8")
    except UnicodeEncodeError:
        raise ReasonError(400, "invalid_request") from None
    # R3: a legally short token can still carry a 310-digit JSON integer
    # that passes the type check above; bound the integer's digits before
    # any float conversion, then guard the conversions themselves (both
    # math.isfinite and float() overflow on huge integers), so every
    # forged cursor is a 400 invalid_request, never an unhandled crash.
    if isinstance(anchor, int) and len(str(abs(anchor))) > MAX_ANCHOR_DIGITS:
        raise ReasonError(400, "invalid_request")
    try:
        finite = math.isfinite(anchor)
    except (OverflowError, ValueError):
        raise ReasonError(400, "invalid_request") from None
    if not finite:
        raise ReasonError(400, "invalid_request")
    try:
        return float(anchor), anchor_id
    except (OverflowError, ValueError):
        raise ReasonError(400, "invalid_request") from None


def decision_history(db_path: Path | str, item_id: str, *,
                     limit: Any = None, cursor: Any = None) -> dict[str, Any]:
    """All stored decisions for one item, newest first, cursor-paginated.

    Rows are the owner's own decision ledger (every device of the single
    owner this bridge serves); each item is projected with RECEIPT_FIELDS,
    exactly like the receipt route.
    """
    page_size = _parse_limit(limit)
    after = None if cursor in (None, "") else decode_cursor(cursor)
    sql = ("SELECT request_id, receipt_json, created_at FROM mobile_approval_requests"
           " WHERE item_id=?")
    params: list[Any] = [item_id]
    if after is not None:
        anchor, anchor_id = after
        sql += " AND (created_at < ? OR (created_at = ? AND request_id < ?))"
        params += [anchor, anchor, anchor_id]
    sql += " ORDER BY created_at DESC, request_id DESC LIMIT ?"
    params.append(page_size + 1)
    with closing(sqlite3.connect(db_path, timeout=10)) as db:
        db.execute("PRAGMA busy_timeout=10000")
        db.row_factory = sqlite3.Row
        rows = db.execute(sql, params).fetchall()
    has_more = len(rows) > page_size
    rows = rows[:page_size]
    items = [{key: json.loads(row["receipt_json"]).get(key)
              for key in RECEIPT_FIELDS} for row in rows]
    next_cursor = (encode_cursor(rows[-1]["created_at"], rows[-1]["request_id"])
                   if has_more and rows else None)
    return {"items": items, "next_cursor": next_cursor}


# -- storage migration ------------------------------------------------------


def migrate(db: sqlite3.Connection) -> list[str]:
    """Add reason/reason_sha256 to the decision tables when missing.

    ALTER TABLE ADD COLUMN only; existing rows keep NULL (contract §1).
    SQLite has no ``ADD COLUMN IF NOT EXISTS``, so column presence is checked
    via PRAGMA table_info first.
    """
    added: list[str] = []
    for table in _DECISION_TABLES:
        columns = {row[1] for row in db.execute(f'PRAGMA table_info("{table}")')}
        if not columns:
            continue  # table absent; the DDL creates it with the columns
        for column in _REASON_COLUMNS:
            if column not in columns:
                db.execute(f'ALTER TABLE "{table}" ADD COLUMN "{column}" TEXT')
                added.append(f"{table}.{column}")
    return added

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "approval_reason",
        "domain": "observability_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
