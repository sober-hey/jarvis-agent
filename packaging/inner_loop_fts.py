"""Local, disposable lexical recall projection; never edits source evidence.

FTS5 indexes words and CJK bigrams. Three independent ranked lists (lexical,
profile topic, entity/time) are fused with RRF(60). Index setup is explicit and
separate from query latency. No model, network, vectors or reranker here; the
optional semantic layer (semantic_memory.py, default off) hooks in at search().
"""

from __future__ import annotations

import json
import random
import re
import sqlite3
import time
import unicodedata
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote

import semantic_memory
import sql_bounded
from inner_loop import MindStore, Record

RRF_K = 60
MAX_QUERY_CHARS = 2048
MAX_TERMS = 64
CHANNEL_LIMIT = 32
# Ranking deadline. 120ms was a guess that assumed a warm page cache; on the
# 2026-10-30 1.1GB production copy the same 16-term query took 9ms warm and
# 249ms cold on first read of the FTS index, so a 120ms budget turned every
# cold start into `timeout` with an empty context corner. The caller
# (curiosity.context) runs under a 2100s round budget, so 500ms is still a
# rounding error; `ranked_search` additionally returns a labelled doc-order
# fallback if even this is exceeded.
RANK_DEADLINE_MS = 500.0
# The degraded path (ranking was cut) gets its own end-to-end budget instead of
# an untimed "grab the newest rows". 250ms covers a bounded MATCH+rowid scan and
# the handful of primary-key loads that name it; the budget is a ceiling, not a
# target, and the deadline handler stays armed until the last record is loaded.
DEGRADED_BUDGET_MS = 250.0
# Bulk loading a few evidence rows is cheap but still SQL: it runs under its own
# small allowance so a cold page fault returns "timeout" instead of raising into
# the thinking round.
HYDRATE_GRACE_S = 0.05
# BRAIN-006: match MindStore.connection()'s writer-vs-writer busy_timeout
# (inner_loop.py). The voice gateway appends to the same mind.db concurrently
# (voice/voice_ledger.py); 25ms was too short to survive a brief overlap, so
# a normal lock wait turned into a whole thinking round failing outright.
# A module constant (not a literal) so tests can shrink it deterministically.
#
# This value is only safe to hold because RecallIndex is only ever
# constructed/called from Curiosity (curiosity.py), which inner_runtime.py's
# think/tasks/dispatch path runs under MODEL_BUDGET_SECONDS=2100s
# (jarvis_daemon.py); a single connection briefly blocked for up to 30s is
# negligible there. daemon_wiring.Wiring.activity_pending() -- the ~15s-budget
# idle-scheduler poll -- no longer touches RecallIndex at all (it now reads
# sense_rows()/messages directly). If a RecallIndex call is ever added back to
# a short-budget phase (activity_pending or similar), this timeout must be
# re-evaluated: 30s would then be long enough to make that phase itself miss
# its budget.
RECALL_BUSY_TIMEOUT_MS = 30000
# Ignore structural/provenance metadata, not domain-specific concepts.
TEXT_KEYS = frozenset(
    {
        "text",
        "content",
        "summary",
        "question",
        "goal",
        "reason",
        "subject",
        "attribute",
        "value",
        "title",
        "description",
        "message",
        "query",
        "name",
        "success_criteria",
    }
)
TOKEN = re.compile(r"[a-z0-9_]+|[\u3400-\u9fff]+")
DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
IDENTIFIER = re.compile(
    r"(?<![a-z0-9_])(?:[a-f0-9]{32,64}|[a-z][a-z0-9_]*"
    r"_[a-z0-9_]{24,})(?![a-z0-9_])"
)


def normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def terms(text: str, limit: int = MAX_TERMS) -> list[str]:
    result: list[str] = []
    for part in TOKEN.findall(normalize(text)):
        if "\u3400" <= part[0] <= "\u9fff":
            result.extend(part[i : i + 2] for i in range(len(part) - 1))
        elif len(part) > 1:
            result.append(part)
    return list(dict.fromkeys(result))[:limit]


# A long Chinese query becomes up to 64 bigrams, most of them common enough to
# match nearly every document. FTS5 must score every match before ORDER BY
# bm25 ... LIMIT, so those terms buy no precision and cost the whole deadline.
# Measured on the 2026-10-30 production copy (16,946 docs): 64 terms matched
# 15,842 docs, bm25 alone 52ms, full ranking 69ms on a warm page cache; a
# document-frequency budget cut the scoring set to a few hundred docs and the
# same ranking to 1-3ms.
LEXICAL_TERM_CAP = 32
LEXICAL_COMMON_RATIO = 0.25
LEXICAL_DF_BUDGET = 400
LEXICAL_FALLBACK_TERMS = 8


def select_lexical_terms(
    db: sqlite3.Connection,
    query_terms: list[str],
    *,
    cap: int = LEXICAL_TERM_CAP,
    ratio: float = LEXICAL_COMMON_RATIO,
    budget: int = LEXICAL_DF_BUDGET,
) -> list[str]:
    """Pick the most selective query terms before building the MATCH string.

    A bigram found in a quarter of the corpus cannot distinguish a hit, and
    even "selective" terms add up: 32 terms averaging 139 documents each is a
    ~4,400-document scoring set, which is what made bm25 + the progress-handler
    checks cross 120ms. Terms are taken rarest-first while their document
    frequencies sum to ``budget`` (an upper bound on the match set), so the
    work is bounded by corpus width instead of query length. When every term is
    common, the eight rarest are kept so the channel degrades rather than going
    blind.
    """
    ordered = list(dict.fromkeys(query_terms))
    if len(ordered) <= LEXICAL_FALLBACK_TERMS:
        return ordered
    try:
        marks = ",".join("?" for _ in ordered)
        df = {
            str(row[0]): int(row[1])
            for row in db.execute(
                f"SELECT term,doc FROM recall_vocab WHERE term IN ({marks})", tuple(ordered)
            )
        }
        total = int(db.execute("SELECT COUNT(*) FROM recall_docs_v1").fetchone()[0] or 1)
    except sqlite3.Error as error:
        # A deadline cut is not a schema problem: re-raise so the caller
        # degrades, instead of widening to 64 unscored terms.
        if "interrupted" in str(error):
            raise
        # Older projection without fts5vocab: bound the work by term count only.
        return ordered[:cap]
    scored = sorted((df.get(term, 0), term) for term in ordered)
    # A term the projection has never indexed matches no document. Keeping it
    # in a *capped* list only steals a slot from a term that does match: a query
    # of 32 unseen words plus one real anchor could fill the list with df=0
    # terms and make a query that had hits return nothing. Only observed terms
    # are selectable; no observed term means there is nothing to look for, and
    # the caller hears "no match" instead of a blind MATCH.
    present = [(count, term) for count, term in scored if count > 0]
    if not present:
        return []
    ceiling = total * ratio
    chosen: list[str] = []
    used = 0
    for count, term in present:
        if count > ceiling:
            continue
        if chosen and used + count > budget:
            break
        chosen.append(term)
        used += count
        if len(chosen) >= cap:
            break
    if not chosen:
        chosen = [term for _count, term in present[:LEXICAL_FALLBACK_TERMS]]
    return chosen


def text_values(value: Any, *, selected: bool = False, depth: int = 0) -> str:
    """Only textual content fields become a query, never IDs or JSON keys."""
    if depth > 6:
        return ""
    if isinstance(value, str):
        return value[:4096] if selected else ""
    if isinstance(value, dict):
        return " ".join(
            text_values(v, selected=selected or k in TEXT_KEYS, depth=depth + 1)
            for k, v in cast(Record, value).items()
        )[:8192]
    if isinstance(value, list):
        return " ".join(
            text_values(v, selected=selected, depth=depth + 1) for v in cast(list[Any], value)[:16]
        )[:8192]
    return ""


def background(payload: Record) -> bool:
    data = payload.get("data", payload)
    if not isinstance(data, dict):
        return True
    data = cast(Record, data)
    sense = data.get("sense_event", {})
    if not isinstance(sense, dict):
        sense = {}
    sense = cast(Record, sense)
    sample = sense.get("payload", data.get("result", {}))
    if isinstance(sample, dict) and any(
        cast(Record, sample).get(k) for k in ("synthetic", "backfill", "background_only")
    ):
        return True
    return bool(
        data.get("synthetic")
        or data.get("backfill")
        or data.get("background_only")
        or sense.get("synthetic")
        or sense.get("backfill")
        or sense.get("background_only")
        or sense.get("kind") == "backfill_summary"
    )


def effective_stamp(payload: Record, created_at: str) -> str:
    """An observation is visible only after ingestion AND all declared sample times."""
    stamps = [created_at]
    pending: list[Any] = [payload]
    while pending:
        value = pending.pop()
        if not isinstance(value, dict):
            continue
        for key, item in cast(Record, value).items():
            if isinstance(item, dict):
                pending.append(item)
            elif key in {"sampled_at", "observed_at", "timestamp", "occurred_at"}:
                if isinstance(item, str):
                    try:
                        moment = datetime.fromisoformat(item)
                        if moment.tzinfo is not None:
                            stamps.append(item)
                    except ValueError:
                        pass
    return max(stamps, key=datetime.fromisoformat)


def exact_topic(topic: str, query: str) -> bool:
    """ASCII token boundaries avoid age matching storage; CJK uses phrase spans."""
    topic, query = normalize(topic), normalize(query)
    if len(topic) < 2:
        return False
    if re.fullmatch(r"[a-z0-9_ ]+", topic):
        return re.search(r"(?<![a-z0-9_])" + re.escape(topic) + r"(?![a-z0-9_])", query) is not None
    return topic in query


def compact(record: Record) -> Record:
    """Bound only the recall view; the immutable source remains available by ID."""
    result: Record = {
        key: record[key]
        for key in (
            "id",
            "evidence_id",
            "recall_role",
            "category",
            "created_at",
            "source",
            "belief_id",
            "subject",
            "attribute",
            "value",
            "key",
            "confidence",
            "version",
        )
        if key in record
    }
    for key in ("value", "content"):
        if key in record:
            result[key] = str(record[key])[:768]
    if "payload" in record:
        result["payload"] = {"text": text_values(record["payload"])[:768]}
    if "refs" in record:
        result["refs"] = record["refs"][:8]
    return result


def readonly_optional(root: Path, name: str) -> sqlite3.Connection | None:
    """Absent optional stores stay absent; do not instantiate a writable store."""
    path = root / name
    if not path.exists():
        return None
    import os
    import stat

    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
    ):
        raise ValueError("Unsafe optional recall store")
    db = sqlite3.connect("file:" + quote(str(path), safe="/") + "?mode=ro", uri=True, timeout=0.025)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    return db


def task_query(store: MindStore, as_of: str) -> str:
    pieces: list[str] = []
    with store.connection() as db:
        rows = store.read(
            db,
            "SELECT payload,created_at FROM entries WHERE category='event' "
            "AND julianday(created_at)<=julianday(?) "
            "AND json_extract(payload,'$.kind') IN ('conversation','tool_result','file_result') "
            "ORDER BY seq DESC LIMIT 8",
            (as_of,),
            point="fts_task_query_events",
        )
        for row in rows:
            payload = json.loads(row[0])
            if not background(payload) and datetime.fromisoformat(
                effective_stamp(payload, row[1])
            ) <= datetime.fromisoformat(as_of):
                text = text_values(payload)[:512]
                if text:
                    pieces.append(text)
                if len(pieces) == 3:
                    break
        rows = store.read(
            db,
            "SELECT e.payload FROM curiosity_question_latest_v1 q "
            "JOIN entries e ON e.seq=q.seq WHERE q.state NOT IN ('resolved','closed','cancelled') "
            "AND julianday(e.created_at)<=julianday(?) ORDER BY q.seq DESC LIMIT 2",
            (as_of,),
            point="fts_task_query_questions",
        )
        pieces.extend(text_values(json.loads(row[0]))[:256] for row in rows)
    goals = readonly_optional(store.path.parent, "goals.db")
    if goals is not None:
        try:
            rows = goals.execute(
                "SELECT goal FROM goals WHERE completed=0 "
                "AND julianday(updated_at)<=julianday(?) "
                "ORDER BY created_at DESC LIMIT 2",
                (as_of,),
            ).fetchall()
            pieces.extend(str(row[0])[:256] for row in rows)
        finally:
            goals.close()
    return "\n".join(piece[:256] for piece in pieces if piece.strip())[:MAX_QUERY_CHARS]


def self_evaluate() -> Record:
    """Describe local retrieval only; does not open private state or claim deployment."""
    return {
        "module": "inner_loop_fts",
        "domain": "task-directed local lexical memory recall",
        "current_version": "FTS5 word/CJK-bigram + exact topic + entity/time RRF(60)",
        "known_limitations": [
            "No semantic vectors or reranking; lexical mismatch is not resolved.",
            "Projection catch-up is bounded; one context sync reads at most 256 rows per kind.",
            "The caller's final context budget can still remove retrieved evidence.",
            "Retrieval success is not verified answer correctness or resident deployment.",
        ],
        "improvement_directions": [
            "Verify evidence survives the final assembled prompt budget.",
            "Evaluate a sealed human-reviewed set beyond identifier/topic questions.",
        ],
        "last_evaluated_at": None,  # static descriptor, not a clocked validation receipt
    }


class RecallIndex:
    def __init__(self, store: MindStore) -> None:
        self.store = store
        with self.connection() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS recall_docs_v1 ("
                "doc INTEGER PRIMARY KEY, evidence TEXT NOT NULL UNIQUE, "
                "kind TEXT NOT NULL, identity TEXT NOT NULL, stamp TEXT NOT NULL, "
                "topic TEXT NOT NULL, entity TEXT NOT NULL, tokens TEXT NOT NULL)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS recall_identity_v1 ON recall_docs_v1(identity,stamp)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS recall_entities_v1 ("
                "entity TEXT NOT NULL,doc INTEGER NOT NULL,PRIMARY KEY(entity,doc)) "
                "WITHOUT ROWID"
            )
            db.execute("CREATE INDEX IF NOT EXISTS recall_entity_doc_v1 ON recall_entities_v1(doc)")
            db.execute(
                "CREATE INDEX IF NOT EXISTS recall_topic_v1 ON recall_docs_v1(kind,topic,stamp)"
            )
            db.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS recall_fts_v1 USING fts5("
                "tokens,content='recall_docs_v1',content_rowid='doc')"
            )
            # Document frequency per token, read in one index lookup. Used to
            # drop corpus-wide bigrams from the MATCH expression before FTS5
            # has to score them (see select_lexical_terms).
            db.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS recall_vocab USING "
                "fts5vocab('recall_fts_v1','row')"
            )
            db.execute(
                "CREATE TRIGGER IF NOT EXISTS recall_docs_insert_v1 "
                "AFTER INSERT ON recall_docs_v1 BEGIN INSERT INTO "
                "recall_fts_v1(rowid,tokens) VALUES(NEW.doc,NEW.tokens); END"
            )
            db.execute(
                "CREATE TRIGGER IF NOT EXISTS recall_docs_delete_v1 "
                "AFTER DELETE ON recall_docs_v1 BEGIN INSERT INTO "
                "recall_fts_v1(recall_fts_v1,rowid,tokens) "
                "VALUES('delete',OLD.doc,OLD.tokens); "
                "DELETE FROM recall_entities_v1 WHERE doc=OLD.doc; END"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS recall_cursor_v1 ("
                "kind TEXT PRIMARY KEY,seq INTEGER NOT NULL)"
            )
        # Initial migration is not hidden in the first timed context call.
        self.sync(full=True)

    @contextmanager
    def connection(self) -> Generator[sqlite3.Connection]:
        db = sqlite3.connect(self.store.path, timeout=RECALL_BUSY_TIMEOUT_MS / 1000)
        db.row_factory = sqlite3.Row
        db.execute(f"PRAGMA busy_timeout={RECALL_BUSY_TIMEOUT_MS}")
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _insert(
        db: sqlite3.Connection,
        evidence: str,
        kind: str,
        identity: str,
        stamp: str,
        text: str,
        topic: str = "",
        entity: str = "",
    ) -> None:
        # Compare instants rather than lexicographic ISO strings with offsets.
        # Invalid/future source timestamps cannot become retrieval evidence.
        if datetime.fromisoformat(stamp).tzinfo is None:
            return
        tokens = " ".join(terms(text[:8192], 4096))
        if not tokens:
            return
        db.execute(
            "INSERT OR IGNORE INTO recall_docs_v1 "
            "(evidence,kind,identity,stamp,topic,entity,tokens) VALUES(?,?,?,?,?,?,?)",
            (evidence, kind, identity, stamp, normalize(topic), normalize(entity), tokens),
        )
        doc = db.execute("SELECT doc FROM recall_docs_v1 WHERE evidence=?", (evidence,)).fetchone()[
            0
        ]
        db.executemany(
            "INSERT OR IGNORE INTO recall_entities_v1 VALUES(?,?)",
            [(e, doc) for e in set(entity.split() + [identity]) if e],
        )

    def sync(self, *, full: bool = False) -> None:
        """Incremental derived writes in batches, never a source-ledger trigger/UDF.

        BRAIN-006: each batch commits immediately (`db.commit()`) instead of
        only at the very end. Without this, the first-run `full=True` rebuild
        over a large historical ledger held mind.db's single writer lock for
        the whole scan, starving the voice gateway's concurrent appends
        (README "语音优先": background writes must be short-held).
        """
        with self.connection() as db:
            for category in ("thought", "event"):
                cursor = db.execute(
                    "SELECT seq FROM recall_cursor_v1 WHERE kind=?", (category,)
                ).fetchone()
                after = int(cursor[0]) if cursor else 0
                while True:
                    rows = db.execute(
                        "SELECT * FROM entries WHERE category=? AND seq>? ORDER BY seq LIMIT 256",
                        (category, after),
                    ).fetchall()
                    for row in rows:
                        payload = json.loads(row["payload"])
                        if not background(payload) and (
                            category == "thought"
                            or payload.get("kind") in {"conversation", "tool_result", "file_result"}
                        ):
                            self._insert(
                                db,
                                "mind:entries:" + row["id"],
                                category,
                                row["id"],
                                effective_stamp(payload, row["created_at"]),
                                text_values(payload),
                                entity=" ".join(json.loads(row["refs"])),
                            )
                    if rows:
                        after = int(rows[-1]["seq"])
                        db.execute(
                            "INSERT INTO recall_cursor_v1 VALUES(?,?) ON CONFLICT(kind) "
                            "DO UPDATE SET seq=excluded.seq",
                            (category, after),
                        )
                        db.commit()
                    if not full or len(rows) < 256:
                        break
            # Keep versions for as-of queries; search suppresses later revisions.
            # Batched the same way as above (full=True no longer loads every
            # historical belief version into one uncommitted transaction).
            after = int(
                (db.execute("SELECT seq FROM recall_cursor_v1 WHERE kind='belief'").fetchone() or (0,))[
                    0
                ]
            )
            while True:
                rows = db.execute(
                    "SELECT * FROM belief_versions WHERE seq>? ORDER BY seq LIMIT 256", (after,)
                ).fetchall()
                for row in rows:
                    latest_stamp = max(
                        (row["obtained_at"], row["last_verified"]), key=datetime.fromisoformat
                    )
                    self._insert(
                        db,
                        "mind:belief_versions:" + str(row["seq"]),
                        "belief",
                        row["belief_id"],
                        latest_stamp,
                        " ".join(str(row[k]) for k in ("subject", "attribute", "value")),
                        row["attribute"],
                        row["subject"],
                    )
                if rows:
                    after = int(rows[-1]["seq"])
                    db.execute(
                        "INSERT INTO recall_cursor_v1 VALUES('belief',?) ON CONFLICT(kind) "
                        "DO UPDATE SET seq=excluded.seq",
                        (after,),
                    )
                    db.commit()
                if not full or len(rows) < 256:
                    break

    def rollback(self) -> None:
        """Drop only R2 derived objects; old source evidence/triggers survive.

        Restore old application code before calling against a stopped runtime.
        Reinstantiating the new version rebuilds the disposable projection.
        """
        with self.connection() as db:
            for trigger in ("recall_docs_insert_v1", "recall_docs_delete_v1"):
                db.execute("DROP TRIGGER IF EXISTS " + trigger)
            for table in (
                "recall_vocab",
                "recall_fts_v1",
                "recall_entities_v1",
                "recall_docs_v1",
                "recall_cursor_v1",
            ):
                db.execute("DROP TABLE IF EXISTS " + table)

    def search(
        self,
        query: str,
        memories: list[Record],
        *,
        as_of: str,
        k: int = 7,
        deadline_ms: float = RANK_DEADLINE_MS,
    ) -> tuple[list[Record], Record]:
        """Search entry. JARVIS_SEMANTIC_RECALL_MODE=off (default) is exactly the
        lexical ranking below, with no semantic_memory call or extra I/O."""
        mode = semantic_memory.recall_mode()
        if mode == "off":
            return self.ranked_search(query, memories, as_of=as_of, k=k, deadline_ms=deadline_ms)
        return semantic_memory.recall_index_hook(
            self, query, memories, as_of=as_of, k=k, deadline_ms=deadline_ms, mode=mode
        )

    def ranked_search(
        self,
        query: str,
        memories: list[Record],
        *,
        as_of: str,
        k: int = 7,
        deadline_ms: float = RANK_DEADLINE_MS,
        semantic: list[str] | None = None,
    ) -> tuple[list[Record], Record]:
        """Return real ranked candidates. Labels/gold are never an input.

        ``semantic`` (vector-ranked evidence ids from semantic_memory) becomes
        one more RRF channel after the same as-of/deletion validity filter;
        None leaves the lexical channels and diagnostics untouched.

        Explicit unknown identifiers abstain instead of matching shared ID
        fragments. SQL's progress handler actually cancels slow FTS work.
        """
        started = time.perf_counter()
        raw_query = query[:MAX_QUERY_CHARS]
        query = normalize(raw_query)
        # Automatic task sources are newline-delimited. Round-robin terms keep
        # the first event from crowding pending work/goals out of the 64-term cap.
        groups = [terms(piece, 16) for piece in query.splitlines()[:8]]
        if len(groups) > 1:
            from itertools import zip_longest

            query_terms = list(
                dict.fromkeys(
                    term for column in zip_longest(*groups, fillvalue="") for term in column if term
                )
            )[:MAX_TERMS]
        else:
            query_terms = terms(query)
        diagnostics: Record = {"status": "ok", "channels": {}, "rrf_k": RRF_K}
        if not query_terms:
            return [], diagnostics
        deadline = started + deadline_ms / 1000.0
        profiles: dict[str, Record] = {}
        profile_db = readonly_optional(self.store.path.parent, "sir_profile.db")
        if profile_db is not None:
            try:
                for row in profile_db.execute(
                    "SELECT * FROM facts WHERE "
                    "julianday(updated_at)<=julianday(?) "
                    "ORDER BY category,key LIMIT 512",
                    (as_of,),
                ):
                    if time.perf_counter() >= deadline:
                        diagnostics["status"] = "timeout"
                        return [], diagnostics
                    record = dict(row)
                    record["evidence_ids"] = json.loads(record["evidence_ids"])
                    profiles["profile:facts:" + record["id"]] = record
            finally:
                profile_db.close()
        memory_map = {"memory:facts:" + m["id"]: m for m in memories}
        channels: dict[str, list[str]] = {"lexical": [], "profile": [], "entity_time": []}
        # Declared before the ranking block: the degraded path below must reuse
        # whatever relevance predicate was already computed, even when the
        # interruption landed before the MATCH string was built.
        lexical_terms: list[str] = []
        identifiers: list[str] = []
        try:
            with self.connection() as db:
                db.execute("CREATE TEMP TABLE authorized_memories(id TEXT PRIMARY KEY)")
                db.executemany(
                    "INSERT INTO authorized_memories VALUES(?)", [(m["id"],) for m in memories]
                )
                # Purge deleted memories before FTS LIMIT so they cannot starve live hits.
                db.execute(
                    "DELETE FROM recall_docs_v1 WHERE kind='memory' AND identity NOT IN "
                    "(SELECT id FROM authorized_memories)"
                )
                # Snapshot-local memory is a caller-authorized set, including deletions.
                for evidence, memory in memory_map.items():
                    if time.perf_counter() >= deadline:
                        diagnostics["status"] = "timeout"
                        return [], diagnostics
                    previous = db.execute(
                        "SELECT tokens FROM recall_docs_v1 WHERE evidence=?", (evidence,)
                    ).fetchone()
                    tokens = " ".join(terms(memory["content"][:8192], 4096))
                    if previous and previous[0] == tokens:
                        continue
                    if previous:
                        db.execute("DELETE FROM recall_docs_v1 WHERE evidence=?", (evidence,))
                    self._insert(
                        db, evidence, "memory", memory["id"], memory["created_at"], memory["content"]
                    )
                # BRAIN-006: commit the (short, bounded-by-len(memories)) memory
                # sync now so this connection does not hold mind.db's single
                # writer lock through the read-heavy ranking phase below;
                # the voice gateway's concurrent writes must not wait on us
                # (README "语音优先": background write transactions stay short).
                db.commit()
                # Deadline first, then term selection: `select_lexical_terms`
                # itself reads fts5vocab and counts the corpus, so installing the
                # cutoff afterwards left that work outside the 500ms promise.
                db.set_progress_handler(lambda: int(time.perf_counter() >= deadline), 1000)
                # Drop corpus-wide bigrams before FTS5 has to score them: a
                # 64-term OR built from a long Chinese query matched 93% of this
                # index (15,842/16,946 docs), and bm25 over that set alone cost
                # ~52ms cold, pushing the whole ranking past its 120ms deadline.
                lexical_terms = select_lexical_terms(db, query_terms)
                # Only latest as-of belief version may contribute, never a correction's old value.
                valid = (
                    "julianday(d.stamp)<=julianday(?) AND (d.kind!='belief' OR "
                    "(NOT EXISTS (SELECT 1 FROM belief_versions b WHERE "
                    "b.seq=CAST(substr(d.evidence,22) AS INTEGER) AND b.memory_id IS NOT NULL "
                    "AND b.memory_id NOT IN (SELECT id FROM authorized_memories)) AND NOT EXISTS ("
                    "SELECT 1 FROM belief_versions b WHERE b.belief_id=d.identity "
                    "AND b.seq>CAST(substr(d.evidence,22) AS INTEGER) "
                    "AND julianday(b.obtained_at)<=julianday(?) "
                    "AND julianday(b.last_verified)<=julianday(?))))"
                )
                args: list[Any] = [as_of, as_of, as_of]

                def hydrate(ranked: list[str], *, stop_at: float | None = None) -> list[Record]:
                    """Evidence ids -> compact records, one query per row.

                    ``stop_at`` (perf_counter) bounds the loop: loading a handful
                    of cold pages is the same I/O the ranking hit, so it must not
                    be able to run past the caller's budget.
                    """
                    results: list[Record] = []
                    for evidence in ranked:
                        if stop_at is not None and time.perf_counter() >= stop_at:
                            diagnostics["hydrate_cut"] = True
                            break
                        record: Record | None = None
                        if evidence in memory_map:
                            record = dict(memory_map[evidence])
                        elif evidence in profiles:
                            record = dict(profiles[evidence])
                            record["content"] = " ".join(
                                str(record[x]) for x in ("category", "key", "value")
                            )
                        elif evidence.startswith("mind:entries:"):
                            row = db.execute(
                                "SELECT * FROM entries WHERE id=?", (evidence[13:],)
                            ).fetchone()
                            if row:
                                record = dict(row)
                                record["payload"] = json.loads(record["payload"])
                                record["refs"] = json.loads(record["refs"])
                        elif evidence.startswith("mind:belief_versions:"):
                            row = db.execute(
                                "SELECT * FROM belief_versions WHERE seq=?", (int(evidence[21:]),)
                            ).fetchone()
                            if row:
                                record = dict(row)
                                record["id"] = record["belief_id"]
                                record["refs"] = json.loads(record["refs"])
                        if record is not None:
                            record.update(evidence_id=evidence, recall_role="evidence")
                            results.append(compact(record))
                            if len(results) >= k:
                                break
                    return results

                def load(ranked: list[str], until: float) -> list[Record]:
                    """Hydrate under an explicit deadline; a cut read degrades.

                    The old code returned ``hydrate(...)`` from inside the
                    ranking ``try``: an ``interrupted`` raised while loading
                    escaped the sibling ``except`` and killed the round. Loading
                    now has its own labelled failure mode.
                    """
                    db.set_progress_handler(lambda: int(time.perf_counter() >= until), 1000)
                    try:
                        return hydrate(ranked, stop_at=until)
                    except sqlite3.OperationalError as error:
                        if "interrupted" not in str(error):
                            raise
                        diagnostics["status"] = "timeout"
                        diagnostics["retry_failed"] = True
                        diagnostics["hydrate_interrupted"] = True
                        return []

                try:
                    identifiers = IDENTIFIER.findall(raw_query)
                    if identifiers:
                        marks = ",".join("?" for _ in identifiers)
                        rows = db.execute(
                            "SELECT d.evidence FROM recall_docs_v1 d WHERE "
                            + valid
                            + " AND d.doc IN (SELECT doc FROM recall_entities_v1 "
                            "WHERE entity IN (" + marks + ")) ORDER BY d.doc DESC "
                            "LIMIT ?",
                            (*args, *identifiers, CHANNEL_LIMIT),
                        ).fetchall()
                        channels["entity_time"] = [row[0] for row in rows]
                        # A literal identifier is a strict filter, not a bag of subwords.
                        channels["lexical"] = list(channels["entity_time"])
                    else:
                        expression = " OR ".join(
                            '"' + term.replace('"', '""') + '"' for term in lexical_terms
                        )
                        # No term exists in the projection: an empty MATCH would
                        # be a syntax error, and falling back to unfiltered rows
                        # would be the very "irrelevant evidence" bug this
                        # guards. Leave the lexical channel empty and honest.
                        rows = (
                            db.execute(
                                "SELECT d.evidence FROM recall_fts_v1 f "
                                "JOIN recall_docs_v1 d ON d.doc=f.rowid "
                                "WHERE recall_fts_v1 MATCH ? AND "
                                + valid
                                + " ORDER BY bm25(recall_fts_v1),d.doc DESC LIMIT ?",
                                (expression, *args, CHANNEL_LIMIT * 2),
                            ).fetchall()
                            if expression
                            else []
                        )
                        channels["lexical"] = [row[0] for row in rows]
                        # Topic exact containment is intentionally separate from FTS scoring.
                        rows = db.execute(
                            "SELECT d.evidence FROM recall_docs_v1 d WHERE "
                            + valid
                            + " AND d.kind='belief' AND length(d.topic)>=2 "
                            "AND instr(?,d.topic)>0 ORDER BY d.doc DESC LIMIT ?",
                            (*args, query, CHANNEL_LIMIT),
                        ).fetchall()
                        channels["profile"] = [
                            row[0]
                            for row in rows
                            if exact_topic(
                                db.execute(
                                    "SELECT topic FROM recall_docs_v1 WHERE evidence=?", (row[0],)
                                ).fetchone()[0],
                                query,
                            )
                        ]
                        entities = [t for t in query_terms if len(t) > 1]
                        if entities:
                            marks = ",".join("?" for _ in entities)
                            rows = db.execute(
                                "SELECT d.evidence FROM recall_docs_v1 d WHERE "
                                + valid
                                + " AND d.doc IN (SELECT doc FROM recall_entities_v1 "
                                "WHERE entity IN (" + marks + ")) "
                                "ORDER BY d.doc DESC LIMIT ?",
                                (*args, *entities, CHANNEL_LIMIT),
                            ).fetchall()
                            channels["entity_time"] = [row[0] for row in rows]
                        dates = DATE.findall(query)
                        if dates:
                            marks = ",".join("?" for _ in dates)
                            rows = db.execute(
                                "SELECT d.evidence FROM recall_docs_v1 d WHERE "
                                + valid
                                + " AND substr(d.stamp,1,10) IN ("
                                + marks
                                + ") "
                                "ORDER BY d.doc DESC LIMIT ?",
                                (*args, *dates, CHANNEL_LIMIT),
                            ).fetchall()
                            channels["entity_time"] = [row[0] for row in rows]
                        for evidence, profile in profiles.items():
                            key = normalize(profile["key"])
                            if exact_topic(key, query):
                                channels["profile"].append(evidence)
                        if semantic is not None:
                            wanted = semantic[:CHANNEL_LIMIT]
                            marks = ",".join("?" for _ in wanted) or "NULL"
                            rows = db.execute(
                                "SELECT d.evidence FROM recall_docs_v1 d WHERE "
                                + valid
                                + " AND d.evidence IN ("
                                + marks
                                + ")",
                                (*args, *wanted),
                            ).fetchall()
                            allowed = {row[0] for row in rows}
                            channels["semantic"] = [e for e in wanted if e in allowed]
                    # Remove deleted caller memories before ranks/fusion, not afterwards.
                    for name, ids in channels.items():
                        channels[name] = list(
                            dict.fromkeys(
                                e for e in ids if not e.startswith("memory:") or e in memory_map
                            )
                        )[:CHANNEL_LIMIT]
                    scores: dict[str, float] = {}
                    for ids in channels.values():
                        for rank, evidence in enumerate(ids, 1):
                            scores[evidence] = scores.get(evidence, 0.0) + 1.0 / (RRF_K + rank)
                    ranked = sorted(scores, key=lambda e: (-scores[e], e))
                    diagnostics["channels"] = {name: len(ids) for name, ids in channels.items()}
                    load_deadline = max(deadline, time.perf_counter()) + HYDRATE_GRACE_S
                    records = load(ranked, load_deadline)
                    return self._dlc_affinity(records, query, diagnostics), diagnostics
                except sqlite3.OperationalError as error:
                    if "interrupted" not in str(error):
                        raise
                    # 排名段整块包含 memory 同步的写（已 commit），因此不作为整体
                    # 重试；但被打断这件事必须可数，也不能只留一个空结果：冷页
                    # 首次访问 1.1GB FTS 时 bm25 会超时，而按 rowid 取「仍满足同
                    # 一 MATCH 条件」的文档只需一次有界扫描。降级只放弃 bm25 排序，
                    # 不放弃相关性：全表最新会把无关文档当召回证据（红队 2026-10-30
                    # 首审 high）。没有任何匹配候选时返回空并明确标 timeout。
                    sql_bounded.report(
                        getattr(self.store, "recorder", None),
                        "sql_read_failed",
                        point="recall_ranked_search",
                        attempts=1,
                        cause="interrupted",
                        final=True,
                    )
                    diagnostics["timed_out"] = True
                    if deadline_ms <= 0:
                        diagnostics["status"] = "timeout"
                        diagnostics["retry_failed"] = True
                        return [], diagnostics
                    diagnostics["status"] = "degraded"
                    diagnostics["retry_failed"] = True
                    diagnostics["fallback"] = "doc_order_matched"
                    retry_deadline = (
                        time.perf_counter() + max(DEGRADED_BUDGET_MS, deadline_ms) / 1000.0
                    )
                    fallback_terms = lexical_terms or query_terms[:LEXICAL_TERM_CAP]
                    if identifiers:
                        marks = ",".join("?" for _ in identifiers)
                        statement = (
                            "SELECT d.evidence FROM recall_docs_v1 d WHERE "
                            + valid
                            + " AND d.doc IN (SELECT doc FROM recall_entities_v1 "
                            "WHERE entity IN (" + marks + ")) ORDER BY d.doc DESC LIMIT ?"
                        )
                        fallback_args: tuple[Any, ...] = (*args, *identifiers, CHANNEL_LIMIT)
                    elif fallback_terms:
                        expression = " OR ".join(
                            '"' + term.replace('"', '""') + '"' for term in fallback_terms
                        )
                        statement = (
                            "SELECT d.evidence FROM recall_fts_v1 f "
                            "JOIN recall_docs_v1 d ON d.doc=f.rowid "
                            "WHERE recall_fts_v1 MATCH ? AND "
                            + valid
                            + " ORDER BY d.doc DESC LIMIT ?"
                        )
                        fallback_args = (expression, *args, CHANNEL_LIMIT)
                    else:
                        # Nothing in the projection can match this query: empty
                        # and labelled, never unrelated newest-first filler.
                        diagnostics["status"] = "timeout"
                        diagnostics["fallback_matches"] = 0
                        return [], diagnostics
                    db.set_progress_handler(
                        lambda: int(time.perf_counter() >= retry_deadline), 1000
                    )
                    try:
                        rows = db.execute(statement, fallback_args).fetchall()
                        ranked_fallback = list(
                            dict.fromkeys(
                                evidence
                                for evidence in (row[0] for row in rows)
                                if not evidence.startswith("memory:") or evidence in memory_map
                            )
                        )
                        diagnostics["fallback_matches"] = len(ranked_fallback)
                        if not ranked_fallback:
                            diagnostics["status"] = "timeout"
                            diagnostics["channels"] = {"lexical": 0}
                            return [], diagnostics
                        channels = {"lexical": ranked_fallback}
                        diagnostics["channels"] = {"lexical": len(ranked_fallback)}
                        records = hydrate(ranked_fallback, stop_at=retry_deadline)
                        if not records:
                            diagnostics["status"] = "timeout"
                            return [], diagnostics
                        return records, diagnostics
                    except sqlite3.OperationalError as retry_error:
                        if "interrupted" not in str(retry_error):
                            raise
                        diagnostics["status"] = "timeout"
                        return [], diagnostics
                    finally:
                        db.set_progress_handler(None, 0)
                finally:
                    db.set_progress_handler(None, 0)
        except sqlite3.OperationalError as error:
            # BRAIN-006: a concurrent writer (voice gateway) holding mind.db's
            # single writer lock past RECALL_BUSY_TIMEOUT_MS used to abort the
            # whole thinking round. Degrade to an empty, labeled result instead;
            # the next sync()/search() call catches up.
            if "database is locked" not in str(error):
                raise
            # 同 `interrupted` 分支：整段含写，不做整段重试；但要可数。
            sql_bounded.report(
                getattr(self.store, "recorder", None),
                "sql_read_failed",
                point="recall_ranked_search",
                attempts=1,
                cause="locked",
                final=True,
            )
            diagnostics["retry_failed"] = True
            diagnostics["status"] = "locked"
            return [], diagnostics

    def _dlc_affinity(
        self,
        records: list[Record],
        query: str,
        diagnostics: Record,
    ) -> list[Record]:
        """召回结果重排（dlc-port，默认关闭）：不删，只重排，并把共 N 条交代清楚。

        上游 memory-affinity 的纪律是"注意力倾斜，而不是物理删除"。这里同样
        只改顺序：条数不变、id 集合不变，诊断里写 ``count`` 与是否真的换了序。
        关着时返回**同一个 list**，连一次 import 都不做。
        """
        try:
            from dlc_port import adapter, flags
        except ImportError:  # 没装这份代码就等于没有这一步
            return records
        if flags.mode("affinity") == flags.OFF:
            return records
        reranked, info = adapter.affinity_rerank(records, query)
        if info is not None:
            info["applied"] = flags.mode("affinity") == flags.ON
            diagnostics["dlc_affinity"] = info
            if [row.get("id") for row in reranked] != [row.get("id") for row in records]:
                # 顺序变了也要把"一条没少"写进诊断，审计只看这里。
                info["ids_preserved"] = sorted(
                    str(row.get("id")) for row in reranked
                ) == sorted(str(row.get("id")) for row in records)
        return cast(list[Record], reranked)

    def exploration(
        self, memories: list[Record], *, seed: int, as_of: str, exclude: set[str]
    ) -> Record | None:
        """One reproducible random item, labeled non-retrieval evidence."""
        with self.connection() as db:
            count = int(
                db.execute(
                    "SELECT COALESCE(MAX(rank),0) FROM curiosity_thought_rank_v1"
                ).fetchone()[0]
            )
            old_count = max(0, count - 8)
            population = old_count + len(memories)
            if not population:
                return None
            # A bounded probe avoids an O(history) randomized ORDER BY.
            for index in random.Random(seed).sample(range(population), min(population, 9)):
                if index >= old_count:
                    record = dict(memories[index - old_count])
                else:
                    row = db.execute(
                        "SELECT e.* FROM curiosity_thought_rank_v1 r "
                        "JOIN entries e ON e.seq=r.seq WHERE r.rank=?",
                        (index + 1,),
                    ).fetchone()
                    if not row or datetime.fromisoformat(
                        row["created_at"]
                    ) > datetime.fromisoformat(as_of):
                        continue
                    record = dict(row)
                    record["payload"] = json.loads(record["payload"])
                    record["refs"] = json.loads(record["refs"])
                    if background(record["payload"]):
                        continue
                created_at = datetime.fromisoformat(record["created_at"])
                if record["id"] not in exclude and created_at <= datetime.fromisoformat(as_of):
                    record["recall_role"] = "exploration"
                    return compact(record)
        return None
