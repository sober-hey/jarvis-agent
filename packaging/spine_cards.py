"""Card helpers for the K3.1 control plane.

The card table lives in the spine; this module only parses the agent's `ask`
block and drives the pure `decide` inputs.  Delivery to email/mobile is a
separate adapter so the core stays testable without a mail bridge.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, cast

# `packaging/jarvis.py`（产品 CLI 壳）与真包 `src/jarvis/` 同名：只要 packaging/ 在
# src/ 前面，`import jarvis` 就会解析成那个壳，`jarvis.spine` 直接
# ModuleNotFoundError: 'jarvis' is not a package。任务交付路径
# （task_workers → spine_cards）只在**交付那一刻**才炸，最难查。
# 导入前无条件把 src/ 提到最前，并清掉已被解析成壳的 sys.modules 项。
import pathlib as _pathlib
import sys as _sys

_SRC = _pathlib.Path(__file__).resolve().parent.parent / "src"
if (_SRC / "jarvis" / "__init__.py").is_file():
    # 必须在**最前**：src 通常已在 PYTHONPATH 里（排在 packaging 之后），
    # 只判"在不在"会跳过插入，于是 `''`(cwd)/packaging 仍然先命中 jarvis 壳。
    _src_text = str(_SRC)
    while _src_text in _sys.path:
        _sys.path.remove(_src_text)
    _sys.path.insert(0, _src_text)
    # 只在**被解析成壳**时才清：正常已经导入的真包不能 pop —— 那会让
    # 已绑在旧父模块上的子模块（jarvis.openai_adapter 等）失去父属性，
    # 之后 `monkeypatch.setattr("jarvis.openai_adapter.x")` 全报 AttributeError，
    # 且测试顺序一变红一批（2026-11-27 全量：35 条 openai_adapter 连坐）。
    _existing = _sys.modules.get("jarvis")
    if _existing is not None and getattr(_existing, "__file__", None) != str(
        _SRC / "jarvis" / "__init__.py"
    ):
        _sys.modules.pop("jarvis", None)
    import importlib as _importlib

    _importlib.invalidate_caches()

from jarvis.spine import RuleSet, Store, decide


import spine_writer
ASK_BLOCK = re.compile(
    r"(?m)^[ \t]*```jarvis-ask[ \t]*\r?\n(.*?)\r?\n[ \t]*```[ \t]*$",
    re.DOTALL,
)


class CardError(RuntimeError):
    """The card could not be parsed or answered."""


@dataclass(frozen=True)
class OpenCard:
    id: int
    run_id: int | None
    backend_ref: str | None
    title: str
    text: str
    options: tuple[str, ...]
    state: str


def parse_ask(text: str) -> dict[str, Any] | None:
    """Return the last ```jarvis-ask block as a validated ask object, or None."""

    blocks = ASK_BLOCK.findall(text or "")
    if not blocks:
        return None
    try:
        value = json.loads(blocks[-1])
    except (ValueError, TypeError) as exc:
        raise CardError(f"jarvis-ask is not valid JSON: {exc}") from None
    if not isinstance(value, dict):
        raise CardError("jarvis-ask must be a JSON object")
    given = cast(dict[str, Any], value)
    title = given.get("title")
    body = given.get("text")
    if not isinstance(title, str) or not title.strip():
        raise CardError("ask.title is required")
    if not isinstance(body, str) or not body.strip():
        raise CardError("ask.text is required")
    options = value.get("options")
    if options is None:
        options = []
    if not isinstance(options, list) or not all(isinstance(item, str) for item in options):
        raise CardError("ask.options must be a list of strings")
    about = value.get("about", "")
    if not isinstance(about, str):
        raise CardError("ask.about must be a string")
    recommend = value.get("recommend")
    if recommend is not None and (isinstance(recommend, bool) or not isinstance(recommend, int)):
        raise CardError("ask.recommend must be an integer")
    return {
        "title": title.strip(),
        "text": body.strip(),
        "options": options,
        "recommend": recommend,
        "about": about,
    }


class CardService:
    def __init__(self, store: Store) -> None:
        self.store = store

    def open_for_run(self, run_id: int, ask: Mapping[str, Any], *, now: str) -> dict[str, Any]:
        facts, value = decide(
            self.store.view,
            {"type": "open_card", "run": run_id, "ask": dict(ask)},
            now,
            RuleSet(version=0, rules=()),
        )
        spine_writer.commit(self.store, lambda _view: facts, at=now)  # D9：跨进程写走统一入口
        cards = value.get("cards") or []
        if not cards:
            raise CardError("card was not created")
        return cards[0]

    def answer(self, card_id: int, answer: str, *, by: str, now: str) -> dict[str, Any]:
        facts, value = decide(
            self.store.view,
            {"type": "answer", "card": card_id, "answer": answer, "by": by},
            now,
            RuleSet(version=0, rules=()),
        )
        spine_writer.commit(self.store, lambda _view: facts, at=now)  # D9：跨进程写走统一入口
        return value

    def open_cards(self) -> list[OpenCard]:
        result: list[OpenCard] = []
        for row in self.store.view.rows("cards"):
            if row.get("state") != "open":
                continue
            try:
                options = tuple(json.loads(row.get("options_json") or "[]"))
            except (ValueError, TypeError):
                options = ()
            result.append(
                OpenCard(
                    id=int(row["id"]),
                    run_id=int(row["run_id"]) if row.get("run_id") is not None else None,
                    backend_ref=str(row["backend_ref"]) if row.get("backend_ref") else None,
                    title=str(row.get("title", "")),
                    text=str(row.get("text", "")),
                    options=options,
                    state=str(row.get("state", "")),
                )
            )
        return result


def answer_task(task_ledger: Any, card: OpenCard, answer: str) -> str:
    """Resume the TaskLedger task bound to a card; returns the task id."""

    if not card.backend_ref:
        raise CardError("card has no task ref")
    task_ledger.release_waiting_input(card.backend_ref, answer)
    return card.backend_ref


__all__ = ["CardError", "CardService", "OpenCard", "answer_task", "parse_ask"]


def self_evaluate() -> dict[str, object]:
    """静态自评（A-R2-3.5 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "spine_cards",
        "domain": "spine_decision_cards",
        "current_version": "1.0",
        "known_limitations": ["只做卡片开/答两个写点，不含投递与重试", "答案原话不落库，只存哈希与判定"],
    }
