"""Tests for the three-position switch module (P0 S0.3.1)."""

from __future__ import annotations

import stat

import pytest

import mode_flags


def test_default_when_unset(monkeypatch):
    monkeypatch.delenv("JARVIS_SESSION_MODE", raising=False)
    # 2026-11-23 Sir 令：新功能不停在影子、直接上线 ⇒ 缺省 on（档位此后由 CEO 巡检经 overrides 调整）
    assert mode_flags.mode("JARVIS_SESSION_MODE") == "on"


def test_invalid_value_raises_with_name():
    with pytest.raises(mode_flags.ModeFlagError) as info:
        mode_flags.mode("JARVIS_SESSION_MODE", {"JARVIS_SESSION_MODE": "yes"})
    assert "JARVIS_SESSION_MODE" in str(info.value)


def test_unregistered_name_keyerror():
    with pytest.raises(KeyError):
        mode_flags.mode("JARVIS_NOPE")


def test_gliner_only_off_shadow():
    with pytest.raises(mode_flags.ModeFlagError):
        mode_flags.mode("JARVIS_GLINER_MODE", {"JARVIS_GLINER_MODE": "on"})


def test_learning_default_shadow(monkeypatch):
    monkeypatch.delenv("JARVIS_LEARNING_MODE", raising=False)
    assert mode_flags.mode("JARVIS_LEARNING_MODE") == "shadow"


def test_internal_split_mode_registered_default_on(monkeypatch):
    # internal-split 总闸：P2 起默认 on（Sir 规则：新功能默认上线，off 仅作刹车）
    monkeypatch.delenv("JARVIS_INTERNAL_SPLIT_MODE", raising=False)
    mode_flags._OVERRIDES_CACHE.clear()
    assert mode_flags.mode("JARVIS_INTERNAL_SPLIT_MODE") == "on"
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "off")
    assert mode_flags.mode("JARVIS_INTERNAL_SPLIT_MODE") == "off"
    with pytest.raises(mode_flags.ModeFlagError):
        mode_flags.mode("JARVIS_INTERNAL_SPLIT_MODE", {"JARVIS_INTERNAL_SPLIT_MODE": "bogus"})


def test_internal_split_default_flip_is_declared():
    # 默认值翻转是「已申报的语义变化」：钉死登记表里的初值
    assert mode_flags.REGISTERED["JARVIS_INTERNAL_SPLIT_MODE"][1] == "on"


def test_internal_split_mode_not_in_feature_flags():
    # 总闸是刹车，不能交给 CEO 巡检自动升降级
    import feature_guard

    assert "JARVIS_INTERNAL_SPLIT_MODE" not in feature_guard.FEATURE_FLAGS


def test_validate_all_reports_bad():
    errors = mode_flags.validate_all({"JARVIS_SESSION_MODE": "yes"})
    assert errors and "JARVIS_SESSION_MODE" in errors[0]


def test_shadow_record_appends(tmp_path):
    root = tmp_path / "data"
    mode_flags.shadow_record(root, "demo", {"a": 1})
    mode_flags.shadow_record(root, "demo", {"a": 2}, {"b": 3})
    files = sorted((root / "state" / "shadow" / "demo").glob("*.jsonl"))
    assert len(files) == 1
    lines = files[0].read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert stat.S_IMODE(files[0].stat().st_mode) == 0o600


def test_self_evaluate_is_static():
    data = mode_flags.self_evaluate()
    assert data["module"] == "mode_flags"
    assert data["current_version"]
    assert isinstance(data["known_limitations"], list)
