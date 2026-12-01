"""Requirement checklist generation and grading (P5 F5.7, 裁决 D-P5-1 / A1 approved).

Turns a requirement into a 必要/建议/可不做 checklist; only the three Sir classes
(spend / irreversible delete / direction change) go to the decision inbox. "可不做"
items are recorded and never interrupt Sir (zero interruption).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from item_ledger import ItemLedger

MODULE = "requirement_check"
VERSION = "1.0"

# 待确认参数 GAP_RECALL，见方案附录 A（建议初值 70%）
GAP_RECALL = 0.70

ASPECTS: tuple[str, ...] = ("goal", "acceptance", "dependencies", "risk")


class RequirementCheck:
    """Build and grade a requirement checklist; route only the three Sir classes to inbox."""

    def __init__(self, root: Path, ledger: ItemLedger) -> None:
        self.root = Path(root)
        self.ledger = ledger

    def build_checklist(self, session_id: str, requirement: Mapping[str, Any]) -> list[dict[str, Any]]:
        req = dict(requirement)
        omissions = set(req.get("omissions") or [])
        checklist: list[dict[str, Any]] = []
        for aspect in ASPECTS:
            present = bool(req.get(aspect))
            if aspect in omissions or not present:
                checklist.append({"aspect": aspect, "level": "必要",
                                  "reason": f"缺少{aspect}，必须补齐", "sir_confirm": False})
            else:
                checklist.append({"aspect": aspect, "level": "建议",
                                  "reason": f"已有{aspect}，建议再复核", "sir_confirm": False})
        for opt in req.get("optional", []):
            checklist.append({"aspect": str(opt), "level": "可不做",
                              "reason": "非必要，仅记录不打扰", "sir_confirm": False})

        # Three Sir classes: open one and only one card per (class, action id).
        import confirm_policy
        import decision_inbox

        for action in req.get("actions", []):
            cls = confirm_policy.classify(action)
            if not cls:
                continue
            for entry in checklist:
                if entry["aspect"] == action.get("aspect"):
                    entry["sir_confirm"] = True
            try:
                decision_inbox.open_item(
                    self.root, source_kind=cls,
                    source_ref=f"req:{session_id}:{cls}:{action.get('id', '')}",
                    title=f"{cls} 需 Sir 拍板", question=f"需求 {session_id} 涉及 {cls}",
                    session_id=session_id, sir_class=cls, urgency="high",
                )
            except Exception:  # noqa: BLE001 - 登记层故障不影响核对单
                pass

        # "necessary" items are written into the session plan as plan sub-items.
        for entry in checklist:
            if entry["level"] != "必要":
                continue
            try:
                self.ledger.create_item(
                    type="plan", title=entry["reason"], session_id=session_id,
                    source_ref=f"req:{session_id}:{entry['aspect']}",
                    attrs={"level": "必要", "aspect": entry["aspect"]},
                    idem_key=f"req:{session_id}:{entry['aspect']}", actor="requirement_check",
                )
            except Exception:  # noqa: BLE001
                pass
        return checklist

    def self_evaluate(self) -> dict[str, object]:
        return {
            "module": MODULE,
            "domain": "requirement_check",
            "current_version": VERSION,
            "known_limitations": [
                "核对单由对话模型据需求生成，本类只做落账/分级/转收件箱",
                "必需项创建 plan 子项，幂等键 req:<session>:<aspect>",
            ],
            "gap_recall_target": GAP_RECALL,
        }


def self_evaluate() -> dict[str, object]:
    """Static metadata only (module-level for integration registry)."""
    return {
        "module": MODULE,
        "domain": "requirement_check",
        "current_version": VERSION,
        "known_limitations": ["GAP_RECALL 需影子期校准"],
    }
