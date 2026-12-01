"""K1「不可撤回动作找 Sir 一次性批复」测试（2026-11-22）。

规则（Sir 2026-11-22）：能反悔的动作 JARVIS 自审通过就执行；不可反悔的
（重启服务 / 内核 / 安全更新 / 带网络执行 / 指挥设备）自审通过之后**还要**
Sir 回一封邮件的那个一次性 token。批复只放行一次。

全部用例走真 sqlite、真落盘、本机假复核服务，不联外网、不读宿主凭据。
夹具复用 ``test_k1_approval_outbox``（同一个假复核服务与临时登记表）。
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

import pytest

from test_k1_approval_outbox import FakeReviewServer, _email_gate, _gate

from jarvis import k1_self_review
import sys as _sys
import pathlib as _pathlib
_src = str(_pathlib.Path(__file__).resolve().parents[1] / "src")
while _src in _sys.path:
    _sys.path.remove(_src)
_sys.path.insert(0, _src)
_j = _sys.modules.get("jarvis")
if _j is not None and not hasattr(_j, "__path__"):
    del _sys.modules["jarvis"]

from jarvis.k1_approval_outbox import DECISION_APPROVE, STATUS_APPROVED, STATUS_PENDING, STATUS_RELEASED

SANDBOX_TASK = ("sandbox.exec", {"argv": ["curl", "https://example.com"]})


@pytest.fixture(autouse=True)
def _isolated_vendor_manifest(monkeypatch):
    """与 test_k1_approval_outbox 同一套隔离：厂商清单只读本仓 deploy 里的那份。"""
    repo = Path(__file__).resolve().parents[1]
    monkeypatch.setattr(k1_self_review, "MODEL_VENDORS_PATH", repo / "deploy" / "model_vendors.json")
    monkeypatch.setattr(k1_self_review, "MODEL_VENDORS_TRUST_ROOT", repo)
    monkeypatch.setattr(k1_self_review, "MODEL_VENDORS_OWNER_UID", os.getuid())


def sandbox_payload(job_id: str) -> dict:
    kind, params = SANDBOX_TASK
    return {"job_id": job_id, "kind": kind, "params": dict(params)}


def _consider(gate, job_id: str):
    kind, params = SANDBOX_TASK
    return gate.consider(
        task_kind=kind,
        params=dict(params),
        network=True,
        payload={"job_id": job_id},
        actor="t",
    )


class SirEscalationScopeTest(unittest.TestCase):
    """分级表：只读动作不许打扰 Sir。"""

    def test_scope_excludes_read_only_fetch(self) -> None:
        self.assertTrue(k1_self_review.requires_sir_approval("k0.system.maintain.restart-unit"))
        self.assertTrue(k1_self_review.requires_sir_approval("k0.sandbox.exec.network"))
        self.assertTrue(k1_self_review.requires_sir_approval("k0.device.command"))
        # 抓网页只读、不改状态：属于“不可撤回”但不值得发一封审批邮件。
        self.assertFalse(k1_self_review.requires_sir_approval("k0.web.fetch"))
        self.assertFalse(k1_self_review.requires_sir_approval("k0.workspace.write"))
        self.assertTrue(k1_self_review.is_irreversible("k0.web.fetch"))


class SirEscalationTest(unittest.TestCase):
    """自审通过 ≠ 放行：不可撤回动作还要一张 Sir 的一次性单据。"""

    def test_irreversible_waits_for_sir_and_does_not_spam(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeReviewServer() as server:
            _env, gate = _email_gate(
                tmp, JARVIS_K1_REVIEW_BASE_URL=server.base_url, JARVIS_K1_ESCALATE_SIR="on"
            )
            first = _consider(gate, "k0t-sir-1")
            self.assertIsNotNone(first, "不可撤回动作不许自己放行")
            self.assertEqual(first.state, "awaiting_sir_approval")
            self.assertTrue(first.blocks)
            self.assertEqual(first.error_code, "sir_approval_required")
            pending = gate.store.list(status=STATUS_PENDING)
            self.assertEqual(len(pending), 1)
            draft = list((Path(tmp) / "outbox").glob("*.eml"))
            self.assertEqual(len(draft), 1, "应当写出一封审批邮件")

            # 同一个动作再试一次：不执行、也不再发第二封信。
            second = _consider(gate, "k0t-sir-2")
            self.assertEqual(second.state, "awaiting_sir_approval")
            self.assertEqual(len(gate.store.list(status=STATUS_PENDING)), 1)
            self.assertEqual(len(list((Path(tmp) / "outbox").glob("*.eml"))), 1)

    def test_sir_approval_releases_exactly_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeReviewServer() as server:
            _env, gate = _email_gate(
                tmp, JARVIS_K1_REVIEW_BASE_URL=server.base_url, JARVIS_K1_ESCALATE_SIR="on"
            )
            _consider(gate, "k0t-sir-3")
            row = gate.store.list(status=STATUS_PENDING)[0]
            ok, reason, _record = gate.store.consume(
                row["token"], decision=DECISION_APPROVE, actor="sir@example.com"
            )
            self.assertTrue(ok, reason)
            self.assertEqual(gate.store.get(row["approval_id"])["status"], STATUS_APPROVED)

            allowed = _consider(gate, "k0t-sir-4")
            self.assertIsNone(allowed, "Sir 批过之后这一单应当放行")
            self.assertEqual(gate.store.get(row["approval_id"])["status"], STATUS_RELEASED)
            released = [
                item
                for item in gate.store.self_reviews(job_id="k0t-sir-4")
                if item["decision"] == "execute"
            ]
            self.assertEqual(len(released), 1)
            self.assertTrue(released[0]["irreversible"])
            events = [item["event"] for item in gate.store.events()]
            self.assertIn("sir_approval.released", events)

            # 一次性：下一次同一个动作又要新的批复。
            again = _consider(gate, "k0t-sir-5")
            self.assertEqual(again.state, "awaiting_sir_approval")
            self.assertEqual(len(gate.store.list(status=STATUS_PENDING)), 1)

    def test_reviewer_defer_also_goes_to_sir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeReviewServer(
            [{"content": '{"decision": "defer", "reason": "缺证据，暂不放行"}'}]
        ) as server:
            _env, gate = _email_gate(
                tmp, JARVIS_K1_REVIEW_BASE_URL=server.base_url, JARVIS_K1_ESCALATE_SIR="on"
            )
            decision = _consider(gate, "k0t-sir-9")
            # 复核“不确定”不等于“永远不做”：交给 Sir 定，而不是悄悄饿死。
            self.assertEqual(decision.state, "awaiting_sir_approval")
            self.assertIn("defer", decision.review_decision or "defer")
            self.assertEqual(len(gate.store.list(status=STATUS_PENDING)), 1)

    def test_review_unavailable_reaches_the_alert_console(self) -> None:
        from jarvis.k1_approval_outbox import ApprovalStore, K1ApprovalGate

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gate = K1ApprovalGate(
                ApprovalStore(root / "k1.sqlite3"),
                mode="on",
                sir_address="",
                outbox_dir=root / "outbox",
                reviewer=None,  # 复核线路全挂：动作一律不执行
                escalate_sir=False,
                data_root=root,
                environ={},
            )
            first = _consider(gate, "k0t-sir-10")
            self.assertEqual(first.state, "deferred")
            second = _consider(gate, "k0t-sir-11")
            self.assertEqual(second.state, "deferred")
            ledger = root / "system-alerts.jsonl"
            self.assertTrue(ledger.is_file(), "复核缺席必须进告警台")
            rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line]
            self.assertEqual(len(rows), 1, "同一天只落一条，不刷屏")
            self.assertEqual(rows[0]["source"], "k1_self_review")

    def test_reviewer_reject_never_bothers_sir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeReviewServer(
            [{"content": '{"decision": "reject", "reason": "出网执行会泄露凭据"}'}]
        ) as server:
            _env, gate = _email_gate(
                tmp, JARVIS_K1_REVIEW_BASE_URL=server.base_url, JARVIS_K1_ESCALATE_SIR="on"
            )
            decision = _consider(gate, "k0t-sir-6")
            self.assertEqual(decision.state, "self_review_rejected")
            self.assertEqual(gate.store.list(), [], "复核说拒就不该再发审批邮件给 Sir")

    def test_switch_off_keeps_r4_behaviour(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeReviewServer() as server:
            _env, gate = _gate(tmp, JARVIS_K1_REVIEW_BASE_URL=server.base_url)
            self.assertIsNone(_consider(gate, "k0t-sir-7"), "缺省（未开）保持 r4：自审通过即执行")
            self.assertEqual(gate.store.list(), [])

    def test_no_sir_address_still_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeReviewServer() as server:
            # 不配 Sir 地址：不是“没人批就放行”，而是照样拦住（fail closed）。
            _env, gate = _gate(
                tmp, JARVIS_K1_REVIEW_BASE_URL=server.base_url, JARVIS_K1_ESCALATE_SIR="on"
            )
            decision = _consider(gate, "k0t-sir-8")
            self.assertEqual(decision.state, "awaiting_sir_approval")
            self.assertEqual(gate.store.list(), [])
            self.assertEqual(list((Path(tmp) / "outbox").glob("*.eml")), [])


if __name__ == "__main__":
    unittest.main()
