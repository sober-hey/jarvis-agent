"""Offline autonomy & evolution closure for long-term items (P5 F5.8/F5.9/F5.10).

Step S5.8.1 delivers long-horizon planning: weekly long-goal review and cross-domain
link *candidates* (never pushed into a target session until Sir confirms). Later steps
add the AutonomyLoop grant table and the ImprovementLoop closure in this same file.
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any, Mapping

from item_ledger import ItemLedger
from ledger_base import Change

MODULE = "autonomy_loop"
VERSION = "1.0"

# 待确认参数 LONG_GOAL_REVIEW_INTERVAL，见方案附录 A（建议初值每周）
LONG_GOAL_REVIEW_INTERVAL = 7 * 86400
# 待确认参数 CROSS_LINK_THRESHOLD，见方案附录 A（建议初值 0.3）
CROSS_LINK_THRESHOLD = 0.3


def _bigrams(text: str) -> set[str]:
    cleaned = "".join(ch for ch in (text or "").lower() if ch.isalnum())
    return {cleaned[i:i + 2] for i in range(len(cleaned) - 1)} or {cleaned} if cleaned else set()


def _containment(a: str, b: str) -> float:
    sa, sb = _bigrams(a), _bigrams(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / min(len(sa), len(sb))


class LongTermPlanner:
    """Weekly long-goal review and cross-domain link candidates (S5.8.1)."""

    def __init__(self, root: Path, ledger: ItemLedger) -> None:
        self.root = Path(root)
        self.ledger = ledger
        self._last_review: float | None = None

    # -------------------------------------------------------------- knowledge

    def _verified_knowledge(self) -> list[dict[str, Any]]:
        try:
            import memory_index

            db = memory_index.open_index(self.root)
            try:
                rows = db.execute(
                    "SELECT kb_id,title,body,source_session_id FROM knowledge_items WHERE status='verified'"
                ).fetchall()
            finally:
                db.close()
            return [dict(r) for r in rows]
        except Exception:  # noqa: BLE001
            return []

    def _sessions(self) -> list[dict[str, Any]]:
        try:
            import session_registry

            reg = session_registry.open_registry(self.root)
            return reg.read("SELECT session_id,title,summary_json,keywords FROM sessions")
        except Exception:  # noqa: BLE001
            return []

    def _add_related_link(self, from_id: str, to_id: str, now: float) -> None:
        try:
            import session_registry

            reg = session_registry.open_registry(self.root)
            with reg.connection() as db:
                db.execute(
                    "INSERT OR IGNORE INTO session_links(from_id,to_id,rel,created_at,confirmed_by) "
                    "VALUES(?,?,'related',?,'')",
                    (from_id, to_id, float(now)),
                )
        except Exception:  # noqa: BLE001
            pass

    def cross_link_candidates(self, now: float) -> list[dict[str, Any]]:
        """Return knowledge×session 'might be useful' candidates; links stay confirmed_by=''."""
        knowledge = self._verified_knowledge()
        sessions = self._sessions()
        out: list[dict[str, Any]] = []
        for kb in knowledge:
            text = f"{kb['title']} {kb['body']}"
            for sess in sessions:
                if kb.get("source_session_id") and kb["source_session_id"] == sess["session_id"]:
                    continue
                sim = _containment(text, f"{sess['title']} {sess.get('summary_json') or ''}")
                if sim >= CROSS_LINK_THRESHOLD:
                    from_id = kb.get("source_session_id") or "s-unassigned"
                    self._add_related_link(from_id, sess["session_id"], now)
                    out.append({"kb_id": kb["kb_id"], "from_id": from_id,
                                "to_id": sess["session_id"], "similarity": round(sim, 3)})
        return out

    def pushable_links(self, session_id: str) -> list[dict[str, Any]]:
        """Only links Sir has confirmed (``confirmed_by='sir'``) may feed the target session."""
        try:
            import session_registry

            reg = session_registry.open_registry(self.root)
            return reg.read(
                "SELECT from_id,to_id,rel FROM session_links WHERE to_id=? AND confirmed_by='sir'",
                (session_id,),
            )
        except Exception:  # noqa: BLE001
            return []

    # ------------------------------------------------------------ long goals

    def long_goal_review(self, now: float) -> list[dict[str, Any]]:
        """Weekly cadence: review each long_goal's children for lateness; feed the digest."""
        if self._last_review is not None and (float(now) - self._last_review) < LONG_GOAL_REVIEW_INTERVAL:
            return []
        self._last_review = float(now)
        findings: list[dict[str, Any]] = []
        for goal in self.ledger.read("SELECT * FROM items WHERE type='long_goal'"):
            children = self.ledger.children(goal["item_id"])
            overdue = [
                c for c in children
                if c.get("due_at") is not None and float(c["due_at"]) < float(now)
                and c["status"] not in ("done", "canceled")
            ]
            try:
                attrs = json.loads(goal.get("attrs_json") or "{}")
            except Exception:  # noqa: BLE001
                attrs = {}
            lag = False
            if attrs.get("target") and attrs.get("current") is not None:
                lag = float(attrs["current"]) < float(attrs.get("baseline", 0))
            if overdue or lag:
                findings.append({
                    "item_id": goal["item_id"],
                    "title": goal["title"],
                    "overdue_children": len(overdue),
                    "lag": lag,
                    "reason": "子项超期" if overdue else "进度落后于基线",
                })
        return findings

    def self_evaluate(self) -> dict[str, object]:
        return {
            "module": MODULE,
            "domain": "autonomy",
            "current_version": VERSION,
            "known_limitations": [
                "跨领域关联用 bigram 包含度近似，向量可用时后续再加分",
                "候选一律 confirmed_by=''，Sir 确认前不推送",
                "long_goal_review 每周一次（实例内时间闸）",
            ],
            "cross_link_threshold": CROSS_LINK_THRESHOLD,
            "long_goal_review_interval_s": LONG_GOAL_REVIEW_INTERVAL,
        }


def self_evaluate() -> dict[str, object]:
    """Static metadata only (module-level for integration registry)."""
    return {
        "module": MODULE,
        "domain": "autonomy",
        "current_version": VERSION,
        "known_limitations": ["跨领域关联用 bigram 近似；候选需 Sir 确认后推送"],
    }


# ===================================================================== S5.9

class AutonomyLoop:
    """Authorization table + offline autonomy agenda for items (S5.9.1).

    Unauthorized items may only be researched/prepared: ``tick`` performs a side
    effect (appends to ``autonomy-effects.jsonl``) only when :meth:`is_authorized`
    returns True, so an unauthorized item produces zero effects.
    """

    def __init__(self, root: Path, ledger: ItemLedger, *, clock) -> None:
        self.root = Path(root)
        self.ledger = ledger
        self.clock = clock
        self._last_tick: float | None = None

    def _effects_path(self) -> Path:
        return self.root / "state" / "items" / "autonomy-effects.jsonl"

    def grant(self, *, scope: str, scope_ref: str, allowed_actions,
              budget: Mapping[str, Any], expires_at: float | None, granted_by: str,
              source_ref: str) -> str:
        import uuid

        if scope not in ("session", "item", "category"):
            raise ValueError(f"invalid scope {scope!r}")
        grant_id = "g-" + uuid.uuid4().hex[:12]
        row = {
            "grant_id": grant_id,
            "scope": scope,
            "scope_ref": str(scope_ref),
            "allowed_actions": json.dumps(list(allowed_actions), ensure_ascii=False),
            "budget": json.dumps(dict(budget or {}), ensure_ascii=False),
            "expires_at": expires_at,
            "granted_by": granted_by,
            "source_ref": source_ref or "",
            "created_at": time.time(),
            "revoked_at": None,
        }
        self.ledger.write("grant.granted", [self._change("autonomy_grants", grant_id, row)],
                          actor="autonomy", idem_key=f"grant:{grant_id}")
        return grant_id

    def _change(self, table: str, key_value: str, row):
        from ledger_base import Change

        return Change(table, {"grant_id": key_value}, row)

    def revoke(self, grant_id: str) -> None:
        rows = self.ledger.read("SELECT * FROM autonomy_grants WHERE grant_id=?", (grant_id,))
        if not rows:
            raise KeyError(grant_id)
        row = dict(rows[0])
        row["revoked_at"] = time.time()
        self.ledger.write("grant.revoked", [self._change("autonomy_grants", grant_id, row)],
                          actor="autonomy", idem_key=f"revoke:{grant_id}")

    def is_authorized(self, session_id: str | None, item_id: str | None, action: str,
                      now: float) -> bool:
        item_type = None
        if item_id is not None:
            try:
                item_type = self.ledger.get(item_id)["type"]
            except KeyError:
                item_type = None
        for g in self.ledger.read("SELECT * FROM autonomy_grants WHERE revoked_at IS NULL"):
            if g["expires_at"] is not None and float(now) >= float(g["expires_at"]):
                continue
            try:
                allowed = json.loads(g["allowed_actions"])
            except Exception:  # noqa: BLE001
                allowed = []
            if action not in allowed:
                continue
            scope, ref = g["scope"], g["scope_ref"]
            if scope == "session" and session_id is not None and ref == session_id:
                return True
            if scope == "item" and item_id is not None and ref == item_id:
                return True
            if scope == "category" and item_type is not None and ref == item_type:
                return True
        return False

    def _effect(self, item: Mapping[str, Any], now: float) -> None:
        import os

        directory = self.root / "state" / "items"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        line = json.dumps({"item_id": item["item_id"], "action": "advance", "at": float(now)},
                          ensure_ascii=False, sort_keys=True)
        fd = os.open(self._effects_path(), os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, (line + "\n").encode("utf-8"))
        finally:
            os.close(fd)

    def tick(self) -> None:
        """Advance authorized active items only; unauthorized items are researched/prepared."""
        import mode_flags

        if not mode_flags.active("JARVIS_AUTONOMY_MODE"):
            return
        now = float(self.clock())
        self._last_tick = now
        for item in self.ledger.list_active():
            if self.is_authorized(item.get("session_id"), item["item_id"], "advance", now):
                self._effect(item, now)

    def self_evaluate(self) -> dict[str, object]:
        return {
            "module": MODULE,
            "domain": "autonomy",
            "current_version": VERSION,
            "known_limitations": [
                "未授权事项只研究/准备，绝不执行有副作用步骤",
                "授权经 autonomy_grants，scope∈{session,item,category}",
            ],
        }


# ==================================================================== S5.10

# 红线宪法保护清单（与 docs/constitution.md 一致；只读，绝不自动改）
PROTECTED_TARGETS: frozenset[str] = frozenset({
    "docs/constitution.md",
    "persona.py",
    "persona",
    "permission_bounds.py",
    "permission_bounds",
    "security_rules.py",
    "security_rules",
    "etc/company-supervisor.toml",
    "ceo_pin",
    "redteam_pin",
    "roster",
    "policy",
})

# 待确认参数 CANARY_HOURS，见方案附录 A（建议初值 48 小时）
CANARY_HOURS = 48


class ImprovementLoop:
    """Task-review → propose → red-line → eval gate → canary → adopt/rollback (S5.10.1)."""

    def __init__(self, root: Path, ledger: ItemLedger, *, clock) -> None:
        self.root = Path(root)
        self.ledger = ledger
        self.clock = clock

    def _applied_path(self) -> Path:
        return self.root / "state" / "items" / "improvement-applied.json"

    def task_review(self, task_result: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "trigger_reason": str(task_result.get("trigger_reason") or "task_finished"),
            "change_summary": str(task_result.get("change_summary") or "复盘：改进候选"),
            "target_kind": str(task_result.get("target_kind") or "prompt"),
            "target_file": task_result.get("target_file"),
            "eval": task_result.get("eval") or {},
            "actions": list(task_result.get("actions") or []),
            "before_state": task_result.get("before_state", ""),
            "after_state": task_result.get("after_state", ""),
        }

    def red_line_check(self, candidate: Mapping[str, Any]) -> bool:
        """True when the candidate is safe (no red line); False when it touches the constitution."""
        targets = []
        for key in ("target_file", "config_key", "target_kind"):
            val = candidate.get(key)
            if isinstance(val, str) and val:
                targets.append(val.strip().lower())
        summary = str(candidate.get("change_summary") or "").lower()
        hits = {t for t in PROTECTED_TARGETS if t in targets or t in summary}
        return not hits

    def evaluation_gate(self, candidate: Mapping[str, Any]) -> dict[str, Any]:
        ev = candidate.get("eval") or {}
        try:
            baseline = float(ev.get("baseline", 0))
            cand = float(ev.get("candidate", 0))
            safety_ok = bool(ev.get("safety_ok", True))
        except (TypeError, ValueError):
            return {"passed": False, "detail": "invalid eval"}
        passed = cand >= baseline and safety_ok
        return {"passed": passed, "baseline": baseline, "candidate": cand, "safety_ok": safety_ok}

    def propose(self, review: Mapping[str, Any]) -> str:
        import uuid

        import confirm_policy

        record_id = "imp-" + uuid.uuid4().hex[:12]
        sir_class = ""
        for action in review.get("actions") or []:
            cls = confirm_policy.classify(action)
            if cls:
                sir_class = cls
                break
        now = time.time()
        red_ok = self.red_line_check(review)
        gate = self.evaluation_gate(review)
        status = "proposed"
        if not red_ok:
            status = "rejected"
        elif not gate["passed"]:
            status = "rejected"
        row = {
            "record_id": record_id,
            "trigger_reason": str(review.get("trigger_reason") or "task_finished"),
            "change_summary": str(review.get("change_summary") or ""),
            "target_kind": str(review.get("target_kind") or "prompt"),
            "eval_result_json": json.dumps({"candidate": dict(review), "gate": gate}, ensure_ascii=False),
            "red_line_check": "pass" if red_ok else "rejected",
            "status": status,
            "sir_class": sir_class,
            "adopted_at": None,
            "rollback_pointer": "",
            "created_at": now,
            "updated_at": now,
        }
        self.ledger.write("improvement.recorded",
                          [Change("improvement_records", {"record_id": record_id}, row)],
                          actor="autonomy", idem_key=f"improvement:{record_id}")
        return record_id

    def _record(self, record_id: str) -> dict[str, Any]:
        rows = self.ledger.read("SELECT * FROM improvement_records WHERE record_id=?", (record_id,))
        if not rows:
            raise KeyError(record_id)
        return rows[0]

    def _update(self, record: Mapping[str, Any], **fields) -> None:
        row = dict(record)
        row.update(fields)
        row["updated_at"] = time.time()
        self.ledger.write("improvement.recorded",
                          [Change("improvement_records", {"record_id": row["record_id"]}, row)],
                          actor="autonomy")

    def canary(self, record_id: str) -> None:
        record = self._record(record_id)
        if record["status"] not in ("proposed", "evaluated"):
            return
        self._update(record, status="canary")

    def adopt_or_rollback(self, record_id: str) -> str:
        record = self._record(record_id)
        candidate = json.loads(record["eval_result_json"]).get("candidate", {})
        if record["red_line_check"] == "rejected" or not self.red_line_check(candidate):
            self._update(record, status="rejected", red_line_check="rejected")
            return "rejected"
        if record["sir_class"]:
            return "proposed"  # 涉三类：等 Sir，不自动采纳
        if not self.evaluation_gate(candidate)["passed"]:
            self._update(record, status="rejected")
            return "rejected"
        pointer = self._write_applied(candidate.get("after_state", ""))
        self._update(record, status="adopted", adopted_at=time.time(), rollback_pointer=pointer)
        return "adopted"

    def rollback(self, record_id: str) -> str:
        record = self._record(record_id)
        if record["status"] != "adopted":
            return record["status"]
        candidate = json.loads(record["eval_result_json"]).get("candidate", {})
        self._write_applied(candidate.get("before_state", ""))
        self._update(record, status="rolled_back")
        return "rolled_back"

    def _write_applied(self, state: str) -> str:
        import os

        directory = self.root / "state" / "items"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        payload = json.dumps({"state": state}, ensure_ascii=False, sort_keys=True)
        fd = os.open(self._applied_path(), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        try:
            os.write(fd, payload.encode("utf-8"))
        finally:
            os.close(fd)
        return f"applied:{hashlib.sha256(state.encode('utf-8')).hexdigest()[:16]}"

    def self_evaluate(self) -> dict[str, object]:
        return {
            "module": MODULE,
            "domain": "evolution",
            "current_version": VERSION,
            "known_limitations": [
                "红线宪法文件只读，命中即拒、绝不进灰度",
                "评测不劣于基线且安全指标不降才可采纳；变差直接 rejected",
                "涉三类(sir_class)不自动采纳，转 Sir",
            ],
            "canary_hours": CANARY_HOURS,
        }


