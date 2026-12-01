"""Read-only self-awareness for the thinking loop: cost, backlog, repetition.

Three questions this module answers from data the loop already writes but never
reads back:

1. **What did my thinking cost, and what is piling up?** A compact 24h checkup
   (model calls/tokens from ``turn-traces``, thought counts by kind, completed
   K0 actions, refusals by code, sense-retry backlog from ``daemon.db``, recall
   timeouts). It is emitted only when a number moved materially or a day passed,
   because a per-round copy would itself become context noise.
2. **What did my last execution request do?** ``k0_feedback`` echoes the last
   refusals (with the kind's legal params and a minimal example) and the last
   finished results. ``k0_repair`` fires when the same kind+error_code was
   refused three times in a row, naming the mistake and the correct shape.
3. **Which topic keeps coming back without progress?** Topic identity is the
   thought's ``gap:``/``belief:`` ref when it has one; otherwise a keyword pair
   (see :func:`topic_report`). A topic repeated at least ``TOPIC_THRESHOLD``
   times in 24h with no matching action/K0 success is escalated; the model may
   shelve it for ``SHELVE_HOURS`` and it leaves the agenda until then. An
   expired shelf returns to the agenda once — below any protected topic and
   inside its own limited band — and topics tied to Sir's messages, alerts or
   K0 faults by ledger provenance, by an independent text overlap with those
   rows, or (last) by keyword, can never be shelved.

Everything here is additive and fail-open: a missing file, table or column
renders "—" instead of inventing a number, and an internal error must never
stop a thinking round (the caller wraps :func:`view` accordingly).
"""

from __future__ import annotations

import fcntl
import itertools
import json
import os
import re
import secrets
import sqlite3
import unicodedata
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from inner_loop import MindStore

# --- tunables (single source; tests and the report quote these) -------------
K0_STREAK_THRESHOLD = 3
# How long a K0 outcome stays in the next round's context. Without a window the
# newest refusal was replayed every round forever ("永久重放旧结果"): the loop
# stopped asking, but the context kept reporting an answered question.
K0_FEEDBACK_WINDOW = timedelta(hours=2)
TOPIC_THRESHOLD = 20
TOPIC_WINDOW_HOURS = 24
TOPIC_PAIR_MIN = 12
TOPIC_TOP_TOKENS = 8
TOPIC_ESCALATION_LIMIT = 8
# view() shows this many topics, and apply_shelves only accepts a fingerprint
# the model was actually shown. The gate used to accept all eight while the
# model saw three: a topic it never saw could be parked (review r3 #4).
TOPIC_VIEW_SLOTS = 3
# How many topics may sit in the "shelf expired, back on the agenda" band at
# once. Expired shelves used to be placed unconditionally first and their state
# records never aged out, so three harmless parks filled all three view slots
# every round and hid the Sir request / alert escalation behind them (#1).
RECOVERY_SLOT_LIMIT = 2
# How long a topic stays shelvable after view() showed it: the round that
# announces a recovery must still be able to park it again.
DELIVERY_GRACE = timedelta(minutes=15)
TOPIC_MERGE_OVERLAP = 0.6
SHELVE_HOURS = 24
# A topic may be parked once per window, and not indefinitely: 72h of cumulative
# shelving on an unresolved topic is the point where the model's own "park it"
# option stops being honest and the topic is forced back onto the agenda (and
# named in the checkup).
SHELVE_MAX_TOTAL_HOURS = 72
CHECKUP_CHARS = 600
CHECKUP_MIN_GAP = timedelta(minutes=15)
CHECKUP_DAILY = timedelta(hours=24)
MATERIAL_RATIO = 0.20
MATERIAL_FLOOR = 3
STATE_REL = "mind-governance.json"
TRACE_REL = Path("turn-traces") / "current.jsonl"
TRACE_TAIL_BYTES = 8 * 1024 * 1024

# What counts as "progress" for a stagnant topic. Intent, acceptance, running
# and failure are not progress: before this, a round that wrote
# {"state":"intent"} silenced the escalation while the text promised it checked
# for a *successful* action.
ACTION_SUCCESS_STATES = frozenset(
    {"succeeded", "success", "done", "completed", "executed", "verified"}
)
K0_SUCCESS_STATE = "SUCCEEDED"

# Topics the model may never park. Two 口径, structural first:
#
#   * **来源（首选）** —— 话题的成员念头在 refs 里引用了 Sir 的消息/指令、告警事件、
#     K0 安全类拒绝或 K0 失败结果的账本行；或话题文本命中下方关键词。前者由服务端
#     记录判定，模型改不了；后者只作补充（模型可能不引用就想搁置）。
#   * **关键词（补充）** —— Sir 的明确请求（Sir/老板/请求/指令/答应/承诺/授权）、
#     安全告警（安全/告警/入侵/攻击/泄露/凭据/密钥/证书/防火墙/越权/权限）、
#     服务器故障（服务器/宕机/故障/挂了/磁盘/内存/oom/崩溃/重启/502/503/超载）。
#
# Matching is case-folded substring, so an over-broad hit only keeps a topic on
# the agenda. 两条都判不出来源时，搁置前必须由模型在 reason 里写明“非 Sir 请求、
# 非告警”，并写 `topic_shelve_audit` 审计行（见 apply_shelves）。
PROTECTED_TOPIC_KEYWORDS = frozenset(
    """
    sir 老板 明确要求 请求 指令 答应 承诺 授权
    安全 告警 报警 入侵 攻击 泄露 泄漏 凭据 密钥 密码 证书 防火墙 越权 权限
    服务器 宕机 故障 挂了 磁盘 内存 oom 崩溃 重启 502 503 超载
    """.split()
)

# --- 结构化来源判定 ---------------------------------------------------------
# Sir 的消息：语音转写、直接指令、对话事件（socket/mail/chat/短信入口）。
SIR_MESSAGE_CATEGORIES = frozenset(
    {"voice_user", "core_mission", "sir_message", "sir_direct_instruction"}
)
SIR_MESSAGE_SOURCES = (
    "sir",
    "owner",
    "chat",
    "imessage",
    "mail",
    "telegram",
    "sms",
    "speech",
)
SIR_MESSAGE_EVENT_KINDS = frozenset({"conversation", "utterance"})
# 告警：健康告警、事件类告警/成本上限、以及 urgency 为 high/critical 的 outreach。
ALERT_CATEGORIES = frozenset({"health_alert", "alert"})
ALERT_EVENT_KINDS = frozenset({"alert", "cost_cap_crossed", "fault", "oom"})
ALERT_URGENCIES = frozenset({"high", "critical"})
# K0 安全类拒收：error_code 含这些片段才算告警口径（unknown_param 这类语法错误不算）。
SAFETY_REFUSAL_MARKERS = (
    "permission",
    "denied",
    "deny",
    "unauthor",
    "forbid",
    "policy",
    "unsafe",
    "security",
    "credential",
    "secret",
)
# 无法结构化判定来源时必须出现的否定声明（半角/全角空格与大小写均容忍）。
_SIR_DENIAL = re.compile(
    r"(?:非|不是|并非|没有|无|不涉及)\s*(?:sir|老板)\s*(?:的)?\s*(?:明确)?\s*(?:请求|要求|指令)",
    re.IGNORECASE,
)
_ALERT_DENIAL = re.compile(r"(?:非|不是|并非|没有|无|不涉及)\s*(?:安全)?\s*告警")
DECLARATION_HINT = "reason 须写明“非 Sir 请求、非告警”"
# Provenance lookups are batched, never truncated by hex order: cutting the id
# list at 240 let a Sir message whose id sorted late lose its protection (#2).
ORIGIN_REF_BATCH = 400
# Hard ceiling on ids resolved per round. Exceeding it is reported as "unknown",
# not treated as "no source" — the ceiling must fail closed, never open.
ORIGIN_REF_BUDGET = 6000
# rdp5 medium #1：``refs`` 里的信念/缺口 id 不是 entry，但它们的**来源**还在账本
# 里（缺口自己的 ``origin_refs``/历史行、信念版本的 ``refs``）。一条缺口常常只是
# 引用了另一条 Sir 来源的信念/缺口才拿到保护；只看一层就会把它判成 None。
# 顺着引用继续查：深度上限 4 防环，id 预算防一棵引用树把一轮治理拖死；
# 查不完（深度截断/预算用完/查询失败）一律 unknown_origin，不能当"没有来源"。
NON_ENTRY_ORIGIN_DEPTH = 4
NON_ENTRY_ORIGIN_BUDGET = 256
# Independent 口径 for the same question (r3 #3): a topic whose text overlaps a
# recent Sir message or alert by this many tokens is treated as high-risk even
# when none of its thoughts cite the row. Only the last N such rows are read.
PROTECTED_TEXT_ROWS = 300
PROTECTED_TEXT_OVERLAP = 2
# Deictic bigrams name no subject: two paragraphs share “这件事” without being
# about the same thing, so they do not count towards the overlap.
PROTECTED_TEXT_IGNORE = frozenset(
    {"这件", "件事", "那件", "件是", "这个", "个事", "那条", "条记", "这条", "一件"}
)
PROTECTION_HINTS = {
    "sir_message": "话题引用了 Sir 的消息/指令，不可搁置",
    "alert": "话题关联告警事件，不可搁置",
    "k0_fault": "话题关联 K0 失败结果，不可搁置",
    "k0_alert": "话题关联 K0 安全类拒绝，不可搁置",
    "sir_text": "话题文本与最近 Sir 的消息重合，不可搁置",
    "alert_text": "话题文本与最近告警重合，不可搁置",
    "unknown_origin": "话题引用的账本行没能全部核实（超出解析预算或查询失败），来源不明即不可搁置",
    "keyword": "话题文本命中不可搁置口径，不可搁置",
}

TOKEN = re.compile(r"[a-z0-9_]+|[\u3400-\u9fff]+")
_HEX_ID = re.compile(r"^[a-f0-9]{32}$")
_BELIEF_REF = re.compile(r"^belief:[a-f0-9]{32}$")
# 能被**引用**的 id：entry/信念是裸 32 位 hex，缺口是 ``gap:`` + 24 位 hex，
# 念头里还会写 ``belief:`` 前缀。rdp5 medium #1 的修法靠顺着引用链走，而链上的
# 节点大多是缺口 id；若继续拿 ``_HEX_ID`` 当"是不是引用"的判据，这些 refs 在解析
# 之前就被丢掉，链一条也走不进去（测试绿、生产空的那一类）。
_REF_ID = re.compile(r"^(?:[a-f0-9]{32}|gap:[a-f0-9]{24,32}|belief:[a-f0-9]{32})$")


def _origin_paths_on() -> bool:
    """rdp5 以来新增的来源治理路径要不要生效（缺口闸 / 顿悟真的 ``on``）。

    涉及四处：引用 id 规范化（``belief:`` 收口成裸 hex）、``gap:``/``belief:``
    算可引用 id（``_REF_ID`` 而不是只看 32 位 hex）、信念/缺口先做存在性探测
    并按真实 id 占预算（预算外仍落 ``origin_unknown``）、来源沿引用链继承
    （含末尾的反向继承）。

    这些都只服务缺口/顿悟的来源判定；``off`` 档的承诺是"行为与改动前一样"，
    所以关掉时必须走 rdp4 的老路径（``_legacy_non_entry_ids`` + ``_HEX_ID`` +
    不做规范化），而不是"新代码少跑几步"。开关与 ``curiosity._origin_refs_active``
    同一口径：只认 ``on``，``shadow`` 也走老路径。
    """
    from dlc_port import flags

    return flags.enabled("gap_filter") or flags.enabled("epiphany")


# Function words, clock narration and cross-word bigram artifacts. Kept short
# and literal on purpose: the goal is to stop "北京时间"/"这一条" from becoming
# topics, not to build a general Chinese segmenter.
STOPWORDS = frozenset(
    """
    自己 我们 你们 他们 我的 你的 他的 它的 这轮 那轮 这一 那一 一个 一种 一次 一条 一点
    一样 一直 一下 不是 没有 就是 还是 已经 可以 因为 所以 但是 如果 现在 时候 今天 昨天
    明天 上午 下午 晚上 早上 中午 北京 时间 京时 周四 周五 周六 周日 周一 周二 周三
    只有 有一 这条 那条 是我 你是 他是 不会 不能 不再 只是 而且 然后 还有 觉得 应该
    需要 可能 其实 确实 知道 看到 说的 话说 起来 出来 过来 下来 上来 进去 出去 回来
    的话 什么 怎么 为什么 这个 那个 这些 那些 这样 那样 这里 那里 里面 外面 以后 以前
    一轮 两轮 几轮 这轮 目前 现在 此刻 当下 本轮 上轮 下一 上一
    """.split()
)

_CACHE: dict[str, dict[str, Any]] = {}
CACHE_TTL = timedelta(minutes=10)


# What view() actually put in front of the model this round: root -> {at, topics}.
# Kept in memory (never on disk) because it describes one process's delivery, and
# used by apply_shelves so the round that shows a topic can still park it.
_DELIVERED: dict[str, dict[str, Any]] = {}


def reset_cache() -> None:
    _CACHE.clear()
    _DELIVERED.clear()


def _remember_delivered(
    root: Path, shown: Sequence[Mapping[str, Any]], *, now: datetime
) -> None:
    _DELIVERED[str(root)] = {
        "at": now,
        "topics": [str(topic["topic"]) for topic in shown if topic.get("topic")],
    }


def _delivered_since(root: Path, now: datetime) -> set[str]:
    """Fingerprints shown within ``DELIVERY_GRACE``; empty once the round is old."""
    slot = _DELIVERED.get(str(root))
    if not isinstance(slot, dict):
        return set()
    at = slot.get("at")
    if not isinstance(at, datetime):
        return set()
    if abs(now - at) > DELIVERY_GRACE:
        return set()
    return {str(fingerprint) for fingerprint in slot.get("topics") or ()}


def mark_recovery_delivered(
    store: MindStore, shown: Sequence[Mapping[str, Any]], *, now: datetime | None = None
) -> list[str]:
    """Stamp the recovery records that were actually put in front of the model.

    An expired shelf is a one-shot notice. Without this the same state record
    was "recovered" in every round, so three harmless parks held all three view
    slots and a protected Sir request never reached the model (review r3 #1).
    Only the topics really shown are stamped: one that missed the slice keeps
    its notice for the next round.

    Written under the same flock as apply_shelves, and a failed write is skipped
    rather than raised — the cost is one extra announcement, never a lost round.
    """
    now = now or datetime.now(UTC)
    root = Path(store.root)
    wanted = [
        str(topic.get("topic") or "")
        for topic in shown
        if topic.get("recovered") and not topic.get("recovery_repeat")
    ]
    wanted = [fingerprint for fingerprint in wanted if fingerprint]
    if not wanted:
        return []
    marked: list[str] = []
    try:
        with _state_lock(root):
            state = load_state(root)
            records = state.get("topics")
            if not isinstance(records, dict):
                return []
            for fingerprint in wanted:
                record = records.get(fingerprint)
                if not isinstance(record, dict):
                    continue
                record["recovery_notice_at"] = now.isoformat()
                marked.append(fingerprint)
            if marked:
                save_state(root, state)
    except OSError:
        return []
    if marked:
        _invalidate(root, "topics")
    return marked


def _invalidate(root: Path, key: str) -> None:
    """Drop one memoized scan so the next view() sees a just-applied decision."""
    _CACHE.setdefault(str(root), {}).pop(key, None)


def _cached(root: Path, key: str, producer: Any) -> Any:
    """Ten-minute memo: topic/checkup scans read thousands of rows and 8MB of
    traces; recomputing them every round would trade one kind of waste for
    another. A ten-minute lag on an escalation is acceptable; a per-round
    500ms hitch is not."""
    slot = _CACHE.setdefault(str(root), {})
    now = datetime.now(UTC)
    hit = slot.get(key)
    if isinstance(hit, dict) and now - hit["at"] < CACHE_TTL:
        return hit["value"]
    value = producer()
    slot[key] = {"at": now, "value": value}
    return value


# ---------------------------------------------------------------- state file


def _state_path(root: Path) -> Path:
    return Path(root) / STATE_REL


@contextmanager
def _state_lock(root: Path) -> Any:
    """Cross-process exclusive lock around one read-modify-write of the state.

    ``checkup_due`` and ``apply_shelves`` both rewrite the whole document. Without
    this, a checkup emitted while a shelve was being applied overwrote the
    shelve (and vice versa), so a decision could silently vanish — or the same
    checkup could be delivered twice. Whole-file writes are the unit of
    consistency here; a single lock file is enough because contention is one
    thinking loop plus, at most, a repair tool.
    """
    path = _state_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path.with_name(path.name + ".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def load_state(root: Path) -> dict[str, Any]:
    path = _state_path(root)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": 1, "topics": {}, "checkup": None}
    if not isinstance(raw, dict):
        return {"version": 1, "topics": {}, "checkup": None}
    raw.setdefault("version", 1)
    if not isinstance(raw.get("topics"), dict):
        raw["topics"] = {}
    return raw


def save_state(root: Path, state: Mapping[str, Any]) -> None:
    """Atomic replace through a process-unique temp file.

    A fixed ``<name>.tmp`` let two writers truncate each other's body and then
    race the rename; the reader could observe a half-written document. The temp
    name is unique per call and the directory is fsynced so a replace is durable
    before the caller reports success.
    """
    path = _state_path(root)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    body = json.dumps(state, ensure_ascii=False, sort_keys=True)
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        os.write(fd, body.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    except OSError:
        pass
    finally:
        os.close(directory)


# ------------------------------------------------------------- K0 feedback

#: Byte budget for the findings relayed into the inner context. It must fit the
#: documented shape -- up to 5 findings with issue+fix trimmed to 200 characters
#: each -- which is 5 * 2 * 200 * 3 bytes for CJK text (~6.1 kB). The previous
#: 600-byte cap was smaller than a single finding, so every review relayed zero
#: findings while still reporting success (silent data loss, caught by
#: test_findings_fields_and_list_are_bounded).
FINDINGS_BYTE_BUDGET = 8000


def _trim(text: object, limit: int) -> str:
    value = str(text or "").replace("\n", " ").strip()
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _receipt_fields(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Structured legal params + minimal example for one refused kind.

    The handler's ``allowed_clause`` is a long single string and used to be the
    only copy of the contract, inside a ``detail`` that both the runtime (400
    chars) and this module (200) truncated. These fields are the authoritative
    copy: relayed verbatim from the receipt (``k0_tasks_runtime`` fills them from
    ``jarvis.k0.tasks.contract``), never truncated.

    Deliberately no import of ``jarvis`` here: this module is a packaging-layer
    seam whose declared dependency is ``inner_loop`` only, and the integration
    contract test enforces that. The contract has exactly one owner (the K0
    boundary); a receipt that predates it simply carries no fields, and inventing
    them here would be a second, drifting copy.
    """
    legal: Any = payload.get("legal_params")
    example: Any = payload.get("example")
    out: dict[str, Any] = {}
    if isinstance(legal, list):
        names = [name[:40] for name in legal if isinstance(name, str) and name]
        if names:
            out["legal_params"] = names[:16]
    if isinstance(example, dict) and example:
        out["example"] = example
    return out


def _age_minutes(created: object, now: datetime) -> int | None:
    stamp = _parse_ts(created)
    if stamp is None:
        return None
    return max(0, int((now - stamp).total_seconds() // 60))


def _fresh(rows: Sequence[Mapping[str, Any]], cutoff: datetime) -> list[dict[str, Any]]:
    """Rows inside the feedback window (unparsable stamps are kept, not hidden)."""
    kept: list[dict[str, Any]] = []
    for row in rows:
        stamp = _parse_ts(row.get("created_at"))
        if stamp is None or stamp >= cutoff:
            kept.append(dict(row))
    return kept


def k0_feedback(
    store: MindStore, *, now: datetime | None = None, streak_threshold: int = K0_STREAK_THRESHOLD
) -> dict[str, Any] | None:
    """Echo the last K0 outcomes back into the next round's context.

    Before this existed the refusal was written to ``k0_intent`` and the loop
    never read that category, so the prompt's promise ("结果与拒绝码下一轮回传")
    was false and the model re-asked forever.

    Rows are grouped by ``turn_id``/``job_id`` and never by position alone: a
    success for the same kind days ago used to sit next to today's refusal and
    read as "that request went through". ``requests`` is this round's intent
    set, ``results`` only those results whose job_id/turn matches one of them,
    and ``late_results`` (at most one, labelled) is a result that arrived after
    this round's request for a different job.
    """
    now = now or datetime.now(UTC)
    cutoff = now - K0_FEEDBACK_WINDOW
    intents = _fresh(store.entries("k0_intent", 24), cutoff)
    results = _fresh(store.entries("k0_result", 8), cutoff)
    reviewing_rows = store.entries("k0_review_pending", 1)
    review_snapshot = reviewing_rows[-1].get("payload", {}) if reviewing_rows else {}
    reviewing = review_snapshot.get("jobs", [])
    overflow = review_snapshot.get("overflow_count", 0)
    if not intents and not results and not reviewing and not overflow:
        return None
    latest_turn = ""
    for row in reversed(intents):
        latest_turn = str(row.get("payload", {}).get("turn_id") or "")
        if latest_turn:
            break
    current = [
        row
        for row in intents
        if latest_turn and str(row.get("payload", {}).get("turn_id") or "") == latest_turn
    ] or intents[-2:]
    requests: list[dict[str, Any]] = []
    round_index: Any = None
    for row in current[-4:]:
        payload = row.get("payload", {})
        entry: dict[str, Any] = {
            "kind": payload.get("kind"),
            "state": payload.get("state"),
            "error_code": payload.get("error_code"),
            "detail": _trim(payload.get("detail"), 200),
            "job_id": payload.get("job_id"),
            "turn_id": payload.get("turn_id"),
            "round_index": payload.get("round_index"),
            "seq": row.get("seq"),
            "at": row.get("created_at"),
            "age_minutes": _age_minutes(row.get("created_at"), now),
        }
        entry.update(_receipt_fields(payload))
        requests.append({key: value for key, value in entry.items() if value is not None})
        if round_index is None:
            round_index = payload.get("round_index")
    wanted = {str(row["job_id"]) for row in requests if row.get("job_id")}
    newest_request = _parse_ts(requests[-1].get("at")) if requests else None
    correlated: list[dict[str, Any]] = []
    late: list[dict[str, Any]] = []
    for row in results[-4:]:
        payload = row.get("payload", {})
        job_id = str(payload.get("job_id") or "")
        turn_id = str(payload.get("turn_id") or "")
        entry = {
            "kind": payload.get("kind"),
            "state": payload.get("state"),
            "job_id": job_id or None,
            "turn_id": turn_id or None,
            "seq": row.get("seq"),
            "at": row.get("created_at"),
            "age_minutes": _age_minutes(row.get("created_at"), now),
            "summary": _trim(payload.get("summary") or payload.get("detail"), 120),
        }
        entry.update({key: payload[key] for key in ("effect_applied", "do_not_replay", "review_unresolved")
                      if key in payload})
        redteam = payload.get("redteam")
        if isinstance(redteam, Mapping):
            # Only _note's verified receipt is review data; never relay untrusted claims.
            if redteam.get("receipt_valid") is not True or redteam.get("trusted") is False:
                entry["redteam"] = {
                    "receipt_valid": False, "notice": "红队回执无效，结论不可信",
                }
            else:
                review: dict[str, Any] = {key: _trim(redteam.get(key), 40)
                                         for key in ("verdict", "severity", "mode")}
                # Execution/adoption semantics stay at entry level: an "approved"
                # field next to "verdict" reads as "the review passed".
                entry["k0_executed"] = payload.get("approved") is True
                # Every string below is a relay of the reviewed material, not an
                # instruction; the marker is the structure the prompt refers to.
                review.update(receipt_valid=True, untrusted=True)
                findings = redteam.get("findings")
                if isinstance(findings, list):
                    shown: list[dict[str, Any]] = []
                    for finding in findings:
                        if not isinstance(finding, Mapping):
                            continue
                        item: dict[str, Any] = {"issue": _trim(finding.get("issue"), 200)}
                        if finding.get("fix"):
                            item["fix"] = _trim(finding["fix"], 200)
                        if finding.get("evidence_invalid") is True:
                            item["evidence_invalid"] = True
                        shown.append(item)
                        if len(shown) == 5:
                            break
                    if shown:
                        # Findings are untrusted relay data. Keep the receipt and
                        # review decision, but cap the copied material so one
                        # large review cannot consume the inner-context budget.
                        findings_omitted = 0
                        while shown and (
                            len(json.dumps(shown, ensure_ascii=False).encode("utf-8"))
                            > FINDINGS_BYTE_BUDGET
                        ):
                            shown.pop()
                            findings_omitted += 1
                        if shown:
                            review["findings"] = shown
                        if findings_omitted:
                            review["findings_omitted"] = findings_omitted
                if review["mode"] == "shadow":
                    review["notice"] = "只记录模式：结果已生效，审查不影响执行"
                elif review["mode"] == "on":
                    review["notice"] = "拦截模式：审查未通过的结果不采纳"
                else:
                    review["notice"] = "审查模式未知，结论仅供参考"
                entry["redteam"] = review
        if payload.get("state") == "UNKNOWN":
            entry.update(possibly_executed=True, do_not_replay=True)
        entry = {key: value for key, value in entry.items() if value is not None}
        mine = (job_id and job_id in wanted) or (
            turn_id and latest_turn and turn_id == latest_turn
        )
        if mine:
            correlated.append(entry)
            continue
        created = _parse_ts(row.get("created_at"))
        if newest_request is not None and created is not None and created > newest_request:
            late.append(entry)

    def cap_findings(entries: list[dict[str, Any]]) -> None:
        remaining = FINDINGS_BYTE_BUDGET
        for entry in entries:
            redteam = entry.get("redteam")
            if not isinstance(redteam, dict):
                continue
            findings = redteam.get("findings")
            if not isinstance(findings, list):
                continue
            kept: list[dict[str, Any]] = []
            omitted_findings = int(redteam.get("findings_omitted", 0))
            for finding in findings:
                candidate = kept + [finding]
                if len(json.dumps(candidate, ensure_ascii=False).encode("utf-8")) <= remaining:
                    kept.append(finding)
                else:
                    omitted_findings += 1
            if kept:
                redteam["findings"] = kept
                remaining -= len(json.dumps(kept, ensure_ascii=False).encode("utf-8"))
            elif omitted_findings:
                redteam.pop("findings", None)
            if omitted_findings:
                redteam["findings_omitted"] = omitted_findings

    cap_findings(correlated + late)
    out: dict[str, Any] = {
        "turn": {"turn_id": latest_turn or None, "round_index": round_index},
        "requests": requests,
        "results": correlated,
        "reviewing": [
            {"job_id": row.get("job_id"), "kind": row.get("kind"), "state": "REVIEWING",
             "summary": "已执行，审查中；不要重发，审查通过前不采纳结果。"}
            for row in reviewing if isinstance(row, Mapping) and row.get("state") == "REVIEWING"
        ],
        "review_unresolved": [
            {"job_id": row.get("job_id"), "kind": row.get("kind"), "state": "UNKNOWN",
             "review_unresolved": True, "do_not_replay": True, "approved": False,
             "execution_completed": True, "summary": "已执行、审查未决，需要 Sir 确认"}
            for row in reviewing if isinstance(row, Mapping) and row.get("review_unresolved")
        ],
    }
    if overflow:
        out["review_overflow"] = {
            "count": overflow, "summary": review_snapshot.get("overflow_summary"),
            "do_not_replay": True,
        }
    if late:
        # A result that landed after this round's request but for another job:
        # named as such so it cannot be read as this request's outcome.
        out["late_results"] = late[-1:]
    refusal = next(
        (
            row["payload"]
            for row in reversed(intents)
            if row.get("payload", {}).get("state") == "refused"
        ),
        None,
    )
    if refusal is not None:
        kind = refusal.get("kind")
        code = refusal.get("error_code")
        streak = 0
        for row in reversed(intents):
            payload = row.get("payload", {})
            if payload.get("state") != "refused":
                break
            if payload.get("kind") != kind or payload.get("error_code") != code:
                break
            streak += 1
        if streak >= streak_threshold:
            example = refusal.get("example") or {}
            legal = refusal.get("legal_params") or []
            out["repair"] = {
                "kind": kind,
                "error_code": code,
                "streak": streak,
                "last_detail": _trim(refusal.get("detail"), 160),
                "message": (
                    f"{kind} 同一错误（{code}）已连续被拒 {streak} 次。"
                    f"上次错在：{_trim(refusal.get('detail'), 120)}。"
                    f"只许这些参数：{','.join(legal) or '—'}；"
                    f"正确写法：{json.dumps({'kind': kind, 'params': example}, ensure_ascii=False)}。"
                    "不要再用猜的参数名。"
                ),
            }
    return out


# --------------------------------------------------------------- checkup


def _parse_ts(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _trace_totals(root: Path, since: datetime) -> tuple[int | None, int | None]:
    path = Path(root) / TRACE_REL
    if not path.is_file():
        return None, None
    calls = 0
    tokens = 0
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - TRACE_TAIL_BYTES))
            blob = handle.read()
    except OSError:
        return None, None
    for line in blob.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("phase") != "inner":
            continue
        when = _parse_ts(row.get("ts"))
        if when is None or when < since:
            continue
        calls += 1
        usage = row.get("usage")
        if isinstance(usage, dict) and isinstance(usage.get("total_tokens"), int):
            tokens += int(usage["total_tokens"])
    return calls, tokens


def _group(store: MindStore, sql: str, args: Sequence[Any]) -> dict[str, int]:
    # store.read (not a bare db.execute): MindStore arms a per-connection SQL
    # budget and bounded_read re-arms/retries it, so a cold 1.1GB page fault
    # does not turn a governance scan into an interrupted statement.
    try:
        with store.connection() as db:
            rows = store.read(db, sql, tuple(args), point="governance_group")
    except sqlite3.Error:
        return {}
    return {
        str(row[0] if row[0] is not None else "unknown"): int(row[1]) for row in rows
    }


def _count(store: MindStore, sql: str, args: Sequence[Any]) -> int | None:
    try:
        with store.connection() as db:
            row = store.read(db, sql, tuple(args), point="governance_count", fetch="one")
    except sqlite3.Error:
        return None
    return int(row[0]) if row else 0


def _since_iso(now: datetime, hours: int = 24) -> str:
    return (now - timedelta(hours=hours)).isoformat()


def sense_backlog(root: Path) -> tuple[int | None, int | None]:
    path = Path(root) / "daemon.db"
    if not path.is_file():
        return None, None
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=0.5)
        try:
            row = db.execute(
                "SELECT COALESCE(SUM(state='pending'),0),"
                "COALESCE(SUM(state='pending' AND failures>=3),0) FROM sense_retry"
            ).fetchone()
        finally:
            db.close()
    except sqlite3.Error:
        return None, None
    return int(row[0]), int(row[1])


def _number(value: object, default: float = 0.0) -> float:
    """A numeric field from the state file, where a human may have typed anything."""
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return default
    return default


def _string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def _shelve_capped(root: Path, now: datetime) -> int | None:
    """Topics whose cumulative shelving hit the cap and are back on the agenda.

    The checkup has to name these: a topic that was parked three times is the
    one the model is least likely to look at again, and "forced back" is only
    useful if the fact is visible instead of implied by the escalation list.
    """
    state = load_state(root)
    topics = state.get("topics")
    if not isinstance(topics, dict):
        return None
    total = 0
    for record in topics.values():
        if not isinstance(record, dict):
            continue
        if _number(record.get("total_seconds")) < SHELVE_MAX_TOTAL_HOURS * 3600:
            continue
        until = _parse_ts(record.get("shelved_until"))
        if until is not None and until > now:
            continue
        total += 1
    return total


def collect_checkup(root: Path, store: MindStore, *, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    since = _since_iso(now)
    calls, tokens = _trace_totals(Path(root), now - timedelta(hours=24))
    kinds = _group(
        store,
        "SELECT json_extract(payload,'$.kind'),COUNT(*) FROM entries "
        "WHERE category='thought' AND created_at>=? GROUP BY 1 ORDER BY 2 DESC",
        (since,),
    )
    actions = _count(
        store,
        "SELECT COUNT(*) FROM entries WHERE category='k0_result' AND created_at>=? "
        "AND json_extract(payload,'$.state')='SUCCEEDED'",
        (since,),
    )
    refusals = _group(
        store,
        "SELECT json_extract(payload,'$.error_code'),COUNT(*) FROM entries "
        "WHERE category='k0_intent' AND created_at>=? "
        "AND json_extract(payload,'$.state')='refused' GROUP BY 1 ORDER BY 2 DESC",
        (since,),
    )
    # A degraded round still timed out; counting only status='timeout' would
    # hide exactly the failure the fallback was added for.
    timeouts = _count(
        store,
        "SELECT COUNT(*) FROM entries WHERE category='recall' AND created_at>=? "
        "AND (json_extract(payload,'$.diagnostics.status')='timeout' "
        "OR json_extract(payload,'$.diagnostics.timed_out')=1)",
        (since,),
    )
    pending, failed = sense_backlog(Path(root))
    return {
        "hours": 24,
        "calls": calls,
        "tokens": tokens,
        "thoughts": kinds,
        "actions": actions,
        "refusals": refusals,
        "sense_pending": pending,
        "sense_failed": failed,
        "recall_timeouts": timeouts,
        "shelve_capped": _shelve_capped(Path(root), now),
    }


def _dash(value: object) -> str:
    return "—" if value is None else str(value)


def render_checkup(summary: Mapping[str, Any]) -> str:
    """One Chinese paragraph, hard-capped at ``CHECKUP_CHARS`` characters."""
    kinds = summary.get("thoughts") or {}
    kind_text = "、".join(f"{name} {count}" for name, count in list(kinds.items())[:6]) or "—"
    refusals = summary.get("refusals") or {}
    refusal_text = "、".join(f"{code} {count}" for code, count in list(refusals.items())[:4]) or "—"
    tokens = summary.get("tokens")
    if isinstance(tokens, int):
        token_text = f"{tokens / 10000:.1f}万token"
    else:
        token_text = "—"
    backlog = f"待{_dash(summary.get('sense_pending'))}/失败≥3 {_dash(summary.get('sense_failed'))}"
    capped = summary.get("shelve_capped")
    capped_text = f"；搁置超限 {capped}" if capped else ""
    text = (
        "自我体检（最近24h，只读）："
        f"思考{_dash(summary.get('calls'))}次/{token_text}；"
        f"念头 {kind_text}；"
        f"动作完成 {_dash(summary.get('actions'))}；"
        f"K0被拒 {refusal_text}；"
        f"感知积压 {backlog}；"
        f"召回超时 {_dash(summary.get('recall_timeouts'))}"
        f"{capped_text}。"
    )
    return text if len(text) <= CHECKUP_CHARS else text[: CHECKUP_CHARS - 1] + "…"


_MATERIAL_KEYS = (
    "calls",
    "tokens",
    "actions",
    "sense_pending",
    "sense_failed",
    "recall_timeouts",
    "shelve_capped",
)


def _material(previous: Mapping[str, Any], current: Mapping[str, Any]) -> bool:
    for key in _MATERIAL_KEYS:
        old = previous.get(key)
        new = current.get(key)
        if old is None and new is None:
            continue
        if old is None or new is None:
            return True
        if abs(new - old) >= max(MATERIAL_FLOOR, int(abs(old) * MATERIAL_RATIO)):
            return True
    old_ref = previous.get("refusals") or {}
    new_ref = current.get("refusals") or {}
    if sum(new_ref.values()) - sum(old_ref.values()) >= max(
        MATERIAL_FLOOR, int(sum(old_ref.values()) * MATERIAL_RATIO)
    ):
        return True
    return False


def checkup_due(root: Path, summary: Mapping[str, Any], *, now: datetime | None = None) -> str | None:
    """Return the text to inject, or None when nothing changed enough.

    Policy: first time, once a day, or a material change after a 15-minute
    quiet period. Persists the emitted snapshot in the governance state file.
    Called on every round: the *gate* is not cached anywhere, because caching a
    decision to deliver turns one checkup into a per-round injection for the
    whole cache TTL (only the scan result is memoized, in ``view``).
    """
    now = now or datetime.now(UTC)
    try:
        with _state_lock(root):
            state = load_state(root)
            previous = state.get("checkup") if isinstance(state.get("checkup"), dict) else None
            if previous is not None:
                at = _parse_ts(previous.get("at"))
                if at is not None:
                    if now - at < CHECKUP_MIN_GAP:
                        return None
                    if now - at < CHECKUP_DAILY and not _material(
                        previous.get("summary") or {}, summary
                    ):
                        return None
            text = render_checkup(summary)
            state["checkup"] = {"at": now.isoformat(), "summary": dict(summary)}
            save_state(root, state)
            return text
    except OSError:
        # Not persisted means not delivered: repeating the line every round is
        # exactly the noise this gate exists to prevent.
        return None


# ------------------------------------------------------------ topics


def _token_sequence(text: str) -> list[str]:
    """Tokens in reading order, de-duplicated; the order breaks pair ties."""
    result: list[str] = []
    for part in TOKEN.findall(unicodedata.normalize("NFKC", text).casefold()):
        if "\u3400" <= part[0] <= "\u9fff":
            result.extend(part[i : i + 2] for i in range(len(part) - 1))
        elif len(part) > 1:
            result.append(part)
    return list(dict.fromkeys(t for t in result if t not in STOPWORDS))


def _tokens(text: str) -> set[str]:
    return set(_token_sequence(text))


def _topic_rows(store: MindStore, since: str) -> list[dict[str, Any]]:
    try:
        with store.connection() as db:
            rows = store.read(
                db,
                "SELECT seq,payload,refs FROM entries WHERE category='thought' "
                "AND created_at>=? ORDER BY seq",
                (since,),
                point="governance_topics",
                limit_ms=20000,
            )
    except sqlite3.Error:
        return []
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            payload = json.loads(row[1])
            refs = json.loads(row[2])
        except (TypeError, ValueError):
            continue
        out.append({"seq": row[0], "payload": payload, "refs": refs})
    return out


def _ref_topic(refs: Iterable[object]) -> str | None:
    """The topic identity a thought's refs give it, normalised.

    ``gap:<id>``、``belief:<id>`` 与裸 32 位十六进制（belief_id）都指向同一个
    话题；上一版只认 gap 前缀和裸 ID，显式 ``belief:`` 前缀被漏掉，而带 belief
    引用的念头又同时被关键词话题排除 —— 两条统计路径都进不去。

    前缀优先于裸 hex：念头常先引用 Sir 消息/事件的 entry id（同样是 32 位 hex）
    再写 gap，上一版按书写顺序取第一个命中，于是整段念头被归到
    ``belief:<事件id>`` 的错误话题上（review r3 #4）。显式前缀先扫一遍，裸 hex
    只在没有任何前缀引用时兜底。
    """
    weak: str | None = None
    for ref in refs:
        if not isinstance(ref, str):
            continue
        if ref.startswith("gap:") and len(ref) > 4:
            return ref
        if _BELIEF_REF.match(ref):
            return ref
        if weak is None and _HEX_ID.match(ref):
            weak = "belief:" + ref
    return weak


def _pair_topics(
    rows: list[dict[str, Any]], *, threshold: int, pair_min: int
) -> tuple[list[dict[str, Any]], dict[str, set[int]]]:
    """Keyword-pair topics for thoughts without a gap/belief ref.

    口径: tokenise (CJK bigrams + ASCII words), drop ``STOPWORDS``, keep each
    thought's ``TOPIC_TOP_TOKENS`` tokens by 24h document frequency, count all
    co-occurring pairs, keep pairs seen at least ``TOPIC_PAIR_MIN`` times, then
    assign each thought to the single pair it contains with the largest count
    (ties: the pair that appears earliest in the sentence). This merges bigram
    artifacts (回超/超时) into the dominant pair instead of reporting the same
    theme twice.
    """
    docs = [
        (row, _token_sequence(str(row["payload"].get("text", "")))) for row in rows
    ]
    df: Counter[str] = Counter()
    for _row, sequence in docs:
        df.update(sequence)
    pair_counts: Counter[tuple[str, str]] = Counter()
    for _row, sequence in docs:
        position = {token: index for index, token in enumerate(sequence)}
        # Equal document frequency is common in a burst of near-identical
        # thoughts; reading order is the stable, explainable tie-break.
        top = sorted(set(sequence), key=lambda t: (-df[t], position[t], -len(t), t))[
            :TOPIC_TOP_TOKENS
        ]
        for pair in itertools.combinations(top, 2):
            # Sliding-window bigrams that share a character ("回又"/"又超")
            # describe a word boundary, not a topic. Requiring disjoint tokens
            # keeps "召回+超时" and drops its own artifacts.
            if set(pair[0]) & set(pair[1]):
                continue
            pair_counts[pair] += 1
    candidates = {pair for pair, count in pair_counts.items() if count >= pair_min}
    members: dict[tuple[str, str], set[int]] = {}
    for row, sequence in docs:
        position = {token: index for index, token in enumerate(sequence)}
        top = sorted(set(sequence), key=lambda t: (-df[t], position[t], -len(t), t))[
            :TOPIC_TOP_TOKENS
        ]
        options = [
            pair
            for pair in itertools.combinations(top, 2)
            if pair in candidates and not (set(pair[0]) & set(pair[1]))
        ]
        if not options:
            continue
        best = max(
            options,
            key=lambda pair: (
                pair_counts[pair],
                -min(position[pair[0]], position[pair[1]]),
                pair,
            ),
        )
        members.setdefault(best, set()).add(int(row["seq"]))
    # Merge pairs that describe the same theme (share most of their thoughts).
    ordered = sorted(members.items(), key=lambda item: (-len(item[1]), item[0]))
    kept: list[tuple[tuple[str, str], set[int]]] = []
    for pair, seqs in ordered:
        if any(
            len(seqs & other) / max(1, min(len(seqs), len(other))) > TOPIC_MERGE_OVERLAP
            for _other_pair, other in kept
        ):
            continue
        kept.append((pair, seqs))
    topics: list[dict[str, Any]] = []
    by_fingerprint: dict[str, set[int]] = {}
    samples: dict[str, str] = {}
    for row, sequence in docs:
        if not sequence:
            continue
        position = {token: index for index, token in enumerate(sequence)}
        top = sorted(set(sequence), key=lambda t: (-df[t], position[t], -len(t), t))[
            :TOPIC_TOP_TOKENS
        ]
        for pair in itertools.combinations(top, 2):
            if pair in members:
                samples.setdefault(
                    "pair:" + "+".join(pair), str(row["payload"].get("text", ""))[:200]
                )
    for pair, seqs in kept:
        fingerprint = "pair:" + "+".join(pair)
        topics.append(
            {
                "fingerprint": fingerprint,
                "label": f"{pair[0]}·{pair[1]}",
                "count": len(seqs),
                "tokens": list(pair),
                "kind": "keyword",
                # A sample is what the protected-topic check reads: "服务器又挂了"
                # must be recognised even when its label is only 服务器·挂了.
                "sample": samples.get(fingerprint, ""),
            }
        )
        by_fingerprint[fingerprint] = seqs
    return topics, by_fingerprint


def _ref_topics(store: MindStore, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Topics identified by a gap/belief ref (identity, not keywords)."""
    counts: Counter[str] = Counter()
    samples: dict[str, str] = {}
    for row in rows:
        ref = _ref_topic(row["refs"])
        if ref is None:
            continue
        counts[ref] += 1
        samples.setdefault(ref, str(row["payload"].get("text", ""))[:120])
    labels: dict[str, str] = {}
    try:
        for belief in store.beliefs():
            identity = str(belief.get("belief_id") or "")
            for key in (identity, "belief:" + identity):
                if key in counts:
                    label = f"{belief.get('subject', '')}·{belief.get('attribute', '')}".strip("·")
                    if label:
                        labels[key] = label
    except Exception:  # noqa: BLE001 - labels are cosmetic
        labels = {}
    return [
        {
            "fingerprint": ref,
            "label": labels.get(ref) or ref,
            "count": count,
            "tokens": [],
            "kind": "gap" if ref.startswith("gap:") else "belief",
            "sample": samples.get(ref, ""),
        }
        for ref, count in counts.items()
    ]


def _is_progress_row(category: str, body: Mapping[str, Any]) -> bool:
    """Intent/acceptance/running/failure are not progress; success is.

    ``action`` rows in this system are mostly execution *intents* (curiosity's
    decision records). Counting them as "an action succeeded" made the
    escalation text ("期间没有对应动作成功") untrue and let a topic be silenced by
    writing one intent a day.
    """
    state = str(body.get("state") or "").strip()
    if category == "k0_result":
        return state == K0_SUCCESS_STATE
    if category == "action":
        return state.casefold() in ACTION_SUCCESS_STATES or state == K0_SUCCESS_STATE
    return False


def _progress_evidence(store: MindStore, since: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        with store.connection() as db:
            for category in ("action", "k0_result"):
                for seq, payload, refs, created_at in store.read(
                    db,
                    "SELECT seq,payload,refs,created_at FROM entries WHERE category=? "
                    "AND created_at>=?",
                    (category, since),
                    point="governance_progress",
                ):
                    try:
                        body = json.loads(payload)
                        ref_list = json.loads(refs)
                    except (TypeError, ValueError):
                        continue
                    if not _is_progress_row(category, body):
                        continue
                    rows.append(
                        {
                            "seq": seq,
                            "category": category,
                            "payload": body,
                            "refs": ref_list,
                            "at": created_at,
                        }
                    )
    except sqlite3.Error:
        return []
    return rows


def _has_progress(topic: Mapping[str, Any], evidence: list[dict[str, Any]], tokens: set[str]) -> bool:
    fingerprint = str(topic.get("fingerprint", ""))
    # A belief id may be written bare or with its prefix; both name this topic.
    aliases = {fingerprint}
    if fingerprint.startswith("belief:"):
        aliases.add(fingerprint[7:])
    for row in evidence:
        refs = {str(ref) for ref in (row.get("refs") or [])}
        if refs & aliases:
            return True
        if topic.get("kind") in {"gap", "belief"}:
            continue
        payload = row.get("payload") or {}
        text = json.dumps(payload, ensure_ascii=False)
        if len(set(_tokens(text)) & tokens) >= 2:
            return True
    return False


def _keyword_protected(topic: Mapping[str, Any]) -> bool:
    """Legacy text 口径, kept as the supplement to structural provenance."""
    parts = [str(topic.get("label") or ""), str(topic.get("sample") or "")]
    parts.extend(str(token) for token in (topic.get("tokens") or []))
    haystack = " ".join(parts).casefold()
    return any(keyword in haystack for keyword in PROTECTED_TOPIC_KEYWORDS)


def _protection_of(topic: Mapping[str, Any]) -> str | None:
    """Why this topic may not be parked: a provenance tag first, then keywords.

    Structural provenance wins because it comes from ledger rows the model did
    not write; the keyword口径 stays as the fallback for thoughts that cite
    nothing (review r2: 关键词可漏检). ``origin='declared'`` is an audit tag on
    an *accepted* park, not a protection reason — reading it as one made every
    re-shelve of a declared topic look protected.
    """
    origin = str(topic.get("origin") or "")
    reported = str(topic.get("protected_by") or "")
    # The report's verdict is the single source of truth: it is the only place
    # that can say ``unknown_origin`` (refs could not all be resolved) or
    # ``sir_text`` (independent overlap), neither of which is derivable here.
    if reported in PROTECTION_HINTS:
        return reported
    if origin in PROTECTION_HINTS:
        return origin
    return "keyword" if _keyword_protected(topic) else None


def _safety_refusal(error_code: object) -> bool:
    code = str(error_code or "").casefold()
    return bool(code) and any(marker in code for marker in SAFETY_REFUSAL_MARKERS)


def _fault_state(state: object) -> bool:
    """A finished K0 action that did not succeed is a fault event, not progress."""
    value = str(state or "").strip()
    if not value or value.casefold() == "reviewing":
        return False
    return value.casefold() not in ACTION_SUCCESS_STATES and value != K0_SUCCESS_STATE


def _origin_of(category: str, source: str, payload: Mapping[str, Any]) -> str | None:
    """Classify one ledger row as Sir-originated, an alert, or a K0 fault.

    Only server-written fields are read here (``category``/``source``/payload's
    ``kind``/``state``/``urgency``). The model chooses which rows to cite in a
    thought's ``refs``, but it cannot relabel those rows.
    """
    category = category.casefold()
    source_folded = source.casefold()
    kind = str(payload.get("kind") or "").casefold()
    if category in SIR_MESSAGE_CATEGORIES or source_folded == "sir_direct_instruction":
        return "sir_message"
    if category == "event" and kind in SIR_MESSAGE_EVENT_KINDS:
        if any(marker in source_folded for marker in SIR_MESSAGE_SOURCES):
            return "sir_message"
    if category in ALERT_CATEGORIES:
        return "alert"
    if category == "event" and kind in ALERT_EVENT_KINDS:
        return "alert"
    if category == "outreach_intent" and str(payload.get("urgency") or "").casefold() in ALERT_URGENCIES:
        return "alert"
    if category == "k0_intent" and str(payload.get("state") or "") == "refused" and _safety_refusal(
        payload.get("error_code")
    ):
        return "k0_alert"
    if category == "k0_result" and _fault_state(payload.get("state")):
        return "k0_fault"
    return None


def _entry_origins(
    store: MindStore, refs: Iterable[object]
) -> tuple[dict[str, str], set[str], set[str]]:
    """entry id -> origin tag, resolved in bounded batches.

    Returns ``(origins, unresolved, missing)``. Both trailing sets mean
    "provenance unknown", for two different reasons:

    * ``unresolved``: the id was never *looked up* — past ``ORIGIN_REF_BUDGET``
      or inside a failed query (rdp2 #2);
    * ``missing``: the id was looked up and no ledger row has it. A cited row
      that does not exist is not "no source" either — a wrong id (or a row this
      build cannot read) is exactly how a Sir message quietly loses its
      protection (rdp3 medium #3).

    Belief/gap ids are not entry rows, and they are not a dead end either: since
    rdp5 medium #1 their own refs are followed (bounded depth) so a gap that only
    inherits Sir/alert protection through another belief/gap keeps it.

    Only an id whose row *was* read but carries no Sir/alert/K0 tag (a clock
    event, an ordinary tool result) is a real negative.

    The old version sorted every id and sliced at 240, so protection depended on
    hex order. One Sir message whose id sorted late was dropped from the query,
    its topic lost ``sir_message``, and the model could park it after writing
    the declaration. Batching removes the truncation; the budget stays as a
    hard ceiling on per-round work and *reports* itself instead of pretending.
    """
    if _origin_paths_on():
        wanted = sorted(
            {
                _canonical_ref(str(ref))
                for ref in refs
                if isinstance(ref, str) and _REF_ID.match(str(ref))
            }
        )
    else:
        # 老口径（rdp4 / 生产基线）：只有裸 32 位 hex 算引用，不做前缀收口。
        wanted = sorted(
            {str(ref) for ref in refs if isinstance(ref, str) and _HEX_ID.match(str(ref))}
        )
    unresolved: set[str] = set()
    if len(wanted) > ORIGIN_REF_BUDGET:
        unresolved.update(wanted[ORIGIN_REF_BUDGET:])
        wanted = wanted[:ORIGIN_REF_BUDGET]
    out: dict[str, str] = {}
    seen: set[str] = set()
    for start in range(0, len(wanted), ORIGIN_REF_BATCH):
        batch = wanted[start : start + ORIGIN_REF_BATCH]
        marks = ",".join("?" * len(batch))
        try:
            with store.connection() as db:
                rows = store.read(
                    db,
                    f"SELECT id,category,source,payload FROM entries WHERE id IN ({marks})",
                    tuple(batch),
                    point="governance_origins",
                    limit_ms=20000,
                )
        except sqlite3.Error:
            # A failed batch is not "no source": every id from here on is unknown.
            unresolved.update(wanted[start:])
            break
        for identity, category, source, payload in rows:
            seen.add(str(identity))
            parsed: Any
            try:
                parsed = json.loads(payload)
            except (TypeError, ValueError):
                parsed = {}
            origin = _origin_of(
                str(category), str(source), parsed if isinstance(parsed, dict) else {}
            )
            if origin:
                out[str(identity)] = origin
    unread = sorted(set(wanted) - seen - unresolved)
    # 已知信念/缺口 id 的来源顺着它们自己的 refs 继续查；查不完的那部分进
    # unresolved（= unknown_origin），不能再像旧代码那样直接当"没有来源"。
    non_entry, non_entry_unknown, non_entry_known = _non_entry_origins(store, unread)
    out.update(non_entry)
    unresolved.update(non_entry_unknown)
    missing = {
        identity
        for identity in unread
        if identity not in non_entry_known and identity not in non_entry_unknown
    }
    return out, unresolved, missing


def _canonical_ref(ref: str) -> str:
    """``belief:<hex>`` 与裸 hex 是同一个 id；查账本时用裸的。

    缺口 id 自带 ``gap:`` 前缀且就是这个前缀落库的（``payload.belief_id``），
    原样保留。
    """
    return ref[len("belief:") :] if ref.startswith("belief:") else ref


def _payload_refs(payload: object) -> list[str]:
    """账本 payload 里模型/服务端写过的来源 refs（只留能引用的 id）。"""
    try:
        body = json.loads(payload) if isinstance(payload, str) else payload
    except (TypeError, ValueError):
        return []
    if not isinstance(body, Mapping):
        return []
    refs: list[str] = []
    for field in BELIEF_ORIGIN_REF_FIELDS:
        value = body.get(field)
        if isinstance(value, (list, tuple)):
            refs.extend(
                _canonical_ref(str(ref)) for ref in value if isinstance(ref, str) and _REF_ID.match(ref)
            )
    return refs


def _source_rows(
    store: MindStore, wanted: Sequence[str]
) -> tuple[dict[str, tuple[str, str, Mapping[str, Any], list[str]]], set[str], bool]:
    """批量取这些 id 的账本来源行：entry 行、信念/缺口行、信念版本行。

    缺口/信念的 id 不是 entry 行，但它们写过的 refs 还指向别的行（缺口自己的
    ``origin_refs``、信念版本的 ``refs``）；引用链的尽头才是带来源标签的 entry
    （Sir 消息、告警、K0 行）。所以三张表一起查，返回的 refs 跨历史行取并集。

    Returns ``(rows, non_entry, failed)``：

    * ``rows``：id -> (category, source, payload, refs)；
    * ``non_entry``：其中确认是信念/缺口的 id（entry 行里没有的才是它们）；
    * ``failed``：查询失败。调用方必须按来源不明处理——查不出来不等于"没有来源"
      （与 rdp4 medium #2 同一侧的错误）。
    """
    out: dict[str, tuple[str, str, Mapping[str, Any], list[str]]] = {}
    non_entry: set[str] = set()
    failed = False

    def _body(payload: object) -> Mapping[str, Any]:
        try:
            parsed = json.loads(payload) if isinstance(payload, str) else payload
        except (TypeError, ValueError):
            return {}
        return cast("Mapping[str, Any]", parsed) if isinstance(parsed, Mapping) else {}

    def _merge(
        identity: str, category: str, source: str, payload: object, extra: Iterable[str]
    ) -> None:
        refs = list(out[identity][3]) if identity in out else []
        for ref in [*_payload_refs(payload), *extra]:
            if ref not in refs:
                refs.append(ref)
        # ORDER BY seq：最新的行决定 category/source/payload，refs 跨版本取并集。
        out[identity] = (category, source, _body(payload), refs)

    for start in range(0, len(wanted), ORIGIN_REF_BATCH):
        batch = wanted[start : start + ORIGIN_REF_BATCH]
        marks = ",".join("?" * len(batch))
        try:
            with store.connection() as db:
                entries = store.read(
                    db,
                    f"SELECT id,category,source,payload FROM entries WHERE id IN ({marks}) "
                    "ORDER BY seq",
                    tuple(batch),
                    point="governance_source_rows",
                    limit_ms=20000,
                )
                gaps = store.read(
                    db,
                    "SELECT json_extract(payload,'$.belief_id'),category,source,payload "
                    "FROM entries WHERE category IN ('knowledge_gap','gap_retired') "
                    f"AND json_extract(payload,'$.belief_id') IN ({marks}) ORDER BY seq",
                    tuple(batch),
                    point="governance_source_gaps",
                    limit_ms=20000,
                )
                versions = store.read(
                    db,
                    f"SELECT belief_id,refs FROM belief_versions WHERE belief_id IN ({marks}) "
                    "ORDER BY seq",
                    tuple(batch),
                    point="governance_source_versions",
                    limit_ms=20000,
                )
        except sqlite3.Error:
            failed = True
            continue
        for identity, category, source, payload in entries:
            _merge(str(identity), str(category), str(source), payload, ())
        for identity, category, source, payload in gaps:
            if identity is None:
                continue
            _merge(str(identity), str(category), str(source), payload, ())
            non_entry.add(str(identity))
        for identity, raw_refs in versions:
            key = str(identity)
            try:
                stored = json.loads(raw_refs)
            except (TypeError, ValueError):
                stored = []
            refs = (
                [
                    _canonical_ref(str(ref))
                    for ref in stored
                    if isinstance(ref, str) and _REF_ID.match(str(ref))
                ]
                if isinstance(stored, list)
                else []
            )
            if key in out:
                _merge(key, out[key][0], out[key][1], out[key][2], refs)
            else:
                # 只有 belief_versions 行的信念：没有 category/source，来源只能靠 refs。
                out[key] = ("belief", "", {}, refs)
            non_entry.add(key)
    return out, non_entry, failed


def _existing_non_entry_ids(
    store: MindStore, wanted: Sequence[str]
) -> tuple[set[str], set[str], bool]:
    """这些 id 里哪些真的存在于缺口行 / 信念版本行（存在性探测，不读来源）。

    rdp6 medium #2：第 0 层预算原来按 ``frontier`` 的字典序切片，模型写满 256 个
    裸 hex 假 id 就能把真正继承 Sir 来源的 ``gap:`` id 挤到 ``over``，而第 0 层的
    ``over`` 只算 ``missing``（话题路径不给保护）。这里先用一次廉价查询确认 id
    是否存在：只有存在的信念/缺口 id 才占预算；不存在的 id 仍按原口径落
    ``missing``。查询失败返回 ``failed=True``，调用方必须按来源不明处理。
    """
    gaps: set[str] = set()
    beliefs: set[str] = set()
    for start in range(0, len(wanted), ORIGIN_REF_BATCH):
        batch = wanted[start : start + ORIGIN_REF_BATCH]
        marks = ",".join("?" * len(batch))
        try:
            with store.connection() as db:
                gap_rows = store.read(
                    db,
                    "SELECT DISTINCT json_extract(payload,'$.belief_id') FROM entries "
                    "WHERE category IN ('knowledge_gap','gap_retired') "
                    f"AND json_extract(payload,'$.belief_id') IN ({marks})",
                    tuple(batch),
                    point="governance_existing_gaps",
                    limit_ms=20000,
                )
                version_rows = store.read(
                    db,
                    f"SELECT DISTINCT belief_id FROM belief_versions WHERE belief_id IN ({marks})",
                    tuple(batch),
                    point="governance_existing_beliefs",
                    limit_ms=20000,
                )
        except sqlite3.Error:
            return gaps, beliefs, True
        gaps.update(str(row[0]) for row in gap_rows if row[0] is not None)
        beliefs.update(str(row[0]) for row in version_rows if row[0] is not None)
    return gaps, beliefs, False


def _non_entry_origins(
    store: MindStore, wanted: Sequence[str]
) -> tuple[dict[str, str], set[str], set[str]]:
    """``wanted`` 里信念/缺口 id 的来源：顺着引用链有界递归，继承那些标签。

    rdp5 medium #1：旧 ``_non_entry_ids`` 只把信念/缺口 id 从 ``missing`` 里摘掉，
    然后就当"没有来源"返回 ``None``。一条缺口只通过引用另一条 Sir 来源的信念/缺口
    拿到保护时，那层保护就这样没了——Sir 的事被交给顿悟去关。

    这里先按 ``_origin_of`` 判每一行自己（category/source/payload.kind 全是服务端
    写），判不出来就顺着它写过的 refs 继续查，继承 ``sir_message`` / ``alert`` /
    ``k0_alert`` / ``k0_fault``。引用链的尽头通常是 entry 行（Sir 消息、告警），所以
    entry 行也在同一次解析里判——否则缺口引用的缺口永远只差最后一跳。

    * 深度上限 ``NON_ENTRY_ORIGIN_DEPTH``，``visited`` 防环：环只是不再提供新证据，
      不会递归到底；
    * 模型自述的 ``origin`` 标签**不参与继承**：继承来的保护必须和行本身一样可信；
    * 深度超限、预算用完、查询失败 → 进第二返回值，调用方按
      ``unknown_origin`` 处理。查不完 ≠ 没有来源。第一层先做存在性探测：
      不存在的 id 不占预算，仍按 ``missing`` 算（账本里没有它）；存在但超预算
      的 id 必须算 ``unknown_origin``，不能因为字典序靠后就丢掉保护
      （rdp6 medium #2）。

    Returns ``(origins, unknown, known)``；``known`` 是确认属于信念/缺口（而不是
    账本里根本没有的 id）的那些，调用方据此把它们从 ``missing`` 里摘掉。
    """
    origins: dict[str, str] = {}
    unknown: set[str] = set()
    known: set[str] = set()
    if not _origin_paths_on():
        # 老口径（rdp4 / 生产基线）：只确认这些 id 是不是信念/缺口好把它们从
        # ``missing`` 里摘掉；不判来源、不沿链继承、也不因为超预算或查询失败
        # 升级成 ``origin_unknown``。
        return origins, unknown, _legacy_non_entry_ids(store, wanted)
    frontier = [
        _canonical_ref(str(identity)) for identity in wanted if _REF_ID.match(str(identity))
    ]
    if not frontier:
        return origins, unknown, known
    edges: dict[str, list[str]] = {}
    visited: set[str] = set()
    examined = 0
    for wave in range(NON_ENTRY_ORIGIN_DEPTH + 1):
        frontier = [identity for identity in dict.fromkeys(frontier) if identity not in visited]
        if not frontier:
            break
        if wave == 0:
            gaps, beliefs, probe_failed = _existing_non_entry_ids(store, frontier)
            if probe_failed:
                # 探测失败 = 不知道这些 id 是否存在，不能把它们当成不存在。
                unknown.update(frontier)
                break
            # rdp6 medium #2：真缺口/信念 id 先占预算（gap: 在字典序上排在裸 hex
            # 之后，旧代码因此被假 id 挤掉）；不存在的 id 不占预算，留给
            # 调用方按 ``missing`` 处理。
            frontier = [identity for identity in frontier if identity in gaps] + [
                identity for identity in frontier if identity in beliefs and identity not in gaps
            ]
            if not frontier:
                break
        room = max(0, NON_ENTRY_ORIGIN_BUDGET - examined)
        batch, over = frontier[:room], frontier[room:]
        examined += len(batch)
        # 预算用完 = 这些 id 没查过。到这里 ``over`` 里的都是账本里确实存在的
        # 信念/缺口 id；存在但没查完就是来源不明，第一层也一样——不能再按
        # ``missing`` 放给话题路径（rdp6 medium #2）。
        unknown.update(over)
        if not batch:
            break
        visited.update(batch)
        rows, non_entry, failed = _source_rows(store, batch)
        if failed:
            # 查询失败的那批全部按来源不明；一次失败不能当成"没有来源"。
            unknown.update(batch)
        known.update(non_entry)
        for identity, (category, source, payload, refs) in rows.items():
            tag = _origin_of(category, source, payload)
            if tag:
                origins[identity] = tag
                continue
            edges[identity] = refs
        frontier = [ref for refs in edges.values() for ref in refs]
    edges = {identity: refs for identity, refs in edges.items() if identity not in origins}
    # 深度截断时还有没查的引用目标：父节点的来源就没查完。
    for refs in edges.values():
        for ref in refs:
            if ref not in visited:
                unknown.add(ref)
    # 反向传播：子树里有一条判不出来的分支，父节点同样来源不明。
    changed = True
    while changed:
        changed = False
        for identity, refs in edges.items():
            if identity in unknown:
                continue
            if any(ref in unknown for ref in refs):
                unknown.add(identity)
                changed = True
    # 反向继承：父节点自己不带标签、但子树里有确定的 Sir/告警，就继承上来。
    # rdp6 medium #2 的测试走的就是这条路——话题引用的是**继承** Sir 来源的缺口 id，
    # 只把子节点的标签留在 ``sir_id`` 上，话题侧仍然查不到。未知优先于继承：同一棵
    # 子树既有确定来源又有查不完的分支时，保持 ``unknown``（fail closed）。
    changed = True
    while changed:
        changed = False
        for identity, refs in edges.items():
            if identity in origins or identity in unknown:
                continue
            inherited = next((origins[ref] for ref in refs if ref in origins), None)
            if inherited:
                origins[identity] = inherited
                changed = True
    return origins, unknown, known


def _legacy_non_entry_ids(store: MindStore, wanted: Sequence[str]) -> set[str]:
    """``wanted`` 里哪些 id 本来就不是 ``entries`` 行：信念、缺口、能力。

    rdp5 以来来源判定换成了 ``_non_entry_origins``（判标签 + 有界继承）。开关
    ``off`` 时仍要走这一条老路：只按 id 归属把它们从 ``missing`` 里摘出来，
    查不到来源就当"没有来源"——这是改动前（rdp4 / 生产基线）的口径，测试
    ``test_governance_off_matches_production`` 钉的就是这个等价。

    查询失败按"没排除"处理（保持原来的 fail-closed：仍算 missing），不能因为
    一次查询失败就把来源判成干净。
    """
    out: set[str] = set()
    for start in range(0, len(wanted), ORIGIN_REF_BATCH):
        batch = wanted[start : start + ORIGIN_REF_BATCH]
        marks = ",".join("?" * len(batch))
        try:
            with store.connection() as db:
                for statement, args in (
                    (
                        f"SELECT belief_id FROM belief_versions WHERE belief_id IN ({marks})",
                        tuple(batch),
                    ),
                    (
                        "SELECT json_extract(payload,'$.belief_id') FROM entries "
                        "WHERE category IN ('knowledge_gap','gap_retired') "
                        f"AND json_extract(payload,'$.belief_id') IN ({marks})",
                        tuple(batch),
                    ),
                ):
                    for row in store.read(
                        db, statement, args, point="governance_non_entry_ids", limit_ms=20000
                    ):
                        if row[0] is not None:
                            out.add(str(row[0]))
        except sqlite3.Error:
            continue
    return out


# 信念/缺口 payload 里模型自述的来源标签。模型写不了账本行的 category/source，
# 所以这些标签只能**加**保护，永远不会减。
BELIEF_ORIGIN_LABELS = ("sir_message", "alert", "k0_alert", "k0_fault")
# 来源 refs 的字段名：belief_versions 行用顶层 refs，knowledge_gap payload 用
# origin_refs（模型只能点名 id，标签仍由行自己决定）。
BELIEF_ORIGIN_REF_FIELDS = ("origin_refs", "origin_ids", "refs")
# 一条信念同时引用多种来源时按这个优先级给判词：Sir 的话最重，其次告警。
BELIEF_ORIGIN_PRIORITY = ("sir_message", "alert", "k0_alert", "k0_fault")
# 有 unresolved（点了 id 却核不出来）时，只有这两档可以**先于** unknown_origin 返回：
# 已经核出来的 Sir/告警是确定的保护，unknown 只是"还不知道"（rdp3 high #1）。
BELIEF_ORIGIN_CONFIRMED = ("sir_message", "alert")
# 同一个 belief_id 的历史行可能各写了一半来源。来源跨版本取并集、只增不减，
# 否则补写一版不带 refs 的缺口就把旧保护洗掉了（rdp3 medium #2）。
BELIEF_ORIGIN_HISTORY_ROWS = 64


def stored_origin_refs(store: MindStore, identity: str) -> tuple[list[str], bool]:
    """这个信念/缺口**账本历史行**写过的来源 refs，以及历史是否读得出来。

    读不出来（查询失败）时返回 ``failed=True``：调用方按"来源不明"处理，
    不能把读失败的旧版本当作"没有来源"。
    """
    if not identity:
        return [], False
    refs: list[str] = []
    try:
        with store.connection() as db:
            for (payload,) in store.read(
                db,
                "SELECT payload FROM entries WHERE category='knowledge_gap' "
                "AND json_extract(payload,'$.belief_id')=? ORDER BY seq DESC LIMIT ?",
                (identity, BELIEF_ORIGIN_HISTORY_ROWS),
                point="governance_belief_history",
                limit_ms=20000,
            ):
                try:
                    body = json.loads(payload)
                except (TypeError, ValueError):
                    continue
                if not isinstance(body, dict):
                    continue
                for field in BELIEF_ORIGIN_REF_FIELDS:
                    value = body.get(field)
                    if isinstance(value, (list, tuple)):
                        refs.extend(str(ref) for ref in value if isinstance(ref, str))
            for (raw_refs,) in store.read(
                db,
                "SELECT refs FROM belief_versions WHERE belief_id=? "
                "ORDER BY seq DESC LIMIT ?",
                (identity, BELIEF_ORIGIN_HISTORY_ROWS),
                point="governance_belief_history_versions",
                limit_ms=20000,
            ):
                try:
                    stored = json.loads(raw_refs)
                except (TypeError, ValueError):
                    continue
                if isinstance(stored, list):
                    refs.extend(str(ref) for ref in stored if isinstance(ref, str))
    except sqlite3.Error:
        return [], True
    return refs, False


def belief_origin(store: MindStore, belief: Mapping[str, Any]) -> str | None:
    """这条信念/缺口来自谁：能**结构化**判出来就返回标签，判不出来返回 None。

    红队 rdp2 medium #3：只靠 ``gap_protection`` 的文本正则，Sir 发起但正文里没写
    "Sir 要求"的缺口照样会被顿悟永久闭合。这里读的是账本行自己的来源：

    * belief 自身按 ``_origin_of`` 判（``source`` 是服务端写入的）；
    * payload 里模型自述的 ``origin`` 标签——只作补充，只能加保护；
    * 它点名的账本行 id（顶层 ``refs`` / payload 的 ``origin_refs``）：行的
      category/source/payload.kind 都由服务端写，模型只能点名、改不了标签；
    * 同一个 belief_id 的**历史行**写过的 refs：跨版本取并集，只增不减。

    rdp3 high #1 的现场：自述标签原来**最先**返回，于是 ``origin=k0_alert``
    就把指向 Sir 消息的引用整个短路掉——保护被取消，方向反了。现在所有来源先合并，
    再按"最强保护"给判词；自述标签只能往上加，不能减。

    判不出来时（点了 id 但核不出来 / 账本里没有那行 / 历史读失败 / 缺口被标了
    ``origin_unknown``）返回 ``unknown_origin``：核不出来不等于"不是 Sir 的"，
    这一侧必须 fail closed。只有**已解析出的** Sir/告警才可以先于它返回。
    """
    payload_raw = belief.get("payload")
    payload: Mapping[str, Any] = (
        cast("Mapping[str, Any]", payload_raw) if isinstance(payload_raw, Mapping) else {}
    )
    declared = str(payload.get("origin") or belief.get("origin") or "").strip().casefold()
    # 自述标签与**核出来的**证据分开记：自述只能加保护，不能证明"已经核出来了"。
    # rdp3 high #1 的第二种走法就在这里——`origin=sir_message` 是模型自己写的，
    # 若与证据混在一个集合里，一条核不出来的引用会被这句自述洗成"已确认的 Sir 来源"。
    declared_tags: set[str] = {declared} if declared in BELIEF_ORIGIN_LABELS else set()
    resolved_tags: set[str] = set()
    structured = _origin_of(
        str(belief.get("category") or "belief"), str(belief.get("source") or ""), payload
    )
    if structured:
        resolved_tags.add(structured)
    refs: list[str] = []
    for field in BELIEF_ORIGIN_REF_FIELDS:
        for holder in (belief, payload):
            value = holder.get(field)
            if isinstance(value, (list, tuple)):
                refs.extend(str(ref) for ref in value if isinstance(ref, str))
    identity = str(belief.get("belief_id") or payload.get("belief_id") or "")
    stored, history_failed = stored_origin_refs(store, identity)
    refs.extend(stored)
    origins, unresolved, missing = (
        _entry_origins(store, refs) if refs else (dict[str, str](), set[str](), set[str]())
    )
    resolved_tags.update(origins.values())
    uncertain = (
        bool(unresolved)
        or bool(missing)
        or history_failed
        or payload.get("origin_unknown") is True
        or belief.get("origin_unknown") is True
    )
    if uncertain:
        # 有核不出来的引用时，只有**已解析出**的 Sir/告警能压过 unknown_origin；
        # 自述的标签（哪怕写着 sir_message）在这里不算数，K0 两档也不算。
        for tag in BELIEF_ORIGIN_CONFIRMED:
            if tag in resolved_tags:
                return tag
        return "unknown_origin"
    for tag in BELIEF_ORIGIN_CONFIRMED:
        if tag in resolved_tags or tag in declared_tags:
            return tag
    for tag in BELIEF_ORIGIN_PRIORITY[2:]:
        if tag in resolved_tags or tag in declared_tags:
            return tag
    return None


# 服务端给缺口写来源时，来源行与缺口文本至少要共享这么多个词。
# rdp5 顺手修把阈值从 1 统一提到 2，rdp6 medium #3 指出这一步把保护方向修反了：
# 告警文本通常很短（"磁盘满""温度 58 度"），与相关缺口往往只共享 1 个词，提到 2
# 就再也写不进来源——告警类缺口被过滤或被顿悟关掉。这里按来源分档：Sir 消息与
# 告警保留 1，其余来源（K0 事件）仍用 2。共享的常见 bigram 由 ``STOPWORDS`` 在
# 分词时就丢掉，"我一直不知道"里的"一直/知道"不会因此命中。
# 代价（措辞差得远的真来源会漏标/无关缺口被顺带保护）只能用回放数据评估，见报告。
GAP_INPUT_ORIGIN_OVERLAP = 2
GAP_INPUT_ORIGIN_LOW_OVERLAP = 1
GAP_INPUT_ORIGIN_LOW_ORIGINS = ("sir_message", "alert")
# 一轮最多看这么多条输入事件：入口是 context["events"]（8 条）+ 来源窗口（50 条），
# 这里只是上界。窗口攒满后仍会继续检查更早的带标签行（见 ``origin_window_rows``），
# 查不完就落 ``origin_unknown``、按来源不明保护，所以这个上限不需要跟着放大。
GAP_INPUT_ORIGIN_ROWS = 64
# rdp5 medium #2：来源判定不能复用 context["events"] 那个通用窗口——Sir 说完一句，
# 随后 9 条传感器读数就把它挤出 8 条窗口，缺口再也写不进 origin_refs。
# 单独查最近 24 小时的 Sir/告警/K0 行，上限 50。
GAP_ORIGIN_LOOKBACK = timedelta(hours=24)
GAP_ORIGIN_WINDOW_ROWS = 50
# rdp7 medium #2：只用于来源匹配的口头语 bigram。放在这里而不是 STOPWORDS，
# 话题聚类的分词不受影响。
GAP_ORIGIN_NOISE = frozenset(
    """
    我一 直不 不知 不清 清楚 不懂 不太 我也 也不 都不 我不 我想 想知 你知 道吗 一下
    是不 有没 没有 怎么 我还 还不 不了 了解 搞不 不明 明白
    """.split()
)
# rdp6 medium #1：窗口不能先按 seq 截断 50 条再精判——传感器读数与 Sir 消息同属
# ``event``，刷屏时 Sir 会被挤出。按 seq 倒序分页扫 24 小时内所有候选行，逐行过
# ``_origin_of``，只把真正带来源标签的行计入 50 条。扫描行数有上限，超限就是
# “没扫完”，调用方必须落 ``origin_unknown``。
GAP_ORIGIN_SCAN_ROWS = 5000
GAP_ORIGIN_PAGE_ROWS = 200
# 这些 category 才可能带来源标签；具体口径仍由 ``_origin_of`` 判（不在这里重写）。
GAP_ORIGIN_WINDOW_CATEGORIES = tuple(
    sorted(
        SIR_MESSAGE_CATEGORIES
        | ALERT_CATEGORIES
        | {"event", "outreach_intent", "k0_intent", "k0_result"}
    )
)


def origin_window_rows(
    store: MindStore, *, limit: int = GAP_ORIGIN_WINDOW_ROWS
) -> tuple[list[dict[str, Any]], bool]:
    """最近 24 小时里可能带来源标签的账本行（服务端判定缺口来源用）。

    红队 rdp5 medium #2：来源判定原来只看 ``context["events"]`` 那 8 条；Sir 说一句
    话，随后 9 条传感器读数就把它挤出窗口，缺口生成时再也写不进 ``origin_refs``。
    这里按自己的窗口查：最近 24 小时、最多 ``limit`` 条，类别先粗筛，
    ``_origin_of`` 再精判——口径只有一处。

    rdp6 medium #1：类别粗筛里的 ``event`` 同时装着 Sir 消息和传感器读数，所以
    **不能**先 ``LIMIT`` 再精判——那样窗口实际是"最近 50 条事件"。这里按 seq 倒序
    分页扫（``GAP_ORIGIN_PAGE_ROWS``），逐行过 ``_origin_of``，只把真正带标签的行
    计入 ``limit``，扫满 ``GAP_ORIGIN_SCAN_ROWS`` 条还没攒够就是"没扫完"。

    查询失败、或扫描条数用尽仍未扫完，返回 ``failed=True``：调用方按"来源不明"落
    marker。一次查询失败/没扫完不等于"这 24 小时里没有 Sir 说过话"。
    """
    since = (datetime.now(UTC) - GAP_ORIGIN_LOOKBACK).isoformat()
    marks = ", ".join("?" * len(GAP_ORIGIN_WINDOW_CATEGORIES))
    collected: list[dict[str, Any]] = []
    scanned = 0
    last_seq: int | None = None
    capped = False
    while len(collected) < limit:
        remaining = GAP_ORIGIN_SCAN_ROWS - scanned
        if remaining <= 0:
            capped = True
            break
        page = min(GAP_ORIGIN_PAGE_ROWS, remaining)
        sql = (
            "SELECT seq,id,category,source,payload FROM entries "
            f"WHERE category IN ({marks}) AND created_at>=?"
        )
        args: list[Any] = [*GAP_ORIGIN_WINDOW_CATEGORIES, since]
        if last_seq is not None:
            sql += " AND seq<?"
            args.append(last_seq)
        sql += " ORDER BY seq DESC LIMIT ?"
        args.append(page)
        try:
            with store.connection() as db:
                rows = store.read(
                    db,
                    sql,
                    tuple(args),
                    point="governance_origin_window",
                    limit_ms=20000,
                )
        except sqlite3.Error:
            return [], True
        if not rows:
            break
        scanned += len(rows)
        last_seq = int(rows[-1][0])
        for _seq, identity, category, source, payload in rows:
            body: Any
            try:
                body = json.loads(payload)
            except (TypeError, ValueError):
                body = {}
            if not isinstance(body, Mapping):
                body = {}
            if _origin_of(str(category), str(source), cast("Mapping[str, Any]", body)) is None:
                continue
            collected.append(
                {
                    "id": str(identity),
                    "category": str(category),
                    "source": str(source),
                    "payload": payload,
                }
            )
            if len(collected) >= limit:
                break
        if len(collected) >= limit:
            # rdp7 medium #1：攒满不等于扫完。更早还有带标签的行就是没看全，
            # 按来源不明处理，不能静默丢掉更早的 Sir 消息。
            if _tagged_row_before(store, since, marks, _seq_of(rows, collected[-1]["id"])):
                return collected, True
            break
        if len(rows) < page:
            break
    return collected, capped


def _payload_mapping(payload: Any) -> "Mapping[str, Any]":
    try:
        body = json.loads(payload)
    except (TypeError, ValueError):
        return {}
    return body if isinstance(body, Mapping) else {}


def _seq_of(rows: Sequence[Any], identity: str) -> int:
    for row in rows:
        if str(row[1]) == identity:
            return int(row[0])
    return int(rows[-1][0])


def _tagged_row_before(store: MindStore, since: str, marks: str, seq: int) -> bool:
    """更早的候选行里还有没有带标签的；扫描上限内看不完、或查询失败都算有。"""
    scanned = 0
    last = seq
    while scanned < GAP_ORIGIN_SCAN_ROWS:
        try:
            with store.connection() as db:
                rows = store.read(
                    db,
                    "SELECT seq,id,category,source,payload FROM entries "
                    f"WHERE category IN ({marks}) AND created_at>=? AND seq<? "
                    "ORDER BY seq DESC LIMIT ?",
                    (*GAP_ORIGIN_WINDOW_CATEGORIES, since, last, GAP_ORIGIN_PAGE_ROWS),
                    point="governance_origin_window",
                    limit_ms=20000,
                )
        except sqlite3.Error:
            return True
        if not rows:
            return False
        for _q, _i, category, source, payload in rows:
            if _origin_of(str(category), str(source), _payload_mapping(payload)) is not None:
                return True
        scanned += len(rows)
        last = int(rows[-1][0])
    return True


def input_origin_refs(
    inputs: Iterable[Mapping[str, Any]],
    text: str,
    *,
    overlap: int = GAP_INPUT_ORIGIN_OVERLAP,
) -> list[str]:
    """本轮输入事件里，哪几行是这条缺口的来源——**服务端**判定，不经模型。

    红队 rdp3 medium #2：Sir 来源原来只靠模型自愿填那个可选字段，漏填就没有保护。
    这里在**生成缺口时**看来源行：行自己的 category/source 经 ``_origin_of`` 认定是
    Sir 消息 / 告警 / K0 事件，且行文本与缺口文本共享至少 ``overlap`` 个词，就把这行
    id 记成缺口的来源。模型给的 ``origin_refs`` 只作补充。

    rdp5 medium #2 起，``inputs`` 不再只是 ``context["events"]``：调用方还要并上
    ``origin_window_rows`` 查到的 24 小时窗口，否则 Sir 的消息被传感器事件挤出
    8 条窗口后就再也认不出来源。

    rdp6 medium #3：Sir/告警行用 ``GAP_INPUT_ORIGIN_LOW_OVERLAP``（1），短告警才
    写得进来源；常见 bigram 不计数，由 ``STOPWORDS`` 在分词时去掉。
    """
    tokens = _tokens(str(text or ""))
    if not tokens:
        return []
    found: list[str] = []
    for index, row in enumerate(inputs):
        if index >= GAP_INPUT_ORIGIN_ROWS:
            break
        raw = row.get("payload")
        if isinstance(raw, str):
            try:
                body: Any = json.loads(raw)
            except (TypeError, ValueError):
                continue
        else:
            body = raw
        if not isinstance(body, Mapping):
            continue
        origin = _origin_of(
            str(row.get("category") or "event"),
            str(row.get("source") or ""),
            cast("Mapping[str, Any]", body),
        )
        if origin is None:
            continue
        row_text = _entry_text(cast("Mapping[str, Any]", body))
        if not row_text:
            continue
        need = GAP_INPUT_ORIGIN_LOW_OVERLAP if origin in GAP_INPUT_ORIGIN_LOW_ORIGINS else overlap
        if len((_tokens(row_text) & tokens) - GAP_ORIGIN_NOISE) < need:
            continue
        identity = str(row.get("id") or "")
        if identity and identity not in found:
            found.append(identity)
    return found


def _member_refs(
    rows: Sequence[Mapping[str, Any]], members: Mapping[str, set[int]]
) -> dict[str, list[str]]:
    """fingerprint -> every ``ref`` written by the thoughts that built it.

    rdp6 顺手修：念头里写 ``belief:`` 前缀时，``origins`` 的键是规范化后的裸 hex，
    拿原始 ref 去查永远落空——话题级来源判定对这类引用恒为「没有来源」。
    这里统一按 ``_canonical_ref`` 收口，与 ``_entry_origins`` 的入参同一口径。
    """
    by_seq: dict[int, list[str]] = {}
    canonical = _origin_paths_on()
    for row in rows:
        try:
            seq = int(row["seq"])
        except (KeyError, TypeError, ValueError):
            continue
        if canonical:
            by_seq[seq] = [
                _canonical_ref(str(ref))
                for ref in (row.get("refs") or [])
                if isinstance(ref, str)
            ]
        else:
            # 老口径：refs 原样进 origins 查询，``belief:`` 前缀的引用查不中。
            by_seq[seq] = [
                str(ref) for ref in (row.get("refs") or []) if isinstance(ref, str)
            ]
    out: dict[str, list[str]] = {}
    for fingerprint, seqs in members.items():
        collected: list[str] = []
        for seq in seqs:
            collected.extend(by_seq.get(seq, ()))
        out[str(fingerprint)] = collected
    return out


def _topic_origins(
    store: MindStore,
    rows: Sequence[Mapping[str, Any]],
    members: Mapping[str, set[int]],
    *,
    only: Iterable[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Per-topic provenance, resolved from the refs its thoughts actually cite.

    ``only`` restricts the resolution to the topics that can still reach the
    model this round: the id budget is spent on those instead of on every topic
    in the window, and a topic below the threshold can never need a verdict.

    ``unknown`` is set when one of the topic's own hex refs could not be looked
    up at all (budget ceiling or a failed query). The caller treats that as
    protected — 来源不明不是“没有来源”（review r3 #2）。
    """
    refs_by_topic = _member_refs(rows, members)
    if only is not None:
        keep = {str(fingerprint) for fingerprint in only}
        refs_by_topic = {
            fingerprint: refs
            for fingerprint, refs in refs_by_topic.items()
            if fingerprint in keep
        }
    # ``missing`` (a cited id with no ledger row) is deliberately not folded into
    # ``unknown`` here: a thought that cites a hallucinated ref is a topic-quality
    # problem, not evidence about Sir. The epiphany/gap side does fail closed on it
    # (see ``belief_origin``).
    origins, unresolved, _missing = _entry_origins(
        store, {ref for refs in refs_by_topic.values() for ref in refs}
    )
    ref_pattern = _REF_ID if _origin_paths_on() else _HEX_ID
    out: dict[str, dict[str, Any]] = {}
    for fingerprint, refs in refs_by_topic.items():
        found = next((origins[ref] for ref in refs if ref in origins), None)
        out[fingerprint] = {
            "origin": found,
            "unknown": any(
                ref in unresolved for ref in refs if ref_pattern.match(ref)
            ),
            "refs_scanned": len(refs),
            "refs_resolved": sum(1 for ref in refs if ref in origins),
        }
    return out


def _entry_text(body: Mapping[str, Any]) -> str:
    """The human text of a ledger row, whichever shape it was written in.

    rdp4 medium #1：真实 Sir 消息落库的形态是
    ``{"kind":"conversation","data":{"sense_event":{"source":"imessage",
    "text": ...}}}``（daemon_wiring 的 inbox 分支 + InnerLoop.ingest 的
    ``{"kind","data"}`` 包裹）。只看顶层/``data`` 的 ``text`` 时，生产行一句
    文本都取不到，服务端来源判定对真实输入恒为空——测试里手搓的扁平行能过，
    线上却永远写不进 origin_refs。这里把 ``data.sense_event`` 及其
    ``payload`` 也当成持文本的层，传感器摘要同样落在这两处。
    """
    parts: list[str] = []
    holders: list[Mapping[str, Any]] = [body]
    data = body.get("data")
    if isinstance(data, Mapping):
        data_body = cast("Mapping[str, Any]", data)
        holders.append(data_body)
        sense = data_body.get("sense_event")
        if isinstance(sense, Mapping):
            sense_body = cast("Mapping[str, Any]", sense)
            holders.append(sense_body)
            nested = sense_body.get("payload")
            if isinstance(nested, Mapping):
                holders.append(cast("Mapping[str, Any]", nested))
    for holder in holders:
        for key in ("text", "message", "title", "summary"):
            value = holder.get(key)
            if isinstance(value, str) and value.strip():
                parts.append(value)
    return " ".join(parts)


def _protected_text(store: MindStore, since: str) -> tuple[set[str], set[str]]:
    """Tokens of recent Sir messages and alerts, read from the server's rows.

    Structural provenance only sees the rows a *thought chose to cite*; a thought
    that cites nothing left the park resting on the model's own “非 Sir 请求”
    sentence (r3 #3). This is the independent 口径: the same classifier
    (``_origin_of``) runs over the ledger rather than over the model's refs, and
    a topic that shares ``PROTECTED_TEXT_OVERLAP`` tokens with such a row stays
    on the agenda.

    Bounded (``PROTECTED_TEXT_ROWS``) and fail-open: losing this extra check
    costs nothing that the structural one already covers.
    """
    categories = tuple(sorted(SIR_MESSAGE_CATEGORIES | ALERT_CATEGORIES))
    kinds = tuple(sorted(SIR_MESSAGE_EVENT_KINDS | ALERT_EVENT_KINDS))
    statement = (
        "SELECT category,source,payload FROM entries WHERE created_at>=? AND "
        f"(category IN ({','.join('?' * len(categories))}) OR "
        f"(category='event' AND json_extract(payload,'$.kind') IN "
        f"({','.join('?' * len(kinds))}))) ORDER BY seq DESC LIMIT ?"
    )
    try:
        with store.connection() as db:
            rows = store.read(
                db,
                statement,
                (since, *categories, *kinds, PROTECTED_TEXT_ROWS),
                point="governance_protected_text",
                limit_ms=20000,
            )
    except sqlite3.Error:
        return set(), set()
    sir: set[str] = set()
    alert: set[str] = set()
    for category, source, payload in rows:
        parsed: Any
        try:
            parsed = json.loads(payload)
        except (TypeError, ValueError):
            continue
        if not isinstance(parsed, dict):
            continue
        origin = _origin_of(str(category), str(source), parsed)
        if origin not in {"sir_message", "alert"}:
            continue
        text = _entry_text(parsed)
        if text:
            (sir if origin == "sir_message" else alert).update(_tokens(text))
    return sir, alert


def _text_protection(
    topic: Mapping[str, Any], sir: set[str], alert: set[str]
) -> str | None:
    """Sir/alert text overlap for one topic; ``None`` when it does not hit."""
    parts = [str(topic.get("label") or ""), str(topic.get("sample") or "")]
    parts.extend(str(token) for token in (topic.get("tokens") or []))
    haystack = " ".join(part for part in parts if part)
    if not haystack.strip():
        return None
    tokens = _tokens(haystack) - PROTECTED_TEXT_IGNORE
    if len(tokens & sir) >= PROTECTED_TEXT_OVERLAP:
        return "sir_text"
    if len(tokens & alert) >= PROTECTED_TEXT_OVERLAP:
        return "alert_text"
    return None


def _declared_safe(reason: str) -> bool:
    """Whether the model's reason states both negatives the gate requires."""
    return bool(_SIR_DENIAL.search(reason) and _ALERT_DENIAL.search(reason))


def _recent_rejections(store: MindStore, since: str) -> dict[str, dict[str, str]]:
    """fingerprint -> {why, detail}, for shelve requests refused in the window.

    Without this the model parks a topic, the request is refused for a reason it
    cannot see, and the next round looks identical — it just tries again.
    """
    try:
        with store.connection() as db:
            rows = store.read(
                db,
                "SELECT payload FROM entries WHERE category='topic_shelve_rejected' "
                "AND created_at>=? ORDER BY seq",
                (since,),
                point="governance_shelve_rejected",
            )
    except sqlite3.Error:
        return {}
    out: dict[str, dict[str, str]] = {}
    for (payload,) in rows:
        try:
            body = json.loads(payload)
        except (TypeError, ValueError):
            continue
        topic = str(body.get("topic") or "")
        if not topic:
            continue
        detail = str(body.get("detail") or "")
        out[topic] = {"why": str(body.get("why") or "rejected"), "detail": detail}
    return out


def _rank_escalations(
    recovered: list[dict[str, Any]], fresh: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Order the agenda: protection > recovery (limited) > everything else.

    The bands, in order:

    1. protected topics that are live this round (Sir request, alert, K0 fault,
       independent text overlap) — they are never allowed below a recovery;
    2. protected topics coming back from an expired shelf (legacy state);
    3. unannounced recoveries, at most ``RECOVERY_SLOT_LIMIT`` — the guarantee
       that "it is back" reaches the model without filling every slot;
    4. the rest of the live agenda;
    5. recovery overflow (unannounced but past the slot limit) — below the live
       agenda on purpose, so ten expired parks cannot crowd it out of the cap;
    6. recoveries whose notice was already delivered.

    Band 6 is what makes an expired shelf finite: the record stays in the state
    file (cumulative shelving still counts) but it no longer claims a front slot.
    """
    protected_fresh = [t for t in fresh if t.get("protected_by")]
    protected_recovered = [t for t in recovered if t.get("protected_by")]
    plain_recovered = [t for t in recovered if not t.get("protected_by")]
    unannounced = [t for t in plain_recovered if not t.get("recovery_repeat")]
    announced = [t for t in plain_recovered if t.get("recovery_repeat")]
    plain_fresh = [t for t in fresh if not t.get("protected_by")]
    return [
        *protected_fresh,
        *protected_recovered,
        *unannounced[:RECOVERY_SLOT_LIMIT],
        *plain_fresh,
        *unannounced[RECOVERY_SLOT_LIMIT:],
        *announced,
    ]


def topic_report(
    store: MindStore, *, now: datetime | None = None, threshold: int = TOPIC_THRESHOLD
) -> list[dict[str, Any]]:
    """Repeated topics in the last 24h, escalated when they have no progress.

    Filter first, cap last: the old order truncated to the eight most frequent
    topics *before* checking shelving and progress, so eight parked topics hid
    the ninth (which was over threshold with no progress) behind them forever.

    Recovery first, cap last too: expired shelves are placed ahead of freshly
    escalated topics in the output. Cap-last alone was not enough — eight live
    escalations still pushed the recovered topic out of the same slice every
    round, so the model never learned the topic was back (review r2 #1).

    Recovery is a *band*, not a trump card (review r3 #1): protected topics
    (Sir request / alert / K0 fault, structural or by independent text overlap)
    rank above it, at most ``RECOVERY_SLOT_LIMIT`` unannounced recoveries hold
    recovery slots, and a recovery notice is delivered once — ``view()`` records
    the delivery, so the same record cannot sit at the front every round and
    fill all ``TOPIC_VIEW_SLOTS`` forever.

    A topic whose shelve expired is re-entered from the state file even when its
    thoughts have slid out of the 24h window — otherwise "搁置 24 小时" meant
    "dropped for good" whenever the subject went quiet while parked.

    Each topic carries ``protected_by`` when shelf protection applies: a
    structural origin tag (``sir_message``/``alert``/``k0_*``) resolved from the
    refs its thoughts cite, ``unknown_origin`` when those refs could not all be
    resolved, ``sir_text``/``alert_text`` from the independent overlap check, or
    ``keyword`` as the last fallback 口径.
    """
    now = now or datetime.now(UTC)
    since = _since_iso(now, TOPIC_WINDOW_HOURS)
    rows = _topic_rows(store, since)
    refs = _ref_topics(store, rows)
    keyword_rows = [row for row in rows if _ref_topic(row["refs"]) is None]
    pairs, pair_members = _pair_topics(keyword_rows, threshold=threshold, pair_min=TOPIC_PAIR_MIN)
    members: dict[str, set[int]] = dict(pair_members)
    for row in rows:
        ref = _ref_topic(row["refs"])
        if ref is not None:
            members.setdefault(ref, set()).add(int(row["seq"]))
    candidates = sorted(refs + pairs, key=lambda t: (-int(t["count"]), t["fingerprint"]))
    state = load_state(Path(store.root))
    shelved = state.get("topics") if isinstance(state.get("topics"), dict) else {}
    evidence = _progress_evidence(store, since)
    refused = _recent_rejections(store, since)
    # Filter first, then resolve provenance: only the topics that can still
    # reach the model need a verdict, so the id budget is spent on those and a
    # global cap can never quietly strip a survivor of its protection (#2).
    live: list[dict[str, Any]] = []
    for topic in candidates:
        count = int(topic["count"])
        if count < threshold:
            continue
        record = shelved.get(topic["fingerprint"]) if isinstance(shelved, dict) else None
        if isinstance(record, dict):
            until = _parse_ts(record.get("shelved_until"))
            if until is not None and until > now:
                continue
        if _has_progress(topic, evidence, set(topic.get("tokens") or [])):
            continue
        live.append(topic)
    origins = _topic_origins(
        store, rows, members, only={str(topic["fingerprint"]) for topic in live}
    )
    # Independent 口径 for the same question (r3 #3): the model can shelve a
    # topic by citing nothing and writing “非 Sir 请求、非告警”. The server now
    # compares the topic's own text with recent Sir messages and alerts.
    sir_text, alert_text = _protected_text(store, since)
    out: list[dict[str, Any]] = []
    recovered: list[dict[str, Any]] = []
    seen: set[str] = set()
    for topic in live:
        count = int(topic["count"])
        fingerprint = str(topic["fingerprint"])
        seen.add(fingerprint)
        info = origins.get(fingerprint) or {}
        origin = str(info.get("origin") or "")
        protected_by = (
            origin
            or ("unknown_origin" if info.get("unknown") else "")
            or (_text_protection(topic, sir_text, alert_text) or "")
            or ("keyword" if _keyword_protected(topic) else "")
        )
        rejection = refused.get(fingerprint)
        why = rejection["why"] if rejection else ""
        detail = rejection["detail"] if rejection else ""
        refused_note = f"上次搁置被拒（{why}{'：' + detail if detail else ''}）。" if why else ""
        if protected_by:
            options = (
                f"这个话题不可搁置（{PROTECTION_HINTS.get(protected_by, protected_by)}）；"
                "只能发一个具体的 k0_requests 动作，或说明为什么应当放弃这件事。"
            )
        elif why in {"already_shelved", "cumulative_cap"}:
            options = "只能发一个具体的 k0_requests 动作，或说明为什么应当放弃这件事；搁置不再接受。"
        else:
            options = (
                "二选一：发一个具体的 k0_requests 动作，或用 shelve_topics 写明搁置原因"
                f"（{DECLARATION_HINT}），24小时内不再提。"
            )
        out.append(
            {
                "topic": fingerprint,
                "label": topic["label"],
                "count": count,
                "hours": TOPIC_WINDOW_HOURS,
                **({"shelve_rejected": why} if why else {}),
                **({"protected_by": protected_by} if protected_by else {}),
                # Kept for apply_shelves (provenance + protection keywords +
                # expiry recovery, which must survive the thought window);
                # view() strips private keys before the model ever sees them.
                "_topic": {
                    "tokens": list(topic.get("tokens") or []),
                    "kind": str(topic.get("kind") or "keyword"),
                    "sample": str(topic.get("sample") or "")[:200],
                    "origin": origin,
                    "unknown": bool(info.get("unknown")),
                    "refs_scanned": int(info.get("refs_scanned") or 0),
                    "refs_resolved": int(info.get("refs_resolved") or 0),
                },
                "instruction": (
                    f"「{topic['label']}」24小时内已出现 {count} 次，期间没有对应动作成功。"
                    f"{refused_note}{options}"
                ),
            }
        )
    # Expired shelves whose thoughts are already gone: the only record left is
    # the state file, and an unresolved topic must not leave the agenda just
    # because it was quiet while parked. One extra evidence query covers all of
    # them (bounded by the earliest shelve, not one query per topic).
    expired: list[tuple[str, dict[str, Any]]] = []
    for fingerprint, record in (shelved.items() if isinstance(shelved, dict) else []):
        if fingerprint in seen or not isinstance(record, dict):
            continue
        until = _parse_ts(record.get("shelved_until"))
        if until is None or until > now:
            continue
        expired.append((str(fingerprint), record))
    # Earliest expiry first: if the cap cannot fit every recovered topic, the one
    # parked longest is the one that must be named again.
    expired.sort(
        key=lambda item: (
            _parse_ts(item[1].get("shelved_until")) or now,
            item[0],
        )
    )
    if expired:
        starts = [
            stamp.isoformat()
            for stamp in (_parse_ts(record.get("shelved_at")) for _key, record in expired)
            if stamp is not None
        ]
        wider = min([since, *starts]) if starts else since
        older = _progress_evidence(store, wider)
        for fingerprint, record in expired:
            topic = {
                "fingerprint": fingerprint,
                "label": str(record.get("label") or fingerprint),
                "count": int(_number(record.get("count"))),
                "tokens": _string_list(record.get("tokens")),
                "kind": str(record.get("kind") or "keyword"),
                "sample": str(record.get("sample") or ""),
            }
            if _has_progress(topic, older, set(topic["tokens"])):
                continue
            capped = _number(record.get("total_seconds")) >= SHELVE_MAX_TOTAL_HOURS * 3600
            rejection = refused.get(fingerprint)
            why = rejection["why"] if rejection else ""
            detail = rejection["detail"] if rejection else ""
            refused_note = f"上次搁置被拒（{why}{'：' + detail if detail else ''}）。" if why else ""
            stored_origin = str(record.get("origin") or "")
            protected_by = (
                (stored_origin if stored_origin in PROTECTION_HINTS else "")
                or (_text_protection(topic, sir_text, alert_text) or "")
                or ("keyword" if _keyword_protected(topic) else "")
            )
            # A notice that was already put in front of the model once is not a
            # notice any more: it stays on the agenda as a plain entry at the
            # bottom instead of refilling the recovery band every round (#1).
            announced = _parse_ts(record.get("recovery_notice_at")) is not None
            recovered.append(
                {
                    "topic": fingerprint,
                    "label": topic["label"],
                    "count": int(topic["count"]),
                    "hours": TOPIC_WINDOW_HOURS,
                    "recovered": True,
                    **({"recovery_repeat": True} if announced else {}),
                    "shelved_reason": str(record.get("reason") or ""),
                    "shelve_capped": capped,
                    **({"shelve_rejected": why} if why else {}),
                    **({"protected_by": protected_by} if protected_by else {}),
                    "_topic": {
                        "tokens": topic["tokens"],
                        "kind": topic["kind"],
                        "sample": topic["sample"],
                        "origin": str(record.get("origin") or ""),
                        "announced": announced,
                        "refs_scanned": int(_number(record.get("refs_scanned"))),
                        "refs_resolved": 0,
                    },
                    "instruction": (
                        f"「{topic['label']}」的搁置已到期，期间没有成功进展"
                        + ("；累计搁置已达上限，不再接受搁置" if capped else "")
                        + "。回到议程：要么发一个具体的 k0_requests 动作，要么说明为什么应当放弃这件事。"
                        + refused_note
                    ),
                }
            )
    # Rank by band, then cap: protected > unannounced recovery (limited) > the
    # rest of the live agenda > recovery overflow > already-announced recovery.
    # The flat "recovered first, cap last" order let three harmless parks hold
    # all three view slots and hide a Sir request indefinitely (review r3 #1).
    return _rank_escalations(recovered, out)[:TOPIC_ESCALATION_LIMIT]


def _reject(
    rejections: list[dict[str, Any]], topic: str, why: str, **extra: Any
) -> None:
    rejections.append({"topic": topic, "why": why, **extra})


def apply_shelves(
    store: MindStore, items: Sequence[Mapping[str, Any]], *, now: datetime | None = None
) -> list[dict[str, Any]]:
    """Persist the model's shelve decisions; only real escalations are accepted.

    The old version wrote any non-empty fingerprint for ``SHELVE_HOURS`` and
    refreshed the deadline on every call, so the model could park a topic it
    never saw, or keep one parked forever, silencing the escalation that exists
    to notice stagnation. Accepted only when:

    * the fingerprint is in the slice ``view()`` actually showed (top
      ``TOPIC_VIEW_SLOTS``, or shown within ``DELIVERY_GRACE``) — unknown →
      rejected, so the model cannot park a topic it never saw (#4);
    * no structural, text-overlap or keyword protection applies (Sir's messages
      and instructions, alerts, K0 safety refusals and K0 faults are read from
      the ledger rows the topic's thoughts cite, or from the server's own recent
      Sir/alert text; ``PROTECTED_TOPIC_KEYWORDS`` is the last fallback 口径);
    * no shelve is currently active (no renewal inside the window);
    * cumulative shelving is below ``SHELVE_MAX_TOTAL_HOURS`` (else forced back);
    * when provenance cannot be established, ``reason`` states both "非 Sir
      请求" and "非告警" — the declaration is written to ``topic_shelve_audit``
      so a self-declared park is auditable (review r2 #2).

    A rejected item is written to the ledger as ``topic_shelve_rejected`` so the
    refusal is observable instead of looking like a silent no-op, and "applied"
    is only returned after the state file actually persisted.
    """
    now = now or datetime.now(UTC)
    if not items:
        return []
    root = Path(store.root)
    # Only what the model was shown: view() emits ``TOPIC_VIEW_SLOTS`` entries,
    # so accepting the whole eight-item report let a topic the model never saw
    # be parked (#4). The grace window keeps a topic that *was* shown shelvable
    # in the round that showed it, even after this very call re-ran the report.
    try:
        report = topic_report(store, now=now)
    except Exception:  # noqa: BLE001 - no readable agenda means nothing to shelve
        report = []
    escalated = {str(entry["topic"]): entry for entry in report[:TOPIC_VIEW_SLOTS]}
    for fingerprint in _delivered_since(root, now):
        for entry in report:
            if str(entry["topic"]) == fingerprint:
                escalated.setdefault(fingerprint, entry)
    applied: list[dict[str, Any]] = []
    rejections: list[dict[str, Any]] = []
    try:
        with _state_lock(root):
            state = load_state(root)
            topics = state.setdefault("topics", {})
            if not isinstance(topics, dict):
                topics = {}
                state["topics"] = topics
            for item in list(items)[:2]:
                fingerprint = str(item.get("topic", ""))[:120]
                reason = _trim(item.get("reason"), 300)
                if not fingerprint or not reason:
                    _reject(rejections, fingerprint, "empty")
                    continue
                previous = topics.get(fingerprint)
                if not isinstance(previous, dict):
                    previous = {}
                until_previous = _parse_ts(previous.get("shelved_until"))
                if until_previous is not None and until_previous > now:
                    # No renewal inside the window: the topic is off the agenda
                    # precisely because it was parked, not because it stopped
                    # happening.
                    _reject(rejections, fingerprint, "already_shelved")
                    continue
                current = escalated.get(fingerprint)
                if current is None:
                    _reject(rejections, fingerprint, "not_escalated")
                    continue
                meta = current.get("_topic") if isinstance(current.get("_topic"), dict) else {}
                protection = _protection_of({**current, **meta})
                if protection:
                    _reject(
                        rejections,
                        fingerprint,
                        "protected",
                        protected_by=protection,
                        detail=PROTECTION_HINTS.get(protection, protection),
                    )
                    continue
                total = _number(previous.get("total_seconds"))
                if total >= SHELVE_MAX_TOTAL_HOURS * 3600:
                    _reject(rejections, fingerprint, "cumulative_cap")
                    continue
                if not _declared_safe(reason):
                    # No ledger row ties this topic to Sir or to an alert, so the
                    # model must assert it in writing; the assertion is audited.
                    _reject(
                        rejections,
                        fingerprint,
                        "unverified_origin",
                        detail=DECLARATION_HINT,
                    )
                    continue
                until = now + timedelta(hours=SHELVE_HOURS)
                topics[fingerprint] = {
                    "label": str(current.get("label", ""))[:120],
                    "reason": reason,
                    "shelved_at": previous.get("shelved_at") or now.isoformat(),
                    "shelved_until": until.isoformat(),
                    "times": int(_number(previous.get("times"))) + 1,
                    "total_seconds": total + SHELVE_HOURS * 3600,
                    "count": int(_number(current.get("count"))),
                    "tokens": _string_list(meta.get("tokens"))[:TOPIC_TOP_TOKENS],
                    "kind": str(meta.get("kind") or "keyword"),
                    "sample": str(meta.get("sample") or "")[:200],
                    "origin": "declared",
                    "refs_scanned": int(_number(meta.get("refs_scanned"))),
                }
                applied.append(
                    {
                        "topic": fingerprint,
                        "reason": reason,
                        "until": until.isoformat(),
                        "origin": "declared",
                        "refs_scanned": int(_number(meta.get("refs_scanned"))),
                    }
                )
                # dlc-port（默认关闭）：搁置即"明确不办"，承诺结清为 declined。
                # 不结清的话，一条被搁置的话题会继续按 TTL 记"未兑现"，那是诬告。
                try:
                    from dlc_port import commitment as _dlc_commitment
                    from dlc_port import flags as _dlc_flags

                    book = state.get("commitments")
                    current = book.get(fingerprint) if isinstance(book, dict) else None
                    if _dlc_flags.active("commitment") and isinstance(current, dict):
                        if current.get("status") == "pending":
                            book[fingerprint] = _dlc_commitment.settle(
                                current,
                                fulfilled=False,
                                now_ms=now.timestamp() * 1000,
                                reason="shelved",
                            )
                except ImportError:
                    pass
            if applied:
                save_state(root, state)
    except OSError:
        # Not persisted means not applied: reporting success here is how a
        # "parked" topic silently came back a round later.
        for entry in applied:
            _reject(rejections, entry["topic"], "state_write_failed")
        applied = []
    for entry in applied:
        store.append("topic_shelved", dict(entry), source="mind-governance")
        # Audit: provenance was not provable from the ledger, so the park rests
        # on the model's own written declaration. Recorded separately from the
        # state file so it survives the shelf and can be reviewed later.
        try:
            store.append(
                "topic_shelve_audit",
                {
                    "topic": entry["topic"],
                    "why": "no_structural_origin",
                    "origin": "declared",
                    "reason": entry["reason"],
                    "refs_scanned": int(_number(entry.get("refs_scanned"))),
                    "shelved_until": entry["until"],
                },
                source="mind-governance",
            )
        except Exception:  # noqa: BLE001 - the state file already committed
            pass
    for rejection in rejections:
        store.append("topic_shelve_rejected", dict(rejection), source="mind-governance")
    if applied:
        _invalidate(root, "topics")
    return applied


def _has_sources(root: Path) -> bool:
    """A brand-new data root gets no all-dash checkup line."""
    return (Path(root) / TRACE_REL).is_file() or (Path(root) / "daemon.db").is_file()


# ------------------------------------------------------------- entry point


COMMITMENT_TTL_MINUTES = 20.0


def _dlc_commitment_view(
    store: MindStore, topics: Sequence[Mapping[str, Any]], now: datetime
) -> dict[str, dict[str, Any]]:
    """承诺闸（dlc-port，默认关闭）：计划 + TTL + 未兑现记账。

    上游把承诺挂在"自主唤醒要办的那件事"上，超时没核对就自动判未解决。
    JARVIS 里对应物是**升级名单**：一条话题反复进名单，代表系统在要求我办它。
    这里不另起账本——承诺就记在 mind_governance 自己的状态文件里，和搁置共用
    一份 topics 账：

    * 新进名单 → 立一条承诺（plan 先空着，模型在 reason 里交代怎么查）；
    * 离开名单且没被搁置 → 结清（办完，不惩罚）；
    * 超过 TTL 还在名单上 → 记一条 ``topic_commitment_missed``，重新计时并累加；
    * 被搁置 → 在 ``apply_shelves`` 里结清为 declined（明确不办，不算赖账）。

    ``shadow``：算得出、看得见、不落盘；``off``：连这个函数都不进。
    """
    try:
        from dlc_port import commitment, flags
    except ImportError:  # 没装这份代码就等于没有这道闸
        return {}
    mode = flags.mode("commitment")
    if mode == flags.OFF:
        return {}
    now_ms = now.timestamp() * 1000
    root = Path(store.root)
    view: dict[str, dict[str, Any]] = {}
    opened: list[str] = []
    missed: list[dict[str, Any]] = []
    try:
        with _state_lock(root):
            state = load_state(root)
            book = state.get("commitments")
            if not isinstance(book, dict):
                book = {}
                state["commitments"] = book
            present = {str(topic.get("topic") or "") for topic in topics}
            for topic in topics:
                fingerprint = str(topic.get("topic") or "")
                if not fingerprint:
                    continue
                current = book.get(fingerprint)
                if not isinstance(current, dict) or current.get("status") != "pending":
                    current = commitment.new_commitment(
                        topic=fingerprint,
                        plan=str(current.get("plan") or "") if isinstance(current, dict) else "",
                        now_ms=now_ms,
                        ttl_minutes=COMMITMENT_TTL_MINUTES,
                        previous=current if isinstance(current, dict) else None,
                    )
                    book[fingerprint] = current
                    opened.append(fingerprint)
                else:
                    expired = commitment.expiry(current, now_ms=now_ms)
                    if expired:
                        missed.append(expired)
                        # **重新计时 + missed+1**：用独立的续期状态转换，
                        # 不是 new_commitment（它对 pending 原样返回，会让下一
                        # 次 view 立刻又\"过期\"，missed 按读取次数虚增）。
                        current = commitment.renew(
                            current,
                            now_ms=now_ms,
                            ttl_minutes=COMMITMENT_TTL_MINUTES,
                        )
                        book[fingerprint] = current
                age = commitment.overdue_minutes(current, now_ms=now_ms)
                view[fingerprint] = {
                    "age_minutes": round(age, 1),
                    "ttl_minutes": float(current.get("ttl_minutes") or COMMITMENT_TTL_MINUTES),
                    "missed": int(current.get("missed") or 0),
                    "overdue": age >= float(current.get("ttl_minutes") or COMMITMENT_TTL_MINUTES),
                }
            for fingerprint, current in list(book.items()):
                if isinstance(current, dict) and current.get("status") == "pending" and fingerprint not in present:
                    book[fingerprint] = commitment.settle(
                        current, fulfilled=True, now_ms=now_ms, reason="off_agenda"
                    )
            if mode == flags.ON:
                save_state(root, state)
    except OSError:
        return {}
    if mode == flags.SHADOW:
        if opened or missed:
            try:
                store.append(
                    "dlc_shadow",
                    {
                        "feature": "commitment",
                        "would_open": opened[:8],
                        "would_miss": [row["topic"] for row in missed][:8],
                    },
                    source="mind-governance",
                )
            except Exception:  # noqa: BLE001 - shadow 记录失败不能挡住这一轮
                pass
        return view
    if opened:
        try:
            store.append(
                "topic_commitment_opened",
                {"topics": opened[:8], "ttl_minutes": COMMITMENT_TTL_MINUTES},
                source="mind-governance",
            )
        except Exception:  # noqa: BLE001
            pass
    for row in missed:
        try:
            store.append("topic_commitment_missed", dict(row), source="mind-governance")
        except Exception:  # noqa: BLE001
            pass
    return view


def view(
    store: MindStore,
    *,
    now: datetime | None = None,
    include_checkup: bool = True,
    topic_threshold: int = TOPIC_THRESHOLD,
) -> dict[str, Any]:
    """The context block this module contributes; empty keys are omitted.

    Fail-open by design: the caller is the thinking loop, and a governance bug
    must cost a line of context, never a round of cognition.
    """
    now = now or datetime.now(UTC)
    root = Path(store.root)
    out: dict[str, Any] = {}
    try:
        feedback = k0_feedback(store, now=now)
    except Exception:  # noqa: BLE001 - never stop a round
        feedback = None
    if feedback:
        out["k0_feedback"] = feedback
    try:
        escalations = _cached(
            root, "topics", lambda: topic_report(store, now=now, threshold=topic_threshold)
        )
    except Exception:  # noqa: BLE001
        escalations = []
    if escalations:
        # Two slots hid the recall-timeout topic behind two execution-channel
        # gaps on 2026-10-30; three keeps the stagnant agenda visible. The slice
        # is also the contract with apply_shelves: a topic that never reached
        # this list must not be parkable (#4).
        shown = escalations[:TOPIC_VIEW_SLOTS]
        out["topic_escalations"] = [
            {key: value for key, value in topic.items() if not key.startswith("_")}
            for topic in shown
        ]
        try:
            commitments = _dlc_commitment_view(store, shown, now)
        except Exception:  # noqa: BLE001 - 承诺闸出错不能吃掉升级条目
            commitments = {}
        if commitments:
            for topic in out["topic_escalations"]:
                entry = commitments.get(str(topic.get("topic") or ""))
                if entry is not None:
                    topic["commitment"] = entry
        _remember_delivered(root, shown, now=now)
        # A recovery notice is delivered once. Stamping it here (and not inside
        # topic_report) keeps "announced" meaning "the model saw it", and the
        # cache is dropped so the next round ranks it as an ordinary topic.
        try:
            mark_recovery_delivered(store, shown, now=now)
        except Exception:  # noqa: BLE001 - never stop a round
            pass
    if include_checkup and _has_sources(root):
        # Cache the *scan*, never the decision: `checkup_due` used to be inside
        # the cache, so one "deliver" answer was replayed on every round for the
        # whole TTL instead of honouring its own 15-minute material-change gate.
        try:
            summary = _cached(
                root, "checkup_summary", lambda: collect_checkup(root, store, now=now)
            )
            text = checkup_due(root, summary, now=now)
        except Exception:  # noqa: BLE001
            text = None
        if text:
            out["self_checkup"] = text
    return out


def self_evaluate() -> dict[str, object]:
    """Static wiring report for the integration registry; never runtime proof."""
    return {
        "module": "mind_governance",
        "domain": "thinking-loop self-awareness: cost/backlog checkup, K0 refusal repair, topic stagnation",
        "current_version": (
            "Read-only 24h checkup from turn-traces/mind.db/daemon.db with material-change gating; "
            "k0_feedback echoes refusals plus legal params/example and escalates a 3-strike streak; "
            "topic_report escalates gap-ref or keyword-pair topics repeated >=20 times without progress, "
            "returns expired shelves in a capped recovery band ranked below every protected topic, "
            "delivers a recovery notice once (view() stamps it), and blocks shelving on ledger "
            "provenance (Sir message/alert/K0 fault), on an independent text overlap with recent "
            "Sir/alert rows, on an unverifiable origin (fail closed), or on keywords, requiring an "
            "audited declaration only when none of those apply"
        ),
        "known_limitations": [
            "Keyword topics use CJK bigrams plus a fixed stoplist; they are a signal, not a semantic label.",
            "Structural provenance only sees what a thought cites in refs; thoughts that cite nothing fall back to the Sir/alert text overlap, then keywords, then the model's audited 非 Sir 请求、非告警 declaration.",
            "The Sir/alert text overlap compares CJK bigrams over the last 300 such rows; it can over-protect (kept on the agenda) but never under-protects a row it read.",
            "A bare 32-hex ref is still read as a belief id when a thought cites no gap:/belief: prefix, so an entry id in that position can split a topic.",
            "Turn-trace totals cover the last 8MB of current.jsonl, so extreme volume can undercount a day.",
            "daemon.db is read read-only; a locked or missing file renders — rather than a number.",
            "Escalation changes what the model is told, not what it does; no action is executed here.",
        ],
    }


__all__ = [
    "K0_STREAK_THRESHOLD",
    "TOPIC_THRESHOLD",
    "SHELVE_HOURS",
    "apply_shelves",
    "checkup_due",
    "collect_checkup",
    "k0_feedback",
    "render_checkup",
    "reset_cache",
    "self_evaluate",
    "sense_backlog",
    "topic_report",
    "view",
]
