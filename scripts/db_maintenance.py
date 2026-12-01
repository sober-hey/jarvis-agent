#!/usr/bin/env python3
"""loop-data SQLite 维护：归档 + 保留期 + 索引补齐 + 按需 VACUUM。

默认干跑（只读打开，只打印计划）；``--apply`` 才动手。任何一步失败都在
“删除”之前中止，因此不存在“归档没成功却把数据删了”的路径。

设计约束（与 AGENTS.md 一致）：
* Sir 说过的话、信念、教训、知识图谱节点永不删：本脚本只按**白名单**动
  ``mind.db`` 的 ``entries``，白名单之外的类别一律不碰（含未来新增类别）。
* 删除前先归档：gzip JSONL 落盘 → fsync → 回读校验 sha256 与行数 → 才删。
* 空闲页占比 > 20% 才 VACUUM。
* 全程持 ``<root>/maintenance.lock``（flock），删除走 ``BEGIN IMMEDIATE``。
"""

from __future__ import annotations

# Direct script execution must also find the shared product layout.
import sys as _site_sys
from pathlib import Path as _SitePath

_site_repo = next(
    p for p in _SitePath(__file__).resolve().parents if (p / "packaging/site_paths.py").is_file()
)
_site_sys.path.insert(0, str(_site_repo / "packaging"))
import argparse  # noqa: E402
import codecs  # noqa: E402
import fcntl  # noqa: E402
import gzip  # noqa: E402
import hashlib  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import sqlite3  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402
from collections.abc import Iterable, Iterator, Sequence  # noqa: E402
from dataclasses import dataclass, field  # noqa: E402
from datetime import UTC, datetime, timedelta, timezone  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Any  # noqa: E402

from site_paths import site_path as _site_path  # noqa: E402

CST = timezone(timedelta(hours=8))
MIND_DB = "mind.db"
DAEMON_DB = "daemon.db"
REFLECTION_DB = "reflection.db"
CURSOR_DB = "senses_cursor.db"
DATABASES = (MIND_DB, DAEMON_DB, REFLECTION_DB, CURSOR_DB)

# 永不删除的 mind.db 类别。白名单机制已经挡住了它们，这里是第二道闸：
# 一旦这些类别出现在删除集合里，直接抛错而不是照删。
PROTECTED_CATEGORIES = frozenset(
    {
        "conversation",
        "message",
        "owner_message",
        "owner_turn",
        "belief",
        "belief_origin",
        "knowledge_gap",
        "gap_retired",
        "lesson",
        "memory",
        "knowledge_node",
        "knowledge_edge",
        "question",
        "skill",
        "task",
        "tool_result",
    }
)

# 只有这些类别允许被保留期压缩；其余（包括未来新增类别）默认不动。
COMPACTABLE_CATEGORIES = frozenset(
    {"daemon_sense_merged", "daemon_sense_consumed", "daemon_sense_suspended"}
)

RECEIPT_CATEGORIES = (
    "daemon_sense_consumed",
    "daemon_sense_merged",
    "daemon_sense_suspended",
)
RECEIPT_SQL = "(" + ",".join(f"'{name}'" for name in RECEIPT_CATEGORIES) + ")"
# 与 packaging/daemon_wiring.py SENSE_EVENT_SQL 的首段一致：这是部分索引能
# 被命中的必要条件（查询里必须出现与索引谓词同形的项）。
SENSE_FLAG_SQL = "json_extract(e.payload,'$.data.daemon_event_id') IS NOT NULL"
SENSE_EVENT_SQL = (
    "e.category='event' AND " + SENSE_FLAG_SQL + " AND "
    "CASE json_type(e.payload,'$.data.daemon_event_id') "
    "WHEN 'null' THEN 0 WHEN 'text' THEN json_extract(e.payload,'$.data.daemon_event_id')!='' "
    "WHEN 'array' THEN json_array_length(e.payload,'$.data.daemon_event_id')>0 "
    "WHEN 'object' THEN EXISTS(SELECT 1 FROM json_each(e.payload,'$.data.daemon_event_id')) "
    "ELSE coalesce(json_extract(e.payload,'$.data.daemon_event_id'),0)!=0 END"
)
# 内部轮次事件：生产形状是 {"kind":"time","data":{"round":N}}（inner_runtime.ingest
# 把 payload 包进 data），历史/旧夹具里也有顶层 {"round":N,...}。
# 两种形状都要求 kind='time'：真实副本上顶层 $.round 命中 59,625 行（recall/thought/
# context_scan/model_call… 全带），第二支若不限定 kind，只要将来有非 time 的 event
# 带上顶层 round 就会被当成轮次标记删掉。2026-10-28 副本实测 category='event' 且带
# 顶层 round 的行为 0，故收紧不影响任何现存行。
ROUND_EVENT_SQL = (
    "category='event' AND json_extract(payload,'$.data.daemon_event_id') IS NULL "
    "AND json_extract(payload,'$.kind')='time' "
    "AND (json_type(payload,'$.data.round') IS NOT NULL "
    "OR json_type(payload,'$.round') IS NOT NULL)"
)

# 思想循环前的查询走这个部分索引：按 seq 倒序只看“感知事件”本身。
SENSE_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS entries_sense_seq_v1 ON entries(seq) "
    "WHERE category='event' AND json_extract(payload,'$.data.daemon_event_id') IS NOT NULL"
)
# 读取面（daemon_wiring.sense_rows）：把 NOT IN 反连接的 id 和 CASE 用的两个
# JSON 表达式并入同一个部分索引，过滤不再回表(DBM-003)。
SENSE_ROW_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS entries_sense_row_v1 "
    "ON entries(seq, id, json_type(payload,'$.data.daemon_event_id'), "
    "json_extract(payload,'$.data.daemon_event_id')) "
    "WHERE category='event' AND json_extract(payload,'$.data.daemon_event_id') IS NOT NULL"
)
ORPHAN_SELECT_SQL = (
    "SELECT * FROM curiosity_pending_v1 p WHERE NOT EXISTS "
    "(SELECT 1 FROM entries e WHERE e.seq=p.seq) ORDER BY p.catalog, p.seq"
)


def _settled_event_core() -> str:
    """已结算感知事件的形态 + 时间窗（不含「凭证存在」那一半）。"""
    return f"{SENSE_EVENT_SQL} AND e.created_at<?"


def _settled_event_pred() -> str:
    """已结算感知事件的判定（列名可带 `e.` 前缀，用于 `entries e` 别名内）。"""
    return (
        _settled_event_core()
        + " AND EXISTS(SELECT 1 FROM entries receipt WHERE receipt.category IN "
        f"{RECEIPT_SQL} AND json_extract(receipt.payload,'$.event_id')=+e.id)"
    )


# 凭证里记的 event_id 集合，一次性物化用（见 CASCADE_ORPHAN_COUNT_SQL）。
# 教训：相关子查询写成 `json_extract(receipt.payload,'$.event_id')=+e.id` 时，
# 一元 `+` 会让 SQLite 放弃 daemon_receipt_event 索引（该索引在真实副本上确实存在），
# 于是 12 万条待消化问题各自扫 9.9 万条凭证 —— 2026-10-28 实测 dry-run 从 34 s
# 涨到 >5 min（被中途 kill）。改成「凭证 id 集合物化一次」后回到 1.9 s。
RECEIPT_ID_SET_SQL = (
    "SELECT json_extract(r.payload,'$.event_id') FROM entries r "
    f"WHERE r.category IN {RECEIPT_SQL} "
    "AND json_extract(r.payload,'$.event_id') IS NOT NULL"
)


def _settled_event_where(cutoff: str) -> tuple[str, tuple[Any, ...]]:
    return "FROM entries e WHERE " + _settled_event_pred(), (cutoff,)


# 孤儿待消化问题的判定必须把「本轮将删掉的事件行」一并算进去：apply_mind 先删已结算感知
# 与内部轮次事件，之后才判孤儿，于是指向这些事件的待消化问题会在**同一轮**里被判为孤儿
# 并删除。2026-10-28 真实副本上 dry-run 报 0 行而 apply 实删 122,656 行（pending 122,707
# 行里 122,656 行指向「早于 cutoff 的已结算感知事件」，当下就 JOIN 不到的真孤儿 0 行），
# 差 12 万行，等于批准了一个「0 行」的干跑却删了 37% 的表。故 dry-run 用这个合并判定，
# 预测值才等于实做值（演练后剩 51 行，与推演一致）。
ORPHAN_COUNT_SQL = (
    "SELECT count(*), coalesce(sum(length(p.catalog)+length(p.id)+length(p.identity)"
    "+length(p.verified)+length(coalesce(p.evidence,''))+64),0) "
    "FROM curiosity_pending_v1 p WHERE NOT EXISTS (SELECT 1 FROM entries e WHERE e.seq=p.seq)"
)
CASCADE_ORPHAN_COUNT_SQL = (
    "WITH victims(seq) AS ("
    f"SELECT e.seq FROM entries e WHERE {ROUND_EVENT_SQL} AND e.created_at<? "
    "UNION "
    f"SELECT e.seq FROM entries e WHERE {_settled_event_core()} "
    f"AND e.id IN ({RECEIPT_ID_SET_SQL}))"
    " SELECT count(*), coalesce(sum(length(p.catalog)+length(p.id)+length(p.identity)"
    "+length(p.verified)+length(coalesce(p.evidence,''))+64),0) "
    "FROM curiosity_pending_v1 p WHERE NOT EXISTS (SELECT 1 FROM entries e WHERE e.seq=p.seq)"
    " OR p.seq IN (SELECT seq FROM victims)"
)
RECEIPT_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS entries_receipt_event_v1 ON entries("
    "json_extract(payload,'$.event_id')) "
    f"WHERE category IN {RECEIPT_SQL}"
)

LEGACY_DIGEST_BYTES = 64 * 1024
VACUUM_FREELIST_RATIO = 0.20
HASH_CHUNK = 4 * 1024 * 1024
# SQLite 每个语句最多 32,766 个绑定变量（SQLITE_MAX_VARIABLE_NUMBER）；归档
# `id IN (?,…)` 必须分批，否则真实副本上 99,285 条已结算感知直接抛
# "too many SQL variables"。与删除时的 400 一批保持一致，便于对照日志。
ARCHIVE_ID_BATCH = 400


@dataclass
class Policy:
    """保留期（天）；keep_* 是按行数上限保留。"""

    sense_days: int = 14
    round_event_days: int = 30
    log_days: int = 14
    budget_days: int = 30
    round_days: int = 30
    inbox_keep: int = 1000
    identity_keep: int = 50000
    summary_group_keep: int = 64


@dataclass
class Action:
    database: str
    table: str
    rule: str
    rows: int = 0
    bytes: int = 0
    detail: str = ""
    applied: bool = False
    archive: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "database": self.database,
            "table": self.table,
            "rule": self.rule,
            "rows": self.rows,
            "bytes": self.bytes,
            "detail": self.detail,
            "applied": self.applied,
            "archive": self.archive,
        }


@dataclass
class DatabaseReport:
    name: str
    path: str
    exists: bool = False
    bytes_before: int = 0
    bytes_after: int = 0
    pages: int = 0
    freelist: int = 0
    freelist_ratio: float = 0.0
    # VACUUM 前的空闲页占比：报告里既要知道“为什么压缩”，也要知道压缩后剩多少
    freelist_ratio_before: float = 0.0
    integrity: str = ""
    snapshot: str = ""
    vacuum: str = "skipped"
    actions: list[Action] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "path": self.path,
            "exists": self.exists,
            "bytes_before": self.bytes_before,
            "bytes_after": self.bytes_after,
            "pages": self.pages,
            "freelist": self.freelist,
            "freelist_ratio": round(self.freelist_ratio, 4),
            "freelist_ratio_before": round(self.freelist_ratio_before, 4),
            "integrity": self.integrity,
            "snapshot": self.snapshot,
            "vacuum": self.vacuum,
            "actions": [a.as_dict() for a in self.actions],
            "errors": self.errors,
        }


class MaintenanceError(RuntimeError):
    """归档/校验失败：调用方必须停止，不得继续删除。"""


# ------------------------------------------------------------------ 基础工具


def _connect(path: Path, *, readonly: bool) -> sqlite3.Connection:
    if readonly:
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
    else:
        db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=30000")
    return db


def _db_bytes(db: sqlite3.Connection) -> int:
    page_size = int(db.execute("PRAGMA page_size").fetchone()[0])
    page_count = int(db.execute("PRAGMA page_count").fetchone()[0])
    return page_size * page_count


def _freelist(db: sqlite3.Connection) -> tuple[int, int]:
    pages = int(db.execute("PRAGMA page_count").fetchone()[0])
    free = int(db.execute("PRAGMA freelist_count").fetchone()[0])
    return pages, free


def _integrity(db: sqlite3.Connection) -> str:
    return str(db.execute("PRAGMA integrity_check").fetchone()[0])


def _table_exists(db: sqlite3.Connection, table: str) -> bool:
    return (
        db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
        is not None
    )


def _columns(db: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in db.execute(f'PRAGMA table_info("{table}")')}


def _iso_cutoff(now: float, days: int) -> str:
    return datetime.fromtimestamp(now - days * 86400.0, UTC).isoformat()


def _epoch_cutoff(now: float, days: int) -> float:
    return now - days * 86400.0


def _fsync(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _verify_framed_archive(path: Path) -> int:
    """回读 framed-v2 归档：逐行核对 sha256 / 字符数 / 字节数，返回通过校验的行数。

    任何不一致都抛 ``MaintenanceError``，调用方据此在“删除”之前中止。
    """
    checked = 0
    try:
        with gzip.open(path, "rb") as gz:
            header = gz.readline()
            if not header:
                raise MaintenanceError(f"归档为空 {path}")
            meta = json.loads(header.decode())["meta"]
            if meta.get("format") != "framed-v2":
                raise MaintenanceError(f"归档格式不认识 {path}: {meta}")
            while True:
                line = gz.readline()
                if not line:
                    break
                info = json.loads(line.decode())["meta"]
                remaining = int(info["bytes"])
                sha = hashlib.sha256()
                chars = 0
                # 逐块解码必须用增量解码器：4MB 边界可能正好切在多字节 UTF-8 字符中间，
                # 直接 chunk.decode() 会抛 UnicodeDecodeError → 把正常归档判成损坏而中止维护。
                decoder = codecs.getincrementaldecoder("utf-8")()
                while remaining > 0:
                    chunk = gz.read(min(HASH_CHUNK, remaining))
                    if not chunk:
                        raise MaintenanceError(f"归档被截断 {path}: day={info['day']}")
                    sha.update(chunk)
                    chars += len(decoder.decode(chunk))
                    remaining -= len(chunk)
                chars += len(decoder.decode(b"", True))
                if sha.hexdigest() != info["sha256"] or chars != int(info["chars"]):
                    raise MaintenanceError(f"归档内容校验不符 {path}: day={info['day']}")
                checked += 1
    except (OSError, EOFError, gzip.BadGzipFile, UnicodeDecodeError, KeyError, ValueError) as exc:
        raise MaintenanceError(f"归档回读失败 {path}: {exc}") from exc
    return checked


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(HASH_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def snapshot_database(source: Path, target: Path) -> dict[str, Any]:
    """用 SQLite 在线备份拷一份一致快照，并校验哈希与完整性。"""
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if target.exists():
        target.unlink()
    src = sqlite3.connect(source, timeout=30)
    try:
        dst = sqlite3.connect(target)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    _fsync(target)
    check = sqlite3.connect(target)
    try:
        result = _integrity(check)
    finally:
        check.close()
    if result != "ok":
        raise MaintenanceError(f"快照完整性校验失败 {target}: {result}")
    return {"path": str(target), "bytes": target.stat().st_size, "sha256": _sha256_file(target)}


def _jsonable(value: Any) -> Any:
    if isinstance(value, bytes):
        return {"__bytes_hex__": value.hex()}
    return value


@dataclass
class ArchiveResult:
    path: Path
    rows: int
    sha256: str
    uncompressed_bytes: int
    compressed_bytes: int


def _row_line(row: sqlite3.Row) -> bytes:
    return (
        json.dumps({k: _jsonable(row[k]) for k in row.keys()}, ensure_ascii=False) + "\n"
    ).encode()


def archive_rows(
    db: sqlite3.Connection,
    select_sql: str,
    params: Sequence[Any],
    target: Path,
    *,
    meta: dict[str, Any],
    batch_size: int = 0,
) -> ArchiveResult:
    """把选中的行写成 gzip JSONL（首行 meta，不计入 sha256），回读校验后返回。

    `batch_size>0` 时把 params 分批绑定同一个 select_sql，仍写进同一个 gzip、
    只校验一次 sha。SQLite 的变量上限只有 32,766（SQLITE_MAX_VARIABLE_NUMBER），
    真实副本上一次要归档 99,285 条已结算感知，`id IN (?,?,…)` 会直接抛
    "too many SQL variables"；分批后每批 400 个参数，行序与整批绑定一致
    （调用方传入的 ids 已按 seq 排序，_chunks 保序）。

    `select_sql` 里的 `{marks}` 会按每批参数个数替换成相应数量的 `?`
    （不用 `%` 格式化，避免 SQL 里其它 `%` 被误当占位符）。
    """
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    digest = hashlib.sha256()
    rows = 0
    raw_bytes = 0
    tmp = target.with_suffix(target.suffix + ".part")
    param_batches: Iterable[Sequence[Any]] = [params]
    if batch_size > 0 and len(params) > batch_size:
        param_batches = _chunks(params, batch_size)
    with open(tmp, "wb") as raw_handle:
        with gzip.GzipFile(fileobj=raw_handle, mode="wb", mtime=0) as gz:
            header = json.dumps({"meta": meta}, ensure_ascii=False, sort_keys=True) + "\n"
            gz.write(header.encode())
            for batch in param_batches:
                sql = select_sql.replace("{marks}", _marks(len(batch)))
                for row in db.execute(sql, batch):
                    payload = _row_line(row)
                    gz.write(payload)
                    digest.update(payload)
                    raw_bytes += len(payload)
                    rows += 1
        raw_handle.flush()
        os.fsync(raw_handle.fileno())
    os.replace(tmp, target)
    _fsync(target)
    expected = digest.hexdigest()
    check = hashlib.sha256()
    checked_rows = 0
    checked_bytes = 0
    try:
        with gzip.open(target, "rb") as gz:
            first = True
            for line in gz:
                if first:
                    first = False
                    continue
                check.update(line)
                checked_bytes += len(line)
                checked_rows += 1
    except (OSError, EOFError, gzip.BadGzipFile) as exc:
        # 归档被截断/写坏时这里会炸；必须变成 MaintenanceError，好让调用方
        # 在“删除”之前中止（DB-MAINT-001 负控：坏归档绝不删数据）。
        raise MaintenanceError(f"归档回读失败 {target}: {exc}") from exc
    if check.hexdigest() != expected or checked_rows != rows or checked_bytes != raw_bytes:
        raise MaintenanceError(
            f"归档回读校验失败 {target}: rows {checked_rows}/{rows} "
            f"bytes {checked_bytes}/{raw_bytes} sha {check.hexdigest()[:12]}/{expected[:12]}"
        )
    return ArchiveResult(
        path=target,
        rows=rows,
        sha256=expected,
        uncompressed_bytes=raw_bytes,
        compressed_bytes=target.stat().st_size,
    )


def _rollup(rows: Sequence[Sequence[Any]]) -> dict[str, int]:
    out: dict[str, int] = {}
    for day, count in rows:
        out[str(day)] = out.get(str(day), 0) + int(count)
    return out


def _chunks(values: Sequence[Any], size: int) -> Iterator[Sequence[Any]]:
    for start in range(0, len(values), size):
        yield values[start : start + size]


class transaction:
    """BEGIN IMMEDIATE 事务；mind.db 的 append-only 触发器在事务内临时放开。"""

    def __init__(self, db: sqlite3.Connection, *, drop_guards: Sequence[str] = ()) -> None:
        self.db = db
        self.guards = list(drop_guards)
        self.ddl: dict[str, str] = {}

    def __enter__(self) -> sqlite3.Connection:
        for name in self.guards:
            row = self.db.execute(
                "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (name,)
            ).fetchone()
            if not row or not row[0]:
                raise MaintenanceError(f"找不到守卫触发器 {name}，拒绝在没有守卫时删除")
            self.ddl[name] = str(row[0])
        self.db.execute("BEGIN IMMEDIATE")
        for name in self.guards:
            self.db.execute(f"DROP TRIGGER {name}")
        return self.db

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is not None:
            self.db.execute("ROLLBACK")
            # 回滚同时撤销了 DROP TRIGGER，守卫本就还在；再确认一次。
            for name in self.guards:
                self._ensure_guard(name)
            return False
        self.db.execute("COMMIT")
        for name in self.guards:
            self._ensure_guard(name)
        return False

    def _ensure_guard(self, name: str) -> None:
        present = self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name=?", (name,)
        ).fetchone()
        if not present:
            self.db.execute(self.ddl[name])
            self.db.commit()


# ---------------------------------------------------------------- mind.db 规则


def plan_mind(db: sqlite3.Connection, now: float, policy: Policy) -> list[Action]:
    actions: list[Action] = []
    if not _table_exists(db, "entries"):
        return actions
    where, params = _settled_event_where(_iso_cutoff(now, policy.sense_days))
    row = db.execute(
        "SELECT count(*), coalesce(sum(length(e.payload)+length(e.refs)+length(e.source)+64),0) "
        + where,
        params,
    ).fetchone()
    if row[0]:
        actions.append(
            Action(
                MIND_DB,
                "entries",
                "settled_sense",
                rows=int(row[0]),
                bytes=int(row[1]),
                detail=f"已结算感知 >{policy.sense_days} 天（与其结算凭证成对删除）",
            )
        )
    rounds = db.execute(
        "SELECT count(*), coalesce(sum(length(payload)+length(refs)+length(source)+64),0) "
        f"FROM entries WHERE {ROUND_EVENT_SQL} AND created_at<?",
        (_iso_cutoff(now, policy.round_event_days),),
    ).fetchone()
    if rounds[0]:
        actions.append(
            Action(
                MIND_DB,
                "entries",
                "internal_round",
                rows=int(rounds[0]),
                bytes=int(rounds[1]),
                detail=f"内部轮次事件（不含 Sir 内容）>{policy.round_event_days} 天",
            )
        )
    if _table_exists(db, "curiosity_pending_v1"):
        if row[0] or rounds[0]:
            orphans = db.execute(
                CASCADE_ORPHAN_COUNT_SQL,
                (
                    _iso_cutoff(now, policy.round_event_days),
                    _iso_cutoff(now, policy.sense_days),
                ),
            ).fetchone()
            reason = "（含本轮将删除的感知/轮次事件所指向的）"
        else:
            orphans = db.execute(ORPHAN_COUNT_SQL).fetchone()
            reason = ""
        if orphans[0]:
            actions.append(
                Action(
                    MIND_DB,
                    "curiosity_pending_v1",
                    "curiosity_orphan",
                    rows=int(orphans[0]),
                    bytes=int(orphans[1]),
                    detail=f"待消化问题指向的条目已不存在（JOIN 不到，永远读不到）{reason}",
                )
            )
    return actions


def _assert_not_protected(categories: Sequence[str]) -> None:
    bad = sorted(set(categories) & PROTECTED_CATEGORIES)
    if bad:
        raise MaintenanceError(f"拒绝删除受保护类别: {bad}")


def _assert_compactable(categories: Sequence[str]) -> None:
    bad = sorted(set(categories) - COMPACTABLE_CATEGORIES - {"event"})
    if bad:
        raise MaintenanceError(f"类别未在可压缩白名单内: {bad}")


def apply_mind(
    db: sqlite3.Connection, now: float, policy: Policy, archive_dir: Path
) -> list[Action]:
    done: list[Action] = []
    day = datetime.fromtimestamp(now, UTC).date().isoformat()

    # 1) 已结算感知 + 其结算凭证：成对归档、成对删除。
    #    只删凭证不删事件会让事件重新变“未结算”，所以二者必须同一事务。
    where, params = _settled_event_where(_iso_cutoff(now, policy.sense_days))
    pairs = db.execute(
        "SELECT e.id AS id, e.category AS category, e.seq AS seq " + where + " ORDER BY e.seq",
        params,
    ).fetchall()
    if pairs:
        ids = [str(row["id"]) for row in pairs]
        _assert_not_protected([str(row["category"]) for row in pairs])
        _assert_compactable([str(row["category"]) for row in pairs])
        events_path = archive_dir / day / "mind-settled-sense-events.jsonl.gz"
        receipts_path = archive_dir / day / "mind-settled-sense-receipts.jsonl.gz"
        events_arch = archive_rows(
            db,
            "SELECT * FROM entries WHERE id IN ({marks}) ORDER BY seq",
            ids,
            events_path,
            meta={
                "database": MIND_DB,
                "table": "entries",
                "rule": "settled_sense",
                "cutoff": _iso_cutoff(now, policy.sense_days),
            },
            batch_size=ARCHIVE_ID_BATCH,
        )
        receipts_arch = archive_rows(
            db,
            f"SELECT * FROM entries WHERE category IN {RECEIPT_SQL} "
            "AND json_extract(payload,'$.event_id') IN ({marks}) ORDER BY seq",
            ids,
            receipts_path,
            meta={
                "database": MIND_DB,
                "table": "entries",
                "rule": "settled_receipts",
                "cutoff": _iso_cutoff(now, policy.sense_days),
            },
            batch_size=ARCHIVE_ID_BATCH,
        )
        if events_arch.rows != len(ids):
            raise MaintenanceError(
                f"已结算感知归档 {events_arch.rows} 行，选中 {len(ids)} 行，拒绝删除"
            )
        deleted_events = 0
        deleted_receipts = 0
        with transaction(db, drop_guards=("no_delete",)):
            for id_chunk in _chunks(ids, 400):
                marks = _marks(len(id_chunk))
                deleted_receipts += db.execute(
                    f"DELETE FROM entries WHERE category IN {RECEIPT_SQL} "
                    f"AND json_extract(payload,'$.event_id') IN ({marks})",
                    id_chunk,
                ).rowcount
                deleted_events += db.execute(
                    f"DELETE FROM entries WHERE id IN ({marks})", id_chunk
                ).rowcount
        if deleted_events != len(ids):
            raise MaintenanceError(f"已结算感知删除 {deleted_events} 行，预期 {len(ids)} 行")
        done.append(
            Action(
                MIND_DB,
                "entries",
                "settled_sense",
                rows=deleted_events,
                bytes=events_arch.compressed_bytes + receipts_arch.compressed_bytes,
                detail=f"事件 {deleted_events} + 凭证 {deleted_receipts} 成对归档删除",
                applied=True,
                archive=str(events_path.parent),
            )
        )

    # 2) 内部轮次事件（payload 里只有 round/phase，没有 daemon_event_id）。
    round_sql = f"SELECT * FROM entries WHERE {ROUND_EVENT_SQL} AND created_at<? ORDER BY seq"
    round_params = (_iso_cutoff(now, policy.round_event_days),)
    rounds = db.execute(round_sql, round_params).fetchall()
    if rounds:
        _assert_not_protected([str(row["category"]) for row in rounds])
        _assert_compactable([str(row["category"]) for row in rounds])
        path = archive_dir / day / "mind-internal-rounds.jsonl.gz"
        arch = archive_rows(
            db,
            round_sql,
            round_params,
            path,
            meta={
                "database": MIND_DB,
                "table": "entries",
                "rule": "internal_round",
                "cutoff": _iso_cutoff(now, policy.round_event_days),
            },
        )
        if arch.rows != len(rounds):
            raise MaintenanceError(f"内部轮次归档 {arch.rows} 行，选中 {len(rounds)} 行，拒绝删除")
        ids = [str(row["id"]) for row in rounds]
        deleted = 0
        with transaction(db, drop_guards=("no_delete",)):
            for id_chunk in _chunks(ids, 400):
                deleted += db.execute(
                    f"DELETE FROM entries WHERE id IN ({_marks(len(id_chunk))})", id_chunk
                ).rowcount
        if deleted != len(ids):
            raise MaintenanceError(f"内部轮次删除 {deleted} 行，预期 {len(ids)} 行")
        done.append(
            Action(
                MIND_DB,
                "entries",
                "internal_round",
                rows=deleted,
                bytes=arch.compressed_bytes,
                detail="内部轮次事件归档删除",
                applied=True,
                archive=str(path),
            )
        )

    # 3) 孤儿待消化问题：指向的条目已经不在（curiosity 的 JOIN 永远读不到），
    #    留着只占行数；entries 是 append-only，seq 不会重现，所以删掉不会被"复活"。
    if _table_exists(db, "curiosity_pending_v1"):
        orphans = db.execute(ORPHAN_SELECT_SQL).fetchall()
        if orphans:
            path = archive_dir / day / "mind-curiosity-orphans.jsonl.gz"
            arch = archive_rows(
                db,
                ORPHAN_SELECT_SQL,
                (),
                path,
                meta={
                    "database": MIND_DB,
                    "table": "curiosity_pending_v1",
                    "rule": "curiosity_orphan",
                    "cutoff": "",
                },
            )
            if arch.rows != len(orphans):
                raise MaintenanceError(
                    f"孤儿问题归档 {arch.rows} 行，选中 {len(orphans)} 行，拒绝删除"
                )
            keys = [(str(row["catalog"]), int(row["seq"])) for row in orphans]
            deleted = 0
            with transaction(db):
                for chunk in _chunks(keys, 400):
                    values = ",".join("(?,?)" for _ in chunk)
                    flat: list[Any] = [part for key in chunk for part in key]
                    deleted += db.execute(
                        f"DELETE FROM curiosity_pending_v1 WHERE (catalog,seq) IN (VALUES {values})",
                        flat,
                    ).rowcount
            if deleted != len(orphans):
                raise MaintenanceError(f"孤儿问题删除 {deleted} 行，预期 {len(orphans)} 行")
            done.append(
                Action(
                    MIND_DB,
                    "curiosity_pending_v1",
                    "curiosity_orphan",
                    rows=deleted,
                    bytes=arch.compressed_bytes,
                    detail="孤儿待消化问题归档删除",
                    applied=True,
                    archive=str(path),
                )
            )
    return done


def _marks(count: int) -> str:
    return ",".join("?" for _ in range(count))


# -------------------------------------------------------------- daemon.db 规则


def _timed_rules(now: float, policy: Policy) -> list[tuple[str, str, str, Sequence[Any]]]:
    rules: list[tuple[str, str, str, Sequence[Any]]] = []
    rules.append(("log", "timestamp", "timestamp < ?", (_epoch_cutoff(now, policy.log_days),)))
    rules.append(
        ("budget", "dispatched_at", "dispatched_at < ?", (_epoch_cutoff(now, policy.budget_days),))
    )
    rules.append(
        (
            "cognitive_rounds",
            "timestamp",
            "timestamp < ?",
            (_epoch_cutoff(now, policy.round_days),),
        )
    )
    return rules


def referenced_summary_signatures(mind_path: Path) -> set[str]:
    """mind 里还引用着的 summary 签名（未删的 backlog_summary 感知事件）。

    summary_groups 只在这些事件被合并时才会被读到，事件删了它就再没人读；
    所以只有被引用（或最新若干条）的行才必须留。
    """
    if not mind_path.exists():
        return set()
    db = sqlite3.connect(f"file:{mind_path}?mode=ro", uri=True)
    try:
        rows = db.execute(
            "SELECT DISTINCT json_extract(payload,'$.data.sense_event.payload.group_signature') "
            "FROM entries WHERE payload LIKE '%group_signature%'"
        ).fetchall()
    finally:
        db.close()
    return {str(row[0]) for row in rows if row[0]}


def _install_refs(db: sqlite3.Connection, refs: set[str]) -> None:
    db.execute("CREATE TEMP TABLE IF NOT EXISTS ref_sig(signature TEXT PRIMARY KEY)")
    db.execute("DELETE FROM temp.ref_sig")
    db.executemany("INSERT OR IGNORE INTO temp.ref_sig VALUES(?)", [(s,) for s in refs])
    # 临时表写入会开一个隐式事务，先提交，免得和后面的 BEGIN IMMEDIATE 冲突
    db.commit()


def _bounded_rules(policy: Policy, refs: set[str]) -> list[tuple[str, str, int]]:
    group_where = (
        "rowid NOT IN (SELECT rowid FROM summary_groups ORDER BY rowid DESC LIMIT ?) "
        "AND signature NOT IN (SELECT signature FROM temp.ref_sig)"
        if refs
        else "rowid NOT IN (SELECT rowid FROM summary_groups ORDER BY rowid DESC LIMIT ?)"
    )
    return [
        (
            "inbox",
            "delivered=1 AND rowid NOT IN (SELECT rowid FROM inbox WHERE delivered=1 "
            "ORDER BY rowid DESC LIMIT ?)",
            policy.inbox_keep,
        ),
        (
            "backfill_seen",
            "rowid NOT IN (SELECT rowid FROM backfill_seen ORDER BY rowid DESC LIMIT ?)",
            policy.identity_keep,
        ),
        (
            "once_keys",
            "rowid NOT IN (SELECT rowid FROM once_keys ORDER BY rowid DESC LIMIT ?)",
            policy.identity_keep,
        ),
        ("summary_groups", group_where, policy.summary_group_keep),
    ]


def plan_daemon(
    db: sqlite3.Connection, now: float, policy: Policy, refs: set[str] | None = None
) -> list[Action]:
    refs = refs or set()
    _install_refs(db, refs)
    actions: list[Action] = []
    for table, column, where, params in _timed_rules(now, policy):
        if not _table_exists(db, table) or column not in _columns(db, table):
            continue
        row = db.execute(f"SELECT count(*) FROM {table} WHERE {where}", params).fetchone()
        if row[0]:
            actions.append(
                Action(
                    DAEMON_DB, table, "age", rows=int(row[0]), detail=where.replace("?", "cutoff")
                )
            )
    for table, where, keep in _bounded_rules(policy, refs):
        if not _table_exists(db, table):
            continue
        row = db.execute(f"SELECT count(*) FROM {table} WHERE {where}", (keep,)).fetchone()
        if row[0]:
            extra = ""
            if table == "summary_groups":
                wasted = db.execute(
                    "SELECT coalesce(sum(length(groups_json)),0) FROM summary_groups "
                    "WHERE " + where,
                    (keep,),
                ).fetchone()[0]
                extra = f"，释放 {int(wasted) / 1e6:.1f}MB"
            actions.append(
                Action(
                    DAEMON_DB,
                    table,
                    "retain_newest",
                    rows=int(row[0]),
                    detail=f"只保留最新 {keep} 条{extra}",
                )
            )
    return actions


def apply_daemon(
    db: sqlite3.Connection,
    now: float,
    policy: Policy,
    archive_dir: Path,
    refs: set[str] | None = None,
) -> list[Action]:
    refs = refs or set()
    _install_refs(db, refs)
    done: list[Action] = []
    day = datetime.fromtimestamp(now, UTC).date().isoformat()
    for table, column, where, params in _timed_rules(now, policy):
        if not _table_exists(db, table) or column not in _columns(db, table):
            continue
        total = int(db.execute(f"SELECT count(*) FROM {table} WHERE {where}", params).fetchone()[0])
        if not total:
            continue
        path = archive_dir / day / f"daemon-{table}.jsonl.gz"
        daily = db.execute(
            f"SELECT date({column},'unixepoch','+8 hours') AS day, count(*) FROM {table} "
            f"WHERE {where} GROUP BY 1 ORDER BY 1",
            params,
        ).fetchall()
        arch = archive_rows(
            db,
            f"SELECT * FROM {table} WHERE {where}",
            params,
            path,
            meta={
                "database": DAEMON_DB,
                "table": table,
                "where": where,
                "rollup_cst_daily": _rollup(daily),
            },
        )
        if arch.rows != total:
            raise MaintenanceError(f"{table} 归档 {arch.rows} 行，选中 {total} 行，拒绝删除")
        with transaction(db):
            deleted = db.execute(f"DELETE FROM {table} WHERE {where}", params).rowcount
        if deleted != total:
            raise MaintenanceError(f"{table} 删除 {deleted} 行，预期 {total} 行")
        done.append(
            Action(
                DAEMON_DB,
                table,
                "age",
                rows=deleted,
                bytes=arch.compressed_bytes,
                applied=True,
                archive=str(path),
                detail=f"归档后按 CST 每日汇总删除（{len(daily)} 天）",
            )
        )
    for table, where, keep in _bounded_rules(policy, refs):
        if not _table_exists(db, table):
            continue
        total = int(
            db.execute(f"SELECT count(*) FROM {table} WHERE {where}", (keep,)).fetchone()[0]
        )
        if not total:
            continue
        path = archive_dir / day / f"daemon-{table}.jsonl.gz"
        arch = archive_rows(
            db,
            f"SELECT * FROM {table} WHERE {where}",
            (keep,),
            path,
            meta={"database": DAEMON_DB, "table": table, "keep": keep},
        )
        if arch.rows != total:
            raise MaintenanceError(f"{table} 归档 {arch.rows} 行，选中 {total} 行，拒绝删除")
        with transaction(db):
            deleted = db.execute(f"DELETE FROM {table} WHERE {where}", (keep,)).rowcount
        if deleted != total:
            raise MaintenanceError(f"{table} 删除 {deleted} 行，预期 {total} 行")
        done.append(
            Action(
                DAEMON_DB,
                table,
                "retain_newest",
                rows=deleted,
                bytes=arch.compressed_bytes,
                applied=True,
                archive=str(path),
                detail=f"只保留最新 {keep} 条",
            )
        )
    return done


# ---------------------------------------------------------- reflection.db 规则


def _stream_digest(db: sqlite3.Connection, day: str) -> tuple[str, int]:
    """分块哈希 digest，避免把 200MB 的行一次读进内存。"""
    sha = hashlib.sha256()
    total = 0
    offset = 1
    while True:
        chunk = db.execute(
            "SELECT substr(source_digest,?,?) FROM reflections WHERE day=?",
            (offset, HASH_CHUNK, day),
        ).fetchone()[0]
        if chunk is None:
            break
        text = str(chunk)
        sha.update(text.encode())
        total += len(text)
        if len(text) < HASH_CHUNK:
            break
        offset += HASH_CHUNK
    return sha.hexdigest(), total


def _legacy_rows(db: sqlite3.Connection) -> list[sqlite3.Row]:
    if not _table_exists(db, "reflections"):
        return []
    return db.execute(
        "SELECT day, length(source_digest) AS size FROM reflections "
        "WHERE length(source_digest) > ? ORDER BY day",
        (LEGACY_DIGEST_BYTES,),
    ).fetchall()


def plan_reflection(db: sqlite3.Connection, now: float, policy: Policy) -> list[Action]:
    db.row_factory = sqlite3.Row  # 不依赖调用方先设好
    rows = _legacy_rows(db)
    if not rows:
        return []
    return [
        Action(
            REFLECTION_DB,
            "reflections",
            "legacy_digest",
            rows=len(rows),
            bytes=sum(int(r["size"]) for r in rows),
            detail="旧 source_digest 存了整份原料；改为 sha256 + 有界要点，原文归档",
        )
    ]


def apply_reflection(
    db: sqlite3.Connection, now: float, policy: Policy, archive_dir: Path
) -> list[Action]:
    db.row_factory = sqlite3.Row
    rows = _legacy_rows(db)
    if not rows:
        return []
    day_dir = datetime.fromtimestamp(now, UTC).date().isoformat()
    target = archive_dir / day_dir / "reflection-legacy-digests.jsonl.gz"
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".part")

    def row_sizes(name: str) -> tuple[str, int, int]:
        """分块读一遍：算 sha256 / 字符数 / 字节数，不把 200MB 原料读进内存。"""
        sha = hashlib.sha256()
        chars = 0
        size = 0
        offset = 1
        while True:
            chunk = db.execute(
                "SELECT substr(source_digest,?,?) FROM reflections WHERE day=?",
                (offset, HASH_CHUNK, name),
            ).fetchone()[0]
            if chunk is None:
                return sha.hexdigest(), chars, size
            text = str(chunk)
            payload = text.encode()
            sha.update(payload)
            chars += len(text)
            size += len(payload)
            if len(text) < HASH_CHUNK:
                return sha.hexdigest(), chars, size
            offset += HASH_CHUNK

    def row_chunks(name: str) -> Iterator[bytes]:
        offset = 1
        while True:
            chunk = db.execute(
                "SELECT substr(source_digest,?,?) FROM reflections WHERE day=?",
                (offset, HASH_CHUNK, name),
            ).fetchone()[0]
            if chunk is None:
                return
            text = str(chunk)
            yield text.encode()
            if len(text) < HASH_CHUNK:
                return
            offset += HASH_CHUNK

    # 归档格式（每行可独立恢复，且能被逐行校验）：
    #   第 1 行容器说明 → 之后每行是一条 meta，紧接 meta["bytes"] 个字节的原文
    with open(tmp, "wb") as raw_handle:
        with gzip.GzipFile(fileobj=raw_handle, mode="wb", mtime=0) as gz:
            header = (
                json.dumps(
                    {
                        "meta": {
                            "database": REFLECTION_DB,
                            "table": "reflections",
                            "rule": "legacy_digest",
                            "format": "framed-v2",
                        }
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
                + "\n"
            )
            gz.write(header.encode())
            for row in rows:
                name = str(row["day"])
                sha, chars, size = row_sizes(name)
                record = (
                    json.dumps(
                        {
                            "meta": {
                                "day": name,
                                "sha256": sha,
                                "chars": chars,
                                "bytes": size,
                                "archived_at": datetime.fromtimestamp(now, UTC).isoformat(),
                            }
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    )
                    + "\n"
                )
                gz.write(record.encode())
                for payload in row_chunks(name):
                    gz.write(payload)
        raw_handle.flush()
        os.fsync(raw_handle.fileno())
    os.replace(tmp, target)
    _fsync(target)
    checked = _verify_framed_archive(target)
    if checked != len(rows):
        raise MaintenanceError(
            f"reflection 旧摘要归档回读校验失败（{checked}/{len(rows)} 行），拒绝改写"
        )
    replaced = 0
    with transaction(db):
        for row in rows:
            name = str(row["day"])
            sha, chars = _stream_digest(db, name)
            bounded = json.dumps(
                {
                    "sha256": sha,
                    "chars": chars,
                    "event_ids": [],
                    "legacy": True,
                    "archive": str(target.name),
                },
                ensure_ascii=False,
                sort_keys=True,
            )
            if len(bounded.encode()) >= LEGACY_DIGEST_BYTES:
                raise MaintenanceError("压缩后的摘要仍超限，拒绝写入")
            db.execute("UPDATE reflections SET source_digest=? WHERE day=?", (bounded, name))
            replaced += 1
    return [
        Action(
            REFLECTION_DB,
            "reflections",
            "legacy_digest",
            rows=replaced,
            bytes=target.stat().st_size,
            applied=True,
            archive=str(target),
            detail="原文已归档为 gzip；库里只留 sha256 + 原字符数",
        )
    ]


# -------------------------------------------------------------------- 顶层


def ensure_indexes(db: sqlite3.Connection) -> list[str]:
    """补齐思考前查询需要的索引；返回新建的索引名。"""
    created: list[str] = []
    if not _table_exists(db, "entries"):
        return created
    for sql, name in (
        (SENSE_INDEX_SQL, "entries_sense_seq_v1"),
        (SENSE_ROW_INDEX_SQL, "entries_sense_row_v1"),
        (RECEIPT_INDEX_SQL, "entries_receipt_event_v1"),
    ):
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", (name,)
        ).fetchone()
        db.execute(sql)
        if not exists:
            created.append(name)
    db.commit()
    return created


def _lock(root: Path) -> int:
    fd = os.open(root / "maintenance.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise MaintenanceError("另一个维护进程正持有 maintenance.lock") from None
    return fd


def run(
    root: Path,
    *,
    apply: bool = False,
    archive_root: Path | None = None,
    snapshot_root: Path | None = None,
    now: float | None = None,
    policy: Policy | None = None,
) -> dict[str, Any]:
    policy = policy or Policy()
    now = time.time() if now is None else float(now)
    stamp = datetime.fromtimestamp(now, UTC).strftime("%Y%m%dT%H%M%SZ")
    archive_root = archive_root or (root.parent / "archive")
    snapshot_root = snapshot_root or (archive_root / "snapshots")
    report: dict[str, Any] = {
        "root": str(root),
        "mode": "apply" if apply else "dry-run",
        "now": datetime.fromtimestamp(now, UTC).isoformat(),
        "archive_root": str(archive_root),
        "snapshot_root": str(snapshot_root),
        "databases": [],
        "snapshots": [],
        "errors": [],
    }
    planners = {MIND_DB: plan_mind, DAEMON_DB: plan_daemon, REFLECTION_DB: plan_reflection}
    # summary_groups 的可删集合取决于 mind 里是否还引用它的签名：先取引用集
    refs = referenced_summary_signatures(root / MIND_DB)
    for name in DATABASES:
        path = root / name
        entry = DatabaseReport(name=name, path=str(path), exists=path.exists())
        report["databases"].append(entry)
        if not entry.exists:
            continue
        probe = _connect(path, readonly=True)
        try:
            entry.bytes_before = _db_bytes(probe)
            entry.pages, entry.freelist = _freelist(probe)
            entry.freelist_ratio = entry.freelist / entry.pages if entry.pages else 0.0
            entry.freelist_ratio_before = entry.freelist_ratio
            entry.integrity = _integrity(probe)
            planner = planners.get(name)
            if planner is not None:
                entry.actions = (
                    planner(probe, now, policy, refs)
                    if name == DAEMON_DB
                    else planner(probe, now, policy)
                )
        finally:
            probe.close()
        if not apply:
            continue
        snapshot = snapshot_database(path, snapshot_root / stamp / name)
        entry.snapshot = snapshot["path"]
        report["snapshots"].append({"database": name, **snapshot})
        db = _connect(path, readonly=False)
        try:
            if name == MIND_DB:
                ensure_indexes(db)
                entry.actions = apply_mind(db, now, policy, archive_root) or entry.actions
            elif name == DAEMON_DB:
                entry.actions = apply_daemon(db, now, policy, archive_root, refs) or entry.actions
            elif name == REFLECTION_DB:
                entry.actions = apply_reflection(db, now, policy, archive_root) or entry.actions
            pages, free = _freelist(db)
            entry.freelist_ratio = free / pages if pages else 0.0
            if entry.freelist_ratio > VACUUM_FREELIST_RATIO:
                try:
                    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    db.execute("VACUUM")
                    entry.vacuum = "done"
                except sqlite3.OperationalError as exc:
                    entry.vacuum = f"failed: {exc}"
                    entry.errors.append(f"vacuum failed: {exc}")
            entry.pages, entry.freelist = _freelist(db)
            entry.freelist_ratio = entry.freelist / entry.pages if entry.pages else 0.0
            entry.integrity = _integrity(db)
            entry.bytes_after = _db_bytes(db)
        finally:
            db.close()
    report["databases"] = [entry.as_dict() for entry in report["databases"]]
    return report


def _summary(report: dict[str, Any]) -> str:
    lines = [f"模式: {report['mode']}  根目录: {report['root']}"]
    total_before = total_after = 0
    for entry in report["databases"]:
        if not entry["exists"]:
            lines.append(f"  {entry['name']}: 不存在，跳过")
            continue
        before = entry["bytes_before"] / 1e6
        after = (entry["bytes_after"] or entry["bytes_before"]) / 1e6
        total_before += before
        total_after += after
        lines.append(
            f"  {entry['name']}: {before:.1f}MB -> {after:.1f}MB "
            f"(空闲页 {entry['freelist']}/{entry['pages']}={entry['freelist_ratio']:.0%}, "
            f"integrity={entry['integrity']}, vacuum={entry['vacuum']})"
        )
        for action in entry["actions"]:
            lines.append(
                f"     - {action['rule']}/{action['table']}: {action['rows']} 行 "
                f"{action['bytes'] / 1e6:.1f}MB {action['detail']}"
            )
        for error in entry["errors"]:
            lines.append(f"     ! {error}")
    lines.append(f"  合计: {total_before:.1f}MB -> {total_after:.1f}MB")
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="loop-data SQLite 维护（默认干跑）")
    parser.add_argument("--root", type=Path, default=Path(_site_path("/var/lib/jarvis/loop-data")))
    parser.add_argument("--apply", action="store_true", help="真正执行（默认只打印计划）")
    parser.add_argument("--archive-root", type=Path, default=None)
    parser.add_argument("--snapshot-root", type=Path, default=None)
    parser.add_argument("--json", action="store_true", help="输出 JSON 报告")
    parser.add_argument("--sense-days", type=int, default=Policy.sense_days)
    parser.add_argument("--round-event-days", type=int, default=Policy.round_event_days)
    parser.add_argument("--log-days", type=int, default=Policy.log_days)
    parser.add_argument("--budget-days", type=int, default=Policy.budget_days)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    policy = Policy(
        sense_days=args.sense_days,
        round_event_days=args.round_event_days,
        log_days=args.log_days,
        budget_days=args.budget_days,
    )
    lock_fd = None
    try:
        if args.apply:
            lock_fd = _lock(args.root)
        report = run(
            args.root,
            apply=args.apply,
            archive_root=args.archive_root,
            snapshot_root=args.snapshot_root,
            policy=policy,
        )
    except MaintenanceError as exc:
        print(f"维护中止: {exc}", file=sys.stderr)
        return 2
    finally:
        if lock_fd is not None:
            os.close(lock_fd)
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else _summary(report))
    bad = [entry["name"] for entry in report["databases"] if entry["integrity"] not in ("", "ok")]
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
