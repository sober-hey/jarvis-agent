"""Queue one JARVIS spine card into the existing email outbox.

Delivery is deliberately split from answering: this module only writes a
`.eml` draft in mail_bridge's protocol.  A reply still goes through the card
service and can only be consumed once.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from spine_cards import OpenCard
from task_api import write_outbox_draft

CARD_SUBJECT = re.compile(r"\[JARVIS 卡片 #(\d+)\]")


def deliver_card(root: str | Path, card: OpenCard, *, to_addr: str) -> Path:
    if not to_addr.strip():
        raise ValueError("card recipient is required")
    lines = [
        f"JARVIS 需要你拍板：{card.title}",
        "",
        card.text,
    ]
    if card.options:
        lines += ["", "选项："] + [f"{index}. {item}" for index, item in enumerate(card.options, 1)]
    if card.run_id is not None:
        lines += ["", f"run: {card.run_id}"]
    lines += ["", f"回复时保留主题里的 [JARVIS 卡片 #{card.id}]。"]
    return write_outbox_draft(
        Path(root) / "outbox",
        message_id=f"<spine-card-{card.id}@jarvis.invalid>",
        to_addr=to_addr,
        subject=f"[JARVIS 卡片 #{card.id}] {card.title}",
        text="\n".join(lines),
        file_stem=f"spine-card-{card.id}",
        kind="sir_ask",
    )


def card_id_from_subject(subject: str) -> int | None:
    match = CARD_SUBJECT.search(subject or "")
    return int(match.group(1)) if match else None


def describe(card: OpenCard) -> dict[str, Any]:
    return {
        "id": card.id,
        "run_id": card.run_id,
        "title": card.title,
        "options": list(card.options),
        "state": card.state,
    }

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "spine_card_delivery",
        "domain": "feature_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
