"""高-1：公司子步骤落 waiting_ceo 后，internal_hold 绝不 retry（只 cancel 交回公司执行器）。

双跑的根源：公司执行器（company_runner）自己的等待循环一看到 waiting_ceo 就立即 StepFailed
并进入它自己的修订/预算逻辑；若 internal_hold 再 retry（置 queued + dispatch_ready=1），
同一步骤会被两套逻辑各跑一次。故对 company_step（company_delivery_kind != 'external'）
只允许 cancel（reason=company_runner_owns_step），不 retry。
负控：把 internal_hold.review 里的 company-step 分支去掉 → 本用例变红（步骤被 retry→queued 双跑）。
"""
from __future__ import annotations

import escalation_gate
import internal_hold
import task_workers as tw
from task_ledger import TaskLedger


def test_internal_hold_does_not_retry_company_step(tmp_path):
    ledger = TaskLedger(tmp_path / "task-ledger.db")
    tid = tw.submit_company_step(
        ledger, "company:c-x:r1:s0", "写文案",
        task_id="c-x", index=0, round_=1, origin_channel="web",
        step={"model_id": "m", "provider": "p", "pure_text": True, "side_effect": False})
    assert tw.company_delivery_kind(ledger.get(tid)) != "external"   # 确为合法公司子步骤
    ledger.start_attempt(tid, f"a-{tid}")
    ledger.transition(tid, "waiting_ceo", "seed")
    calls = []

    def judge(task_obj, system, payload, **k):
        calls.append(payload)
        return {"decision": "retry", "reason": "再试"}

    internal_hold.review(tmp_path, ledger=ledger, judge=judge)
    task = ledger.get(tid)
    assert task.state == "cancelled", task.state     # 只 cancel，绝不 retry→queued（双跑）
    assert task.state != "queued"
    assert calls == []                               # 根本没问 CEO：公司执行器接管
    recs = escalation_gate.read_today(tmp_path, "internal")
    assert any(r.get("reason") == "company_runner_owns_step" for r in recs)
