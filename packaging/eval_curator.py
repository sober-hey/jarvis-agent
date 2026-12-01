"""评测集自动策展器（eval_curator）：从日积月累的真实对话自动抽取、用轻量模型
标注/反思/扩充「消息归属」评测集，达到充分标准后自动停止。

边界（硬约束）
------------
* 开关 ``JARVIS_EVAL_CURATOR_MODE`` = off/shadow/on，默认 on（直接上线，不再停在影子）。off 档
  **零行为**：不读库、不调模型、不建目录、不改任何文件。
* 只在离线路线上跑（每小时/每日由 supervisor 触发），**绝不**在对话/邮件/语音热路径里调用。
* 不给 Sir 发消息、不开待确认卡、只做「告知」（日报一行）。
* 只读生产库的**临时副本**（调用方先用 ``cp`` 拷到临时目录再以 ``mode=ro`` 打开），
  绝不打开生产库写。脱敏规则与 ``scripts/build_eval_set.py`` 一致。
* 只通过既有的 :mod:`light_judge` / :mod:`ceo_judge` 判定出口调模型，不新造模型客户端，
  不改任何岗位模型配置/roster/toml。

运行期产物全部落在 ``<data_root>`` 之下（用参数/环境变量指定，默认见 ``params``）：
``evaluation/timeline-session/``（评测集版本）、``state/eval_curator/``（游标/校准/反思/状态）。
仓库里的种子文件只在**首次运行**时被复制过去初始化，仓库内原文件永不改写。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import time
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable, Mapping

# 判定出口按真实 import 登记（integration_registry.reads_from 依赖这几条 import）。
import ceo_judge
import light_judge
import mode_flags

MODULE = "eval_curator"
VERSION = "1.1"

MODE_FLAG = "JARVIS_EVAL_CURATOR_MODE"

#: 轻量判定钉住 77api deepseek-v4.1-flash「不思考」档（主脑实测归属准确率 95–96%，
#: p50≈2.3s）。该中转忽略 system 指令，故指令必须并入单条 user 消息并写明「只判断，不要回答它」；
#: 该 model 通过 light_judge.judge 的 ``route`` 参数钉住（另一工作流负责加这个参数）。
LIGHT_ROUTE = "pinned_ds_flash"
#: 并入单条 user 消息的指令尾部（配合中转忽略 system 的行为）。
_LIGHT_TAIL = "\n只判断，不要回答它。只输出 JSON。"

#: light_judge / ceo_judge 的统一输出 schema（形状 + 类型校验在 light_judge._check 里做）。
SCHEMA: dict[str, type] = {
    "belongs_to": str,
    "is_new": bool,
    "is_direction_change": bool,
    "has_decision": bool,
    "has_commitment": bool,
    "has_risk": bool,
    "ambiguous": bool,
    "confidence": float,
    "reason": str,
}

#: 双标一致 / 与人工一致率判定里参与比较的字段（reason/confidence 不参与）。
_DECISION_FIELDS: tuple[str, ...] = (
    "belongs_to",
    "is_new",
    "is_direction_change",
    "has_decision",
    "has_commitment",
    "has_risk",
    "ambiguous",
)

# ---------------------------------------------------------------- 默认参数（全部可环境覆盖）

DEFAULTS: dict[str, Any] = {
    "target_size": 300,          # 去重后总条数目标（EVAL_ROUTE_SIZE 建议 300）
    "min_labels": 8,             # 不同事项标签下限
    "min_is_new": 30,            # is_new 正例下限
    "min_direction_change": 20,  # is_direction_change 正例下限
    "min_ambiguous": 20,
    "min_decision": 20,
    "min_commitment": 20,
    "min_risk": 20,
    "min_channel": 10,           # 每个出现过的渠道下限
    "cluster_max": 3,            # 同一近重复簇最多收 3 条
    "accept_conf": 0.8,          # 双标一致且最低 confidence 门槛（EVAL_ACCEPT_CONF）
    "ceo_cap": 10,               # 每次运行 CEO 调用上限（EVAL_CEO_CAP）
    "light_cap": 200,            # 每次运行轻量模型调用上限（EVAL_LIGHT_CAP）
    "min_agree": 0.85,           # 校准一致率门槛（EVAL_MODEL_MIN_AGREE）
    "calib_size": 30,            # 校准固定子集大小
    "reflect_every": 50,         # 每累计 N 条新接受做一次反思
    "run_budget_s": 600.0,       # 单次运行总时长上限（秒）
    "context_span": 3,           # 前后各取几条上下文消息
    "similarity": 0.9,           # 近重复编辑距离相似度阈值
}

#: 环境变量名 -> DEFAULTS 键（整型/浮点按 DEFAULTS 的类型解析）。
_ENV_INT = {
    "EVAL_ROUTE_SIZE": "target_size",
    "EVAL_MIN_LABELS": "min_labels",
    "EVAL_MIN_IS_NEW": "min_is_new",
    "EVAL_MIN_DIRECTION_CHANGE": "min_direction_change",
    "EVAL_MIN_AMBIGUOUS": "min_ambiguous",
    "EVAL_MIN_DECISION": "min_decision",
    "EVAL_MIN_COMMITMENT": "min_commitment",
    "EVAL_MIN_RISK": "min_risk",
    "EVAL_MIN_CHANNEL": "min_channel",
    "EVAL_CLUSTER_MAX": "cluster_max",
    "EVAL_CEO_CAP": "ceo_cap",
    "EVAL_LIGHT_CAP": "light_cap",
    "EVAL_CALIB_SIZE": "calib_size",
    "EVAL_REFLECT_EVERY": "reflect_every",
    "EVAL_CONTEXT_SPAN": "context_span",
}
_ENV_FLOAT = {
    "EVAL_ACCEPT_CONF": "accept_conf",
    "EVAL_MODEL_MIN_AGREE": "min_agree",
    "EVAL_RUN_BUDGET_S": "run_budget_s",
    "EVAL_SIMILARITY": "similarity",
}

#: 路径类环境变量覆盖。
_ENV_EVAL_DIR = "EVAL_CURATOR_EVAL_DIR"
_ENV_STATE_DIR = "EVAL_CURATOR_STATE_DIR"
_ENV_SEED_DIR = "EVAL_CURATOR_SEED_DIR"
_ENV_DB = "EVAL_CURATOR_DB"

REDACTED = "<redacted>"

# ---------------------------------------------------------------- 脱敏（与 build_eval_set 一致）

_PHONE = re.compile(r"1[3-9]\d{9}")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z][A-Za-z0-9.-]*\.[A-Za-z]{2,}")
_KEYISH = re.compile(r"\b(sk|pk|rk)-[A-Za-z0-9]{8,}\b|\b[0-9a-f]{32,}\b", re.IGNORECASE)


def redact(text: str) -> str:
    """手机号/邮箱/密钥形态串一律脱敏；与 ``scripts/build_eval_set.py`` 逐字一致。"""
    text = _PHONE.sub(REDACTED, text or "")
    text = _EMAIL.sub(REDACTED, text)
    return _KEYISH.sub(REDACTED, text)


def content_hash(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- 参数与路径


def params(environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    """汇总默认参数 + 环境变量覆盖，返回一份纯 dict（不读模块全局，方便测试注入）。"""
    env = environ if environ is not None else os.environ
    out = dict(DEFAULTS)
    for env_name, key in _ENV_INT.items():
        raw = env.get(env_name)
        if raw is not None and str(raw).strip():
            try:
                out[key] = int(float(raw))
            except (TypeError, ValueError):
                pass
    for env_name, key in _ENV_FLOAT.items():
        raw = env.get(env_name)
        if raw is not None and str(raw).strip():
            try:
                out[key] = float(raw)
            except (TypeError, ValueError):
                pass
    return out


def mode_of(environ: Mapping[str, str] | None = None) -> str:
    """读取三档开关；未登记会抛 KeyError（mode_flags 的既定语义）。"""
    return mode_flags.mode(MODE_FLAG, environ)


def _data_root(root: str | os.PathLike[str] | None) -> Path:
    if root is not None:
        return Path(root)
    env = os.environ.get("JARVIS_DATA_ROOT")
    if not env:
        raise RuntimeError("eval_curator 需要数据根：传 root 或设 JARVIS_DATA_ROOT")
    return Path(env)


def eval_dir(root: Path, environ: Mapping[str, str] | None = None) -> Path:
    env = environ if environ is not None else os.environ
    override = env.get(_ENV_EVAL_DIR)
    return Path(override) if override else Path(root) / "evaluation" / "timeline-session"


def state_dir(root: Path, environ: Mapping[str, str] | None = None) -> Path:
    env = environ if environ is not None else os.environ
    override = env.get(_ENV_STATE_DIR)
    return Path(override) if override else Path(root) / "state" / "eval_curator"


def seed_dir(environ: Mapping[str, str] | None = None) -> Path:
    env = environ if environ is not None else os.environ
    override = env.get(_ENV_SEED_DIR)
    if override:
        return Path(override)
    # 仓库种子：packaging/../evaluation/timeline-session
    return Path(__file__).resolve().parent.parent / "evaluation" / "timeline-session"


def state_db_path(root: Path, environ: Mapping[str, str] | None = None) -> Path:
    env = environ if environ is not None else os.environ
    override = env.get(_ENV_DB)
    return Path(override) if override else Path(root) / "engine-home" / "state.db"


# ---------------------------------------------------------------- 读写小工具（tmp + os.replace）


def _atomic_write_text(path: Path, text: str, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{int(time.monotonic() * 1e6)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                 mode)
    try:
        os.fchmod(fd, mode)
        data = text.encode("utf-8")
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("write made no progress")
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def _write_jsonl(path: Path, rows: list[dict[str, Any]], *, mode: int = 0o600) -> None:
    body = "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in rows)
    _atomic_write_text(path, body, mode=mode)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---------------------------------------------------------------- 时间线读取 / 抽取 / 聚类


def load_timeline(db_path: Path, *, limit: int = 20000) -> list[dict[str, Any]]:
    """只读打开 state.db，读出所有消息（升序）。调用方须传入**临时副本**路径。"""
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    db.row_factory = sqlite3.Row
    try:
        rows = db.execute(
            "SELECT id, timestamp, role, content, display_metadata FROM messages "
            "ORDER BY timestamp, id LIMIT ?",
            (limit,),
        ).fetchall()
    finally:
        db.close()
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            meta = json.loads(row["display_metadata"] or "{}")
        except (json.JSONDecodeError, TypeError):
            meta = {}
        out.append(
            {
                "msg_id": f"m{row['id']}",
                "id": row["id"],
                "timestamp": float(row["timestamp"]),
                "role": row["role"],
                "content": row["content"] or "",
                "source_channel": (meta.get("source_channel") or "web"),
            }
        )
    return out


# ---------------------------------------------------------------- 多来源（真实全量对话）抽象
#
# Sir 的真实原话分散在多个入口（网页/语音/邮件/手表/手机）。它们最终都经 chat_entry 汇入
# 「时间线」——各引擎 home 的 state.db messages 表，用 display_metadata.source_channel 标注来源
# 渠道；此外 session.db 的 session_refs(timeline_msg) 记录归属引用、mind.db 的 entries 记录引擎
# 内部事件。本抽象把各渠道的 Sir 原话合并、跨来源按脱敏内容去重、保留 source_channel，并返回
# 各来源条数，供抽取/聚类与只读演练使用。

_CHANNELS = {"web", "voice", "email", "imessage", "watch", "phone"}


def _canonical_channel(raw: Any, default: str = "web") -> str:
    ch = str(raw or "").strip().lower()
    return ch if ch in _CHANNELS else default


def _read_messages_db(db_path: Path, source_name: str) -> list[dict[str, Any]]:
    """从单个引擎 state.db 的 messages 表读 role='user' 的 Sir 原话（只读副本）。"""
    db_path = Path(db_path)
    if not db_path.is_file():
        return []
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    con.row_factory = sqlite3.Row
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(messages)")}
        if "content" not in cols:
            return []
        ts_expr = "timestamp" if "timestamp" in cols else "NULL"
        meta_expr = "display_metadata" if "display_metadata" in cols else "NULL"
        id_expr = "id" if "id" in cols else "rowid"
        order = ts_expr if ts_expr != "NULL" else "rowid"
        rows = con.execute(
            f"SELECT {id_expr} AS rid, {ts_expr} AS ts, content, {meta_expr} AS meta "
            f"FROM messages WHERE role='user' ORDER BY {order}"
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        con.close()
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            meta = json.loads(row["meta"] or "{}") if row["meta"] is not None else {}
        except (json.JSONDecodeError, TypeError):
            meta = {}
        out.append({
            "msg_id": f"{source_name}:m{row['rid']}",
            "timestamp": float(row["ts"]) if row["ts"] is not None else 0.0,
            "source_channel": _canonical_channel(meta.get("source_channel")),
            "content": row["content"] or "",
            "source": source_name,
        })
    return out


def _read_session_timeline_refs(session_db: Path | None) -> int:
    """读取 session.db 中 timeline_msg 归属引用数（引用本身不带原话，仅用于核对覆盖）。"""
    if session_db is None:
        return 0
    session_db = Path(session_db)
    if not session_db.is_file():
        return 0
    try:
        con = sqlite3.connect(f"file:{session_db}?mode=ro", uri=True, timeout=5.0)
        try:
            return int(con.execute(
                "SELECT COUNT(*) FROM session_refs WHERE ref_kind='timeline_msg'").fetchone()[0])
        finally:
            con.close()
    except sqlite3.OperationalError:
        return 0


def _iso_to_ts(value: Any) -> float:
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    try:
        from datetime import datetime

        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return 0.0


def _read_mind_entries(mind_db: Path | None) -> list[dict[str, Any]]:
    """从 mind.db entries 抽取 Sir 原话。

    entries 绝大多数是引擎内部记录（thought/event/model_call 等），只有极少数渠道落账条目会带
    Sir 原话。此处只取 source 属于渠道集合、或 payload 显式带 sir/user 文本的条目，避免把内部
    独白当对话。当前数据下通常贡献 0 条，但保留该通道以便未来接入。
    """
    if mind_db is None:
        return []
    mind_db = Path(mind_db)
    if not mind_db.is_file():
        return []
    try:
        con = sqlite3.connect(f"file:{mind_db}?mode=ro", uri=True, timeout=5.0)
        con.row_factory = sqlite3.Row
        try:
            rows = con.execute(
                "SELECT id, source, created_at, payload FROM entries "
                "WHERE source IN ('web','voice','email','imessage','watch','phone','sir') "
                "ORDER BY created_at"
            ).fetchall()
        finally:
            con.close()
    except sqlite3.OperationalError:
        return []
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            payload = json.loads(row["payload"] or "{}")
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(payload, dict):
            continue
        text = payload.get("sir_text") or payload.get("user_text") or payload.get("message") or ""
        if not isinstance(text, str) or not text.strip():
            continue
        out.append({
            "msg_id": f"mind:{row['id']}",
            "timestamp": _iso_to_ts(row["created_at"]),
            "source_channel": _canonical_channel(row["source"]),
            "content": text,
            "source": "mind_entries",
        })
    return out


@dataclass
class SourceBundle:
    """各入口 Sir 原话合并去重后的结果与各来源/渠道统计。"""
    messages: list[dict[str, Any]]       # 合并去重后、按时间升序的 Sir 原话
    per_source: dict[str, int]           # 各来源原始条数（去重前）
    per_channel: dict[str, int]          # 合并去重后各渠道条数
    raw_total: int
    duplicates_removed: int
    session_refs: int
    mind_entries: int


def _discover_message_stores(base: Path | None, db_path: Path | None) -> list[tuple[str, Path]]:
    if db_path is not None:
        return [("engine_timeline", Path(db_path))]
    if base is None:
        return []
    base = Path(base)
    stores: list[tuple[str, Path]] = []
    seen: set[Path] = set()

    def add(name: str, p: Path) -> None:
        try:
            rp = p.resolve()
        except OSError:
            return
        if rp in seen or not p.is_file():
            return
        seen.add(rp)
        stores.append((name, p))

    add("engine-home", base / "engine-home" / "state.db")
    for p in sorted(base.glob("*/state.db")):
        if p.parent.name == "inner-home":
            continue
        add(p.parent.name, p)
    return stores


def collect_sir_messages(
    base: Path | str | None = None,
    *,
    db_path: Path | None = None,
    session_db: Path | None = None,
    mind_db: Path | None = None,
) -> SourceBundle:
    """合并各入口的 Sir 原话：多引擎时间线 home + session.db 引用 + mind.db 渠道条目。

    跨来源按「脱敏后内容哈希」去重（保留首次出现），保留 source_channel；返回各来源条数。
    """
    basep = Path(base) if base is not None else None
    stores = _discover_message_stores(basep, db_path)
    collected: list[dict[str, Any]] = []
    per_source: dict[str, int] = {}
    for name, path in stores:
        rows = _read_messages_db(path, name)
        per_source[name] = len(rows)
        collected.extend(rows)

    if session_db is not None:
        sdb: Path | None = Path(session_db)
    elif basep is not None:
        sdb = basep / "state" / "session" / "session.db"
    else:
        sdb = None
    if mind_db is not None:
        mdb: Path | None = Path(mind_db)
    elif basep is not None:
        mdb = basep / "mind.db"
    else:
        mdb = None
    session_refs = _read_session_timeline_refs(sdb)
    mind_rows = _read_mind_entries(mdb)
    per_source["mind_entries"] = len(mind_rows)
    collected.extend(mind_rows)

    raw_total = len(collected)
    merged: list[dict[str, Any]] = []
    seen_hashes: set[str] = set()
    for row in collected:
        if not str(row["content"]).strip():
            continue
        chash = content_hash(redact(row["content"]))
        if chash in seen_hashes:
            continue
        seen_hashes.add(chash)
        merged.append(row)
    merged.sort(key=lambda r: (r["timestamp"], r["msg_id"]))
    per_channel: dict[str, int] = {}
    for row in merged:
        per_channel[row["source_channel"]] = per_channel.get(row["source_channel"], 0) + 1
    return SourceBundle(
        messages=merged,
        per_source=per_source,
        per_channel=per_channel,
        raw_total=raw_total,
        duplicates_removed=raw_total - len(merged),
        session_refs=session_refs,
        mind_entries=len(mind_rows),
    )


def bundle_to_timeline(bundle: SourceBundle) -> list[dict[str, Any]]:
    """把合并后的 Sir 原话转成 ``extract_candidates`` 用的时间线行（全 role='user'）。"""
    return [
        {
            "msg_id": m["msg_id"],
            "timestamp": m["timestamp"],
            "role": "user",
            "content": m["content"],
            "source_channel": m["source_channel"],
        }
        for m in bundle.messages
    ]


def _context_of(timeline: list[dict[str, Any]], index: int, span: int) -> tuple[list[str], list[str]]:
    """取该消息前后各 ``span`` 条上下文的脱敏摘要（截断到 60 字）。"""
    def short(row: dict[str, Any]) -> str:
        text = redact(row["content"]).strip().replace("\n", " ")
        return f"{row['role']}:{text[:60]}"

    lo = max(0, index - span)
    hi = min(len(timeline), index + span + 1)
    before = [short(timeline[i]) for i in range(lo, index)]
    after = [short(timeline[i]) for i in range(index + 1, hi)]
    return before, after


def extract_candidates(
    timeline: list[dict[str, Any]],
    *,
    cursor_ts: float,
    cursor_id: str | None,
    known_hashes: set[str],
) -> list[dict[str, Any]]:
    """增量抽取：取游标之后的 Sir（role='user'）消息，脱敏 + 按 content_hash 去重。"""
    seen = set(known_hashes)
    out: list[dict[str, Any]] = []
    for i, row in enumerate(timeline):
        if row["role"] != "user":
            continue
        if row["timestamp"] < cursor_ts:
            continue
        if cursor_id is not None and row["msg_id"] == cursor_id:
            continue
        text = redact(row["content"])
        if not text.strip():
            continue
        chash = content_hash(text)
        if chash in seen:
            continue
        seen.add(chash)
        before, after = _context_of(timeline, i, span=3)
        out.append(
            {
                "msg_id": row["msg_id"],
                "timestamp": row["timestamp"],
                "source_channel": row["source_channel"],
                "content_hash": chash,
                "content": text,
                "context_before": before,
                "context_after": after,
            }
        )
    return out


def _normalize(text: str) -> str:
    t = text.lower()
    t = re.sub(r"\s+", "", t)
    t = re.sub(r"[^\w\u4e00-\u9fff]", "", t)
    return t


def assign_clusters(candidates: list[dict[str, Any]], *, similarity: float = 0.9) -> dict[str, str]:
    """近重复聚类：规范化空白/标点后相同，或前缀/编辑距离高度相似 → 同一簇。

    返回 ``{msg_id: cluster_id}``。簇 id 形如 ``c0``、``c1``…（按首次出现顺序）。
    """
    clusters: list[dict[str, Any]] = []  # {cid, norm, full}
    assignment: dict[str, str] = {}
    for cand in candidates:
        norm = _normalize(cand["content"])
        full = cand["content"].strip()
        joined = None
        for cluster in clusters:
            if norm == cluster["norm"]:
                joined = cluster["cid"]
                break
            if not norm or not cluster["norm"]:
                continue
            # 前缀高度相似
            shorter, longer = sorted((norm, cluster["norm"]), key=len)
            if len(shorter) >= 6 and longer.startswith(shorter):
                joined = cluster["cid"]
                break
            # 编辑距离高度相似
            ratio = SequenceMatcher(None, norm, cluster["norm"]).ratio()
            if ratio >= similarity:
                joined = cluster["cid"]
                break
        if joined is None:
            cid = f"c{len(clusters)}"
            clusters.append({"cid": cid, "norm": norm, "full": full})
            joined = cid
        assignment[cand["msg_id"]] = joined
    return assignment


# ---------------------------------------------------------------- 判定（双标 + CEO 裁决）


def _all_labels(rows: list[dict[str, Any]]) -> dict[str, str]:
    """当前全部事项标签 -> 一句话描述（缺描述时用标签名占位）。"""
    out: dict[str, str] = {}
    for row in rows:
        label = str(row.get("belongs_to") or "").strip()
        if label and label not in out:
            out[label] = str(row.get("label_description") or label)
    return out


def _base_payload(cand: Mapping[str, Any], labels: Mapping[str, str], *, order: str) -> dict[str, Any]:
    context = {
        "前文": list(cand.get("context_before") or []),
        "后文": list(cand.get("context_after") or []),
    }
    payload: dict[str, Any] = {
        "message": cand["content"],
        "message_id": cand["msg_id"],
        "channel": cand.get("source_channel"),
        "existing_labels": {k: v for k, v in labels.items()},
    }
    if order == "context_first":
        payload = {"context": context, **payload}
    else:  # message_first
        payload = {**payload, "context": context}
    return payload


_PROMPT_A = (
    "你是 JARVIS 的评测标注器。判断给定 Sir 消息属于哪个事项（belongs_to，可复用已有标签或给新标签名），"
    "以及是否新事项(is_new)、是否方向变化(is_direction_change)、是否含决策/承诺/风险(has_decision/"
    "has_commitment/has_risk)、是否含糊(ambiguous)，并给出 confidence(0~1) 与 reason。"
    "只输出 JSON。"
)
_PROMPT_B = (
    "任务：给一条用户消息打结构化标签。先看上下文，再定位这条消息本身。字段："
    "belongs_to(事项标签)、is_new、is_direction_change、has_decision、has_commitment、has_risk、"
    "ambiguous、confidence、reason。已有标签优先复用；确实不同才起新标签。仅返回 JSON 对象。"
)

#: 校准专用 prompt：强制模型只能从「候选标签清单」里选一个 id，或输出 NEW。
#: 该清单随每条请求放进 user 消息（candidate_labels 字段），是模型唯一可选的归属集合；
#: 输出清单外的任何自由文本都判无效（解析层还会重试一次，仍无效记 ok=null 不计分）。
_PROMPT_CALIB = (
    "你是 JARVIS 的评测标注器。判断给定 Sir 消息归属于哪个已有事项标签、或是否开启新事项。"
    "硬约束：belongs_to 只能从 candidate_labels 里的某个 id 中选一个，或输出大写 NEW（表示新事项）；"
    "不得自创、翻译或改写标签名，输出清单外的字符串一律无效。"
    "is_new 表示这条消息是否开启一个新事项：输出 NEW 时 is_new=true；选中已有 id 时 is_new=false。"
    "另给出 is_direction_change、has_decision、has_commitment、has_risk、ambiguous（true/false）、"
    "confidence(0~1)、reason。context_before 只含该消息之前的历史，绝不参考其后的内容。"
    "只输出 JSON。"
)


def _with_instruction(prompt: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    """把 system 指令并入单条 user 消息（77api flash 中转忽略 system）。

    仍然把 prompt 作为 ``system_prompt`` 传参（便于测试替身区分两种标法），但真正生效的是塞进
    payload 的 ``instruction`` 字段——它随 user 消息一起发送，并含「只判断，不要回答它」。
    """
    out = dict(payload)
    out["instruction"] = f"{prompt.rstrip()}{_LIGHT_TAIL}"
    return out


def _call_light(root: Path, prompt: str, payload: Mapping[str, Any],
                light: Callable[..., Any] | None) -> dict[str, Any] | None:
    """调轻量判定：钉住 ``route=LIGHT_ROUTE``；若 judge 尚未支持 route（TypeError）则退一次不带 route。"""
    body = _with_instruction(prompt, payload)
    if light is not None:
        try:
            return light("eval_curator_label", prompt, body, schema_keys=SCHEMA, route=LIGHT_ROUTE)
        except TypeError:
            return light("eval_curator_label", prompt, body, schema_keys=SCHEMA)
    try:
        return light_judge.judge("eval_curator_label", prompt, body, schema_keys=SCHEMA,
                                 root=root, route=LIGHT_ROUTE)
    except TypeError:
        return light_judge.judge("eval_curator_label", prompt, body, schema_keys=SCHEMA, root=root)


def _call_ceo(root: Path, prompt: str, payload: Mapping[str, Any],
              ceo: Callable[..., Any] | None) -> dict[str, Any] | None:
    if ceo is not None:
        return ceo("eval_curator_adjudicate", prompt, payload, schema_keys=SCHEMA)
    return ceo_judge.judge("eval_curator_adjudicate", prompt, payload, schema_keys=SCHEMA, root=root)


def _agree(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    return all(a.get(k) == b.get(k) for k in _DECISION_FIELDS)


# ---------------------------------------------------------------- 校准闸门


def calibration_subset(seed_rows: list[dict[str, Any]], size: int) -> list[dict[str, Any]]:
    """按 content_hash 固定挑出校准子集（确定性：排序后取前 size 条）。"""
    ordered = sorted(seed_rows, key=lambda r: str(r.get("content_hash") or ""))
    return ordered[:size]


def _representative_examples(seed_rows: list[dict[str, Any]], label: str, *,
                             limit: int = 3, max_chars: int = 80) -> list[str]:
    """该标签下近几条代表句（脱敏、截断）。"""
    out: list[str] = []
    for r in seed_rows:
        if str(r.get("belongs_to") or "").strip() != label:
            continue
        text = redact(str(r.get("content") or "")).strip().replace("\n", " ")
        if text:
            out.append(text[:max_chars])
        if len(out) >= limit:
            break
    return out


def _registry_active_labels(base: Path | None) -> dict[str, dict[str, Any]]:
    """会话注册表里活跃（非 system）会话：标题 -> {description, examples}。读不到就当空。"""
    if base is None:
        return {}
    sdb = Path(base) / "state" / "session" / "session.db"
    if not sdb.is_file():
        return {}
    try:
        import session_registry  # 延迟导入：不新增顶层依赖，仅在真正需要时用

        reg = session_registry.open_registry(base, readonly=True)
        rows = reg.read(
            "SELECT title, goal FROM sessions WHERE state='active' AND kind!='system'", ())
    except Exception:  # noqa: BLE001 - 注册表不可用不阻塞校准
        return {}
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        title = str(row["title"] or "").strip()
        if not title or title in out:
            continue
        out[title] = {"description": str(row["goal"] or title), "examples": []}
    return out


def build_candidate_labels(seed_rows: list[dict[str, Any]], *,
                           base: Path | None = None) -> dict[str, dict[str, Any]]:
    """候选标签清单：labeled.jsonl 已有标签 + 会话注册表活跃会话（id + 一句话描述 + 代表句）。

    这是轻模型唯一可选的归属集合——它只能从中选一个 id，或输出 NEW。
    """
    out: dict[str, dict[str, Any]] = {}
    for r in seed_rows:
        label = str(r.get("belongs_to") or "").strip()
        if not label or label in out:
            continue
        out[label] = {
            "description": str(r.get("label_description") or label),
            "examples": _representative_examples(seed_rows, label),
        }
    for title, meta in _registry_active_labels(base).items():
        if title not in out:
            out[title] = meta
        elif meta.get("description"):
            out[title]["description"] = meta["description"]
    return out


def _is_new_output(value: Any) -> bool:
    return str(value or "").strip().upper() == "NEW"


def _label_valid(value: Any, candidate_ids: set[str]) -> bool:
    """合法输出：候选清单内的 id，或 NEW。其余（自创自由文本）一律无效。"""
    if _is_new_output(value):
        return True
    return str(value or "").strip() in candidate_ids


def _calibration_payload(cand: Mapping[str, Any],
                        candidates: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """校准单条请求体：带候选标签清单，只给该句之前的上下文（绝不附带未来句）。"""
    return {
        "message": cand["content"],
        "message_id": cand.get("msg_id"),
        "channel": cand.get("source_channel"),
        "candidate_labels": {
            str(k): {"description": v.get("description"),
                     "examples": list(v.get("examples") or [])}
            for k, v in candidates.items()
        },
        "context_before": list(cand.get("context_before") or []),
        # 这里刻意不带 context_after：与 scripts/route_latency_bench.py 的回放口径一致，
        # 标注时只能看到该消息之前的历史，不泄露未来句。
    }


def run_calibration(
    root: Path,
    seed_rows: list[dict[str, Any]],
    *,
    size: int,
    light: Callable[..., Any] | None,
    light_budget: list[int],
    context_span: int = 3,
) -> dict[str, Any]:
    """用轻量模型盲标固定人工子集，算与人工标签的**归属**一致率。

    口径（旧→新）：旧口径把 belongs_to / is_new / 其余 5 个布尔字段一起逐字段比较，故一句自由
    文本标签就会把整条判错、把一致率拖到 0.1；新口径只比归属——把 belongs_to 与 is_new 合成一个
    有效标签（is_new 为真即 NEW，否则为 belongs_to），与人工同口径比较。其余布尔字段另行单独统计，
    不拖累主一致率。

    轻模型只能从候选标签清单（labeled 现有标签 + 会话注册表活跃会话）选 id 或输 NEW；输出清单外
    自由文本判无效并重试一次，仍无效记 ok=null 不计分。按时间回放，只给该句之前的上下文。
    """
    subset = calibration_subset(seed_rows, size)
    candidates = build_candidate_labels(seed_rows, base=root)
    candidate_ids = set(candidates)

    # 全量时间线：按时间升序回放，只取目标句之前的上下文（与 route_latency_bench 口径一致）。
    full = sorted(seed_rows, key=lambda r: (float(r.get("timestamp") or 0.0),
                                            str(r.get("msg_id") or "")))
    timeline = [redact(str(r.get("content") or "")).strip().replace("\n", " ") for r in full]
    index_of = {str(r.get("msg_id")): i for i, r in enumerate(full)}

    details: list[dict[str, Any]] = []
    correct = 0
    scored = 0
    field_hits: dict[str, int] = {}
    field_seen: dict[str, int] = {}
    for row in subset:
        if light_budget[0] <= 0:
            break
        idx = index_of.get(str(row.get("msg_id")), 0)
        cand = {
            "msg_id": row.get("msg_id"),
            "content": str(row.get("content") or ""),
            "source_channel": row.get("source_channel") or "unknown",
            "context_before": timeline[max(0, idx - context_span):idx],
            "context_after": [],  # 不回放未来
        }
        payload = _calibration_payload(cand, candidates)
        light_budget[0] -= 1
        got = _call_light(root, _PROMPT_CALIB, payload, light)
        if got is not None and not _label_valid(got.get("belongs_to"), candidate_ids) \
                and light_budget[0] > 0:
            # 清单外输出：重试一次。
            light_budget[0] -= 1
            got = _call_light(root, _PROMPT_CALIB, payload, light)
        if got is None or not _label_valid(got.get("belongs_to"), candidate_ids):
            details.append({
                "msg_id": row.get("msg_id"),
                "ok": None,
                "raw_model_belongs_to": (got or {}).get("belongs_to")
                if isinstance(got, Mapping) else None,
            })
            continue

        scored += 1
        human_belongs = str(row.get("belongs_to") or "")
        human_gold = "NEW" if bool(row.get("is_new")) else human_belongs
        model_belongs = str(got.get("belongs_to") or "").strip()
        model_new = bool(got.get("is_new")) or _is_new_output(model_belongs)
        model_pred = "NEW" if model_new else model_belongs
        agree = (model_pred == human_gold)
        if agree:
            correct += 1
        # 其它布尔字段单独统计：只在两边都给出该字段的条目上比较，不参与主一致率。
        for fname in ("is_direction_change", "has_decision", "has_commitment",
                      "has_risk", "ambiguous"):
            if fname in got and row.get(fname) is not None:
                field_seen[fname] = field_seen.get(fname, 0) + 1
                if bool(got.get(fname)) == bool(row.get(fname)):
                    field_hits[fname] = field_hits.get(fname, 0) + 1
        details.append({
            "msg_id": row.get("msg_id"),
            "agree": bool(agree),
            "model": {"belongs_to": model_belongs, "is_new": bool(got.get("is_new")),
                      "pred": model_pred},
            "human": {"belongs_to": human_belongs, "is_new": bool(row.get("is_new")),
                      "gold": human_gold},
        })
    agreement = (correct / scored) if scored else 0.0
    field_agreement = {
        f: round(field_hits.get(f, 0) / field_seen[f], 4) for f in field_seen if field_seen[f]
    }
    return {
        "agreement": agreement,
        "scored": scored,
        "subset": len(subset),
        "labels": sorted(candidate_ids),
        "field_agreement": field_agreement,
        "details": details,
    }


# ---------------------------------------------------------------- 版本化发布


def _next_version(eval_dir_path: Path) -> int:
    versions = [0]
    for p in eval_dir_path.glob("labeled.v*.jsonl"):
        m = re.match(r"labeled\.v(\d+)\.jsonl$", p.name)
        if m:
            versions.append(int(m.group(1)))
    return max(versions) + 1


def _reserve_ids(eval_dir_path: Path) -> set[str]:
    return {str(r.get("msg_id")) for r in _read_jsonl(eval_dir_path / "reserve.jsonl")}


def split_dev_reserve(
    rows: list[dict[str, Any]],
    *,
    existing_reserve: set[str],
    ratio: float = 0.8,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """按 content_hash 确定性 80/20 切分；已在 reserve 的永远留在 reserve。"""
    ordered = sorted(rows, key=lambda r: str(r.get("content_hash") or ""))
    forced_reserve = [r for r in ordered if str(r.get("msg_id")) in existing_reserve]
    pool = [r for r in ordered if str(r.get("msg_id")) not in existing_reserve]
    total = len(rows)
    target_reserve = total - int(total * ratio) if total else 0
    need = max(0, target_reserve - len(forced_reserve))
    reserve = forced_reserve + pool[len(pool) - need:] if need else forced_reserve
    reserve_ids = {id(r) for r in reserve}
    dev = [r for r in ordered if id(r) not in reserve_ids]
    reserve = [r for r in ordered if id(r) in reserve_ids]
    return dev, reserve


def publish_version(
    eval_dir_path: Path,
    *,
    seed_rows: list[dict[str, Any]],
    accepted_rows: list[dict[str, Any]],
    now: float,
) -> dict[str, Any]:
    """生成 labeled.v<N>.jsonl（种子 + 自动条目），更新 SHA256SUMS、切 dev/reserve、
    把 labeled.jsonl 指向最新版本（复制，不用软链），旧版本保留不删。"""
    eval_dir_path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(eval_dir_path, 0o700)
    except OSError:
        pass
    all_rows = list(seed_rows) + list(accepted_rows)
    version = _next_version(eval_dir_path)
    versioned = eval_dir_path / f"labeled.v{version}.jsonl"
    _write_jsonl(versioned, all_rows)

    existing_reserve = _reserve_ids(eval_dir_path)
    dev_rows, reserve_rows = split_dev_reserve(all_rows, existing_reserve=existing_reserve)
    _write_jsonl(eval_dir_path / "dev.jsonl", dev_rows, mode=0o600)
    _write_jsonl(eval_dir_path / "reserve.jsonl", reserve_rows, mode=0o600)
    try:
        os.chmod(eval_dir_path / "reserve.jsonl", 0o600)
    except OSError:
        pass

    # labeled.jsonl 指向最新版本（复制内容，不软链）。
    _atomic_write_text(eval_dir_path / "labeled.jsonl", versioned.read_text(encoding="utf-8"))

    # SHA256SUMS：覆盖评测集相关文件（raw 若存在也纳入，与既有冻结格式兼容）。
    lines = []
    for name in ("raw.jsonl", "labeled.jsonl", f"labeled.v{version}.jsonl", "dev.jsonl", "reserve.jsonl"):
        p = eval_dir_path / name
        if p.is_file():
            lines.append(f"{_sha256_file(p)}  evaluation/timeline-session/{name}")
    _atomic_write_text(eval_dir_path / "SHA256SUMS", "\n".join(lines) + "\n")

    return {
        "version": version,
        "total": len(all_rows),
        "seed": len(seed_rows),
        "accepted": len(accepted_rows),
        "dev": len(dev_rows),
        "reserve": len(reserve_rows),
        "at": now,
    }


# ---------------------------------------------------------------- 充分性判定


def compute_counts(rows: list[dict[str, Any]], channel_by_id: Mapping[str, str]) -> dict[str, Any]:
    labels = {str(r.get("belongs_to")) for r in rows if r.get("belongs_to")}
    channels: dict[str, int] = {}
    for r in rows:
        ch = channel_by_id.get(str(r.get("msg_id")))
        if ch:
            channels[ch] = channels.get(ch, 0) + 1
    return {
        "total": len(rows),
        "labels": len(labels),
        "is_new": sum(1 for r in rows if r.get("is_new") is True),
        "is_direction_change": sum(1 for r in rows if r.get("is_direction_change") is True),
        "ambiguous": sum(1 for r in rows if r.get("ambiguous") is True),
        "has_decision": sum(1 for r in rows if r.get("has_decision") is True),
        "has_commitment": sum(1 for r in rows if r.get("has_commitment") is True),
        "has_risk": sum(1 for r in rows if r.get("has_risk") is True),
        "channels": channels,
        "labels_seen": sorted(labels),
    }


def sufficiency(counts: Mapping[str, Any], p: Mapping[str, Any]) -> tuple[bool, list[str]]:
    """返回 (是否充分, 未达标项列表)。"""
    missing: list[str] = []
    if counts["total"] < p["target_size"]:
        missing.append(f"总数 {counts['total']}/{p['target_size']}")
    if counts["labels"] < p["min_labels"]:
        missing.append(f"标签 {counts['labels']}/{p['min_labels']}")
    checks = (
        ("is_new", "min_is_new"),
        ("is_direction_change", "min_direction_change"),
        ("ambiguous", "min_ambiguous"),
        ("has_decision", "min_decision"),
        ("has_commitment", "min_commitment"),
        ("has_risk", "min_risk"),
    )
    for field_name, param in checks:
        if counts[field_name] < p[param]:
            missing.append(f"{field_name} {counts[field_name]}/{p[param]}")
    for ch, n in counts["channels"].items():
        if n < p["min_channel"]:
            missing.append(f"渠道[{ch}] {n}/{p['min_channel']}")
    return (not missing), missing


# ---------------------------------------------------------------- 初始化（首次运行复制种子）


_SEED_FILES = ("raw.jsonl", "labeled.jsonl", "dev.jsonl", "reserve.jsonl", "SHA256SUMS")


def ensure_initialized(root: Path, *, environ: Mapping[str, str] | None = None) -> Path:
    """首次运行从仓库种子文件复制初始化运行时评测集目录（仓库原文件只读不改）。"""
    target = eval_dir(root, environ)
    target.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(target, 0o700)
    except OSError:
        pass
    src = seed_dir(environ)
    for name in _SEED_FILES:
        dst = target / name
        if dst.exists():
            continue
        source = src / name
        if source.is_file():
            shutil.copyfile(source, dst)
            if name == "reserve.jsonl":
                os.chmod(dst, 0o600)
    return target


def _load_seed_rows_for_runtime(eval_dir_path: Path) -> list[dict[str, Any]]:
    """人工种子行 = labeled.jsonl 里**没有** auto label_source 的条目。

    自动条目（label_source in light/ceo）单独从 ``state/eval_curator/accepted.jsonl`` 读，
    这样重跑时 labeled.jsonl 即使已是「种子+自动」也不会把自动条目当种子重复计入。
    """
    rows = _read_jsonl(eval_dir_path / "labeled.jsonl")
    return [r for r in rows if str(r.get("label_source") or "human") not in ("light", "ceo")]


# ---------------------------------------------------------------- 主流程


@dataclass
class RunResult:
    state: str = "off"          # off | active | sufficient | shadow
    accepted: int = 0
    light_calls: int = 0
    ceo_calls: int = 0
    pooled: int = 0
    extracted: int = 0
    clusters: dict[str, int] = field(default_factory=dict)
    agreement: float | None = None
    calibration_passed: bool | None = None
    missing: list[str] = field(default_factory=list)
    counts: dict[str, Any] = field(default_factory=dict)
    version: int | None = None
    note: str = ""
    replay: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "accepted": self.accepted,
            "light_calls": self.light_calls,
            "ceo_calls": self.ceo_calls,
            "pooled": self.pooled,
            "extracted": self.extracted,
            "clusters": self.clusters,
            "agreement": self.agreement,
            "calibration_passed": self.calibration_passed,
            "missing": self.missing,
            "counts": self.counts,
            "version": self.version,
            "note": self.note,
            "replay": self.replay,
        }


def _load_accepted(state_path: Path) -> list[dict[str, Any]]:
    return _read_jsonl(state_path / "accepted.jsonl")


def _now(clock: Callable[[], float] | None) -> float:
    return float(clock()) if clock is not None else time.time()


def run_once(
    root: str | os.PathLike[str] | None,
    *,
    now: float | None = None,
    clock: Callable[[], float] | None = None,
    environ: Mapping[str, str] | None = None,
    light: Callable[..., Any] | None = None,
    ceo: Callable[..., Any] | None = None,
    db_path: Path | None = None,
    replay: bool = False,
    router: Any | None = None,
) -> RunResult:
    """跑一轮策展。off 档直接返回、零行为。"""
    env = environ if environ is not None else os.environ
    if mode_of(env) == "off":
        return RunResult(state="off")

    p = params(env)
    base = _data_root(root)
    timestamp = float(now) if now is not None else _now(clock)
    e_dir = ensure_initialized(base, environ=env)
    s_dir = state_dir(base, env)
    deadline = time.monotonic() + float(p["run_budget_s"])

    # 1) 读现有评测集：种子（首批人工）+ 已接受自动条目。
    seed_rows = _load_seed_rows_for_runtime(e_dir)
    accepted = _load_accepted(s_dir)
    # 校准需要真实文本：labeled.jsonl 只有 content_hash，从 raw.jsonl 回填 content。
    raw_content_by_hash = {
        str(r.get("content_hash")): r.get("content")
        for r in _read_jsonl(e_dir / "raw.jsonl")
        if r.get("content_hash")
    }
    seed_for_calib = [
        {**r, "content": raw_content_by_hash.get(str(r.get("content_hash")), r.get("content") or "")}
        for r in seed_rows
    ]
    channel_by_id = {str(r.get("msg_id")): r.get("source_channel")
                     for r in _read_jsonl(e_dir / "raw.jsonl") if r.get("source_channel")}
    # 补：种子行没有 channel 字段时退回 raw 映射；自动条目自带 channel。
    all_rows = list(seed_rows) + [a for a in accepted]
    combined_counts = compute_counts(all_rows, channel_by_id)

    # 2) 充分即停：写 status 后直接返回，绝不调模型。
    already_sufficient = (_read_json(s_dir / "status.json") or {}).get("state") == "sufficient"
    is_sufficient, missing = sufficiency(combined_counts, p)
    if already_sufficient or is_sufficient:
        _write_status(s_dir, "sufficient", timestamp, combined_counts, missing,
                      {"agreement": None}, env)
        result = RunResult(state="sufficient", counts=combined_counts, missing=missing,
                           note="评测集已充分，停止扩充")
        # 即便已充分，仍按需（缺/超 24h）维护 route_accuracy；不影响「不调模型扩充」的语义。
        _maybe_refresh_route_accuracy(result, base, e_dir, timestamp, p, router, replay, env)
        return result

    # 3) 校准闸门：先盲标固定子集，算一致率。
    light_budget = [int(p["light_cap"])]
    calib = run_calibration(base, seed_for_calib, size=int(p["calib_size"]), light=light,
                            light_budget=light_budget, context_span=int(p["context_span"]))
    calib_passed = calib["agreement"] >= float(p["min_agree"]) and calib["scored"] > 0
    _write_calibration(s_dir, timestamp, calib, calib_passed, p)

    # 4) 增量抽取 + 聚类。
    cursor = _read_json(s_dir / "cursor.json") or {}
    cursor_ts = float(cursor.get("last_timestamp") or 0.0)
    cursor_id = cursor.get("last_msg_id")
    known = {str(r.get("content_hash")) for r in all_rows if r.get("content_hash")}
    # Sir 原话来自多个入口：合并各引擎时间线 home + session.db 引用 + mind.db 渠道条目，去重保渠道。
    bundle = collect_sir_messages(base, db_path=db_path)
    timeline = bundle_to_timeline(bundle)
    candidates = extract_candidates(timeline, cursor_ts=cursor_ts, cursor_id=cursor_id,
                                    known_hashes=known)
    clusters = assign_clusters(candidates, similarity=float(p["similarity"]))
    cluster_sizes: dict[str, int] = {}
    for cid in clusters.values():
        cluster_sizes[cid] = cluster_sizes.get(cid, 0) + 1

    result = RunResult(state="active", extracted=len(candidates), clusters=cluster_sizes,
                       agreement=calib["agreement"], calibration_passed=calib_passed,
                       counts=combined_counts, missing=missing)
    result.light_calls = int(p["light_cap"]) - light_budget[0]

    labels_map = _all_labels(all_rows)
    accepted_per_cluster: dict[str, int] = {}
    for row in accepted:
        cid = row.get("cluster_id")
        if cid:
            accepted_per_cluster[cid] = accepted_per_cluster.get(cid, 0) + 1

    pool: list[dict[str, Any]] = _read_jsonl(s_dir / "candidates.jsonl")
    pooled_ids = {str(r.get("msg_id")) for r in pool}
    new_accepted: list[dict[str, Any]] = []
    shadow = mode_of(env) == "shadow"
    shadow_proposed = 0

    for cand in candidates:
        if time.monotonic() >= deadline:
            result.note = "到达时长上限，剩余候选留到下次"
            break
        if light_budget[0] < 2:
            result.note = "轻量模型调用达到上限，剩余候选留到下次"
            break
        cid = clusters.get(cand["msg_id"], cand["msg_id"])

        # 双标：两种提示/上下文顺序各标一次。
        a = _call_light(base, _PROMPT_A, _base_payload(cand, labels_map, order="context_first"), light)
        light_budget[0] -= 1
        b = _call_light(base, _PROMPT_B, _base_payload(cand, labels_map, order="message_first"), light)
        light_budget[0] -= 1
        if a is None or b is None:
            _pool_candidate(pool, pooled_ids, cand, cid, "light_failed")
            continue

        consistent = _agree(a, b)
        conf = min(float(a.get("confidence", 0.0)), float(b.get("confidence", 0.0)))
        chosen = a if float(a.get("confidence", 0.0)) >= float(b.get("confidence", 0.0)) else b

        if not calib_passed:
            _pool_candidate(pool, pooled_ids, cand, cid, "calibration_gate")
            continue

        decision: dict[str, Any] | None = None
        source = None
        if consistent and conf >= float(p["accept_conf"]):
            decision, source = chosen, "light"
        elif not consistent:
            # 不一致 → 交 CEO 裁决（受上限约束）。
            if result.ceo_calls >= int(p["ceo_cap"]):
                _pool_candidate(pool, pooled_ids, cand, cid, "ceo_cap_deferred")
                continue
            payload = _base_payload(cand, labels_map, order="context_first")
            payload["light_label_a"] = {k: a.get(k) for k in SCHEMA}
            payload["light_label_b"] = {k: b.get(k) for k in SCHEMA}
            verdict = _call_ceo(base, _PROMPT_A, payload, ceo)
            result.ceo_calls += 1
            if verdict is None:
                _pool_candidate(pool, pooled_ids, cand, cid, "ceo_failed")
                continue
            decision, source = verdict, "ceo"
        else:
            # 一致但置信不足 → 候选池。
            _pool_candidate(pool, pooled_ids, cand, cid, "low_confidence")
            continue

        # 簇上限：同一近重复簇最多收 cluster_max 条。
        if accepted_per_cluster.get(cid, 0) >= int(p["cluster_max"]):
            _pool_candidate(pool, pooled_ids, cand, cid, "cluster_full")
            continue

        accepted_row = _make_accepted_row(cand, decision, source, cid, timestamp)
        # shadow 档：只写影子记录，不并入评测集。
        if shadow:
            shadow_proposed += 1
            mode_flags.shadow_record(
                base, "eval_curator",
                {"would_do": {
                    "msg_id": cand["msg_id"], "content_hash": cand["content_hash"],
                    "cluster_id": cid, "belongs_to": accepted_row["belongs_to"],
                    "is_new": accepted_row["is_new"],
                    "is_direction_change": accepted_row["is_direction_change"],
                    "label_source": source, "confidence": accepted_row["confidence"],
                }, "actually_did": {"published": False}},
            )
            continue
        new_accepted.append(accepted_row)
        accepted_per_cluster[cid] = accepted_per_cluster.get(cid, 0) + 1
        labels_map.setdefault(str(decision.get("belongs_to") or ""),
                              str(decision.get("belongs_to") or ""))

    # 5) 反思与总结（累计 N 条新接受或每天一次）。
    total_accepted = len(accepted) + len(new_accepted)
    if new_accepted and _should_reflect(s_dir, total_accepted, timestamp, p):
        try:
            _run_reflection(base, s_dir, seed_rows, accepted + new_accepted, timestamp,
                            p, light, light_budget)
        except Exception:  # noqa: BLE001 - 反思失败不能影响本轮已接受的条目
            pass

    # 6) 版本化发布。
    if new_accepted:
        all_seed = seed_rows  # 人工种子永不改
        prev_accepted = accepted + new_accepted
        pub = publish_version(e_dir, seed_rows=all_seed, accepted_rows=prev_accepted, now=timestamp)
        _write_jsonl(s_dir / "accepted.jsonl", prev_accepted)
        result.accepted = len(new_accepted)
        result.version = pub["version"]
        combined_counts = compute_counts(all_seed + prev_accepted, channel_by_id)
        result.counts = combined_counts
        is_sufficient, missing = sufficiency(combined_counts, p)
        result.missing = missing

    # 6b) route_accuracy 维护（每轮检查；缺 route_accuracy 或超过 24h 才回放，限每 24h 一次）：
    # 用当前冻结评测集跑一次 replay_route_score，写 route-score 与 feature_guard.metrics.route_accuracy
    # （附 n / at / 版本），供 feature_guard 的 JARVIS_SESSION_ROUTER_MODE 卡判定 route_accuracy≥0.98。
    _maybe_refresh_route_accuracy(result, base, e_dir, timestamp, p, router, replay, env)

    # 7) 落盘：游标 / 候选池 / 状态。
    last = candidates[-1] if candidates else None
    if last is not None:
        _atomic_write_text(
            s_dir / "cursor.json",
            json.dumps({"last_timestamp": last["timestamp"], "last_msg_id": last["msg_id"]},
                       ensure_ascii=False, sort_keys=True),
        )
    _write_jsonl(s_dir / "candidates.jsonl", pool)
    state = "sufficient" if is_sufficient else "active"
    _write_status(s_dir, state, timestamp, result.counts, result.missing,
                  {"agreement": calib["agreement"], "passed": calib_passed}, env)
    _bump_tally(s_dir, timestamp, new_accepted, result)
    result.state = "shadow" if mode_of(env) == "shadow" else state
    if shadow:
        result.note = f"shadow：{shadow_proposed} 条拟接受，仅影子记录，未并入评测集"
    result.pooled = len(pool)
    return result


def _make_accepted_row(
    cand: Mapping[str, Any], decision: Mapping[str, Any], source: str,
    cluster_id: str, now: float,
) -> dict[str, Any]:
    return {
        "msg_id": cand["msg_id"],
        "content_hash": cand["content_hash"],
        "timestamp": cand["timestamp"],
        "source_channel": cand.get("source_channel"),
        "cluster_id": cluster_id,
        "belongs_to": str(decision.get("belongs_to") or ""),
        "is_new": bool(decision.get("is_new")),
        "is_direction_change": bool(decision.get("is_direction_change")),
        "has_decision": bool(decision.get("has_decision")),
        "has_commitment": bool(decision.get("has_commitment")),
        "has_risk": bool(decision.get("has_risk")),
        "ambiguous": bool(decision.get("ambiguous")),
        "label_source": source,
        "model": (decision.get("model") if isinstance(decision, Mapping) else None) or source,
        "confidence": float(decision.get("confidence", 0.0)),
        "labeled_at": now,
    }


def _pool_candidate(pool: list[dict[str, Any]], pooled_ids: set[str],
                    cand: Mapping[str, Any], cluster_id: str, reason: str) -> None:
    mid = str(cand["msg_id"])
    if mid in pooled_ids:
        return
    pooled_ids.add(mid)
    pool.append(
        {
            "msg_id": mid,
            "content_hash": cand["content_hash"],
            "timestamp": cand["timestamp"],
            "source_channel": cand.get("source_channel"),
            "cluster_id": cluster_id,
            "reason": reason,
        }
    )


def _should_reflect(s_dir: Path, total_accepted: int, now: float, p: Mapping[str, Any]) -> bool:
    marker = _read_json(s_dir / "reflection.json") or {}
    last_count = int(marker.get("accepted_at_last_reflection") or 0)
    last_day = marker.get("day")
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    if total_accepted - last_count >= int(p["reflect_every"]):
        return True
    return last_day != day  # 每天至少一次


def _run_reflection(
    base: Path, s_dir: Path, seed_rows: list[dict[str, Any]],
    accepted_rows: list[dict[str, Any]], now: float,
    p: Mapping[str, Any], light: Callable[..., Any] | None, light_budget: list[int],
) -> dict[str, Any]:
    """对每个事项标签生成/更新一句话描述，并给出可合并/应拆分/矛盾条目。

    只作用于**自动标注条目**；人工种子（seed_rows）绝不修改。
    """
    auto = [r for r in accepted_rows if r.get("label_source") in ("light", "ceo")]
    seed_ids = {str(r.get("msg_id")) for r in seed_rows}
    # 双重保险：即使自动条目里混入种子 msg_id，也剔除。
    auto = [r for r in auto if str(r.get("msg_id")) not in seed_ids]

    by_label: dict[str, list[dict[str, Any]]] = {}
    for r in auto:
        by_label.setdefault(str(r.get("belongs_to") or ""), []).append(r)

    descriptions: dict[str, str] = {}
    for label, rows in by_label.items():
        if light_budget[0] <= 0:
            descriptions[label] = label
            continue
        payload = {
            "label": label,
            "sample_messages": [str(r.get("msg_id")) for r in rows[:5]],
            "count": len(rows),
            "instruction": "用一句话描述这个事项标签涵盖哪类对话",
        }
        light_budget[0] -= 1
        got = _call_light(base, "用一个中文短句概括该事项标签的主题，只输出 JSON {\"description\": ...} 之外的信息无用",
                          payload, light)
        # light schema 固定，这里复用 description 字段从 belongs_to 借位不可靠；退化为标签名。
        desc = label
        if isinstance(got, Mapping):
            cand_desc = str(got.get("reason") or "").strip()
            if cand_desc:
                desc = cand_desc[:80]
        descriptions[label] = desc

    # 合并候选：标签名高度相似（规范化后相同/前缀）。
    merges: list[dict[str, Any]] = []
    labels = sorted(by_label)
    for i in range(len(labels)):
        for j in range(i + 1, len(labels)):
            ni, nj = _normalize(labels[i]), _normalize(labels[j])
            if ni and nj and (ni == nj or ni.startswith(nj) or nj.startswith(ni)):
                merges.append({"a": labels[i], "b": labels[j]})

    # 应拆分：单标签样本很多但方向变化比例高，提示可能混合两类。
    splits: list[dict[str, Any]] = []
    for label, rows in by_label.items():
        if len(rows) >= max(10, int(p["reflect_every"]) // 5):
            dc = sum(1 for r in rows if r.get("is_direction_change"))
            if dc and dc / len(rows) >= 0.4:
                splits.append({"label": label, "direction_change_ratio": round(dc / len(rows), 2)})

    reflection = {
        "at": now,
        "descriptions": descriptions,
        "merges": merges,
        "splits": splits,
        "label_counts": {k: len(v) for k, v in by_label.items()},
        "auto_only": True,
    }
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    _atomic_write_text(s_dir / f"reflection-{day}.json",
                       json.dumps(reflection, ensure_ascii=False, sort_keys=True, indent=2))
    _atomic_write_text(s_dir / "reflection.json",
                       json.dumps({"accepted_at_last_reflection": len(accepted_rows), "day": day},
                                  ensure_ascii=False, sort_keys=True))
    return reflection


# ---------------------------------------------------------------- 状态 / 校准 / 日报落盘


def _write_status(s_dir: Path, state: str, now: float, counts: Mapping[str, Any],
                  missing: list[str], gate: Mapping[str, Any],
                  environ: Mapping[str, str] | None) -> None:
    p = params(environ)
    body = {
        "state": state,
        "at": now,
        "counts": dict(counts),
        "missing": list(missing),
        "gate": dict(gate),
        "target": p["target_size"],
    }
    _atomic_write_text(s_dir / "status.json",
                       json.dumps(body, ensure_ascii=False, sort_keys=True, indent=2))


def _write_calibration(s_dir: Path, now: float, calib: Mapping[str, Any],
                       passed: bool, p: Mapping[str, Any]) -> None:
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    body = {
        "at": now,
        "agreement": calib["agreement"],
        "passed": passed,
        "threshold": p["min_agree"],
        "scored": calib["scored"],
        "subset": calib["subset"],
        "labels": calib.get("labels") or [],
        "field_agreement": calib.get("field_agreement") or {},
        "details": calib["details"],
    }
    _atomic_write_text(s_dir / f"calibration-{day}.json",
                       json.dumps(body, ensure_ascii=False, sort_keys=True, indent=2))


def _bump_tally(s_dir: Path, now: float, new_accepted: list[dict[str, Any]],
                result: RunResult) -> None:
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    path = s_dir / f"tally-{day}.json"
    tally = _read_json(path) or {"added": 0, "light": 0, "ceo": 0}
    tally["added"] = int(tally.get("added", 0)) + len(new_accepted)
    tally["light"] = int(tally.get("light", 0)) + sum(
        1 for r in new_accepted if r.get("label_source") == "light")
    tally["ceo"] = int(tally.get("ceo", 0)) + sum(
        1 for r in new_accepted if r.get("label_source") == "ceo")
    tally["last_run_at"] = now
    _atomic_write_text(path, json.dumps(tally, ensure_ascii=False, sort_keys=True))


# ---------------------------------------------------------------- 归属回放打分（自动驱动）
#
# 每次发布新版本评测集后，用「当前归属器代码路径」（session_router.route，签名若不同则退回现有可
# 调用归属入口）在 dev 集上回放打分：逐条只看它之前已存在的会话（仿 bench_route.py），把准确率/
# 误归率/NEW 召回写到 ``state/eval_curator/route-score-<版本>.json``，并把准确率写进
# ``state/feature_guard/metrics.json`` 的 ``route_accuracy`` 字段（另一工作流的 feature_guard 读它
# 决定是否自动降级归属器）。回放调用受 EVAL_LIGHT_CAP 约束（按受评估条数封顶）。


def _current_version(eval_dir_path: Path) -> int:
    versions = [0]
    for p in eval_dir_path.glob("labeled.v*.jsonl"):
        m = re.match(r"labeled\.v(\d+)\.jsonl$", p.name)
        if m:
            versions.append(int(m.group(1)))
    return max(versions)


def _dev_rows_with_content(eval_dir_path: Path) -> list[dict[str, Any]]:
    rows = _read_jsonl(eval_dir_path / "dev.jsonl")
    if not rows:
        rows = _read_jsonl(eval_dir_path / "labeled.jsonl")
    raw = {str(r.get("content_hash")): r.get("content")
           for r in _read_jsonl(eval_dir_path / "raw.jsonl") if r.get("content_hash")}
    out: list[dict[str, Any]] = []
    for r in rows:
        row = dict(r)
        if not row.get("content"):
            row["content"] = raw.get(str(row.get("content_hash")), "")
        if str(row.get("content") or "").strip():
            out.append(row)
    return out


class _RealRouter:
    """用真实 session_router.route 回放：在临时 home 里按标签增建会话，逐条判归属。"""

    def __init__(self, base: Path, environ: Mapping[str, str] | None = None) -> None:
        import session_registry  # 延迟导入：不新增顶层依赖，只在真正回放时用

        self._regmod = session_registry
        self._env = environ
        self.home = Path(base) / "state" / "eval_curator" / f"replay-home-{os.getpid()}"
        self.home.mkdir(parents=True, exist_ok=True)
        self._reg = session_registry.open_registry(self.home)
        # 回放 home 的 engine-home/state.db：与 route_latency_bench 一致地把已回放的消息写进去，
        # 让归属器在看后续消息时能通过「候选会话最近消息 / 最近活跃会话」拿到同一事项的历史上下文。
        (self.home / "engine-home").mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(self.home / "engine-home" / "state.db")
        try:
            con.execute(
                "CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "session_id TEXT NOT NULL, role TEXT NOT NULL, content TEXT, timestamp REAL NOT NULL)")
            con.commit()
        finally:
            con.close()

    def add_timeline(self, text: str, at: float, session_id: str | None) -> None:
        """把一条已回放的用户消息写进回放 home 的时间线（供后续消息做上下文召回）。"""
        if not session_id:
            return
        try:
            con = sqlite3.connect(Path(self.home) / "engine-home" / "state.db")
            try:
                con.execute(
                    "INSERT INTO messages(session_id, role, content, timestamp) VALUES(?,?,?,?)",
                    (session_id, "user", text, float(at)))
                con.commit()
            finally:
                con.close()
        except sqlite3.Error:  # noqa: BLE001 - 时间线写失败不阻塞回放
            pass

    def ensure(self, label: str, description: str = "") -> str:
        rows = self._reg.read(
            "SELECT session_id FROM sessions WHERE title=? AND kind!='system'", (label,))
        if rows:
            return str(rows[0]["session_id"])
        # 会话标题仍是标签 id（回放映射回标签用），但把中文描述写进 goal：归属器按 title+goal 做
        # 词法/向量匹配，若只用英文 id 标题会与中文消息零重合、一律误判 NEW（与 route_latency_bench
        # 用中文 DESC 建会话的口径对齐）。
        return str(self._reg.create(title=label, kind="project",
                                    goal=(description or label), actor="eval_curator"))

    def route(self, msg_id: str, text: str, channel: str) -> tuple[str, str | None]:
        import session_router

        saved = os.environ.get("JARVIS_SESSION_ROUTER_MODE")
        os.environ["JARVIS_SESSION_ROUTER_MODE"] = "on"
        try:
            res = session_router.route(
                self.home, message_key=f"eval:{msg_id}", text=text, channel=channel)
        finally:
            if saved is None:
                os.environ.pop("JARVIS_SESSION_ROUTER_MODE", None)
            else:
                os.environ["JARVIS_SESSION_ROUTER_MODE"] = saved
        decision = str(getattr(res, "decision", "new"))
        sid = getattr(res, "session_id", None)
        if decision in ("assign", "routine") and sid:
            return ("assign", str(sid))
        return ("new", None)


class FakeRouter:
    """测试用确定性归属器：给定 text→label 映射，模拟「只看之前已有会话」。

    ``route_fn(text, existing_labels) -> label | None``（None=NEW）。便于断言打分机制。
    """

    def __init__(self, route_fn: Callable[[str, list[str]], str | None]) -> None:
        self._fn = route_fn
        self._sessions: dict[str, str] = {}   # label -> sid
        self._next = 0

    def ensure(self, label: str, description: str = "") -> str:
        if label not in self._sessions:
            self._sessions[label] = f"s-{self._next}"
            self._next += 1
        return self._sessions[label]

    def route(self, msg_id: str, text: str, channel: str) -> tuple[str, str | None]:
        existing = sorted(self._sessions)
        label = self._fn(text, existing)
        if not label or label not in self._sessions:
            return ("new", None)
        return ("assign", self._sessions[label])


def _write_route_score(s_dir: Path, version: int, result: Mapping[str, Any]) -> Path:
    path = s_dir / f"route-score-{version}.json"
    _atomic_write_text(path, json.dumps(dict(result), ensure_ascii=False, sort_keys=True, indent=2))
    return path


def _feature_guard_metrics_path(base: Path) -> Path:
    return Path(base) / "state" / "feature_guard" / "metrics.json"


def _update_feature_guard_metrics(base: Path, *, accuracy: float, version: int, at: float,
                                  n: int | None = None) -> Path:
    """把 route_accuracy 连同 n / at / 版本写进 feature_guard/metrics.json。"""
    path = _feature_guard_metrics_path(base)
    data = _read_json(path) or {}
    data["route_accuracy"] = round(float(accuracy), 4)
    data["route_accuracy_version"] = int(version)
    data["route_accuracy_at"] = float(at)
    if n is not None:
        data["route_accuracy_n"] = int(n)
    _atomic_write_text(path, json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2))
    return path


#: route_accuracy 自动回放的最小间隔（秒）：限每 24h 最多一次。
#: 每次回放会走真实 session_router.route，约 40 次付费轻模型调用，故必须限频。
ROUTE_ACCURACY_TTL_S = 86400.0


def _route_accuracy_state_path(base: Path, environ: Mapping[str, str] | None) -> Path:
    return state_dir(Path(base), environ) / "route-accuracy.json"


def _route_accuracy_due(base: Path, now: float,
                        environ: Mapping[str, str] | None) -> bool:
    """是否该重跑 route_accuracy：metrics 里没有它，或距上次回放已超过 24h。"""
    basep = Path(base)
    fg = _read_json(_feature_guard_metrics_path(basep)) or {}
    if fg.get("route_accuracy") is None:
        return True
    # 权威时间戳放策展器自有状态文件（feature_guard.collect_metrics 会重写 metrics.json、
    # 丢掉 route_accuracy_at，故不能只信 metrics）。
    st = _read_json(_route_accuracy_state_path(basep, environ)) or {}
    at = st.get("at")
    if not isinstance(at, (int, float)):
        at = fg.get("route_accuracy_at")
    if not isinstance(at, (int, float)):
        return True
    return (float(now) - float(at)) >= ROUTE_ACCURACY_TTL_S


def _write_route_accuracy_state(base: Path, environ: Mapping[str, str] | None, *,
                                accuracy: float, version: int, at: float, n: int) -> None:
    try:
        _atomic_write_text(
            _route_accuracy_state_path(base, environ),
            json.dumps({"accuracy": round(float(accuracy), 4), "version": int(version),
                        "at": float(at), "n": int(n)}, ensure_ascii=False, sort_keys=True))
    except Exception:  # noqa: BLE001 - 节流状态写失败不阻塞
        pass


def _maybe_refresh_route_accuracy(result: RunResult, base: Path, e_dir: Path,
                                  timestamp: float, p: Mapping[str, Any], router: Any,
                                  replay: bool,
                                  environ: Mapping[str, str] | None) -> None:
    """每轮检查 route_accuracy：缺或超过 24h 才用当前冻结评测集回放一次（限频）。"""
    if not replay:
        return
    try:
        if not _route_accuracy_due(base, timestamp, environ):
            return
    except Exception:  # noqa: BLE001 - 判定失败按不刷新处理
        return
    try:
        result.replay = replay_route_score(
            e_dir, root=base, light_cap=int(p["light_cap"]), router=router,
            now=timestamp, environ=environ)
    except Exception:  # noqa: BLE001 - 回放失败绝不影响本轮其它流程
        result.replay = {"error": "replay_failed"}


def replay_route_score(
    eval_dir_path: Path,
    *,
    root: str | os.PathLike[str] | None,
    light_cap: int | None = None,
    router: Any | None = None,
    now: float | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """在 dev 集上回放归属并打分，写 route-score-<版本>.json 与 feature_guard.metrics.

    router 需实现 ``ensure(label)->sid`` 与 ``route(msg_id,text,channel)->(decision,sid)``；
    默认用真实 ``session_router.route``。精确率/误归率/NEW 召回按「只看该条之前已有的会话」统计。
    """
    env = environ if environ is not None else os.environ
    base = _data_root(root)
    timestamp = float(now) if now is not None else time.time()
    s_dir = state_dir(base, env)
    eval_dir_path = Path(eval_dir_path)
    version = _current_version(eval_dir_path)
    cap = int(light_cap if light_cap is not None else params(env)["light_cap"])
    rows = _dev_rows_with_content(eval_dir_path)
    rows.sort(key=lambda r: float(r.get("timestamp") or 0.0))

    result: dict[str, Any] = {
        "version": version, "at": timestamp, "light_cap": cap,
        "candidates": len(rows), "scored": 0,
        "accuracy": None, "misassign_rate": None, "new_recall": None,
        "counts": {"gold_new": 0, "over_assign": 0, "wrong_session": 0, "correct": 0},
        "router": "fake" if router is not None else "session_router.route",
        "cases": [],
    }
    if not rows or cap <= 0:
        result["note"] = "无 dev 行或 light_cap=0，跳过回放"
        _write_route_score(s_dir, version, result)
        return result

    rows = rows[:cap]
    adapter = router
    if adapter is None:
        try:
            adapter = _RealRouter(base, env)
        except Exception as exc:  # noqa: BLE001 - 归属器不可用则不写脏准确率
            result["error"] = f"router_unavailable:{type(exc).__name__}"
            _write_route_score(s_dir, version, result)
            return result

    label_sid: dict[str, str] = {}
    # 每个标签的中文描述（取该标签前几条消息拼成，供建会话时写进 goal，让归属器有中文语义可匹配）。
    desc_by_label: dict[str, str] = {}
    for row in rows:
        lab = str(row.get("belongs_to") or "")
        if not lab:
            continue
        bucket = desc_by_label.setdefault(lab, "")
        text = str(row.get("content") or "").strip().replace("\n", " ")
        if text and len(bucket) < 120:
            desc_by_label[lab] = (bucket + (" " if bucket else "") + text)[:120]
    correct = over = wrongn = gold_new = new_ok = 0
    cases: list[dict[str, Any]] = []
    for row in rows:
        label = str(row.get("belongs_to") or "")
        desc = desc_by_label.get(label, label)
        is_new = bool(row.get("is_new"))
        if is_new:
            gold: str | None = "NEW"
        else:
            sid = label_sid.get(label)
            if sid is None:
                sid = adapter.ensure(label, description=desc)
                label_sid[label] = sid
            gold = sid
        decision, pred = adapter.route(str(row.get("msg_id")),
                                       str(row.get("content") or ""),
                                       str(row.get("source_channel") or "web"))
        pred_norm = "NEW" if decision == "new" or not pred else pred
        if is_new:
            # 该条开启新会话：回放时它还没被建，判完再补建，后续同类走已有会话。
            label_sid.setdefault(label, adapter.ensure(label, description=desc))
            gold_new += 1
            if pred_norm == "NEW":
                new_ok += 1
            else:
                over += 1
        elif pred_norm != gold:
            wrongn += 1
        ok = pred_norm == gold
        correct += int(ok)
        cases.append({"msg_id": row.get("msg_id"), "gold": gold, "pred": pred_norm, "ok": ok})
        # 把这条消息写进回放时间线（挂在它的**金标**会话下），供后续同类消息做上下文召回。
        insert_sid = label_sid.get(label)
        add_tl = getattr(adapter, "add_timeline", None)
        if callable(add_tl):
            add_tl(str(row.get("content") or ""), float(row.get("timestamp") or 0.0), insert_sid)

    n = len(rows)
    accuracy = correct / n if n else 0.0
    result.update({
        "scored": n,
        "accuracy": round(accuracy, 4),
        "misassign_rate": round((over + wrongn) / n, 4) if n else None,
        "new_recall": round(new_ok / gold_new, 4) if gold_new else None,
        "counts": {"gold_new": gold_new, "over_assign": over,
                   "wrong_session": wrongn, "correct": correct},
        "cases": cases,
    })
    _write_route_score(s_dir, version, result)
    if n and base is not None:
        try:
            _update_feature_guard_metrics(base, accuracy=accuracy, version=version,
                                          at=timestamp, n=n)
            _write_route_accuracy_state(base, env, accuracy=accuracy, version=version,
                                        at=timestamp, n=n)
        except Exception:  # noqa: BLE001 - 指标写失败不影响回放结果
            pass
    return result


# ---------------------------------------------------------------- 入口：tick / dry-run


def tick(root: str | os.PathLike[str] | None = None, **kwargs: Any) -> RunResult:
    """定时入口：读开关；off 直接返回，零行为。发布新版本后自动回放归属打分（replay 默认 True）。"""
    if mode_of() == "off":
        return RunResult(state="off")
    kwargs.setdefault("replay", True)
    return run_once(root, **kwargs)


def dry_run(
    db_path: Path | None = None,
    *,
    root: str | os.PathLike[str] | None = None,
    data_root: str | os.PathLike[str] | None = None,
    now: float | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """只读演练：多来源合并去重 + 抽取 + 聚类（不调模型、不写任何文件）。

    ``db_path`` 给定则只读该 state.db 临时副本；``data_root`` 给定则扫描其下各引擎 home +
    session.db + mind.db 的真实只读副本，报告各来源条数。
    """
    env = environ if environ is not None else os.environ
    p = params(env)
    base = Path(data_root) if data_root is not None else (Path(root) if root is not None else None)
    bundle = collect_sir_messages(base, db_path=Path(db_path) if db_path else None)
    timeline = bundle_to_timeline(bundle)
    seed_rows = _read_jsonl(seed_dir(env) / "labeled.jsonl")
    known = {str(r.get("content_hash")) for r in seed_rows if r.get("content_hash")}
    candidates = extract_candidates(timeline, cursor_ts=0.0, cursor_id=None, known_hashes=set())
    unique = {c["content_hash"] for c in candidates}
    new_vs_seed = [c for c in candidates if c["content_hash"] not in known]
    clusters = assign_clusters(candidates, similarity=float(p["similarity"]))
    cluster_sizes: dict[str, int] = {}
    for cid in clusters.values():
        cluster_sizes[cid] = cluster_sizes.get(cid, 0) + 1
    channel_dist: dict[str, int] = {}
    for c in candidates:
        channel_dist[c["source_channel"]] = channel_dist.get(c["source_channel"], 0) + 1
    return {
        "per_source": dict(sorted(bundle.per_source.items())),
        "session_timeline_refs": bundle.session_refs,
        "mind_entries": bundle.mind_entries,
        "user_messages_total": bundle.raw_total,
        "available_after_cursor_raw": bundle.raw_total,
        "deduped_after_hash": len(candidates),
        "duplicates_removed": bundle.raw_total - len(candidates),
        "unique_hashes": len(unique),
        "new_vs_seed": len(new_vs_seed),
        "clusters": len(cluster_sizes),
        "cluster_sizes": dict(sorted(cluster_sizes.items(), key=lambda kv: -kv[1])),
        "channel_distribution": channel_dist,
        "per_channel_merged": dict(sorted(bundle.per_channel.items())),
        "max_cluster_size": max(cluster_sizes.values()) if cluster_sizes else 0,
    }


# ---------------------------------------------------------------- 日报指标（供 reminder_engine）


def digest_metrics(root: str | os.PathLike[str] | None, now: float,
                   environ: Mapping[str, str] | None = None) -> dict[str, Any] | None:
    """供 compose_digest 只读消费：无状态/off 档返回 None（绝不追加空行）。"""
    env = environ if environ is not None else os.environ
    try:
        if mode_of(env) == "off":
            return None
    except KeyError:
        return None
    base = _data_root(root)
    s_dir = state_dir(base, env)
    status = _read_json(s_dir / "status.json")
    if status is None:
        return None
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    tally = _read_json(s_dir / f"tally-{day}.json") or {}
    counts = status.get("counts") or {}
    gate = status.get("gate") or {}
    agreement = gate.get("agreement")
    return {
        "sufficient": status.get("state") == "sufficient",
        "added_today": int(tally.get("added", 0)),
        "light_today": int(tally.get("light", 0)),
        "ceo_today": int(tally.get("ceo", 0)),
        "total": int(counts.get("total", 0)),
        "target": int(status.get("target", params(env)["target_size"])),
        "agreement_pct": (round(float(agreement) * 100) if agreement is not None else None),
        "missing": list(status.get("missing") or []),
    }


# ---------------------------------------------------------------- 自评（静态元数据）


def self_evaluate() -> dict[str, object]:
    """静态元数据：不读库、不联网、不读环境变量。"""
    return {
        "module": MODULE,
        "domain": "evaluation",
        "current_version": VERSION,
        "mode_flag": MODE_FLAG,
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "只通过 light_judge/ceo_judge 两个既有出口调模型（双标 + CEO 裁决），不自建模型客户端",
            "off 档零行为；只读生产库的临时副本；不改人工种子；不给 Sir 发消息",
            "充分性阈值/预算/校准门槛均为可参数化初值，需在真实数据上复核",
        ],
        "defaults": dict(DEFAULTS),
    }
