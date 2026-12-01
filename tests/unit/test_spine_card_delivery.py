"""Spine card -> email outbox, without sending or auto-answering."""

from __future__ import annotations

from pathlib import Path

from spine_card_delivery import card_id_from_subject, deliver_card
from spine_cards import OpenCard


def card() -> OpenCard:
    return OpenCard(
        id=12,
        run_id=3,
        backend_ref="spine-0003",
        title="要不要部署？",
        text="K0 df 已成功，是否继续 deploy？",
        options=("继续", "暂停"),
        state="open",
    )


def test_deliver_card_queues_email(tmp_path: Path) -> None:
    path = deliver_card(tmp_path, card(), to_addr="sir@example.com")
    assert path.name == "spine-card-12.eml"
    raw = path.read_text(encoding="utf-8", errors="replace")
    assert "[JARVIS 卡片 #12]" in raw
    assert "继续" in raw
    assert path.stat().st_mode & 0o777 == 0o600


def test_subject_parser() -> None:
    assert card_id_from_subject("[JARVIS 卡片 #12] 要不要部署？") == 12
    assert card_id_from_subject("别的主题") is None
