"""花钱下限（step 7）：钱在任何 mode 下都不许直接放行，也不许被 standing grant 放行。

为什么需要：S3 要把花钱的「要不要问」交给 Sentinel。对拍（spend-parity）证实在 `mode=auto` 下，
不带支付字样的花钱请求（"买水"/"囤货"/"换显示器"）会得到 allow —— 那就是钱悄悄走掉。
"""

from __future__ import annotations

import pytest

import tool_policy as tp


def _config(mode="auto", **kwargs):
    return tp.PolicyConfig(mode=mode, **kwargs)


def _evaluate(config, tool, args, risk):
    assessment = tp.assess(tool, args, risk=risk)
    return assessment, tp.evaluate(config, assessment, args, tainted=False)


def test_spend_risk_never_allowed_even_in_auto_mode():
    assessment, result = _evaluate(_config("auto"), "spend.request",
                                   {"amount_cents": 2850, "payee": "小*店"}, risk="spend")
    assert assessment.risk == "spend"
    assert result.decision == "ask"
    assert result.payment_floor is True
    assert "payment_floor" in result.reasons


def test_payment_shaped_tool_name_is_never_allowed_in_auto_mode():
    _, result = _evaluate(_config("auto"), "alipay.checkout", {"amount": 1}, risk="exec")
    assert result.decision == "ask" and result.payment_floor is True


def test_amount_and_payee_args_are_never_allowed_in_auto_mode():
    _, result = _evaluate(_config("auto"), "custom.tool",
                          {"amount_cents": 50000, "merchant": "超市"}, risk="exec")
    assert result.decision == "ask" and result.payment_floor is True


def test_non_payment_calls_still_allowed_in_auto_mode():
    """下限不能外溢：普通写操作在 auto 下照旧放行。"""
    _, result = _evaluate(_config("auto"), "file.write", {"path": "/tmp/x"}, risk="write")
    assert result.decision == "allow" and result.payment_floor is False
    # 只有金额没有收款方 —— 不是花钱形状
    _, result2 = _evaluate(_config("auto"), "metrics.record", {"amount": 3}, risk="exec")
    assert result2.decision == "allow"


def test_explicit_allow_rule_cannot_exempt_payment():
    """显式规则可以更严，但不能把花钱变成 allow。"""
    rule = tp.Rule(tool="*", executor="*", action="allow", code="trusted", match=())
    config = _config("ask", rules=(rule,))
    _, result = _evaluate(config, "spend.request", {"amount_cents": 7, "payee": "x"}, risk="spend")
    assert result.decision == "ask" and result.payment_floor is True


def test_payment_floor_offers_only_once_scope():
    assessment, result = _evaluate(_config("auto"), "spend.request",
                                   {"amount_cents": 1, "payee": "x"}, risk="spend")
    assert tp.grant_options(assessment, result) == ["once"]


def test_standing_grant_cannot_release_payment(tmp_path, monkeypatch):
    """已经有 standing grant 也不行：payment_floor 时 check() 必须仍然 ask。"""
    policy = tp.ToolPolicy(tmp_path / "approvals", config=_config("auto"))
    # 伪造一条匹配的 grant（走私有接口，只为验证「grant 不生效」这一条）
    monkeypatch.setattr(policy, "_match", lambda *a, **k: {"key": "spend.request:@", "scope": "always"})
    verdict = policy.check("spend.request", {"amount_cents": 1, "payee": "x"}, risk="spend")
    assert verdict.decision == "ask"
    assert verdict.scope is None
    assert verdict.approval is not None
