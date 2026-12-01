"""2026-11-22 Sir 的三条新规矩的测试。

1. **CEO 身份钉死**：``claude-fable-5-2``，策略文件里写别的也要被钉回来、写盘要被拒。
2. **K1 不找 Sir**：复核拿不准（defer / 复核不可用）→ 交 CEO 终裁；CEO 也不可用 →
   不执行（fail closed），而不是悄悄放行。
3. **关键岗位断线要通知**：同一岗位同一原因一小时内只报一条。
4. **蒸馏动态调参**：积压多就多吃，退下来就回到小步，上限来自环境变量。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

PACKAGING = str(Path(__file__).resolve().parent)
SRC = str(Path(__file__).resolve().parent.parent / "src")
for path in (SRC, PACKAGING):
    if path not in sys.path:
        sys.path.insert(0, path)

import ceo_pin  # noqa: E402
import company_policy  # noqa: E402
import daemon_wiring  # noqa: E402
import role_alerts  # noqa: E402
from jarvis import k1_self_review  # noqa: E402
import sys as _sys
import pathlib as _pathlib
_src = str(_pathlib.Path(__file__).resolve().parents[1] / "src")
while _src in _sys.path:
    _sys.path.remove(_src)
_sys.path.insert(0, _src)
_j = _sys.modules.get("jarvis")
if _j is not None and not hasattr(_j, "__path__"):
    del _sys.modules["jarvis"]

from jarvis.k1_approval_outbox import ApprovalStore, K1ApprovalGate  # noqa: E402


class CeoPinTests(unittest.TestCase):
    def test_identity_is_the_owner_pinned_model(self) -> None:
        identity = ceo_pin.policy_identity()
        self.assertEqual(identity["model_id"], "claude-fable-5-2")
        self.assertEqual(identity["reasoning_effort"], "high")
        self.assertTrue(ceo_pin.is_pinned("claude-fable-5-2"))
        self.assertFalse(ceo_pin.is_pinned("claude-opus-5-5"))

    def test_policy_normalisation_forces_the_pin(self) -> None:
        data, _issues = company_policy._normalize(  # noqa: SLF001 - 该函数就是归一化本身
            {
                "version": 1,
                "roles": {"ceo": {"model_id": "claude-opus-5-5", "reasoning_effort": "low"}},
            },
            company_policy.default_policy(),
            strict=False,
        )
        self.assertEqual(data["roles"]["ceo"]["model_id"], ceo_pin.MODEL)
        self.assertEqual(data["roles"]["ceo"]["reasoning_effort"], ceo_pin.EFFORT)

    def test_reassignment_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            policy = company_policy.load(root)
            with self.assertRaises(Exception) as caught:
                company_policy._prepare_update(  # noqa: SLF001
                    policy, {"roles": {"ceo": {"model_id": "gpt-6.2-sol"}}}, "2026-11-22T00:00:00+00:00"
                )
            self.assertIn("pinned", str(caught.exception))


class CeoAdjudicationTests(unittest.TestCase):
    """复核 defer → CEO 终裁；CEO 不在 → 不执行。"""

    def _gate(self, tmp: Path, adjudicator=None):
        return K1ApprovalGate(
            ApprovalStore(tmp / "k1.sqlite3"),
            mode="on",
            sir_address="",
            outbox_dir=tmp / "outbox",
            reviewer=None,  # 复核不可用 → 一定会走到裁决分支
            escalate_sir=False,
            data_root=tmp,
            adjudicator=adjudicator,
            adjudicator_model="claude-fable-5-2",
            environ={},
        )

    def _consider(self, gate):
        return gate.consider(
            task_kind="sandbox.exec",
            params={"argv": ["curl", "https://example.com"]},
            network=True,
            payload={"job_id": "j-1"},
            actor="t",
        )

    def test_ceo_approval_lets_it_through(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gate = self._gate(root, adjudicator=lambda _msgs: '{"decision":"approve","reason":"影响面可控"}')
            self.assertIsNone(self._consider(gate), "CEO 裁决 approve 后应当放行")
            row = gate.store.self_reviews(job_id="j-1")[0]
            self.assertEqual(row["decision"], "execute")
            self.assertEqual(row["review_model"], "claude-fable-5-2")
            self.assertEqual(row["review_decision"], "approve")
            events = [item["event"] for item in gate.store.events()]
            self.assertIn("ceo_adjudication.decided", events)

    def test_ceo_rejection_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gate = self._gate(root, adjudicator=lambda _msgs: '{"decision":"reject","reason":"不要出网"}')
            decision = self._consider(gate)
            self.assertIsNotNone(decision)
            self.assertEqual(decision.state, "self_review_rejected")
            self.assertTrue(decision.blocks)

    def test_missing_or_broken_ceo_fails_closed(self) -> None:
        for adjudicator in (None, _raise, lambda _m: "不是 JSON"):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                gate = self._gate(root, adjudicator=adjudicator)
                decision = self._consider(gate)
                self.assertIsNotNone(decision, "没有裁决人就不许执行")
                self.assertEqual(decision.state, "deferred")


def _raise(_messages):
    raise RuntimeError("ceo_line_down")


class RoleAlertTests(unittest.TestCase):
    def setUp(self) -> None:
        role_alerts.reset()

    def test_one_alert_per_role_per_hour(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertTrue(role_alerts.alert_role_down(root, "ceo", "claude-fable-5-2", "404 not supported"))
            self.assertFalse(
                role_alerts.alert_role_down(root, "ceo", "claude-fable-5-2", "404 not supported"),
                "一小时内同一岗位同一原因只报一条",
            )
            self.assertTrue(
                role_alerts.alert_role_down(root, "ceo", "claude-fable-5-2", "timeout"),
                "不同原因应当另报一条",
            )
            rows = [
                json.loads(line)
                for line in (root / "system-alerts.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["source"], "role_health")
            self.assertEqual(rows[0]["level"], "critical", "CEO 断线是 critical")
            self.assertIn("CEO", rows[0]["message"])


class AdaptiveDistillTests(unittest.TestCase):
    def test_batch_grows_with_backlog_and_respects_cap(self) -> None:
        self.assertEqual(daemon_wiring.adaptive_distill_entries(0), 200)
        self.assertEqual(daemon_wiring.adaptive_distill_entries(400), 200)
        self.assertEqual(daemon_wiring.adaptive_distill_entries(900), 300)
        self.assertEqual(daemon_wiring.adaptive_distill_entries(2000), 400)
        self.assertEqual(daemon_wiring.adaptive_distill_entries(12000), 600)
        self.assertEqual(daemon_wiring.adaptive_distill_entries(12000, 400), 400, "上限来自配置")

    def test_cap_is_clamped_to_the_distiller_limit(self) -> None:
        self.assertEqual(
            daemon_wiring.adaptive_distill_entries(12000, 99999),
            daemon_wiring.MAX_DISTILL_MAX_ENTRIES,
        )
        self.assertEqual(daemon_wiring.adaptive_distill_entries(-5), 200)


if __name__ == "__main__":
    unittest.main()
