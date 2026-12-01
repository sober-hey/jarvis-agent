"""独立验收台账：执行与验收分离（P4 F4.8）。

独立库 ``DATA/state/coord/acceptance.db``（与 coord.db 分库便于独立回放，裁决 D-P4-1/D-P4-4），
事件表 ``acceptance_events``，继承 ``ledger_base.EventLedger``。核心纪律：执行方 actor 不得写
``verdict``（``executor_cannot_grade``）；``(ref, round)`` 唯一；``verdict`` 只允许固定枚举。
``JARVIS_COORD_MODE=off`` 时不写台账。
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any, Mapping

import mode_flags
from ledger_base import Change, Conflict, EventLedger

MODULE = "acceptance_ledger"
VERSION = "1.0"

VERDICTS = ("pending", "passed", "failed", "rework", "aborted")
ASSERTION_TYPES = ("command", "file", "http", "review")

DDL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS acceptance_events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, actor TEXT NOT NULL,
  type TEXT NOT NULL, session_id TEXT, ref_kind TEXT, ref_id TEXT, idem_key TEXT, body TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS acceptance_events_idem ON acceptance_events(idem_key) WHERE idem_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS acceptance (
  ref_kind TEXT NOT NULL, ref_id TEXT NOT NULL,
  round INTEGER NOT NULL,
  criteria_json TEXT NOT NULL,
  exec_actor TEXT NOT NULL,
  review_actor TEXT NOT NULL,
  verdict TEXT NOT NULL CHECK (verdict IN ('pending','passed','failed','rework','aborted')),
  evidence_json TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL,
  PRIMARY KEY (ref_kind, ref_id, round)
);
"""


def _off() -> bool:
    try:
        return mode_flags.mode("JARVIS_COORD_MODE") == "off"
    except Exception:
        return True


def open_ledger(root: Path | str | None = None, *, readonly: bool = False) -> "AcceptanceLedger":
    base = Path(root) if root is not None else Path(os.environ.get("JARVIS_DATA_ROOT") or ".")
    return AcceptanceLedger(base / "state" / "coord" / "acceptance.db", readonly=readonly)


class AcceptanceLedger(EventLedger):
    DDL = DDL
    MIGRATIONS: tuple[tuple[str, str, str], ...] = ()
    EVENTS_TABLE = "acceptance_events"
    PROJECTIONS = ("acceptance",)

    def record(self, ref: tuple[str, str], round_: int, *, criteria: list[dict],
               exec_actor: str, review_actor: str, evidence: dict | None = None) -> dict:
        if _off():
            return {"skipped": True, "verdict": "pending"}
        key = {"ref_kind": ref[0], "ref_id": str(ref[1]), "round": int(round_)}
        row = dict(key, criteria_json=json.dumps(list(criteria), ensure_ascii=False),
                   exec_actor=exec_actor, review_actor=review_actor, verdict="pending",
                   evidence_json=json.dumps(dict(evidence or {}), ensure_ascii=False, sort_keys=True),
                   created_at=time.time())
        self.write("acceptance.recorded", [Change("acceptance", key, row)], actor="acceptance",
                   session_id=None, idem_key=f"acc:{ref}:{int(round_)}")
        return row

    def set_verdict(self, ref: tuple[str, str], round_: int, verdict: str, *,
                    evidence: dict | None = None, actor: str) -> dict:
        if verdict not in VERDICTS:
            raise ValueError(f"invalid verdict {verdict!r}")
        rows = self.read("SELECT * FROM acceptance WHERE ref_kind=? AND ref_id=? AND round=?",
                         (ref[0], str(ref[1]), int(round_)))
        if not rows:
            raise ValueError(f"no acceptance record for {ref} round {round_}")
        row = dict(rows[0])
        if actor == row["exec_actor"]:
            raise Conflict("executor_cannot_grade")
        if _off():
            return {"skipped": True}
        row["verdict"] = verdict
        if evidence is not None:
            old = {}
            try:
                old = json.loads(row.get("evidence_json") or "{}")
            except Exception:
                old = {}
            old.update(dict(evidence))
            row["evidence_json"] = json.dumps(old, ensure_ascii=False, sort_keys=True)
        self.write("acceptance.graded",
                   [Change("acceptance", {"ref_kind": ref[0], "ref_id": str(ref[1]), "round": int(round_)}, row)],
                   actor=actor)
        return row

    def of(self, ref: tuple[str, str]) -> list[dict]:
        return self.read("SELECT * FROM acceptance WHERE ref_kind=? AND ref_id=? ORDER BY round",
                         (ref[0], str(ref[1])))


def evaluate_assertions(criteria: list[dict], *, root: Path | str | None = None) -> tuple[bool, list[dict]]:
    """执行「第一类」可执行断言（文件存在/哈希）；command/http 交给执行环境，本函数只做离线可判项。"""
    results: list[dict] = []
    ok = True
    for item in criteria or []:
        kind = item.get("type")
        detail: dict[str, Any] = {"type": kind, "ok": None}
        if kind == "file":
            path = Path(item.get("path", ""))
            if not path.is_absolute() and root is not None:
                path = Path(root) / path
            exists = path.is_file()
            digest_ok = True
            want = item.get("sha256")
            if exists and want:
                digest_ok = hashlib.sha256(path.read_bytes()).hexdigest() == want
            detail["ok"] = bool(exists and digest_ok)
        elif kind == "command":
            # 命令由执行环境实跑；离线判定视为「未证伪」，不在此执行（避免副作用）
            detail["ok"] = item.get("expect_met", None)
            if detail["ok"] is None:
                detail["deferred"] = True
        elif kind == "http":
            detail["ok"] = item.get("status_met", None)
            if detail["ok"] is None:
                detail["deferred"] = True
        else:  # review
            detail["ok"] = None
            detail["deferred"] = True
        if detail["ok"] is False:
            ok = False
        results.append(detail)
    return ok, results


def self_evaluate() -> dict[str, object]:
    """Static metadata only."""
    return {
        "module": MODULE,
        "domain": "independent acceptance ledger",
        "current_version": VERSION,
        "known_limitations": [
            "只落台账与校验执行方不得评分；断言实跑由执行环境负责",
            "criteria 里的 command/http 离线不执行，仅按预置结果判定",
            "独立库便于回放，主脑若要求可合并进 coord.db（增补 Δ4）",
        ],
    }


_ = uuid  # 保留 uuid 便于未来生成 id
