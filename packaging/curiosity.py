"""Generic belief bookkeeping and deterministic value-of-information scheduling."""

from __future__ import annotations

import hashlib
import heapq
import json
import math
import random
import sqlite3
import uuid
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, cast

import product_memory
import memory_growth
from inner_loop import MindStore, Record
from inner_loop_fts import RecallIndex, task_query

INITIAL_CONFIDENCE = {"self_report": 0.6, "observed": 0.9, "inferred": 0.4}
HALF_LIVES = {"self_report": 30 * 86400.0, "observed": 7 * 86400.0, "inferred": 3 * 86400.0}
TOP_K = 8
# Two discoveries per thought keep novelty interpretable alongside existing work;
# sixteen active gaps bound backlog to two full ranking windows. Below the
# question threshold a gap cannot justify interrupting Sir, so prune that tail.
MAX_NEW_GAPS = 2
MAX_ACTIVE_GAPS = 16
MIN_GAP_IMPORTANCE = 0.25
VOI_THRESHOLD = 0.15
QUESTION_THRESHOLD = 0.25
RELEVANCE_THRESHOLD = 0.15
RECENT_THOUGHTS = 8
# Acknowledging obsolete observations is housekeeping, not fresh evidence. Drain
# at most one small batch per context so a cold/catalog rebuild cannot flood the
# append-only ledger; unacknowledged origins remain pending for later rounds.
MAX_HISTORICAL_ORIGINS_PER_ROUND = 32
# A direct statement remains usable for a full decay interval. Confidence
# decay alone must not create an immediate request to repeat that statement.
SELF_REPORT_RECONFIRM_SECONDS = 30 * 86400.0
# 服务端补写来源时一条缺口最多留这么多条 refs。超出时先丢**模型**点的那部分
# （合并顺序是 历史 → 本轮输入 → 模型），已有保护不会被新版本挤掉。
GAP_ORIGIN_REFS_MAX = 16
# BRAIN-005: commit the pending-events cursor every N rows instead of opening
# a fresh write transaction per row. Matches iter_entries' own read batch size
# so one scan touches a bounded, size-independent number of transactions.
CURSOR_COMMIT_BATCH = 256


def self_evaluate() -> dict[str, Any]:
    """Report bounded belief/curiosity policy without opening the ledger.

    This is a static policy and validator-availability audit. It does not read
    mind.db, run the scheduler, or prove that questions were useful.
    """
    return {
        "module": "curiosity",
        "domain": "belief confidence, knowledge gaps and value-of-information scheduling",
        "limits": {
            "top_k": TOP_K,
            "max_new_gaps": MAX_NEW_GAPS,
            "max_active_gaps": MAX_ACTIVE_GAPS,
            "min_gap_importance": MIN_GAP_IMPORTANCE,
            "voi_threshold": VOI_THRESHOLD,
            "question_threshold": QUESTION_THRESHOLD,
            "recent_thoughts": RECENT_THOUGHTS,
            "max_historical_origins_per_round": MAX_HISTORICAL_ORIGINS_PER_ROUND,
        },
        "validators": sorted(
            name
            for name in ("validate_gaps", "validate_updates", "validate_matrix")
            if callable(globals().get(name))
        ),
        "known_limitations": [
            "Policy limits are reported, not exercised; no ranking or scheduling is performed.",
            "Gap and belief values come from caller/model output and are not independently verified here.",
            "Curiosity projections live in mind.db derived tables and are disposable, not provenance.",
        ],
        "improvement_directions": [
            "Add an offline replay test that feeds recorded evidence through confidence and gap selection.",
            "Report observed-versus-synthetic evidence ratios without scanning raw payloads.",
        ],
        "last_evaluated_at": datetime.now(UTC).isoformat(),
    }


INSTRUCTIONS = """补充返回 belief_updates 数组，每项为
{"origin_id":"memory:完整ID 或待处理工具事件ID","belief_id":"原信念ID或null",
"subject":"关于谁，自由写","attribute":"哪方面，自由标注，不设候选列表",
"value":"证据支持的值","importance":0.8,"conflict":false}。
把 pending_memories 逐条标注为信念，origin_id 和 belief_id 均用其 memory:完整ID。
对 pending_observations，可从感知形成一条有范围的信念：belief_id 使用事件 data.belief_id；
已有同 ID 信念就更新它。来源由事件证据决定，真实感知为 observed，本人自述为 self_report。
只有模型解释证据后才写 belief_updates；证据不足可以暂留背景，合成或历史汇总不能算真实观察。
只据实际样本的精度和范围写值，冲突时 conflict=true。不要把单次样本推广为持续习惯。
relevance 为 relevance_candidates 与所有能力的笛卡尔积打分：
这个数据源的输出能否改变我对这条信念的把握？0到1，并说理由。
cached_relevance 已有的配对可以不重复返回，信念或能力变化时自动失效。
scheduler_question 只在无相关数据源且高不确定时提供一句询问；有数据源的先查。
自由联想可以接上 recent_thoughts，也可以由 recalled 的旧片段游离。
同时可返回 knowledge_gaps 数组，表示我意识到自己对 Sir 仍不知道的方面，每项为
{"subject":"关于谁，自由写","attribute":"未知的哪方面，自由标注",
"importance":0.8,"reason":"这项未知为何值得补足"}。
从已有信念、感知和对 Sir 的整体了解自由发现空白，不是复核已知事实，也不是替数据源编造任务。
空白的值保持 null，不确定度为1；attribute 由我自由命名，同一方面沿用原标注。
先检查 beliefs 与 known_gap_identities，已提出、查清或淘汰过的同一空白不重复提出。
每轮最多两项，重要度低的会被淘汰；新空白下一轮与已有信念一起评估相关度，不给它预填答案。
工具返回只有真正填补了目标空白才写 belief_updates；只证明工具有记录不等于回答了未知。
"""

# origin_refs 的说明**只在 dlc 的 EPIPHANY / GAP_FILTER 开启时**拼进提示词。
# 六个开关全 off 时提示词必须与现网逐字节一致（rdp3 high #2）：那段话会改变模型
# 输出，而 off 档的承诺是"行为与改动前一样"，所以它不能常驻在 INSTRUCTIONS 里。
ORIGIN_REFS_INSTRUCTIONS = """
若这项空白是由某条具体记录引起的（Sir 说过的一句话、一条告警、一次工具结果），把那条记录的 id 写进可选字段
origin_refs（数组，最多8条，只填上下文里出现过的 id）；它决定这条空白是否受保护，写不出就不写。
"""


def _origin_refs_active() -> bool:
    """结构化来源这套东西要不要生效：EPIPHANY 或 GAP_FILTER 真的 ``on``。

    只认 ``on``，不认 ``shadow``：shadow 的承诺是"行为不变"，而拼接提示词、
    往缺口行里多写 origin_refs 都会改变落账内容与模型输出。
    """
    from dlc_port import flags

    return flags.enabled("epiphany") or flags.enabled("gap_filter")


def instructions() -> str:
    """本轮的提示词：off 时逐字节等于 ``INSTRUCTIONS``（现网口径）。"""
    return INSTRUCTIONS + ORIGIN_REFS_INSTRUCTIONS if _origin_refs_active() else INSTRUCTIONS


def event_evidence(event: Record, catalog: list[Record]) -> Record | None:
    """Determine provenance mechanically; semantic interpretation stays with the model."""
    payload = event.get("payload")
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        # Rows without a "data" envelope (e.g. internal round markers such as
        # {"round": N, ...}) carry no provenance; they are not evidence.
        return None
    sense = data.get("sense_event")
    if isinstance(sense, dict):
        sense = cast(Record, sense)
        result = sense.get("payload", {})
        source = str(sense.get("source"))
        capability_source = {"digest:location": "overland", "digest:health": "health", "digest:mac": "activitywatch", "digest:day": "overland"}.get(source, source)
        capability = next(
            (
                c
                for c in catalog
                if c.get("call", {}).get("arguments", {}).get("source") == capability_source
            ),
            None,
        )
        if (
            not capability
            or event["source"] not in {"senses:" + source, source}
            or event["payload"]["kind"] != "tool_result"
            or sense.get("background_only")
            or result.get("synthetic")
            or sense.get("kind") == "backfill_summary"
            or result.get("status") != "available"
        ):
            return None
        identity = (
            "perception:"
            + hashlib.sha256(
                json.dumps([sense["source"], sense["kind"]], ensure_ascii=False).encode()
            ).hexdigest()[:24]
        )
        return {
            "belief_id": identity,
            "source": "observed",
            "result": result,
            "capability_id": capability["id"],
            "verified_at": result["sampled_at"],
        }
    if event["payload"]["kind"] == "conversation" and event["source"] in {"chat", "sir", "owner"}:
        if data.get("role", "user") != "user" or data.get("synthetic") or data.get("backfill"):
            return None
        # One statement provides a stable provisional identity; future semantic
        # updates can explicitly target an existing person-level belief.
        return {
            "belief_id": "statement:" + event["id"],
            "source": "self_report",
            "result": data,
            "verified_at": event["created_at"],
            "capability_id": None,
        }
    return None


def confidence(belief: Record, now: datetime) -> float:
    if belief["source"] == "gap":
        return 0.0
    verified = datetime.fromisoformat(belief["last_verified"])
    age = max(0.0, (now - verified).total_seconds())
    return float(belief["confidence"]) * math.exp(-math.log(2) * age / HALF_LIVES[belief["source"]])


def context_capabilities(catalog: list[Record]) -> list[Record]:
    """Shared prompt/cache shape; execution continues to use the full catalog."""
    fields = (
        "id",
        "name",
        "persona_description",
        "call",
        "implementation",
        "available",
        "costs_money",
        "security_sensitive",
    )
    return [{key: row[key] for key in fields if key in row} for row in catalog]


def fingerprint(belief: Record, catalog: list[Record]) -> str:
    payload = {
        k: belief[k]
        for k in ("belief_id", "revision", "subject", "attribute", "value", "source", "importance")
    }
    return hashlib.sha256(
        json.dumps(
            [payload, sorted(context_capabilities(catalog), key=lambda row: row["id"])],
            ensure_ascii=False,
            sort_keys=True,
        ).encode()
    ).hexdigest()


def _provenance_fingerprint(catalog: list[Record]) -> str:
    """Cursor key for `_pending_events`: only fields `event_evidence` reads.

    BRAIN-005: the pending-events cursor used to be keyed by a hash of the
    *entire* catalog (via `context_capabilities`, which includes `available`,
    `costs_money`, `security_sensitive`...). A capability flipping
    `available` at runtime (inner_runtime.py, after an "unavailable" tool
    result) changed that hash, which reset the cursor to seq 0 and forced a
    full ledger rescan. `event_evidence()` only ever reads a capability's
    `id` and `call.arguments.source`, so only those fields can legitimately
    change what counts as provenance; everything else must not invalidate
    the cursor.
    """
    projected = sorted(
        (
            {
                "id": row.get("id"),
                "source": row.get("call", {}).get("arguments", {}).get("source"),
            }
            for row in catalog
        ),
        key=lambda row: ("" if row["id"] is None else str(row["id"])),
    )
    return hashlib.sha256(
        json.dumps(projected, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()


class Curiosity:
    def __init__(self, store: MindStore) -> None:
        self.store = store
        self._prepare_history()
        self.recall_index = RecallIndex(store)

    def _prepare_history(self) -> None:
        """Derived, disposable projections; the append-only ledger stays authoritative."""
        with self.store.connection() as db:
            memory_growth.prepare_origins(db)
            db.executescript("""
                CREATE TABLE IF NOT EXISTS curiosity_cursor_v1 (
                    catalog TEXT PRIMARY KEY, seq INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS curiosity_pending_v1 (
                    catalog TEXT NOT NULL, seq INTEGER NOT NULL, id TEXT NOT NULL,
                    identity TEXT NOT NULL, verified TEXT NOT NULL,
                    evidence TEXT, PRIMARY KEY(catalog,seq)
                );
                CREATE INDEX IF NOT EXISTS curiosity_pending_identity_v1
                    ON curiosity_pending_v1(catalog,identity,verified DESC,seq);
                CREATE INDEX IF NOT EXISTS curiosity_pending_id_v1
                    ON curiosity_pending_v1(catalog,id);
                CREATE TABLE IF NOT EXISTS curiosity_focus_v1 (
                    identity TEXT PRIMARY KEY, seq INTEGER NOT NULL
                );
                CREATE TRIGGER IF NOT EXISTS curiosity_focus_insert_v1
                    AFTER INSERT ON entries WHEN NEW.category='thought'
                    BEGIN
                      INSERT INTO curiosity_focus_v1(identity,seq)
                      SELECT value,NEW.seq FROM json_each(NEW.refs) WHERE 1
                      ON CONFLICT(identity) DO UPDATE SET seq=excluded.seq;
                    END;
                INSERT OR IGNORE INTO curiosity_focus_v1(identity,seq)
                    SELECT j.value,MAX(e.seq) FROM entries e,json_each(e.refs) j
                    WHERE e.category='thought' GROUP BY j.value;
                CREATE TABLE IF NOT EXISTS curiosity_evidence_v1 (
                    identity TEXT PRIMARY KEY, seq INTEGER NOT NULL
                );
                CREATE TRIGGER IF NOT EXISTS curiosity_evidence_insert_v1
                    AFTER INSERT ON entries WHEN NEW.category IN ('event','conflict')
                    BEGIN
                      INSERT INTO curiosity_evidence_v1(identity,seq)
                      SELECT CASE WHEN NEW.category='conflict'
                        THEN json_extract(NEW.payload,'$.belief_id')
                        ELSE COALESCE(json_extract(NEW.payload,'$.data.belief_id'),'*') END, NEW.seq
                      WHERE NEW.category='conflict' OR (
                        COALESCE(json_extract(NEW.payload,'$.data.synthetic'),0)=0 AND
                        COALESCE(json_extract(NEW.payload,'$.data.backfill'),0)=0 AND
                        (json_extract(NEW.payload,'$.data.belief_id') IS NOT NULL OR (
                         json_extract(NEW.payload,'$.kind')='conversation' AND
                         NEW.source IN ('chat','sir','owner') AND
                         COALESCE(json_extract(NEW.payload,'$.data.role'),'user')!='assistant')))
                      ON CONFLICT(identity) DO UPDATE SET seq=excluded.seq;
                    END;
                CREATE TABLE IF NOT EXISTS curiosity_question_latest_v1 (
                    question_id TEXT PRIMARY KEY, seq INTEGER NOT NULL, state TEXT NOT NULL
                );
                CREATE TRIGGER IF NOT EXISTS curiosity_question_latest_insert_v1
                    AFTER INSERT ON entries WHEN NEW.category='question_state'
                    BEGIN
                      INSERT INTO curiosity_question_latest_v1 VALUES (
                        json_extract(NEW.payload,'$.question_id'),NEW.seq,
                        json_extract(NEW.payload,'$.state'))
                      ON CONFLICT(question_id) DO UPDATE SET seq=excluded.seq,state=excluded.state;
                    END;
                CREATE TABLE IF NOT EXISTS curiosity_resolvable_v1 (
                    belief_id TEXT NOT NULL, capability_id TEXT NOT NULL,
                    PRIMARY KEY(belief_id,capability_id)
                );
                CREATE TRIGGER IF NOT EXISTS curiosity_resolvable_insert_v1
                    AFTER INSERT ON entries WHEN NEW.category='action_request'
                    BEGIN
                      INSERT OR IGNORE INTO curiosity_resolvable_v1
                      SELECT json_extract(NEW.payload,'$.belief_id'),
                             json_extract(j.value,'$.capability_id')
                      FROM json_each(NEW.payload,'$.question.assessments') j
                      WHERE json_extract(NEW.payload,'$.belief_id') IS NOT NULL
                      AND json_extract(j.value,'$.can_resolve')=1;
                    END;
                INSERT OR IGNORE INTO curiosity_resolvable_v1
                  SELECT json_extract(e.payload,'$.belief_id'),
                         json_extract(j.value,'$.capability_id')
                  FROM entries e,json_each(e.payload,'$.question.assessments') j
                  WHERE e.category='action_request'
                  AND json_extract(e.payload,'$.belief_id') IS NOT NULL
                  AND json_extract(j.value,'$.can_resolve')=1;
                CREATE TABLE IF NOT EXISTS curiosity_thought_rank_v1 (
                    rank INTEGER PRIMARY KEY, seq INTEGER NOT NULL UNIQUE
                );
                CREATE TRIGGER IF NOT EXISTS curiosity_thought_rank_insert_v1
                    AFTER INSERT ON entries WHEN NEW.category='thought'
                    BEGIN
                      INSERT INTO curiosity_thought_rank_v1(seq) VALUES(NEW.seq);
                    END;
                INSERT OR IGNORE INTO curiosity_thought_rank_v1(seq)
                    SELECT seq FROM entries WHERE category='thought' ORDER BY seq;
                CREATE INDEX IF NOT EXISTS runtime_category_seq_v1 ON entries(category,seq);
                CREATE INDEX IF NOT EXISTS runtime_origin_v1 ON entries(
                    category,json_extract(payload,'$.origin_id'));
                CREATE INDEX IF NOT EXISTS runtime_question_v1 ON entries(
                    category,json_extract(payload,'$.question_id'),seq);
                CREATE INDEX IF NOT EXISTS runtime_belief_capability_v1 ON entries(
                    category,json_extract(payload,'$.belief_id'),
                    json_extract(payload,'$.capability_id'),seq);
                CREATE INDEX IF NOT EXISTS runtime_capability_v1 ON entries(
                    category,json_extract(payload,'$.capability_id'),seq);
                CREATE INDEX IF NOT EXISTS runtime_fingerprint_v1 ON entries(
                    category,json_extract(payload,'$.fingerprint'),seq);
                CREATE INDEX IF NOT EXISTS runtime_action_result_v1 ON entries(
                    category,json_extract(payload,'$.data.action_id'),
                    json_extract(payload,'$.data.result.status'));
            """)

            if not self.store.read(
                db,
                "SELECT 1 FROM curiosity_cursor_v1 WHERE catalog='attention-v1'",
                point="curiosity_cursor_probe",
                fetch="one",
            ):
                db.executescript("""
                    INSERT OR IGNORE INTO curiosity_question_latest_v1
                    SELECT json_extract(payload,'$.question_id'),MAX(seq),
                           json_extract(payload,'$.state') FROM entries
                    WHERE category='question_state' GROUP BY json_extract(payload,'$.question_id');
                    INSERT OR IGNORE INTO curiosity_evidence_v1
                    SELECT CASE WHEN category='conflict' THEN json_extract(payload,'$.belief_id')
                      ELSE COALESCE(json_extract(payload,'$.data.belief_id'),'*') END,MAX(seq)
                    FROM entries WHERE category='conflict' OR (category='event' AND
                      COALESCE(json_extract(payload,'$.data.synthetic'),0)=0 AND
                      COALESCE(json_extract(payload,'$.data.backfill'),0)=0 AND (
                       json_extract(payload,'$.data.belief_id') IS NOT NULL OR (
                        json_extract(payload,'$.kind')='conversation' AND
                        source IN ('chat','sir','owner') AND
                        COALESCE(json_extract(payload,'$.data.role'),'user')!='assistant')))
                    GROUP BY 1;
                    INSERT INTO curiosity_cursor_v1 VALUES('attention-v1',0);
                """)

    def _pending_events(self, catalog: list[Record]) -> Iterator[Record]:
        key = _provenance_fingerprint(catalog)
        with self.store.connection() as db:
            # 有界读：被 SQL 时间限制/写锁打断时重试一次（interrupted 先重装预算），
            # 仍失败才抛，不再直接冒成整轮 curiosity 失败。
            row = self.store.read(
                db,
                "SELECT seq FROM curiosity_cursor_v1 WHERE catalog=?",
                (key,),
                point="curiosity_cursor",
                fetch="one",
            )
            cutoff = int(row[0]) if row else 0
        # BRAIN-005: only the two categories this loop body actually handles
        # are scanned/decoded; model_call/thought/recall/... rows (including
        # large model contexts) are never touched. `key` is stable across a
        # capability's `available` flipping at runtime (see
        # _provenance_fingerprint), so that alone no longer resets `cutoff`
        # to 0 and forces a full-ledger rescan.
        merged = heapq.merge(
            self.store.iter_entries(category="event", after_seq=cutoff),
            self.store.iter_entries(category="belief_origin", after_seq=cutoff),
            key=lambda entry: entry["seq"],
        )
        last_seq = cutoff
        batched = 0
        with self.store.connection() as db:
            for row in merged:
                if row["category"] == "event":
                    evidence = event_evidence(row, catalog)
                    row_payload = row.get("payload")
                    data = row_payload.get("data") if isinstance(row_payload, dict) else None
                    if not isinstance(data, dict):
                        # Internal round markers / non-envelope rows: nothing to
                        # project into curiosity_pending; skip without crashing.
                        last_seq = row["seq"]
                        batched += 1
                        if batched >= CURSOR_COMMIT_BATCH:
                            db.execute(
                                "INSERT INTO curiosity_cursor_v1 VALUES(?,?) "
                                "ON CONFLICT(catalog) DO UPDATE SET seq=excluded.seq",
                                (key, last_seq),
                            )
                            db.commit()
                            batched = 0
                        continue
                    if evidence or (
                        row_payload["kind"] == "tool_result" and data.get("belief_id")
                    ):
                        handled = db.execute(
                            "SELECT 1 FROM entries WHERE category='belief_origin' "
                            "AND json_extract(payload,'$.origin_id')=? "
                            "UNION ALL SELECT 1 FROM memory_origin_handled_v1 WHERE origin_id=? LIMIT 1",
                            (row["id"], row["id"]),
                        ).fetchone()
                        if not handled:
                            db.execute(
                                "INSERT OR IGNORE INTO curiosity_pending_v1 VALUES(?,?,?,?,?,?)",
                                (
                                    key,
                                    row["seq"],
                                    row["id"],
                                    evidence["belief_id"] if evidence else row["id"],
                                    evidence["verified_at"] if evidence else row["created_at"],
                                    json.dumps(evidence) if evidence else None,
                                ),
                            )
                elif row["category"] == "belief_origin":
                    db.execute(
                        "DELETE FROM curiosity_pending_v1 WHERE catalog=? AND id=?",
                        (key, row["payload"]["origin_id"]),
                    )
                last_seq = row["seq"]
                batched += 1
                # BRAIN-005: commit every CURSOR_COMMIT_BATCH rows instead of
                # opening a fresh write transaction per row. INSERT OR IGNORE
                # and the exact-match DELETE above are idempotent, so a crash
                # mid-batch is safely re-processed from the last committed seq.
                if batched >= CURSOR_COMMIT_BATCH:
                    db.execute(
                        "INSERT INTO curiosity_cursor_v1 VALUES(?,?) "
                        "ON CONFLICT(catalog) DO UPDATE SET seq=excluded.seq",
                        (key, last_seq),
                    )
                    db.commit()
                    batched = 0
            if batched:
                db.execute(
                    "INSERT INTO curiosity_cursor_v1 VALUES(?,?) "
                    "ON CONFLICT(catalog) DO UPDATE SET seq=excluded.seq",
                    (key, last_seq),
                )

        # Pending work, not historical payloads. The identity index supplies the
        # newest timestamp (earlier seq wins ties), matching the old Python walk.
        after_seq = 0
        while True:
            with self.store.connection() as db:
                # Catalog-specific projections can be stale even after their cursor
                # passed another catalog's receipt. Recheck the authoritative ledger.
                # Unary + removes TEXT affinity so SQLite can use the JSON expression
                # index for this correlated origin lookup (IDs are already strings).
                #
                # 分页有界读：整表游标扫到底会被 SQL 时间限制在 fetchmany 里打断
                # （OperationalError: interrupted），一条也拿不到。改成每页 256 行、
                # 每页一次 store.read（被锁/被打断时有界重试，interrupted 先重装
                # 预算），失败仍抛给调用方，不返回假空列表。
                rows = self.store.read(
                    db,
                    "SELECT p.*, e.payload,e.refs,e.category,e.created_at,e.source FROM "
                    "curiosity_pending_v1 p JOIN entries e ON e.seq=p.seq WHERE p.catalog=? "
                    "AND p.seq>? "
                    "AND NOT EXISTS (SELECT 1 FROM entries o WHERE o.category='belief_origin' "
                    "AND json_extract(o.payload,'$.origin_id')=+p.id) "
                    "AND NOT EXISTS (SELECT 1 FROM memory_origin_handled_v1 h WHERE h.origin_id=p.id) "
                    "ORDER BY p.seq LIMIT ?",
                    (key, after_seq, CURSOR_COMMIT_BATCH),
                    point="curiosity_pending",
                )
            for row in rows:
                result = dict(row)
                result["payload"] = json.loads(result["payload"])
                result["refs"] = json.loads(result["refs"])
                result["_evidence"] = (
                    json.loads(result["evidence"]) if result["evidence"] else None
                )
                yield result
            if len(rows) < CURSOR_COMMIT_BATCH:
                return
            after_seq = int(rows[-1]["seq"])

    def _acknowledge_historical(self, origins: list[tuple[str, str]]) -> None:
        """A historical semantic source gets one receipt; exact processed IDs remain handled."""
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            suppress = memory_growth.enabled()
            if suppress:
                memory_growth.sync_origins(db)
            for origin, identity in origins:
                if suppress and memory_growth.historical_receipt(db, origin, identity):
                    continue
                receipt = uuid.uuid4().hex
                db.execute(
                    "INSERT INTO entries(id,category,created_at,source,payload,refs) "
                    "SELECT ?, 'belief_origin', ?, 'curiosity', ?, ? "
                    "WHERE NOT EXISTS (SELECT 1 FROM entries WHERE category='belief_origin' "
                    "AND json_extract(payload,'$.origin_id')=? "
                    "AND json_extract(payload,'$.belief_id')=?)",
                    (
                        receipt,
                        datetime.now(UTC).isoformat(),
                        json.dumps(
                            {
                                "origin_id": origin,
                                "belief_id": identity,
                                "status": "historical_or_duplicate",
                            }
                        ),
                        json.dumps([origin, identity]),
                        origin,
                        identity,
                    ),
                )
                if suppress:
                    existing = db.execute(
                        "SELECT id FROM entries WHERE category='belief_origin' "
                        "AND json_extract(payload,'$.origin_id')=? "
                        "AND json_extract(payload,'$.belief_id')=? "
                        "AND json_extract(payload,'$.status')='historical_or_duplicate' ORDER BY seq LIMIT 1",
                        (origin, identity),
                    ).fetchone()
                    if existing:
                        memory_growth.remember_origin(db, origin, identity, existing[0])

    def _question_blocked(self, identity: str) -> bool:
        with self.store.connection() as db:
            return (
                self.store.read(
                    db,
                    "SELECT 1 FROM entries q WHERE q.category IN "
                    "('question_state','question_generation_intent','question_generation_failure') "
                    "AND (json_extract(q.payload,'$.question_id')=? OR "
                    "EXISTS(SELECT 1 FROM entries r WHERE r.category='action_request' "
                    "AND json_extract(r.payload,'$.belief_id')=? AND "
                    "json_extract(r.payload,'$.question_id')="
                    "json_extract(q.payload,'$.question_id'))) "
                    "LIMIT 1",
                    ("scheduler:" + identity, identity),
                    point="curiosity_question_blocked",
                    fetch="one",
                )
                is not None
            )

    def _attempted(self, belief: Record, capability: Record, now: datetime) -> bool:
        with self.store.connection() as db:
            if capability.get("implementation") != "senses_read_only":
                return (
                    self.store.read(
                        db,
                        "SELECT 1 FROM entries WHERE category='action' AND "
                        "json_extract(payload,'$.capability_id')=? LIMIT 1",
                        (capability["id"],),
                        point="curiosity_attempted",
                        fetch="one",
                    )
                    is not None
                )
            sql = (
                "SELECT 1 FROM entries a WHERE a.category='action' AND "
                "json_extract(a.payload,'$.belief_id')=? AND "
                "json_extract(a.payload,'$.capability_id')=? AND "
                "json_extract(a.payload,'$.belief_revision')=?"
            )
            args: list[object] = [belief["belief_id"], capability["id"], belief["revision"]]
            if belief["source"] != "gap":
                # julianday preserves offset-aware timestamp comparison.
                sql += (
                    " AND (julianday(a.created_at)>julianday(?)-?/86400.0 OR NOT EXISTS("
                    "SELECT 1 FROM entries e WHERE e.category='event' AND "
                    "json_extract(e.payload,'$.data.action_id')=a.id AND "
                    "json_extract(e.payload,'$.data.result.status')='available'))"
                )
                args.extend([now.isoformat(), HALF_LIVES[belief["source"]]])
            return self.store.read(db, sql + " LIMIT 1", args,
                                   point="curiosity_attempted_belief", fetch="one") is not None

    def _apply_dlc_dream_relief(self, beliefs: list[Record]) -> list[Record]:
        """把梦境缓解折进缺口权重（dlc-port，默认关闭）。

        只改**交给模型的那份副本**：账本里的 knowledge_gap payload 是历史，
        一条都不改写（append-only）。缓解量来自 ``gap_relief`` 事件，多次入梦
        可累加；降到 0.05 为止——权重再低，缺口还在池子里，不会被悄悄抹掉。

        ``off`` 时返回同一个 list，连一次查询都不做。
        """
        try:
            from dlc_port import dream_schedule, flags
        except ImportError:
            return beliefs
        if flags.mode("dream") != flags.ON:
            return beliefs
        try:
            totals = dream_schedule.relief_map(self.store)
            if not totals:
                return beliefs
            return cast(list[Record], dream_schedule.apply_relief(beliefs, totals))
        except Exception:  # noqa: BLE001 - 缓解算不出来不能挡住这一轮
            return beliefs

    def _gate_dlc_gaps(self, gaps: list[Record], round_number: int) -> list[Record]:
        """缺口入池前的自指闸（dlc-port，默认关闭）。

        上游 v0.9.18 立这道闸，是治"她讲机制的话被收割成执念"。搬来的原表只认
        上游自己的词（执念/缺口/激素…），JARVIS 的噪声（召回超时/词法通道/
        上下文预算）靠扩展表认。两张表分工写在 ``dlc_port.jarvis_ext`` 里。

        ``off``：返回**同一个对象**，一条不碰，也不写账本。
        ``shadow``：全部照收，写一条 ``dlc_shadow`` 说"本来会丢几条"。
        ``on``：真丢，写一条 ``dlc_gap_gate``。
        """
        try:
            from dlc_port import adapter, flags
        except ImportError:  # 没装这份代码就等于没这道闸
            return gaps
        if flags.mode("gap_filter") == flags.OFF:
            return gaps
        # 结构化来源先判：Sir 或告警来源、正文却只含机制词的缺口不许被词表丢掉
        # （rdp3 medium #5）。来源由账本行判定，模型自述的正文一律不参与。
        kept, dropped = adapter.gap_decision(gaps, origins=self._dlc_gap_origins(gaps))
        if not dropped:
            return list(gaps) if kept is not gaps else gaps
        summary: dict[str, Any] = {
            "round": round_number,
            "would_drop" if flags.mode("gap_filter") == flags.SHADOW else "dropped": len(dropped),
            "reasons": {
                code: sum(1 for row in dropped if row["reason_code"] == code)
                for code in {row["reason_code"] for row in dropped}
            },
            "samples": [row["attribute"][:60] for row in dropped[:3]],
        }
        category = "dlc_shadow" if flags.mode("gap_filter") == flags.SHADOW else "dlc_gap_gate"
        if category == "dlc_shadow":
            summary["feature"] = "gap_filter"
        self.store.append(category, summary, source="curiosity")
        return cast(list[Record], kept)

    def _dlc_gap_origins(self, gaps: list[Record]) -> list[str | None]:
        """每条缺口的结构化来源——由账本行判定，不读模型自述（rdp3 medium #5）。"""
        import mind_governance

        origins: list[str | None] = []
        for gap in gaps:
            try:
                origins.append(mind_governance.belief_origin(self.store, gap))
            except (sqlite3.Error, KeyError, TypeError, ValueError):
                # 判来源失败 = 来源不明，按受保护处理；不能因为一次查询失败就放行。
                origins.append("unknown_origin")
        return origins

    def _stamp_dlc_gap_origins(
        self, gaps: list[Record], inputs: Sequence[Mapping[str, Any]]
    ) -> list[Record]:
        """生成缺口时由**服务端**写来源，模型给的 ``origin_refs`` 只作补充。

        红队 rdp3 medium #2：Sir 来源原来全靠模型自愿填那个可选字段，漏填就没有
        保护；保护还只看最新版本，补写一版不带 refs 的缺口就把旧保护洗掉了。
        这里按三条来写，顺序即优先级（截断时先丢模型的那部分）：

        1. 账本历史行写过的 refs（跨版本并集，只增不减）；
        2. 本轮输入事件里与缺口文本相关的 Sir 消息 / 告警 / K0 行；
        3. 模型点名的 ``origin_refs``。

        这整套只在 EPIPHANY / GAP_FILTER 真的 ``on`` 时生效；关闭时原样返回，
        连一个字段都不多写（off 档与现网逐字节一致）。
        """
        if not _origin_refs_active():
            return gaps
        import mind_governance

        # rdp5 medium #2：来源行不共用 context["events"] 那个通用窗口。Sir 说完一句，
        # 随后 9 条传感器读数就把它挤出 8 条窗口；这里并上 24 小时窗口补漏。
        window, window_failed = mind_governance.origin_window_rows(self.store)
        in_context = {
            str(row.get("id") or "") for row in inputs if isinstance(row, Mapping)
        }
        server_inputs: list[Mapping[str, Any]] = [
            *inputs,
            *(row for row in window if str(row.get("id") or "") not in in_context),
        ]
        stamped: list[Record] = []
        for gap in gaps:
            identity = gap_identity(str(gap["subject"]), str(gap["attribute"]))
            prior, failed = mind_governance.stored_origin_refs(self.store, identity)
            text = f"{gap.get('subject') or ''} {gap.get('attribute') or ''}"
            server = mind_governance.input_origin_refs(server_inputs, text)
            refs = gap.get("origin_refs")
            model_refs = [
                ref.strip()
                for ref in (refs if isinstance(refs, list) else [])
                if isinstance(ref, str) and ref.strip()
            ]
            merged: list[str] = []
            for ref in [*prior, *server, *model_refs]:
                if ref not in merged:
                    merged.append(ref)
            updated = dict(gap)
            if merged:
                updated["origin_refs"] = merged[:GAP_ORIGIN_REFS_MAX]
            if failed or window_failed:
                # 历史读不出来 ≠ 历史上没写过来源。按"来源不明"落 marker，
                # 否则一次查询失败就把旧版本的保护洗成"干净"（rdp4 顺手修）。
                # 来源窗口读失败同理（rdp5 medium #2）：认不出 ≠ 没有。
                updated["origin_unknown"] = True
            stamped.append(updated)
        return stamped

    def discover(
        self,
        gaps: list[Record],
        round_number: int,
        *,
        defer_excess: bool = False,
        inputs: Sequence[Mapping[str, Any]] = (),
    ) -> None:
        """Persist model discoveries once; IDs are domain-neutral normalized labels."""
        gaps = self._stamp_dlc_gap_origins(gaps, inputs)
        gaps = self._gate_dlc_gaps(gaps, round_number)
        known = {gap_identity(b["subject"], b["attribute"]) for b in self.store.beliefs()}
        now = datetime.now(UTC).isoformat()
        accepted = 0
        for gap in sorted(gaps, key=lambda g: -g["importance"]):
            identity = gap_identity(gap["subject"], gap["attribute"])
            if identity in known or any(
                self.store.exists(category, where={"belief_id": identity})
                for category in ("knowledge_gap", "gap_retired")
            ):
                continue
            if defer_excess and accepted >= MAX_NEW_GAPS:
                continue
            if gap["importance"] < MIN_GAP_IMPORTANCE or accepted >= MAX_NEW_GAPS:
                self.store.append(
                    "gap_retired",
                    {
                        "belief_id": identity,
                        "reason": "low_importance"
                        if gap["importance"] < MIN_GAP_IMPORTANCE
                        else "per_round_limit",
                        "round": round_number,
                    },
                    source="curiosity",
                )
                continue
            self.store.append(
                "knowledge_gap",
                {
                    **gap,
                    "belief_id": identity,
                    "revision": 1,
                    "value": None,
                    "source": "gap",
                    "confidence": 0.0,
                    "last_verified": now,
                    "obtained_at": now,
                    "memory_id": None,
                    "refs": [],
                    "round": round_number,
                },
                source="model",
            )
            accepted += 1
        active = sorted(
            (b for b in self.store.beliefs() if b["source"] == "gap"),
            key=lambda b: (-b["importance"], b["obtained_at"]),
        )
        for gap in active[MAX_ACTIVE_GAPS:]:
            self.store.append(
                "gap_retired",
                {"belief_id": gap["belief_id"], "reason": "active_limit", "round": round_number},
                source="curiosity",
            )

    def question_eligible(self, belief: Record, now: datetime) -> bool:
        if belief["source"] != "self_report":
            return True
        verified = datetime.fromisoformat(belief["last_verified"])
        if (now - verified).total_seconds() >= SELF_REPORT_RECONFIRM_SECONDS:
            return True
        with self.store.connection() as db:
            return (
                self.store.read(
                    db,
                    "SELECT 1 FROM entries WHERE category='conflict' AND "
                    "json_extract(payload,'$.belief_id')=? AND julianday(created_at)>julianday(?) "
                    "LIMIT 1",
                    (belief["belief_id"], verified.isoformat()),
                    point="curiosity_question_eligible",
                    fetch="one",
                )
                is not None
            )

    def attention(self, belief: Record) -> Record:
        """Explain waiting work and reopen attention only on evidence, not ticks."""
        identity = belief["belief_id"]
        with self.store.connection() as db:
            focus = self.store.read(
                db,
                "SELECT e.seq,e.created_at FROM curiosity_focus_v1 f "
                "JOIN entries e ON e.seq=f.seq WHERE f.identity=?",
                (identity,),
                point="curiosity_attention_focus",
                fetch="one",
            )
            waiting = self.store.read(
                db,
                "SELECT q.seq,e.created_at FROM curiosity_question_latest_v1 q "
                "JOIN entries e ON e.seq=q.seq WHERE q.state IN "
                "('ask_sir','pending_sir_permission') AND q.question_id IN ("
                "SELECT ? UNION SELECT json_extract(payload,'$.question_id') FROM entries "
                "WHERE category='action_request' AND json_extract(payload,'$.belief_id')=?) "
                "ORDER BY q.seq DESC LIMIT 1",
                ("scheduler:" + identity, identity),
                point="curiosity_attention_waiting",
                fetch="one",
            )
            cutoff = max(int(focus["seq"]) if focus else 0, int(waiting["seq"]) if waiting else 0)
            evidence = (
                self.store.read(
                    db,
                    "SELECT 1 FROM curiosity_evidence_v1 "
                    "WHERE identity IN (?, '*') AND seq>? LIMIT 1",
                    (identity, cutoff),
                    point="curiosity_attention_evidence",
                    fetch="one",
                )
                if waiting
                else None
            )
        cutoff_at = max(
            (datetime.fromisoformat(r["created_at"]) for r in (focus, waiting) if r),
            default=datetime.min.replace(tzinfo=UTC),
        )
        new_evidence = bool(evidence) or bool(
            waiting and datetime.fromisoformat(belief["last_verified"]) > cutoff_at
        )
        return {
            "status": "awaiting_sir" if waiting else "open",
            "last_thought_at": focus["created_at"] if focus else None,
            "new_evidence": new_evidence,
            "eligible_focus": not waiting or new_evidence,
        }

    def context(
        self,
        memories: list[Record],
        catalog: list[Record],
        round_number: int,
        *,
        query: str | None = None,
    ) -> Record:
        now = datetime.now(UTC)
        memories = [{k: m[k] for k in ("id", "content", "created_at", "version")} for m in memories]
        beliefs = self.store.beliefs()
        beliefs = self._apply_dlc_dream_relief(beliefs)
        active_memory = {"memory:" + m["id"] for m in memories}
        # A deleted/corrected memory stops being a candidate; its history remains.
        beliefs = [b for b in beliefs if not b["memory_id"] or b["memory_id"] in active_memory]
        imported = {b["memory_id"] for b in beliefs}
        pending = [
            {**m, "origin_id": "memory:" + m["id"]}
            for m in memories
            if "memory:" + m["id"] not in imported
        ]
        for belief in beliefs:
            belief["current_confidence"] = confidence(belief, now)
            belief["u"] = 1 - belief["current_confidence"]
            belief["attention"] = self.attention(belief)
        candidates = sorted(
            (b for b in beliefs if b["attention"]["eligible_focus"]),
            key=lambda b: b["u"] * b["importance"],
            reverse=True,
        )[:TOP_K]
        # Pending memory IDs are stable; model freely supplies their attributes and importance.
        candidates.extend(
            {
                "belief_id": m["origin_id"],
                "value": m["content"],
                "source": "self_report",
                "pending": True,
            }
            for m in pending[:TOP_K]
        )
        observations: list[Record] = []
        # Latest event per provisional identity bounds backlog while preserving the
        # actual source timestamp. Historical summaries are background only.
        latest: dict[str, Record] = {}
        historical: list[tuple[str, str]] = []
        for event in self._pending_events(catalog):
            evidence = event.pop("_evidence")
            data = event["payload"]["data"]
            if evidence:
                identity = evidence["belief_id"]
                existing = latest.get(identity)
                if (
                    existing
                    and existing["payload"]["data"]["evidence"]["verified_at"]
                    >= evidence["verified_at"]
                ):
                    continue
                prior_belief = next((b for b in beliefs if b["belief_id"] == identity), None)
                if prior_belief and evidence["verified_at"] <= prior_belief["last_verified"]:
                    if len(historical) < MAX_HISTORICAL_ORIGINS_PER_ROUND:
                        historical.append((event["id"], identity))
                    continue
                latest[identity] = {
                    **event,
                    "payload": {
                        **event["payload"],
                        "data": {
                            **data,
                            "belief_id": identity,
                            "evidence": evidence,
                        },
                    },
                }
            elif event["payload"]["kind"] == "tool_result" and data.get("belief_id"):
                observations.append(event)
        if historical:
            self._acknowledge_historical(historical)
        observations.extend(list(latest.values())[-TOP_K:])
        candidate_ids = {b["belief_id"] for b in candidates}
        for event in observations:
            evidence = event["payload"]["data"].get("evidence")
            if evidence and evidence["belief_id"] not in candidate_ids:
                candidates.append(
                    {
                        "belief_id": evidence["belief_id"],
                        "pending": True,
                        "value": evidence["result"],
                        "source": evidence["source"],
                    }
                )
                candidate_ids.add(evidence["belief_id"])
        cache: list[Record] = []
        for belief in beliefs:
            if belief["belief_id"] in {e["payload"]["data"]["belief_id"] for e in observations}:
                continue
            key = fingerprint(belief, catalog)
            matches = self.store.recent("relevance_cache", 1, where={"fingerprint": key})
            if matches:
                cache.extend(matches[0]["payload"]["rows"])
        recent = self.store.recent("thought", RECENT_THOUGHTS)
        self.recall_index.sync()
        seed = random.SystemRandom().getrandbits(63)
        recall_query = query if query is not None else task_query(self.store, now.isoformat())
        recalled, recall_diagnostics = self.recall_index.search(
            recall_query, memories, as_of=now.isoformat(), k=TOP_K - 1
        )
        # Exploration is deliberately not a candidate answer or retrieval hit.
        exploration = self.recall_index.exploration(
            memories,
            seed=seed,
            as_of=now.isoformat(),
            exclude={r["id"] for r in recalled} | {r["id"] for r in recent},
        )
        if exploration is not None:
            recalled.append(exploration)
        self.store.append(
            "recall",
            {
                "round": round_number,
                "seed": seed,
                "strategy": "lexical-rrf-v1",
                "query_sha256": hashlib.sha256(recall_query.encode()).hexdigest(),
                "diagnostics": recall_diagnostics,
                "exploration_ids": [
                    r["id"] for r in recalled if r.get("recall_role") == "exploration"
                ],
                "recalled_ids": [r["id"] for r in recalled],
            },
            source="curiosity",
        )
        return {
            "beliefs": beliefs,
            "known_gap_identities": [
                {k: b[k] for k in ("belief_id", "subject", "attribute")}
                for b in beliefs
                if b["source"] == "gap"
            ],
            "pending_memories": pending,
            "pending_observations": observations,
            "relevance_candidates": candidates,
            "cached_relevance": cache,
            "recent_thoughts": recent,
            "recalled": recalled,
            "recall_seed": seed,
            "recall_strategy": "lexical-rrf-v1",
            "recall_diagnostics": recall_diagnostics,
            "as_of": now.isoformat(),
        }

    def update(
        self, updates: list[Record], context: Record, *, relevance: list[Record] | None = None
    ) -> None:
        validate_matrix(relevance or [], context, context.get("capabilities", []))
        memories = {m["origin_id"]: m for m in context["pending_memories"]}
        observations = {e["id"]: e for e in context["pending_observations"]}
        for update in updates:
            # One malformed update must never abort the whole round: a raise here
            # used to propagate out of step() as validation_error
            # field=belief_update_evidence, and because nothing was acknowledged
            # the same pending row was re-selected next round (事故
            # 20261029-230053: 6 consecutive "Invalid evidence time"). The
            # non-evidence path already degraded per-row via
            # status="attempted_no_evidence"; this applies the same isolation to
            # the evidence path, with an audit row and an explicit ack so an
            # undeliverable row cannot poison every following round.
            try:
                self._apply_update(update, memories, observations, context, relevance or [])
            except ValueError as exc:
                # Only ValueError: every rejection _apply_update raises is a
                # data-level ValueError, so a KeyError/TypeError here is a real
                # bug and must surface instead of being filed as "bad row".
                self._reject_update(update, memories, observations, exc)

    def _apply_update(
        self,
        update: Record,
        memories: dict[str, Record],
        observations: dict[str, Record],
        context: Record,
        relevance: list[Record],
    ) -> None:
        origin = update["origin_id"]
        if origin in memories:
            memory = memories[origin]
            identity, source, last_verified, memory_id = (
                origin,
                "self_report",
                memory["created_at"],
                origin,
            )
            if update["belief_id"] != identity:
                raise ValueError("Memory belief identity mismatch")
            refs = [origin]
        elif origin in observations and observations[origin]["payload"]["data"].get("evidence"):
            event = observations[origin]
            evidence = event_evidence(event, context.get("capabilities", []))
            if evidence is None:
                raise ValueError("Invalid perception provenance")
            identity = evidence["belief_id"]
            old = next((b for b in self.store.beliefs() if b["belief_id"] == identity), None)
            if update["belief_id"] not in {None, identity}:
                raise ValueError("Perception target mismatch")
            source, last_verified, memory_id = (
                evidence["source"],
                evidence["verified_at"],
                old["memory_id"] if old else None,
            )
            stamp = datetime.fromisoformat(last_verified)
            if stamp.tzinfo is None or stamp > datetime.now(UTC):
                raise ValueError("Invalid evidence time")
            if old and stamp <= datetime.fromisoformat(old["last_verified"]):
                return
            refs = [origin] + ([identity] if old else [])
            if old and update["conflict"]:
                self.store.append(
                    "conflict",
                    {
                        "belief_id": identity,
                        "previous_value": old["value"],
                        "observed_value": update["value"],
                        "current_source": source,
                    },
                    source="curiosity",
                    refs=refs,
                )
        elif origin in observations:
            event = observations[origin]
            identity = event["payload"]["data"]["belief_id"]
            old = next((b for b in self.store.beliefs() if b["belief_id"] == identity), None)
            if old is None:
                # A tool result for an identity we no longer hold (belief pruned
                # or never created) used to raise StopIteration out of update(),
                # which aborted the entire round on every retry. Same class as
                # "Invalid evidence time": reject this row, keep the round.
                raise ValueError("Unknown observation target")
            if update["belief_id"] != identity:
                raise ValueError("Observation target mismatch")
            # Tool delivery is not evidence about the person. Semantic labels
            # may change; stable IDs alone determine the update target.
            rows = context.get("cached_relevance", []) + (relevance or [])
            matches = [r for r in rows if r["belief_id"] == identity]
            source_rows = [r for r in matches if r["capability_id"] == event["source"]]
            result = event["payload"]["data"]["result"]
            capability = next(
                (c for c in context.get("capabilities", []) if c["id"] == event["source"]), None
            )
            verified_at = event["created_at"]
            real_invalid = False
            if capability and capability.get("implementation") == "senses_read_only":
                try:
                    sampled = datetime.fromisoformat(result.get("sampled_at"))
                    real_invalid = (
                        result.get("status") != "available"
                        or bool(result.get("backfill"))
                        or result.get("source") != capability["call"]["arguments"]["source"]
                        or sampled.tzinfo is None
                        or sampled > datetime.now(UTC)
                        or (
                            old["source"] != "gap"
                            and sampled <= datetime.fromisoformat(old["last_verified"])
                        )
                    )
                    verified_at = sampled.isoformat()
                except (ValueError, TypeError):
                    real_invalid = True
            if (
                real_invalid
                or event["payload"]["data"]["result"].get("synthetic") is True
                or not source_rows
                or float(source_rows[-1]["score"]) <= 0
                or event["payload"]["data"]["result"].get("source_invalid") is True
                or event["payload"]["data"]["result"].get("invalid_source") is True
                or event["source"] not in {c["id"] for c in context.get("capabilities", [])}
                or event["created_at"] <= old["last_verified"]
                or (matches and all(float(r["score"]) == 0 for r in matches))
            ):
                self.store.append(
                    "belief_origin",
                    {
                        "origin_id": origin,
                        "belief_id": identity,
                        "status": "attempted_no_evidence",
                    },
                    source="curiosity",
                    refs=[origin, identity],
                )
                return
            source, last_verified, memory_id = "observed", verified_at, old["memory_id"]
            refs = [origin, identity]
            if update["conflict"]:
                self.store.append(
                    "conflict",
                    {
                        "belief_id": identity,
                        "previous_value": old["value"],
                        "observed_value": update["value"],
                        "current_source": "observed",
                    },
                    source="curiosity",
                    refs=refs,
                )
        else:
            raise ValueError("Unknown belief origin")
        self.store.append_belief(
            belief_id=identity,
            subject=update["subject"],
            attribute=update["attribute"],
            value=update["value"],
            source=source,
            confidence=INITIAL_CONFIDENCE[source],
            last_verified=last_verified,
            importance=float(update["importance"]),
            memory_id=memory_id,
            refs=refs,
        )
        self.store.append(
            "belief_origin",
            {"origin_id": origin, "belief_id": identity},
            source="curiosity",
            refs=refs,
        )

    def _reject_update(
        self,
        update: Record,
        memories: dict[str, Record],
        observations: dict[str, Record],
        exc: Exception,
    ) -> None:
        """Drop a single un-applicable belief update, with an audit trail.

        Never weakens a check: the update is still rejected exactly as before,
        and the reason/type are recorded in the ledger. What changes is the
        blast radius -- one bad row no longer fails every other belief update
        and thought in the round. When the origin is a pending observation or
        memory the origin is acknowledged with an explicit status, because an
        unacknowledged row is re-selected next round and would fail forever.
        """
        origin = update.get("origin_id")
        reason = str(exc)[:300]
        detail: Record = {
            "field": "belief_update_evidence",
            "reason": reason,
            "error_type": type(exc).__name__,
            "origin_id": origin,
            "belief_id": update.get("belief_id"),
            "action": "belief_update_dropped",
        }
        identity = None
        if isinstance(origin, str) and origin in observations:
            data = observations[origin].get("payload", {}).get("data") or {}
            identity = data.get("belief_id") or origin
            evidence = data.get("evidence") or {}
            detail["sampled_at"] = evidence.get("verified_at")
            detail["capability_id"] = evidence.get("capability_id")
        elif isinstance(origin, str) and origin in memories:
            identity = origin
        refs = [r for r in (origin, identity) if isinstance(r, str)]
        self.store.append("validation_degraded", detail, source="curiosity", refs=refs)
        if isinstance(origin, str) and identity:
            self.store.append(
                "belief_origin",
                {
                    "origin_id": origin,
                    "belief_id": identity,
                    "status": "rejected_invalid_evidence",
                },
                source="curiosity",
                refs=[origin, identity],
            )

    def decide(
        self, relevance: list[Record], context: Record, catalog: list[Record], round_number: int
    ) -> Record:
        eligible_ids = {b["belief_id"] for b in context["relevance_candidates"]}
        beliefs = [
            b
            for b in context.get("beliefs", context["relevance_candidates"])
            if b["belief_id"] in eligible_ids and not b.get("pending")
        ]
        validate_matrix(relevance, context, catalog)
        rows = context["cached_relevance"] + relevance
        scores: list[Record] = []
        now = datetime.fromisoformat(context["as_of"])
        question_ids = {
            "scheduler:" + b["belief_id"] for b in beliefs if self._question_blocked(b["belief_id"])
        }
        for belief in beliefs:
            u = 1 - confidence(belief, now)
            ranked: list[Record] = []
            selected_rows: list[Record] = []
            for capability in catalog:
                matches = [
                    r
                    for r in rows
                    if r["belief_id"] == belief["belief_id"]
                    and r["capability_id"] == capability["id"]
                ]
                if belief["belief_id"] in eligible_ids and not matches:
                    raise ValueError("Incomplete relevance matrix")
                r = float(matches[-1]["score"]) if matches else 0.0
                reason = matches[-1]["reason"] if matches else "outside top K"
                blocked = (
                    not capability.get("available", True)
                    or capability["costs_money"]
                    or capability["security_sensitive"]
                )
                voi = u * belief["importance"] * r
                ranked.append(
                    {
                        "capability_id": capability["id"],
                        "r": r,
                        "reason": reason,
                        "raw_voi": voi,
                        "voi": 0.0 if blocked else voi,
                        "available": capability.get("available", True),
                        "permission_required": bool(
                            capability.get("available", True)
                            and (capability["costs_money"] or capability["security_sensitive"])
                        ),
                    }
                )
                if matches:
                    selected_rows.append(matches[-1])
            if selected_rows:
                self.store.append(
                    "relevance_cache",
                    {"fingerprint": fingerprint(belief, catalog), "rows": selected_rows},
                    source="curiosity",
                )
            scores.append(
                {
                    "belief_id": belief["belief_id"],
                    "source": belief["source"],
                    "u": u,
                    "importance": belief["importance"],
                    "uncertainty_priority": u * belief["importance"],
                    "capabilities": ranked,
                }
            )
        # A pending action cannot be blindly repeated, even after restart or an error.
        real_ids = {c["id"] for c in catalog if c.get("implementation") == "senses_read_only"}
        attempted = {
            (b["belief_id"], c["id"])
            for b in beliefs
            for c in catalog
            if self._attempted(b, c, now)
        }
        # Any blocked attempt for this belief also suppresses a source-free ask.
        for b in beliefs:
            with self.store.connection() as db:
                historical = self.store.read(
                    db,
                    "SELECT json_extract(payload,'$.capability_id') FROM entries "
                    "WHERE category='action' AND json_extract(payload,'$.belief_id')=? "
                    "AND json_extract(payload,'$.capability_id') NOT IN ("
                    + ",".join("?" for _ in real_ids)
                    + ") LIMIT 1",
                    (b["belief_id"], *real_ids),
                    point="curiosity_historical_attempt",
                    fetch="one",
                )
            if historical:
                attempted.add((b["belief_id"], historical[0]))
        delivered = {
            c["id"]
            for c in catalog
            if c["id"] not in real_ids
            and self.store.exists("action", where={"capability_id": c["id"]})
        }
        choices = [
            (c["voi"], s, c)
            for s in scores
            for c in s["capabilities"]
            if (s["belief_id"], c["capability_id"]) not in attempted
            and c["capability_id"] not in delivered
        ]
        choices.sort(key=lambda item: (-item[0], item[1]["belief_id"], item[2]["capability_id"]))
        decision: Record = {"kind": "associate", "reason": "no executable value above threshold"}
        if choices and choices[0][0] > VOI_THRESHOLD:
            _, belief_score, capability_score = choices[0]
            decision = {
                "kind": "execute",
                "belief_id": belief_score["belief_id"],
                "capability_id": capability_score["capability_id"],
                "reason": "highest VOI above threshold",
            }
        else:
            permissions = [
                (c["raw_voi"], s, c)
                for s in scores
                for c in s["capabilities"]
                if c["permission_required"]
                and c["raw_voi"] > VOI_THRESHOLD
                and "scheduler:" + s["belief_id"] not in question_ids
            ]
            askable = {
                b["belief_id"]
                for b in beliefs
                if self.question_eligible(b, now)
                and "scheduler:" + b["belief_id"] not in question_ids
            }
            with self.store.connection() as db:
                source_answerable = {
                    b["belief_id"]
                    for b in beliefs
                    if self.store.read(
                        db,
                        "SELECT 1 FROM curiosity_resolvable_v1 WHERE belief_id=? LIMIT 1",
                        (b["belief_id"],),
                        point="curiosity_source_answerable",
                        fetch="one",
                    )
                }
            high = sorted(
                (
                    s
                    for s in scores
                    if s["belief_id"] in askable
                    and s["belief_id"] not in source_answerable
                    and not any(c["r"] > RELEVANCE_THRESHOLD for c in s["capabilities"])
                    and not any(identity == s["belief_id"] for identity, _ in attempted)
                ),
                key=lambda s: s["uncertainty_priority"],
                reverse=True,
            )
            if permissions:
                _, s, c = max(permissions, key=lambda item: item[0])
                decision = {
                    "kind": "pending_sir_permission",
                    "belief_id": s["belief_id"],
                    "capability_id": c["capability_id"],
                    "reason": "paid or security-sensitive; executable VOI is zero",
                }
            elif (
                high
                and high[0]["uncertainty_priority"] > QUESTION_THRESHOLD
                and not any(c["r"] > RELEVANCE_THRESHOLD for c in high[0]["capabilities"])
                and not any(identity == high[0]["belief_id"] for identity, _ in attempted)
            ):
                decision = {
                    "kind": "ask_sir",
                    "belief_id": high[0]["belief_id"],
                    "reason": "high uncertainty without a relevant available source",
                }
        # Queued legacy requests are arbitrated here, after ranked beliefs.
        # A fixed local sample is immutable: one delivery can answer later
        # requests for that same sample without executing it again.
        if decision["kind"] == "associate":
            # Free-form legacy requests cannot bypass scored real-source selection.
            # Query only unresolved requests; historical identities stay in SQL.
            requests: list[Record] = []
            if not real_ids:
                after_seq = 0
                while True:
                    with self.store.connection() as db:
                        # 分页有界读（同 _pending_events）：游标整扫会被时间限制在
                        # fetchmany 里打断，且这里没有任何降级余地。
                        batch = self.store.read(
                            db,
                            "SELECT r.* FROM entries r WHERE r.category='action_request' "
                            "AND r.seq>? "
                            "AND NOT EXISTS(SELECT 1 FROM entries q WHERE q.category IN "
                            "('question_state','question_generation_intent',"
                            "'question_generation_failure') "
                            "AND json_extract(q.payload,'$.question_id')="
                            "json_extract(r.payload,'$.question_id')) "
                            "ORDER BY r.seq LIMIT ?",
                            (after_seq, CURSOR_COMMIT_BATCH),
                            point="curiosity_action_requests",
                        )
                    requests.extend(
                        {**dict(r), "payload": json.loads(r["payload"])} for r in batch
                    )
                    if len(batch) < CURSOR_COMMIT_BATCH:
                        break
                    after_seq = int(batch[-1]["seq"])
            for request in requests:
                p = request["payload"]
                # New question gaps are always scored, including fixture catalogs.
                if p["question"].get("gap") or p.get("state") == "awaiting_voi":
                    continue
                identity = p.get("belief_id") or p["question_id"]
                if self._question_blocked(identity):
                    continue
                question = p["question"]
                selected = question["selected_capability"]
                bound = next((b for b in beliefs if b["belief_id"] == identity), None)
                if p.get("belief_id") and bound is None:
                    continue
                if selected is None and (bound is None or not self.question_eligible(bound, now)):
                    continue
                if selected in delivered:
                    self.store.append(
                        "question_state",
                        {
                            "question_id": p["question_id"],
                            "text": question["text"],
                            "state": "evidence_available",
                            "detail": "existing_result",
                        },
                        source="curiosity-scheduler",
                        refs=[request["id"]],
                    )
                    continue
                if selected is not None:
                    cap = next((c for c in catalog if c["id"] == selected), None)
                    if cap is None or not cap.get("available", True):
                        continue
                    decision = {
                        "kind": "pending_sir_permission"
                        if cap["costs_money"] or cap["security_sensitive"]
                        else "execute",
                        "belief_id": p.get("belief_id") or p["question_id"],
                        "capability_id": selected,
                        "question_id": p["question_id"],
                        "text": question["text"],
                        "reason": "queued model request after ranked beliefs",
                    }
                elif not any(
                    c["r"] > RELEVANCE_THRESHOLD for s in scores for c in s["capabilities"]
                ):
                    decision = {
                        "kind": "ask_sir",
                        "belief_id": p.get("belief_id") or p["question_id"],
                        "question_id": p["question_id"],
                        "text": question["text"],
                        "reason": question["missing_information"],
                    }
                if decision["kind"] != "associate":
                    break
        # A prompt subset supplies no evidence about hidden capabilities. Never
        # turn a missing relevance score into zero and ask Sir prematurely.
        if decision["kind"] == "ask_sir" and context.get("context_omitted", {}).get(
            "capabilities", 0
        ):
            decision = {"kind": "associate", "reason": "capability assessment incomplete; deferred"}
        decision["round"] = round_number
        payload: Record = {
            "round": round_number,
            "as_of": context["as_of"],
            "scores": scores,
            "decision": decision,
            "constants": {
                "voi_threshold": VOI_THRESHOLD,
                "question_threshold": QUESTION_THRESHOLD,
                "relevance_threshold": RELEVANCE_THRESHOLD,
                "top_k": TOP_K,
            },
        }
        self.store.append_belief_score(payload)
        return decision


def gap_identity(subject: str, attribute: str) -> str:
    labels = [product_memory.normalized(s) for s in (subject, attribute)]
    return "gap:" + hashlib.sha256(json.dumps(labels, ensure_ascii=False).encode()).hexdigest()[:24]


def validate_gaps(raw: Any) -> list[Record]:
    if not isinstance(raw, list) or len(cast(list[object], raw)) > 16:
        raise ValueError("Bounded knowledge gaps required")
    # 结构化来源只在 EPIPHANY / GAP_FILTER 开启时才有意义。关着的时候这条校验
    # 与现网逐字节一致：多出的字段照样整批拒收，闸不存在时不许悄悄放宽口径
    # （rdp3 high #2）。
    origin_refs_on = _origin_refs_active()
    required = {"subject", "attribute", "importance", "reason"}
    allowed = required | {"origin_refs"} if origin_refs_on else required
    gaps: list[Record] = []
    for item in cast(list[object], raw):
        # Coerce bare strings to the required object shape.
        # deepseek-flash (and other lean models) sometimes emit a string array
        # instead of the documented object array; treat the string as both
        # attribute and reason so the round does not fail validation entirely.
        if isinstance(item, str):
            text = item.strip()
            if not text or len(text) > 1000:
                raise ValueError("Knowledge gap text")
            item = {
                "subject": "Sir",
                "attribute": text[:200],
                "importance": 0.5,
                "reason": text[:500],
            }
        if not isinstance(item, dict):
            raise ValueError("Knowledge gap object")
        row = cast(Record, item)
        # ``origin_refs`` is optional: the ledger rows that made this gap visible
        # (a Sir message, an alert). The model may only *cite* them; the labels
        # come from the rows themselves (mind_governance._origin_of), so this can
        # add protection but never remove it.
        if not required <= set(row) or not set(row) <= allowed:
            raise ValueError("Knowledge gap fields")
        if any(
            not isinstance(row[k], str) or not row[k].strip() or len(row[k]) > 1000
            for k in ("subject", "attribute", "reason")
        ):
            raise ValueError("Knowledge gap text")
        if type(row["importance"]) not in {int, float} or not 0 <= row["importance"] <= 1:
            raise ValueError("Knowledge gap importance")
        if "origin_refs" in row:
            refs = row["origin_refs"]
            items = cast(list[object], refs) if isinstance(refs, list) else None
            cleaned = [
                ref.strip()
                for ref in (items or [])
                if isinstance(ref, str) and ref.strip() and len(ref) <= 64
            ]
            # 不合规的来源**丢弃并标 unknown_origin**，不拒整批：批里其他缺口是
            # 好的，而且来源不明本来就该按受保护处理（fail closed），不是丢掉。
            if items is None or len(items) > 8 or len(cleaned) != len(items):
                row.pop("origin_refs", None)
                row["origin_unknown"] = True
            else:
                row["origin_refs"] = cleaned
        gaps.append(row)
    return gaps


def validate_updates(raw: Any) -> list[Record]:
    if not isinstance(raw, list) or len(cast(list[object], raw)) > 16:
        raise ValueError("Bounded belief updates required")
    updates: list[Record] = []
    for item in cast(list[object], raw):
        if not isinstance(item, dict) or set(cast(Record, item)) != {
            "origin_id",
            "belief_id",
            "subject",
            "attribute",
            "value",
            "importance",
            "conflict",
        }:
            raise ValueError("Belief update fields")
        row = cast(Record, item)
        if any(
            not isinstance(row[k], str) or not row[k].strip() or len(row[k]) > 3000
            for k in ("origin_id", "subject", "attribute", "value")
        ):
            raise ValueError("Belief update text")
        if row["belief_id"] is not None and not isinstance(row["belief_id"], str):
            raise ValueError("Belief identity")
        if (
            type(row["importance"]) not in {int, float}
            or not 0 <= row["importance"] <= 1
            or type(row["conflict"]) is not bool
        ):
            raise ValueError("Belief update scores")
        updates.append(row)
    return updates


def validate_matrix(
    relevance: list[Record],
    context: Record,
    catalog: list[Record],
    *,
    require_complete: bool = True,
) -> set[tuple[str, str]]:
    """Validate rows strictly; optionally report missing pairs without inventing scores.

    Scheduling and belief updates keep the complete-matrix default. The thought
    boundary may defer those dependent operations while retaining grounded text.
    """
    candidates = {b["belief_id"] for b in context.get("relevance_candidates", [])}
    capability_ids = {c["id"] for c in catalog}
    seen: set[tuple[str, str]] = set()
    cached = [
        r
        for r in context.get("cached_relevance", [])
        if r["belief_id"] in candidates and r["capability_id"] in capability_ids
    ]
    for row in relevance:
        required = {"belief_id", "capability_id", "score", "reason"}
        if set(row) != required:
            raise ValueError("Invalid relevance row")
        key = (row["belief_id"], row["capability_id"])
        if key in seen:
            raise ValueError("Duplicate relevance row")
        seen.add(key)
        if row["belief_id"] not in candidates:
            raise ValueError("Relevance belief outside current candidates")
        if catalog and row["capability_id"] not in capability_ids:
            raise ValueError("Unknown relevance capability")
        if type(row["score"]) not in {int, float} or not 0 <= row["score"] <= 1:
            raise ValueError("Relevance score")
        if not isinstance(row["reason"], str) or not row["reason"].strip():
            raise ValueError("Relevance reason")
    if catalog:
        expected = {
            (belief_id, capability_id)
            for belief_id in candidates
            for capability_id in capability_ids
        }
        missing = expected - seen - {(r["belief_id"], r["capability_id"]) for r in cached}
        if missing and require_complete:
            raise ValueError("Incomplete relevance matrix")
        return missing
    return set()
