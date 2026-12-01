"""Inbound email reply -> one spine card answer.

Mail_bridge keeps SMTP/IMAP and sender authentication.  This module only maps
an authenticated Sir reply with `[JARVIS 卡片 #id]` in the subject to the one
`CardService.answer` call that creates the follow-up run; the daemon's spine
tick dispatches it.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import spine_writer
from spine_card_delivery import card_id_from_subject
from spine_cards import CardService


def _bind_core_package() -> None:
    current = sys.modules.get("jarvis")
    if current is not None and hasattr(current, "__path__"):
        return
    package_dir = Path(__file__).resolve().parent.parent / "src" / "jarvis"
    spec = importlib.util.spec_from_file_location(
        "jarvis", package_dir / "__init__.py", submodule_search_locations=[str(package_dir)]
    )
    if spec is None or spec.loader is None:
        raise ImportError("src/jarvis package not found")
    module = importlib.util.module_from_spec(spec)
    sys.modules["jarvis"] = module
    spec.loader.exec_module(module)


_bind_core_package()

from jarvis.spine import Store  # noqa: E402


def answer_from_email(root: str | Path, card_id: int, text: str, *, by: str) -> dict[str, Any]:
    root = Path(root)
    path = root / "state" / "spine" / "spine.db"
    if not path.is_file():
        raise FileNotFoundError(path)
    store = spine_writer.open_store(path, root)  # A-R2-3.6：跨进程打开走统一入口
    try:
        return CardService(store).answer(card_id, text, by=by, now=_now())
    finally:
        store.close()


def _now() -> str:
    from datetime import datetime

    return datetime.now().astimezone().isoformat()


__all__ = ["answer_from_email", "card_id_from_subject"]


def self_evaluate() -> dict[str, object]:
    """静态自评（A-R2-3.5 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "spine_mail_inbound",
        "domain": "spine_mail_inbound",
        "current_version": "1.0",
        "known_limitations": ["只解析主题行里的卡片号并转交 CardService", "不直接发信，投递归 mail_bridge"],
    }
