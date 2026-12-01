"""In-memory negative controls. No source files or model endpoints are changed."""
import os
from unittest.mock import patch

import pytest
import company_steer
from test_company_steer_e2e import (
    test_step_boundary_replans_remaining_three_step_work_without_repeating_step_zero as contract_boundary,
    test_conflicting_completed_external_effect_is_not_reexecuted_and_sir_gets_note as contract_effect,
    test_correction_during_redteam_invalidates_old_pass_and_reviews_new_artifacts as contract_revision,
    catalogued_company_models,
)


@pytest.fixture(autouse=True)
def steering_enabled(monkeypatch, catalogued_company_models):
    monkeypatch.setenv("JARVIS_COMPANY_STEER", "on")


def test_negative_remove_inbox_boundary_turns_contract_red(tmp_path, capsys):
    with patch.object(company_steer, "pending", lambda *a, **k: []), \
         patch.object(company_steer, "phase_end", lambda *a, **k: None), \
         patch.object(company_steer, "delivery_begin", lambda *a, **k: None):
        with pytest.raises(AssertionError) as caught:
            contract_boundary(tmp_path)
    print("NEGATIVE remove_inbox_check -> AssertionError: " + str(caught.value))


def test_negative_remove_effect_guard_turns_contract_red(tmp_path, capsys):
    original = company_steer._system_plan
    def unfenced(old, new, completed):
        result, conflict, required, blocked = original(old, new, completed)
        result["_steer_blocked_side_effect_steps"] = []
        result["_steer_required_steps"] = sorted(required)
        result["_steer_reuse_map"] = {}
        result["_steer_conflicts"] = []
        return result, conflict, required, set()
    with patch.object(company_steer, "_system_plan", unfenced):
        with pytest.raises(AssertionError) as caught:
            contract_effect(tmp_path)
    print("NEGATIVE remove_side_effect_guard -> AssertionError: " + str(caught.value))


def test_negative_remove_revision_fence_turns_contract_red(tmp_path, capsys):
    with patch.object(company_steer, "phase_end", lambda *a, **k: None):
        with pytest.raises(AssertionError) as caught:
            contract_revision(tmp_path)
    print("NEGATIVE remove_revision_invalidation -> AssertionError: " + str(caught.value))
