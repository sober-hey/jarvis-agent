"""D2: JARVIS_LEARNING_MODE must come from mode_flags, not silent degradation."""

from __future__ import annotations

import pytest

import learning_ledger
import mode_flags


def test_mode_off(monkeypatch):
    monkeypatch.setenv("JARVIS_LEARNING_MODE", "off")
    assert learning_ledger.mode() == "off"


def test_mode_shadow_default(monkeypatch):
    monkeypatch.delenv("JARVIS_LEARNING_MODE", raising=False)
    assert learning_ledger.mode() == "shadow"


def test_active_is_rejected(monkeypatch):
    monkeypatch.setenv("JARVIS_LEARNING_MODE", "active")
    with pytest.raises(mode_flags.ModeFlagError):
        learning_ledger.mode()
