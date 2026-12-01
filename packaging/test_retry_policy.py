"""Tests for retry_policy (P4 S4.7.1 / S4.7.4)."""

from __future__ import annotations

import pytest

import coord_ledger as cl
import retry_policy as rp


def test_unknown_never_retried():
    for code in rp.NEVER_RETRY:
        assert rp.classify(code) == "unknown"
        d = rp.decide(code, 0)
        assert d["action"] == "reconcile"
        assert d["delay_s"] is None


def test_spec_matrix():
    # 六类错误 × 决策与规则一致
    matrix = {
        "rate_limited": "retry",
        "busy": "retry",
        "timeout": "unknown",
        "network": "unknown",
        "unknown": "unknown",
        "server_error": "unknown",
        "side_effect_possible": "unknown",
        "fatal_config": "never",
    }
    for code, cls in matrix.items():
        assert rp.classify(code) == cls, code
        d = rp.decide(code, 0)
        if cls == "unknown":
            assert d["action"] == "reconcile"
        elif cls == "retry":
            assert d["action"] == "retry" and d["delay_s"] >= 0
        else:
            assert d["action"] == "giveup"


def test_backoff_bounded():
    delays = [rp.decide("busy", attempt)["delay_s"] for attempt in range(rp.MAX_ATTEMPTS)]
    assert delays == sorted(delays)
    # 超过次数则 giveup
    assert rp.decide("busy", rp.MAX_ATTEMPTS)["action"] == "giveup"


def test_side_effect_crash_no_duplicate():
    # 副作用后崩溃：可能已执行 -> 对账，绝不重试（重复副作用 0）
    assert rp.decide("side_effect_possible", 0)["action"] == "reconcile"


def test_failure_report_goes_through_presenter(monkeypatch):
    """已申报的语义变化（P3）：重试耗尽不再直调 outreach。

    旧：report_exhausted 直调 outreach.enqueue_intent，靠 intent id 做「同一 Session 只报一次」。
    新：改经呈现层 presenter.notify_sir（source="retry_policy" → digest，只进日报
    「需要你知道」）；呈现层不持有 outreach 的 intent id 语义，故每次调用各记一条。
    本用例钉死新语义：每次调用都经 presenter、kind/source/建议文案正确、outreach 未被调用。
    """
    seen = []

    class Outreach:
        def enqueue_intent(self, intent):
            raise AssertionError("呈现层化后不该再直调 outreach")

    import presenter
    monkeypatch.setattr(presenter, "notify_sir",
                        lambda root, **kw: seen.append(kw) or "digest")
    ref = ("company_task", "t1")
    out = Outreach()
    rp.report_exhausted(None, ref, failures=[{"error_code": "busy"}], outreach=out, session_id="s1")
    rp.report_exhausted(None, ref, failures=[{"error_code": "busy"}], outreach=out, session_id="s1")
    rp.report_exhausted(None, ref, failures=[{"error_code": "busy"}], outreach=out, session_id="s2")
    assert len(seen) == 3
    assert all(k["source"] == "retry_policy" and k["kind"] == "retry_exhausted" for k in seen)
    assert "改派" in seen[0]["text"]


def test_fault_matrix_consistency():
    # 六类故障 × 五执行面，每格与统一规则一致
    faces = ("task_workers", "k0", "company", "delegation", "launcher")
    errors = ("timeout", "rate_limited", "network", "killed", "disk_full", "side_effect_crash")
    # 映射到规范码
    canonical = {
        "timeout": "timeout", "rate_limited": "rate_limited", "network": "network",
        "killed": "unknown", "disk_full": "server_error", "side_effect_crash": "side_effect_possible",
    }
    for face in faces:
        for err in errors:
            action = rp.decide(canonical[err], 0)["action"]
            if canonical[err] in rp.NEVER_RETRY:
                assert action == "reconcile", (face, err)
            elif canonical[err] in rp.RETRYABLE:
                assert action == "retry", (face, err)


def test_mark_unknown_writes_reconcile(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_COORD_MODE", "on")
    ledger = cl.open_ledger(tmp_path)
    rp.mark_unknown(ledger, ("company_task", "t9"), session_id="s1", reason="timeout", now=1.0)
    pending = ledger.pending_reconciles()
    assert len(pending) == 1 and pending[0]["reason"] == "timeout"
    # 幂等
    rp.mark_unknown(ledger, ("company_task", "t9"), session_id="s1", reason="timeout", now=2.0)
    assert len(ledger.pending_reconciles()) == 1


def test_self_evaluate_static():
    data = rp.self_evaluate()
    assert data["module"] == "retry_policy"
    assert set(data) == {"module", "domain", "current_version", "known_limitations"}
