"""Assemble per-Session context: this Session's summary + recent msgs + relevant global memory."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import mode_flags
import session_registry
import session_summary

MODULE = "session_context"
VERSION = "p2-r1"

# 待确认参数，见方案附录 A
RECENT_MESSAGES = 20
ROUTINE_MESSAGES = 3
# 待确认参数 ARCHIVED_MEMORY_WEIGHT，见方案附录 A
ARCHIVED_MEMORY_WEIGHT = 0.5


def self_evaluate() -> dict[str, object]:
    return {"module": MODULE, "domain": "session",
            "current_version": VERSION,
            "known_limitations": ["跨 Session 记忆依赖 P3；P3 未上线时只装配本 Session 与 routine"]}


def _state_db(root: Path) -> Path:
    return Path(root) / "engine-home" / "state.db"


def _read_messages(root: Path, session_id: str, *, limit: int) -> list[dict]:
    path = _state_db(root)
    if not path.exists():
        return []
    try:
        conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
        try:
            rows = conn.execute(
                "SELECT role,content FROM messages WHERE role IN ('user','assistant') "
                "AND session_id=? ORDER BY timestamp DESC,id DESC LIMIT ?",
                (session_id, limit)).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return []
    rows.reverse()
    return [{"role": r[0], "content": str(r[1] or "")} for r in rows]


def _summary_message(root: Path, session_id: str, *,
                     label: str = "[本 Session 摘要] ") -> dict | None:
    try:
        reg = session_registry.open_registry(root)
        row = reg.get(session_id)
        if not row:
            return None
        card = json.loads(row.get("summary_json") or "{}")
        text = session_summary.card_to_text(card)
        if not text:
            title = str(row.get("title") or "")
            goal = str(row.get("goal") or "")
            text = f"{title} {goal}".strip()
        if not text:
            return None
        return {"role": "system", "content": label + text}
    except Exception:  # noqa: BLE001
        return None


def candidate_cards(root: Path, session_ids, *, limit: int = 2) -> list[dict[str, Any]]:
    """归属不确定时的兜底上下文：前几名候选会话的摘要卡（**只加不减**）。

    归属器兜底时上下文必须与线上现行行为一致（全量最近时间线），这里只是往前再补几张
    候选会话的摘要卡，绝不替换或裁剪任何既有上下文。
    """
    out: list[dict[str, Any]] = []
    seen: list[str] = []
    for sid in session_ids or []:
        key = str(sid or "")
        if not key or key in seen:
            continue
        seen.append(key)
        if len(out) >= max(0, int(limit)):
            break
        message = _summary_message(Path(root), key, label=f"[候选会话 {key} 摘要] ")
        if message:
            out.append(message)
    return out


def _global_recall(root: Path, message: str, *, limit: int = 8) -> list[dict]:
    """P3 全局召回：memory_index 跨 Session 记忆 + （JARVIS_KNOWLEDGE_MODE=on 时）知识库命中。

    知识库命中带来源标注（``source_session`` 设为 ``知识库·<分类>``，装配时渲染成
    ``[来自 知识库·<分类>]``），并受条数上限约束；任何一路不可用都只是少一段召回，
    绝不把知识库/记忆当成检索必需路径。
    """
    out: list[dict] = []
    # 1) 跨 Session 记忆（P3 memory_index.search）
    try:
        import memory_index  # type: ignore
        hits = memory_index.search(Path(root), query=message, limit=limit)
    except Exception:  # noqa: BLE001 - P2 不把 P3 当必需路径
        hits = []
    for hit in hits or []:
        if not isinstance(hit, dict):
            continue
        source_session = str(hit.get("source_session") or "")
        content = str(hit.get("text") or hit.get("content") or "")
        if not content:
            continue
        out.append({"source_session": source_session, "content": content})
    # 2) 知识库检索命中（假开关真正接线）：仅当 JARVIS_KNOWLEDGE_MODE=on
    try:
        knowledge_on = mode_flags.mode("JARVIS_KNOWLEDGE_MODE") == "on"
    except Exception:  # noqa: BLE001
        knowledge_on = False
    if knowledge_on:
        try:
            import knowledge_base  # type: ignore
            kb_limit = min(max(0, int(limit)), knowledge_base.KB_RECALL_LIMIT)
            for hit in knowledge_base.retrieve(Path(root), message, limit=kb_limit) or []:
                content = str(hit.get("content") or "")
                if not content:
                    continue
                category = str(hit.get("category") or "").strip()
                out.append({"source_session": f"知识库·{category}" if category else "知识库",
                            "content": content})
        except Exception:  # noqa: BLE001 - 知识库不可用不影响记忆召回
            pass
    return out[:limit] if limit else out


def assemble(root: Path, *, session_id: str, message: str,
             max_chars: int = 12000) -> list[dict[str, Any]]:
    """返回上下文消息列表 [{role,content}]：本 Session 摘要+近期消息、全局记忆、routine 闲聊。"""
    rootp = Path(root)
    messages: list[dict] = []

    # 1) 本 Session 摘要卡 + 最近消息
    summary_msg = _summary_message(rootp, session_id)
    own = _read_messages(rootp, session_id, limit=RECENT_MESSAGES)
    head = ([summary_msg] if summary_msg else []) + own

    # 2) 全局记忆（P3，跨 Session）
    recall = _global_recall(rootp, message)
    recall_msgs = []
    for hit in recall:
        tag = f"[来自 {hit['source_session']}] " if hit.get("source_session") else ""
        recall_msgs.append({"role": "system", "content": tag + hit["content"]})

    # 3) routine 近期闲聊（少量）
    routine_msgs = _read_messages(rootp, session_registry.ROUTINE, limit=ROUTINE_MESSAGES)

    # 按字节预算从新到旧拼装（超出的丢最早）
    ordered = head + recall_msgs + routine_msgs
    kept: list[dict] = []
    remaining = max_chars
    for item in reversed(ordered):
        content = str(item.get("content") or "")
        size = len(content.encode("utf-8"))
        if size > remaining:
            continue
        kept.append(item)
        remaining -= size
    kept.reverse()

    # 影子期：记录新旧上下文差异（只 id/哈希/字节数，不放原话）
    try:
        if mode_flags.is_shadow("JARVIS_SESSION_ROUTER_MODE"):
            import hashlib
            digest = hashlib.sha256(
                json.dumps([m["content"] for m in kept], ensure_ascii=False).encode("utf-8")
            ).hexdigest()[:16]
            mode_flags.shadow_record(rootp, "session_context",
                                     {"new_bytes": max_chars - remaining, "diff_digest": digest})
    except Exception:  # noqa: BLE001
        pass
    return kept
