"""The only write entry for product memory/knowledge: append to mind.db, never block the reply.

Everything that records a memory fact, requirement, decision, commitment, risk,
direction change, cross-session insight or preference goes through
:func:`remember` (or its thin wrappers).  The single source of truth is the
append-only ``mind.db.entries`` table; ``memory.db`` and ``memory_index.db`` are
rebuildable projections built elsewhere.

Import has no side effects.  The hot path (``register_turn``) is rule based,
pure-Python and bounded: it never calls a model and never waits more than the
configured budget before giving the rest to the background sweeper.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
import unicodedata
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

MODULE = "memory_bus"
VERSION = "1.0"

KINDS: tuple[str, ...] = (
    "fact", "requirement", "decision", "state_change", "commitment",
    "risk", "direction_change", "cross_session", "preference",
)
SOURCES: tuple[str, ...] = (
    "chat", "daemon", "code", "migration", "reflection", "sense", "recording",
)
# 分记忆库（scope 命名空间 "domain:<name>"）：生活记忆每天只写结论，不写原始采样
DOMAINS: tuple[str, ...] = ("location", "health", "recording")
MAX_PAYLOAD_BYTES = 524288

# 待确认参数 MEMORY_HOT_SYNC_MS，见方案附录 A（建议初值 50 毫秒）
MEMORY_HOT_SYNC_MS = 50
# 待确认参数 MEMORY_SWEEP_BATCH，见方案附录 A（建议初值 200）
MEMORY_SWEEP_BATCH = 200

GLOBAL_DEFAULT_KINDS: frozenset[str] = frozenset(
    {"requirement", "preference", "commitment", "risk", "direction_change", "cross_session"}
)
SESSION_DEFAULT_KINDS: frozenset[str] = frozenset({"fact", "decision", "state_change"})

# 原始对话准入（S3.6.2）
MAX_RAW_DIALOGUE_CHARS = 4000
RAW_DIALOGUE_MARKERS: tuple[str, ...] = ("用户说：", "Sir：", "user:", "assistant:", "我：", "你：")

SYSTEM_SESSIONS = ("s-unassigned", "s-routine")


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def content_hash(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _mind_path(root: Path | None) -> Path:
    base = Path(root) if root is not None else Path(os.environ.get("JARVIS_DATA_ROOT", "."))
    return base / "mind.db"


def _alert(root: Path | None, message: str, alert_id: str) -> None:
    """Best-effort system alert; never raises."""
    try:
        import system_alerts

        system_alerts.record(
            root, level="warning", source="memory_bus", message=str(message)[:200],
            alert_id=alert_id,
        )
    except Exception:  # noqa: BLE001 - alerts must never break the caller
        return


def _day() -> str:
    return time.strftime("%Y%m%d", time.localtime())


_ENTRIES_DDL = """
CREATE TABLE IF NOT EXISTS entries (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
    category TEXT NOT NULL, created_at TEXT NOT NULL,
    source TEXT NOT NULL, payload TEXT NOT NULL, refs TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS no_update BEFORE UPDATE ON entries
    BEGIN SELECT RAISE(ABORT,'append only'); END;
CREATE TRIGGER IF NOT EXISTS no_delete BEFORE DELETE ON entries
    BEGIN SELECT RAISE(ABORT,'append only'); END;
CREATE INDEX IF NOT EXISTS entries_category_seq ON entries(category,seq);
"""


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(_ENTRIES_DDL)


def _connect_read(root: Path | None) -> sqlite3.Connection:
    db = sqlite3.connect(_mind_path(root), timeout=2.0)
    db.row_factory = sqlite3.Row
    return db


# --------------------------------------------------------------------------- #
# Scope rules (S3.2.2)
# --------------------------------------------------------------------------- #
def default_scope(kind: str, session_id: str | None) -> str:
    """requirement/…/cross_session -> 'global'; fact/decision/state_change -> 'session:<id>'."""
    if kind in GLOBAL_DEFAULT_KINDS:
        return "global"
    sid = session_id or "s-unassigned"
    return f"session:{sid}"


def _known_session(root: Path | None, session_id: str) -> bool:
    if session_id in SYSTEM_SESSIONS:
        return True
    if root is None and not os.environ.get("JARVIS_DATA_ROOT"):
        return False
    db_path = (Path(root) if root is not None else Path(os.environ["JARVIS_DATA_ROOT"])) / "state" / "session" / "session.db"
    if not db_path.exists():
        return False
    try:
        db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
        try:
            row = db.execute("SELECT 1 FROM sessions WHERE session_id=? LIMIT 1", (session_id,)).fetchone()
        finally:
            db.close()
        return row is not None
    except sqlite3.Error:
        return False


def _item_session(root: Path | None, item_id: str) -> str | None:
    base = Path(root) if root is not None else Path(os.environ.get("JARVIS_DATA_ROOT", "."))
    db_path = base / "state" / "memory" / "memory_index.db"
    if not db_path.exists():
        return None
    try:
        db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
        try:
            row = db.execute("SELECT session_id FROM memory_items WHERE item_id=?", (item_id,)).fetchone()
        finally:
            db.close()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    return str(row[0] or "")


def resolve_scope(scope: str, *, root: Path | None = None) -> dict[str, Any] | None:
    """Validate the scope grammar; downgrade unknown sessions; resolve item:<id>."""
    if not isinstance(scope, str):
        return None
    if scope == "global":
        return {"scope": "global", "session_id": "", "scope_downgraded": False}
    if scope.startswith("session:"):
        sid = scope[len("session:"):]
        if not sid:
            return None
        if _known_session(root, sid):
            return {"scope": f"session:{sid}", "session_id": sid, "scope_downgraded": False}
        return {"scope": "session:s-unassigned", "session_id": "s-unassigned", "scope_downgraded": True}
    if scope.startswith("domain:"):
        name = scope[len("domain:"):]
        if name not in DOMAINS:
            return None
        return {"scope": scope, "session_id": "", "scope_downgraded": False}
    if scope.startswith("item:"):
        item_id = scope[len("item:"):]
        if not item_id:
            return None
        sid = _item_session(root, item_id)
        if sid is None:
            return None
        return {"scope": scope, "session_id": sid, "scope_downgraded": False}
    return None


def _looks_like_raw_dialogue(content: str) -> bool:
    head = content.strip()[:200]
    return any(marker in head for marker in RAW_DIALOGUE_MARKERS)


# --------------------------------------------------------------------------- #
# Draft / remember
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Draft:
    kind: str
    content: str
    scope: str
    source_kind: str
    source_ref: str
    evidence: tuple[str, ...] = ()
    importance: float = 0.5
    confidence: float = 0.6
    valid_from: float | None = None
    supersedes: str | None = None
    supersede_intent: str = "supersede"
    idem_key: str = ""
    rule_id: str = ""


def _validate(draft: Draft, root: Path | None) -> tuple[dict[str, Any] | None, str]:
    if draft.kind not in KINDS:
        return None, f"kind:{draft.kind}"
    if draft.source_kind not in SOURCES:
        return None, f"source_kind:{draft.source_kind}"
    if not draft.content or not str(draft.content).strip():
        return None, "empty"
    if len(draft.content.encode("utf-8")) > MAX_PAYLOAD_BYTES:
        return None, "too_large"
    if not draft.source_ref:
        return None, "no_source_ref"
    if not (0.0 <= float(draft.confidence) <= 1.0):
        return None, "confidence"
    if not (0.0 <= float(draft.importance) <= 1.0):
        return None, "importance"
    resolved = resolve_scope(draft.scope, root=root)
    if resolved is None:
        return None, f"scope:{draft.scope}"
    # 原始对话全文不准进 global（S3.6.2）
    if resolved["scope"] == "global" and (
        len(draft.content) > MAX_RAW_DIALOGUE_CHARS or _looks_like_raw_dialogue(draft.content)
    ):
        return None, "raw_global"
    # domain:<name> 不套 GLOBAL 准入（不受 kind 默认 scope 与原始对话标记影响），但长度上限照旧
    if resolved["scope"].startswith("domain:") and len(draft.content) > MAX_RAW_DIALOGUE_CHARS:
        return None, "too_long_domain"
    return resolved, ""


def _row_from(payload: dict[str, Any], row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "category": row["category"],
        "created_at": row["created_at"],
        "source": row["source"],
        "payload": json.loads(row["payload"]),
        "refs": json.loads(row["refs"]),
    }


def _write(
    category: str,
    payload: dict[str, Any],
    *,
    source: str,
    refs: Sequence[str],
    root: Path | None,
    deadline_ms: int | None,
) -> dict[str, Any] | None:
    """Bounded append. Never raises; returns the written (or existing) row or None."""
    deadline = int(deadline_ms if deadline_ms is not None else MEMORY_HOT_SYNC_MS)
    path = _mind_path(root)
    idem_key = payload.get("idem_key") or ""
    try:
        if path.is_symlink():
            return None
        conn = sqlite3.connect(path, timeout=max(deadline, 1) / 1000.0, isolation_level=None)
    except sqlite3.Error:
        return None
    try:
        conn.row_factory = sqlite3.Row
        try:
            conn.execute(f"PRAGMA busy_timeout={max(deadline, 1)}")
            _ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            if idem_key:
                existing = conn.execute(
                    "SELECT * FROM entries WHERE category=? AND json_extract(payload,'$.idem_key')=? LIMIT 1",
                    (category, idem_key),
                ).fetchone()
                if existing is not None:
                    conn.execute("COMMIT")
                    return _row_from(payload, existing)
            identity = uuid.uuid4().hex
            created_at = _now_iso()
            body = json.dumps(payload, ensure_ascii=False, allow_nan=False)
            if len(body.encode("utf-8")) > MAX_PAYLOAD_BYTES:
                conn.execute("ROLLBACK")
                return None
            conn.execute(
                "INSERT INTO entries(id,category,created_at,source,payload,refs) VALUES(?,?,?,?,?,?)",
                (identity, category, created_at, source, body, json.dumps(list(refs))),
            )
            conn.execute("COMMIT")
        except sqlite3.OperationalError:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            _alert(root, "memory-bus-slow", f"memory-bus-slow-{_day()}")
            return None
    finally:
        conn.close()
    return {
        "id": identity,
        "category": category,
        "created_at": created_at,
        "source": source,
        "payload": payload,
        "refs": list(refs),
    }


def remember(draft: Draft, *, source: str, root: Path | None = None,
             deadline_ms: int | None = None) -> dict[str, Any] | None:
    """Validate, dedupe on idem_key, append one memory entry. Returns row or None."""
    resolved, reason = _validate(draft, root)
    if resolved is None:
        _alert(root, f"memory-bus-invalid-{reason}", f"memory-bus-invalid-{_day()}")
        return None
    kind = draft.kind
    session_id = resolved["session_id"]
    valid_from = draft.valid_from if draft.valid_from is not None else time.time()
    idem = draft.idem_key or f"mem:{kind}:{content_hash(draft.content)[:16]}:{resolved['scope']}"
    payload: dict[str, Any] = {
        "schema": "mem-v1",
        "kind": kind,
        "content": draft.content,
        "content_hash": content_hash(draft.content),
        "scope": resolved["scope"],
        "session_id": session_id,
        "source_kind": draft.source_kind,
        "source_ref": draft.source_ref,
        "evidence_ids": list(draft.evidence),
        "confidence": float(draft.confidence),
        "importance": float(draft.importance),
        "valid_from": float(valid_from),
        "supersedes": draft.supersedes,
        "supersede_intent": draft.supersede_intent,
        "idem_key": idem,
    }
    if draft.rule_id:
        payload["rule_id"] = draft.rule_id
    if resolved.get("scope_downgraded"):
        payload["scope_downgraded"] = True
    row = _write(f"memory.{kind}", payload, source=source, refs=list(draft.evidence),
                 root=root, deadline_ms=deadline_ms)
    if row is not None:
        try:
            import mode_flags

            if mode_flags.mode("JARVIS_MEMORY_BUS_MODE") == "shadow":
                mode_flags.shadow_record(
                    root or Path(os.environ.get("JARVIS_DATA_ROOT", ".")),
                    "memory_bus",
                    {"kind": kind, "scope": payload["scope"], "source_ref": draft.source_ref},
                    {"idem_key": idem},
                )
        except Exception:  # noqa: BLE001
            pass
    return row


def remember_simple(kind: str, content: str, *, scope: str,
                    source: str, source_kind: str,
                    source_ref: str, evidence: Sequence[str] = (),
                    importance: float = 0.5, confidence: float = 0.6,
                    valid_from: float | None = None, supersedes: str | None = None,
                    idem_key: str = "", root: Path | None = None,
                    deadline_ms: int | None = None) -> dict[str, Any] | None:
    draft = Draft(
        kind=kind, content=content, scope=scope, source_kind=source_kind,
        source_ref=source_ref, evidence=tuple(evidence), importance=importance,
        confidence=confidence, valid_from=valid_from, supersedes=supersedes,
        idem_key=idem_key,
    )
    return remember(draft, source=source, root=root, deadline_ms=deadline_ms)


def append_entry(category: str, payload: Mapping[str, Any], *, source: str,
                 root: Path | None = None, deadline_ms: int | None = None,
                 refs: Sequence[str] = ()) -> dict[str, Any] | None:
    """Low-level append for operational categories (memory.access, memory.promotion…)."""
    body = dict(payload)
    return _write(category, body, source=source, refs=refs, root=root, deadline_ms=deadline_ms)


def remember_knowledge(*, category: str, title: str, body: str, tags: str = "",
                       source_uri: str = "", source_session_id: str = "",
                       evidence: Sequence[str] = (), source: str = "knowledge-base",
                       idem_key: str = "", root: Path | None = None) -> dict[str, Any] | None:
    if not title or not body:
        return None
    payload = {
        "schema": "kb-v1",
        "title": title,
        "body": body,
        "category": category,
        "tags": tags.split() if isinstance(tags, str) else list(tags),
        "source_uri": source_uri,
        "source_session_id": source_session_id,
        "evidence_ids": list(evidence),
        "idem_key": idem_key or f"kb:{content_hash(title + body)[:16]}",
    }
    return append_entry("knowledge." + category, payload, source=source, root=root,
                        refs=list(evidence))


# --------------------------------------------------------------------------- #
# Rule extractor (S3.3.2)
# --------------------------------------------------------------------------- #
RULE_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("decision", "定了/就这个/用 X/按 X 办", re.compile(r"(.{0,40}?(?:就)?(?:定|确定|敲定)了.{0,120})")),
    ("requirement", "记住/以后都/一律/必须", re.compile(r"((?:记住|以后都|以后一律|从今往后|一律|必须).{0,120})")),
    ("commitment", "答应/我保证/我一定/说好", re.compile(r"((?:答应|我保证|我一定|说好了).{0,120})")),
    ("risk", "风险是/隐患/担心", re.compile(r"((?:风险是|风险在|隐患|担心).{0,120})")),
    ("direction_change", "改成/换成/不做了/改方向", re.compile(r"((?:改成|换成|不做了|不做|改方向|取消这个方向).{0,120})")),
    ("state_change", "已经/现在/上线了/完成了", re.compile(r"((?:已经|目前已|现在已)[^。！？]{0,80}(?:上线|完成|切到|启用))")),
)

_KIND_PRIORITY = {
    "decision": 6, "commitment": 5, "requirement": 4,
    "direction_change": 3, "risk": 2, "state_change": 1,
}
_FIXED_IMPORTANCE = {
    "decision": 0.8, "commitment": 0.8, "risk": 0.8, "direction_change": 0.8,
}


def _nfkc(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "")


def _split_sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[。！？!?\n])", text)
    out: list[str] = []
    for part in parts:
        sentence = part.strip()
        if not sentence:
            continue
        if len(sentence) > 200:
            continue
        out.append(sentence)
    return out


def extract_rules(text: str, *, max_items: int = 8, session_id: str | None = None,
                  source_ref: str = "", source_kind: str = "chat") -> list[Draft]:
    """Deterministic, model-free extraction of the eight memory kinds."""
    if not text:
        return []
    # Keep the original text so extracted content stays verbatim (memory_distiller
    # assess_support needs to re-find exact characters); patterns are CJK-based so
    # full-width/NFKC normalisation buys nothing and would corrupt punctuation.
    norm = text
    drafts: list[Draft] = []
    seen: dict[str, str] = {}
    scope = default_scope("fact", session_id) if session_id else "global"
    for sentence in _split_sentences(norm):
        if "```" in sentence:
            continue
        is_question = any(ch in sentence for ch in "?？") or any(w in sentence for w in ("假设", "如果"))
        best_kind: str | None = None
        for kind, _label, pattern in RULE_PATTERNS:
            if kind in ("decision", "commitment") and is_question:
                continue
            match = pattern.search(sentence)
            if match is None:
                continue
            if best_kind is None or _KIND_PRIORITY[kind] > _KIND_PRIORITY[best_kind]:
                best_kind = kind
        if best_kind is None:
            continue
        content = sentence
        if content in seen:
            continue
        seen[content] = best_kind
        item_scope = default_scope(best_kind, session_id)
        drafts.append(Draft(
            kind=best_kind, content=content, scope=item_scope,
            source_kind=source_kind, source_ref=source_ref or "unknown",
            evidence=(source_ref,) if source_ref else (),
            importance=_FIXED_IMPORTANCE.get(best_kind, 0.5), confidence=0.6,
            rule_id=best_kind,
        ))
        if len(drafts) >= max_items:
            break
    return drafts


# --------------------------------------------------------------------------- #
# Timeline helpers & hot path (S3.3.1)
# --------------------------------------------------------------------------- #
def timeline_ref(root: Path, session: str, msg_id: int | None = None) -> str:
    """Resolve 'tl:<session>:<id>'. When msg_id is None, read engine-home MAX(id)."""
    if msg_id is not None:
        return f"tl:{session}:{int(msg_id)}"
    base = Path(root)
    db_path = base / "engine-home" / "state.db"
    if not db_path.exists():
        return f"turn:{session}"
    try:
        db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        try:
            row = db.execute("SELECT MAX(id) FROM messages WHERE session_id=?", (session,)).fetchone()
        finally:
            db.close()
    except sqlite3.Error:
        return f"turn:{session}"
    if not row or row[0] is None:
        return f"turn:{session}"
    return f"tl:{session}:{int(row[0])}"


def register_turn(*, root: Path, session_id: str, history_session: str, msg_id: int,
                  user_text: str, reply_text: str, deadline_ms: int = MEMORY_HOT_SYNC_MS
                  ) -> dict[str, int]:
    """Rule extraction + bounded write. Returns counts; never raises."""
    result = {"items": 0, "pending": 0, "budget_exceeded": 0}
    try:
        import mode_flags

        if mode_flags.mode("JARVIS_MEMORY_BUS_MODE") == "off":
            return result
    except Exception:  # noqa: BLE001
        return result
    try:
        t0 = time.monotonic()
        text = (user_text + "\n" + reply_text)[:4000]
        source_ref = timeline_ref(root, history_session, msg_id)
        drafts = extract_rules(text, session_id=session_id, source_ref=source_ref,
                               source_kind="chat")
        budget_exceeded = 0
        for draft in drafts:
            used_ms = (time.monotonic() - t0) * 1000.0
            remaining = deadline_ms - used_ms
            if remaining <= 0:
                budget_exceeded = 1
                break
            idem = f"tl:{session_id}:{msg_id}:{draft.kind}:{content_hash(draft.content)[:16]}"
            draft = Draft(**{**draft.__dict__, "scope": f"session:{session_id}" if draft.scope.startswith("session:") else draft.scope, "idem_key": idem})
            row = remember(draft, source="chat", root=root, deadline_ms=int(remaining))
            if row is not None:
                result["items"] += 1
        if budget_exceeded:
            pending_payload = {
                "schema": "mem-v1",
                "session_id": session_id,
                "source_ref": source_ref,
                "prompt_sha256": content_hash(text)[:16],
                "reason": "budget",
                "idem_key": f"pend:{session_id}:{msg_id}",
            }
            append_entry("memory.pending", pending_payload, source="chat", root=root,
                         deadline_ms=deadline_ms)
            result["pending"] = 1
            result["budget_exceeded"] = 1
    except Exception:  # noqa: BLE001 - hot path must never break the turn
        _alert(root, "memory hot path error", f"memory-hot-path-{_day()}")
        return {"items": 0, "pending": 0, "budget_exceeded": 0}
    return result


def self_evaluate() -> dict[str, object]:
    """Static metadata only: no database, no network."""
    return {
        "module": MODULE,
        "domain": "memory_write_bus",
        "current_version": VERSION,
        "known_limitations": [
            "热路径只做规则抽取；模型补齐在守护进程 memory_upkeep 里，不保证即时",
            "写失败不重试，靠幂等水位扫描兜底补齐",
            "scope 降级为 s-unassigned 时不阻塞写入，可能损失会话归属",
        ],
        "kinds": list(KINDS),
        "sources": list(SOURCES),
    }
