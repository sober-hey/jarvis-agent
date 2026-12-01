"""Sir 回日报邮件时的回执归口（life-memory E 包）。

从回信正文里认出 ``#q-xxxxxxxxxxxx`` 编号，且这张卡是生活记忆开的确认卡
（``source_kind='item_confirm'`` 且 ``source_ref`` 以 ``life:`` 开头）时，交给
``life_memory.apply_reply`` 写回，并给 Sir 一句回执；其余情况返回 ``None``，
让这封信继续走原来的路（spine 卡 / K1 命令 / 聊天）。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Mapping

MODULE = "digest_reply"
VERSION = "1.0"

#: 卡片编号锚点，由 decision_inbox/session_registry 生成（``q-`` + 12 位 hex）
INBOX_RE = re.compile(r"#(q-[0-9a-f]{12})")
DOMAIN_CN = {"location": "定位", "health": "健康", "recording": "录音"}


def inbox_id_from_text(body: str) -> str | None:
    match = INBOX_RE.search(str(body or ""))
    return match.group(1) if match else None


def _card(root: Path | str | None, inbox_id: str) -> dict[str, Any] | None:
    try:
        import session_registry

        rows = session_registry.open_registry(root, readonly=True).read(
            "SELECT * FROM inbox WHERE inbox_id=?", (inbox_id,)
        )
    except Exception:  # noqa: BLE001 - 库还没建/老数据：不是生活卡
        return None
    return dict(rows[0]) if rows else None


def reply_text(source_ref: str, result: Mapping[str, Any]) -> str:
    """把 apply_reply 的计数说成人话（``life:<领域>:<日期>`` → 「Sir，11-23 的定位判断已更新…」）。"""
    parts = str(source_ref).split(":")
    domain = parts[1] if len(parts) > 1 else ""
    day = parts[2] if len(parts) > 2 else ""
    short = day[5:] if len(day) >= 10 else day
    text = (f"Sir，{short} 的{DOMAIN_CN.get(domain, '生活')}判断已更新："
            f"{int(result.get('confirmed') or 0)} 条确认，{int(result.get('corrected') or 0)} 条改正。")
    ignored = int(result.get("ignored") or 0)
    if ignored:
        text += f"另有 {ignored} 条没对上编号，先没记，下次日报再问。"
    return text


def route(root: Path | str | None, body: str, *, now: float) -> str | None:
    """认得出生活确认卡就写回并返回给 Sir 的回执文字；否则 ``None``。"""
    inbox_id = inbox_id_from_text(body)
    if not inbox_id:
        return None
    card = _card(root, inbox_id)
    if not card or card.get("source_kind") != "item_confirm":
        return None
    source_ref = str(card.get("source_ref") or "")
    if not source_ref.startswith("life:"):
        return None
    try:
        import life_memory

        result = life_memory.apply_reply(root, inbox_id, str(body or ""), now=now) or {}
    except Exception:  # noqa: BLE001 - 写回失败就当没认出来，让信继续走原路（卡还在，不丢）
        return None
    if not result.get("ok"):
        return None
    return reply_text(source_ref, result)


def self_evaluate() -> dict[str, object]:
    """Static metadata only（供 integration_registry 的接线合同检查）。"""
    return {
        "module": MODULE,
        "domain": "digest_reply",
        "current_version": VERSION,
        "known_limitations": [
            "只认正文里带 #q-xxxxxxxxxxxx 编号、且卡片 source_kind=item_confirm、source_ref 以 life: 开头的回信",
            "认不出或写回失败一律返回 None，邮件继续走原来的路（卡还在，不丢）",
            "不解析自由格式的对错文本：逐条判定在 life_memory.apply_reply 里做",
        ],
    }
