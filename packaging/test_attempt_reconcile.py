"""开机对账测试（2026-11-22）。

测的是「重启一次就把某条模型路由永久锁死」这条自我复制的链条被切断：
只收静置够久、没有 result 的 started/unknown 占位；有正文的、刚写的、已完成的都不动。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

PACKAGING = str(Path(__file__).resolve().parent)
if PACKAGING not in sys.path:
    sys.path.insert(0, PACKAGING)

import attempt_reconcile  # noqa: E402 - 先改 sys.path


def make_attempt(root: Path, attempt_id: str, record: dict, *, age_seconds: float) -> Path:
    directory = root / "task-executions" / "cfg123" / "launcher-attempts"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{attempt_id}.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    stamp = time.time() - age_seconds
    os.utime(path, (stamp, stamp))
    return path


class ReconcileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = tempfile.TemporaryDirectory(prefix="reconcile-")
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name) / "loop-data"
        self.root.mkdir()

    def read(self, attempt_id: str) -> dict:
        path = self.root / "task-executions" / "cfg123" / "launcher-attempts" / f"{attempt_id}.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def test_stale_unknown_without_result_is_reconciled(self) -> None:
        make_attempt(
            self.root, "a" * 32, {"attempt_id": "a" * 32, "state": "unknown"}, age_seconds=7200
        )
        resolved = attempt_reconcile.reconcile_stale_attempts(self.root)
        self.assertEqual([item["attempt_id"] for item in resolved], ["a" * 32])
        record = self.read("a" * 32)
        self.assertEqual(record["state"], "resolved")
        self.assertIn("未重发", record["resolution"]["note"])

    def test_fresh_attempt_is_left_alone(self) -> None:
        make_attempt(
            self.root, "b" * 32, {"attempt_id": "b" * 32, "state": "started"}, age_seconds=30
        )
        self.assertEqual(attempt_reconcile.reconcile_stale_attempts(self.root), [])
        self.assertEqual(self.read("b" * 32)["state"], "started")

    def test_finished_attempts_are_ignored(self) -> None:
        make_attempt(
            self.root, "c" * 32, {"attempt_id": "c" * 32, "state": "completed"}, age_seconds=7200
        )
        make_attempt(
            self.root,
            "d" * 32,
            {"attempt_id": "d" * 32, "state": "resolved"},
            age_seconds=7200,
        )
        self.assertEqual(attempt_reconcile.reconcile_stale_attempts(self.root), [])

    def test_unknown_with_text_keeps_a_human_decision(self) -> None:
        make_attempt(
            self.root,
            "e" * 32,
            {"attempt_id": "e" * 32, "state": "unknown", "result": {"ok": True, "text": "答案"}},
            age_seconds=7200,
        )
        self.assertEqual(attempt_reconcile.reconcile_stale_attempts(self.root), [])
        self.assertEqual(self.read("e" * 32)["state"], "unknown")

    def test_dialogue_root_is_never_touched(self) -> None:
        directory = self.root / "launcher-attempts"
        directory.mkdir()
        path = directory / ("f" * 32 + ".json")
        path.write_text(json.dumps({"attempt_id": "f" * 32, "state": "unknown"}), encoding="utf-8")
        old = time.time() - 7200
        os.utime(path, (old, old))
        self.assertEqual(attempt_reconcile.reconcile_stale_attempts(self.root), [])

    def test_alert_is_idempotent_per_day(self) -> None:
        resolved = [{"attempt_id": "a" * 32, "root": str(self.root), "state": "unknown", "age_hours": 2.0}]
        attempt_reconcile.alert(self.root, resolved)
        attempt_reconcile.alert(self.root, resolved)
        rows = [
            json.loads(line)
            for line in (self.root / "system-alerts.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source"], "attempt_reconcile")


if __name__ == "__main__":
    unittest.main()


# ------------------------------------------------ P4 S4.7.3 reconcile_all

def test_reconcile_all_across_ledgers(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_COORD_MODE", "on")
    import coord_ledger as cl

    import attempt_reconcile as ar

    ledger = cl.open_ledger(tmp_path)
    ledger.open_reconcile(("company_task", "t1"), session_id="s1", reason="timeout", now=100.0)
    ledger.open_reconcile(("bg_task", "b1"), session_id="s1", reason="network", now=100.0)
    lookups = {"company_task": lambda rid: "done", "bg_task": lambda rid: None}
    out = ar.reconcile_all(tmp_path, ledger=ledger, lookups=lookups, now=110.0)
    acts = {tuple(r["ref"]): r["action"] for r in out}
    assert acts[("company_task", "t1")] == "resolved"
    assert acts[("bg_task", "b1")] == "pending"
    # t1 已不再 pending
    pending = {tuple((p["ref_kind"], p["ref_id"])) for p in ledger.pending_reconciles()}
    assert ("company_task", "t1") not in pending


def test_unconfirmed_goes_to_inbox(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_COORD_MODE", "on")
    import coord_ledger as cl

    import attempt_reconcile as ar

    ledger = cl.open_ledger(tmp_path)
    ledger.open_reconcile(("k0_job", "j1"), session_id="s1", reason="unknown", now=1.0)
    out = ar.reconcile_all(tmp_path, ledger=ledger, lookups={}, now=999999.0)
    assert out[0]["action"] == "to_sir"
    rows = ledger.read("SELECT state FROM reconcile_queue WHERE ref_kind='k0_job' AND ref_id='j1'")
    assert rows[0]["state"] == "to_sir"


def test_reconcile_upkeep_passes_task_ledger_moves_internal_to_ceo(tmp_path, monkeypatch):
    """低-2：ReconcileUpkeep 真正把 task_ledger 传给 reconcile_all，
    让 _to_ceo 分支在生产（走 upkeep 而非只测 reconcile_all）生效：
    内部未知回执落 waiting_ceo，而不是升级给 Sir。"""
    monkeypatch.setenv("JARVIS_COORD_MODE", "on")
    import coord_ledger as cl

    import attempt_reconcile as ar
    from task_ledger import TaskLedger

    tl = TaskLedger(tmp_path / "task-ledger.db")
    tid = tl.create_task("internal:spine:1", "内部核对卡住", channel="internal:spine",
                         lane="background", ready=True)
    ledger = cl.open_ledger(tmp_path)
    ledger.open_reconcile(("bg_task", tid), session_id="s1", reason="unknown",
                          now=time.time() - 10 ** 6)
    upkeep = ar.ReconcileUpkeep(
        tmp_path,
        ledger_factory=lambda: cl.open_ledger(tmp_path),
        task_ledger_factory=lambda: tl,
        clock=lambda: time.time(),
    )
    upkeep._run_locked()  # 同步执行 upkeep 的完整路径（不是只调 reconcile_all）
    assert tl.get(tid).state == "waiting_ceo"        # 内部任务改落 CEO
    rows = ledger.read(
        "SELECT state FROM reconcile_queue WHERE ref_kind='bg_task' AND ref_id=?", (tid,))
    assert rows and rows[0]["state"] != "to_sir"      # 绝不升级给 Sir
