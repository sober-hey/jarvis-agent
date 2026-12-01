"""统一待决策收件箱：把三处“等 Sir”归并为唯一待决策项（P1 交付，默认 off）。"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import mode_flags
import session_registry

MODULE = "decision_inbox"
VERSION = "1.0"

SOURCE_KINDS = ("task_waiting_sir", "spine_waiting_input", "spine_card", "approval", "route_ask",
                "research_push", "direction_change", "item_confirm", "irreversible_delete", "spend",
                "conflict_escalation", "reconcile")
URGENCIES = ("low", "normal", "high", "emergency")
SIR_CLASSES = ("", "spend", "irreversible_delete", "direction_change")
#: 待确认参数 收件箱扫描上限，见方案附录 A
SCAN_LIMIT = 200

_URGENCY_RANK = {"emergency": 0, "high": 1, "normal": 2, "low": 3}


def mode() -> str:
    return mode_flags.mode("JARVIS_SESSION_MODE")


def open_item(root: Path | str | None, *, source_kind: str, source_ref: str, title: str,
              question: str, session_id: str | None = None, sir_class: str = "",
              urgency: str = "normal", options: list[str] | None = None,
              due_at: float | None = None, idem_key: str | None = None,
              already_gated: bool = False) -> str | None:
    """开一张待决策卡。``already_gated`` 表示调用方自己的开关已经放行（如三类亲批），
    此时不再受 ``JARVIS_SESSION_MODE`` 影响——否则「亲批开关 on、会话开关 off」会开不出卡，
    卡与实际拦截再次不一致（A-R3-3.3）。"""
    if not already_gated and mode() == "off":
        return None
    if source_kind not in SOURCE_KINDS:
        raise ValueError(f"invalid source_kind {source_kind!r}")
    if urgency not in URGENCIES:
        raise ValueError(f"invalid urgency {urgency!r}")
    if sir_class not in SIR_CLASSES:
        raise ValueError(f"invalid sir_class {sir_class!r}")
    reg = session_registry.open_registry(root)
    existing = reg.read("SELECT inbox_id FROM inbox WHERE source_kind=? AND source_ref=?",
                        (source_kind, str(source_ref)))
    if existing:
        return existing[0]["inbox_id"]
    inbox_id = session_registry.new_inbox_id()
    row = {
        "inbox_id": inbox_id,
        "source_kind": source_kind,
        "source_ref": str(source_ref),
        "session_id": session_id,
        "sir_class": sir_class,
        "urgency": urgency,
        "title": str(title)[:200],
        "question": str(question)[:2000],
        "options_json": json.dumps(list(options or []), ensure_ascii=False),
        "asked_at": time.time(),
        "due_at": due_at,
        "state": "open",
        "answered_at": None,
        "answered_by": None,
        "answer_sha256": None,
    }
    seq = reg.write("inbox.opened", [session_registry.Change("inbox", {"inbox_id": inbox_id}, row)],
                    actor="inbox", session_id=session_id,
                    idem_key=idem_key or f"inbox:{source_kind}:{source_ref}")
    if seq is None:
        rows = reg.read("SELECT inbox_id FROM inbox WHERE source_kind=? AND source_ref=?",
                        (source_kind, str(source_ref)))
        return rows[0]["inbox_id"] if rows else None
    return inbox_id


def _transition(root, inbox_id: str, *, to_state: str, event: str,
                answer_sha256: str | None = None, answered_by: str | None = None) -> bool:
    reg = session_registry.open_registry(root)
    rows = reg.read("SELECT * FROM inbox WHERE inbox_id=?", (inbox_id,))
    if not rows:
        return False
    row = dict(rows[0])
    if row["state"] != "open":
        return False  # 一卡一答
    row["state"] = to_state
    if answer_sha256 is not None:
        row["answer_sha256"] = answer_sha256
        row["answered_at"] = time.time()
        row["answered_by"] = answered_by or "sir"

    def guard(db) -> None:
        current = db.execute("SELECT state FROM inbox WHERE inbox_id=?", (inbox_id,)).fetchone()
        if current is None or current["state"] != "open":
            raise session_registry.Conflict(f"inbox {inbox_id} is no longer open")

    try:
        seq = reg.write(event, [session_registry.Change("inbox", {"inbox_id": inbox_id}, row)],
                        actor="sir" if answered_by else "inbox", guard=guard)
    except session_registry.Conflict:
        return False
    return seq is not None


def answer_item(root: Path | str | None, inbox_id: str, *, answer_sha256: str,
                answered_by: str = "sir") -> bool:
    return _transition(root, inbox_id, to_state="answered", event="inbox.answered",
                       answer_sha256=answer_sha256, answered_by=answered_by)


def expire_item(root: Path | str | None, inbox_id: str) -> bool:
    return _transition(root, inbox_id, to_state="expired", event="inbox.expired")


def withdraw_item(root: Path | str | None, inbox_id: str) -> bool:
    return _transition(root, inbox_id, to_state="withdrawn", event="inbox.withdrawn")



def expire_overdue(root: Path | str | None, now: float, *, source_ref_prefix: str = "") -> int:
    """把过了 ``due_at`` 的 open 卡逐张过期，返回处理张数。

    ``source_ref_prefix`` 非空时只处理该前缀的卡（生活记忆用 ``"life:"``），
    这样一轮 upkeep 只碰自己开的卡，不影响其它来源。出错返回 0，不抛。
    """
    try:
        reg = session_registry.open_registry(root)
        rows = reg.read("SELECT inbox_id, source_ref FROM inbox "
                        "WHERE state='open' AND due_at IS NOT NULL AND due_at < ?", (float(now),))
    except Exception:  # noqa: BLE001 - 读不到就当没有过期卡
        return 0
    expired = 0
    for row in rows:
        if source_ref_prefix and not str(row["source_ref"]).startswith(source_ref_prefix):
            continue
        if expire_item(root, row["inbox_id"]):
            expired += 1
    return expired


def list_open(root: Path | str | None, *, limit: int = 100) -> list[dict]:
    reg = session_registry.open_registry(root, readonly=False)
    rows = reg.read("SELECT * FROM inbox WHERE state='open' ORDER BY asked_at DESC LIMIT ?", (limit,))
    return sorted(rows, key=lambda row: (_URGENCY_RANK.get(row["urgency"], 9), -float(row["asked_at"])))


def count_open(root: Path | str | None) -> int:
    reg = session_registry.open_registry(root)
    rows = reg.read("SELECT COUNT(*) AS n FROM inbox WHERE state='open'")
    return int(rows[0]["n"]) if rows else 0


def scan_sources(root: Path | str | None, *, limit: int = SCAN_LIMIT) -> int:
    """Fold the three existing "waiting for Sir" sources into the inbox (idempotent)."""
    if mode() == "off":
        return 0
    opened = 0
    opened += _scan_task_ledger(root, limit)
    opened += _scan_spine_runs(root, limit)
    opened += _scan_spine_cards(root, limit)
    return opened


def _scan_task_ledger(root, limit: int) -> int:
    try:
        import task_ledger

        ledger = task_ledger.TaskLedger(Path(root) / "task-ledger.db" if root else None)
        with ledger.connection() as db:
            rows = db.execute(
                "SELECT task_id, title, origin_channel, delivery_json FROM tasks "
                "WHERE state='waiting_sir' LIMIT ?", (limit,)).fetchall()
    except Exception:
        return 0
    try:
        from channel_policy import visible_to_sir
    except Exception:  # noqa: BLE001
        def visible_to_sir(_row):
            return True
    opened = 0
    for row in rows:
        if not visible_to_sir(row):
            continue
        before = count_open(root)
        opened_id = open_item(root, source_kind="task_waiting_sir", source_ref=row["task_id"],
                              title=row["title"] or "任务等待 Sir", question="任务在等你决定下一步。",
                              urgency="normal")
        if opened_id and count_open(root) > before:
            opened += 1
    return opened


def _scan_spine_runs(root, limit: int) -> int:
    try:
        import spine_writer

        store = spine_writer.open_store(Path(root) / "state" / "spine" / "spine.db", root)
        rows = store.view.rows("runs")
    except Exception:
        return 0
    opened = 0
    for run in rows:
        if str(run.get("state")) != "waiting_input":
            continue
        if opened >= limit:
            break
        before = count_open(root)
        detail = run.get("detail") or {}
        question = "spine 运行在等你回答。"
        if isinstance(detail, dict) and detail.get("ask"):
            question = str(detail["ask"])[:2000]
        opened_id = open_item(root, source_kind="spine_waiting_input", source_ref=str(run["id"]),
                              title=f"spine run {run['id']} 等待输入", question=question,
                              urgency="high")
        if opened_id and count_open(root) > before:
            opened += 1
    return opened


def _scan_spine_cards(root, limit: int) -> int:
    try:
        import spine_cards

        cards = spine_cards.CardService(Path(root)).open_cards()
    except Exception:
        return 0
    opened = 0
    for card in cards:
        if opened >= limit:
            break
        card_id = str(card.get("id") if isinstance(card, dict) else card)
        before = count_open(root)
        opened_id = open_item(root, source_kind="spine_card", source_ref=card_id,
                              title="spine 决策卡", question="有一张卡片等你答复。", urgency="high")
        if opened_id and count_open(root) > before:
            opened += 1
    return opened


def self_evaluate() -> dict[str, object]:
    """Static metadata only."""
    return {
        "module": MODULE,
        "domain": "decision inbox",
        "current_version": VERSION,
        "known_limitations": [
            "只归并待决策项，不代替来源系统落账（一卡一答仍由来源系统保证）",
            "原话不落库：只存标题、问题摘要与答复哈希",
            "三源扫描的字段依赖各来源系统的只读视图",
        ],
    }
