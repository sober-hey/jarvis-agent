"""test_tool_health —— F6.7 工具健康与替代的单元测试。"""

from __future__ import annotations


def _th_row(root, tool):
    import tool_health

    return tool_health.health(root, tool)


# --------------------------------------------------------------- S6.7.1

def test_record_accumulates_and_marks_failed(tmp_path, monkeypatch):
    import tool_health

    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "on")
    for _ in range(3):
        tool_health.record(tmp_path, "web_fetch", "failed", error_class="timeout")
    row = _th_row(tmp_path, "web_fetch")
    assert row["calls"] == 3
    assert row["failures"] == 3
    assert row["state"] == "failed"


def test_record_success_resets_rate_window(tmp_path, monkeypatch):
    import tool_health

    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "on")
    tool_health.record(tmp_path, "web_fetch", "failed")
    tool_health.record(tmp_path, "web_fetch", "failed")
    before = _th_row(tmp_path, "web_fetch")["fail_rate"]
    tool_health.record(tmp_path, "web_fetch", "success")
    after = _th_row(tmp_path, "web_fetch")["fail_rate"]
    assert after < before


# --------------------------------------------------------------- S6.7.2

def test_substitute_takes_over_when_primary_failed(tmp_path, monkeypatch):
    import tool_health

    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "on")
    assert tool_health.substitute_for(tmp_path, "web_fetch") is None  # 未失败
    for _ in range(3):
        tool_health.record(tmp_path, "web_fetch", "failed")
    assert tool_health.substitute_for(tmp_path, "web_fetch") == "web_search"


def test_substitute_still_goes_through_tool_policy(tmp_path, monkeypatch):
    # 替代只在 tool_router._route 内生效，而 _route 必经 tool_policy.check；
    # 这里静态校验权限闸存在于替代路径所在方法中（不借替代绕过权限）。
    from pathlib import Path

    src = Path(__file__).with_name("tool_router.py").read_text(encoding="utf-8")
    assert "._policy_instance().check(" in src  # 权限闸在 _route 内
    assert "tool_policy.evaluate(" in src
    assert "substitute_for" in src  # 替代接线在同一 _route 内


def test_switch_back_when_primary_recovers(tmp_path, monkeypatch):
    import tool_health

    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "on")
    for _ in range(3):
        tool_health.record(tmp_path, "web_fetch", "failed")
    assert tool_health.substitute_for(tmp_path, "web_fetch") == "web_search"
    # 主工具恢复：连续成功把 fail_rate 降到健康（3/(3+n) < 阈值一半）
    for _ in range(40):
        tool_health.record(tmp_path, "web_fetch", "success")
    row = _th_row(tmp_path, "web_fetch")
    assert row["state"] == "healthy"
    assert row["substitute"] == ""


def test_self_evaluate_has_contract():
    import tool_health

    meta = tool_health.self_evaluate()
    for key in ("module", "domain", "current_version", "known_limitations"):
        assert key in meta
