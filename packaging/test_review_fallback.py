"""评审车道兜底：主通道故障时用 JARVIS 自己的引擎车道补一次，两条都失败才算失败。

为什么需要：评审桌主模型是外部 HTTP 服务，实测有间歇性超时/回落失败（同输入同模型，几分钟后重送就过），
这类失败与代码质量无关却让整轮评审 error、只能人工重送。兜底不许改变成功路径的任何行为。
"""

from __future__ import annotations

import pytest

import redteam_gate as rg

MESSAGES = [{"role": "user", "content": "评审这段 diff"}]


def _call(reviewer):
    return reviewer(model="m", provider="p", messages=MESSAGES, effort="medium")


def test_primary_success_never_calls_fallback():
    calls = []
    reviewer = rg.FallbackReviewer(
        lambda **kw: (calls.append("primary"), '{"verdict": "pass"}')[1],
        lambda **kw: (calls.append("secondary"), '{"verdict": "fail"}')[1],
    )
    assert _call(reviewer) == '{"verdict": "pass"}'
    assert calls == ["primary"], "主通道成功时绝不能调用兜底（否则改变行为与成本）"


def test_primary_failure_uses_fallback():
    calls = []

    def boom(**kw):
        calls.append("primary")
        raise TimeoutError("primary timed out")

    reviewer = rg.FallbackReviewer(boom, lambda **kw: (calls.append("secondary"), '{"verdict": "fail"}')[1])
    assert _call(reviewer) == '{"verdict": "fail"}'
    assert calls == ["primary", "secondary"]


def test_both_failing_is_review_unavailable_with_both_codes():
    def primary(**kw):
        raise TimeoutError("x")

    def secondary(**kw):
        raise OSError("y")

    with pytest.raises(rg.ReviewUnavailable) as error:
        _call(rg.FallbackReviewer(primary, secondary))
    assert str(error.value) == "both_reviewers_failed:TimeoutError:OSError"


def test_fallback_does_not_override_a_verdict_that_is_merely_unwelcome():
    """主通道给出 fail 也照样采用——兜底不是「换个说法再来一次」。"""
    reviewer = rg.FallbackReviewer(
        lambda **kw: '{"verdict": "fail", "findings": []}',
        lambda **kw: '{"verdict": "pass", "findings": []}',
    )
    assert "fail" in _call(reviewer)


@pytest.mark.parametrize("value,expected", [
    ("on", True),
    # 严格字面量：任何「看起来像 on」的写法都不算（红队 r1 medium）
    ("ON", False), ("On", False), (" on ", False), ("on\n", False),
    ("", False), ("true", False), ("1", False), ("on!", False), ("off", False), (None, False),
])
def test_lane_fallback_switch_is_literal_only(value, expected):
    assert rg.lane_fallback_enabled({rg.LANE_FALLBACK_ENV: value}) is expected


def test_default_reviewer_is_unchanged_without_switches():
    """默认路径必须还是 HttpReviewer：这次改动对生产是零行为变化。"""
    assert type(rg._default_reviewer({}, {})).__name__ == "HttpReviewer"


def test_default_reviewer_uses_fallback_only_when_asked():
    reviewer = rg._default_reviewer({}, {rg.LANE_FALLBACK_ENV: "on"})
    assert isinstance(reviewer, rg.FallbackReviewer)
    assert isinstance(reviewer.primary, rg.HttpReviewer)
    assert isinstance(reviewer.secondary, rg.DelegationReviewer)


def test_via_engine_switch_still_wins_over_fallback():
    """「改用车道」优先于「车道兜底」：两个都开时不该再叠一层 HTTP。"""
    reviewer = rg._default_reviewer({}, {rg.LANE_FALLBACK_ENV: "on",
                                        "JARVIS_REDTEAM_VIA_ENGINE": "on"})
    assert isinstance(reviewer, rg.DelegationReviewer)
