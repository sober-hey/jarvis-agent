"""代理协作共享黑板：按 Session 隔离、只追加、只放引用（P4 F4.9）。

黑板落 ``coord.db blackboard``（不写 spine，裁决 MP4-2）。发布只放「产物路径 + sha256 + 摘要」
的引用，不复制大段正文；每条带 publisher 与 hops，``hops > MAX_HOPS`` 拒绝（防循环）。
交叉 Session 读被拒（只按本 Session 过滤）。``kind='plan_change'`` 只登记事件、不改计划，
等主脑裁决。``JARVIS_COORD_MODE=off`` 时读写直返空。
"""

from __future__ import annotations

from pathlib import Path

import coord_ledger
import mode_flags
from ledger_base import Conflict

MODULE = "blackboard"
VERSION = "1.0"

#: 沿用 spine model.MAX_HOPS 的防循环上限
MAX_HOPS = 8


def _off() -> bool:
    try:
        return mode_flags.mode("JARVIS_COORD_MODE") == "off"
    except Exception:
        return True


def open_board(root: Path | str | None = None) -> "Blackboard":
    return Blackboard(coord_ledger.open_ledger(root))


class Blackboard:
    def __init__(self, ledger) -> None:
        self.ledger = ledger

    def publish(self, session_id: str, *, kind: str, artifact_path: str, sha256: str,
                summary: str, publisher: str, hops: int = 0, topic: str = "default") -> dict:
        if int(hops) > MAX_HOPS:
            raise Conflict(f"blackboard_hops_exceeded:{hops}>{MAX_HOPS}")
        if _off():
            return {"skipped": True}
        seq = self.ledger.post_board(session_id, kind=kind, artifact_path=artifact_path,
                                     sha256=sha256, summary=summary, publisher=publisher,
                                     hops=int(hops), topic=topic)
        return {"seq": seq, "session_id": session_id, "kind": kind,
                "artifact_path": artifact_path, "topic": topic}

    def read(self, session_id: str, *, topic: str = "default", after_seq: int = 0) -> list[dict]:
        if _off():
            return []
        return self.ledger.board_read(session_id, topic=topic, after_seq=after_seq)


def self_evaluate() -> dict[str, object]:
    """Static metadata only."""
    return {
        "module": MODULE,
        "domain": "agent shared blackboard",
        "current_version": VERSION,
        "known_limitations": [
            "只追加、只放引用，不复制正文",
            "跨 Session 读被拒，仅同 Session 可见",
            "plan_change 只登记事件，是否重排由主脑（F4.10）决定",
        ],
    }
