"""Tests for the three-class Sir confirmation policy (P0 S0.6.3)."""

from __future__ import annotations

import confirm_policy


def test_spend_payment_call():
    action = {"kind": "tool_call", "tool": "pay_invoice", "args": {"amount": 10, "payee": "x"}, "risk": "spend"}
    assert confirm_policy.classify(action) == "spend"


def test_spend_for_args_only_payment():
    action = {"kind": "tool_call", "tool": "checkout", "args": {"amount": 100, "to": "shop"}, "risk": "write"}
    assert confirm_policy.classify(action) == "spend"


def test_spend_not_for_api_usage():
    assert confirm_policy.classify({"kind": "tool_call", "tool": "read_file", "args": {"path": "/x"}}) is None


def test_irreversible_delete_untracked():
    action = {"kind": "tool_call", "tool": "delete_file", "args": {"path": "/x"},
              "git_tracked": False, "moved_to_trash": False}
    assert confirm_policy.classify(action) == "irreversible_delete"


def test_delete_in_trash_not_flagged():
    action = {"kind": "tool_call", "tool": "delete_file", "args": {"path": "/x"},
              "git_tracked": False, "moved_to_trash": True}
    assert confirm_policy.classify(action) is None


def test_tracked_file_delete_not_flagged():
    action = {"kind": "tool_call", "tool": "delete_file", "args": {"path": "/x"},
              "git_tracked": True, "moved_to_trash": False}
    assert confirm_policy.classify(action) is None


def test_drop_table_flagged():
    action = {"kind": "tool_call", "tool": "sql_exec", "args": {"sql": "DROP TABLE t"}}
    assert confirm_policy.classify(action) == "irreversible_delete"


def test_truncate_flagged():
    action = {"kind": "tool_call", "tool": "sql_exec", "args": {"sql": "truncate table t"}}
    assert confirm_policy.classify(action) == "irreversible_delete"


def test_delete_from_flagged_by_default():
    action = {"kind": "tool_call", "tool": "sql_exec", "args": {"sql": "delete from messages where 1"}}
    assert confirm_policy.classify(action) == "irreversible_delete"


def test_direction_change_jarvis():
    assert confirm_policy.classify({"kind": "direction_change", "initiated_by": "jarvis"}) == "direction_change"


def test_direction_change_sir_not_flagged():
    assert confirm_policy.classify({"kind": "direction_change", "initiated_by": "sir"}) is None


def test_trash_purge_flagged():
    assert confirm_policy.classify({"kind": "trash_purge"}) == "irreversible_delete"


def test_unknown_kind_is_none():
    assert confirm_policy.classify({"kind": "something_else"}) is None
    assert confirm_policy.classify({}) is None


def test_trash_root_layout(tmp_path):
    path = confirm_policy.trash_root(tmp_path, now=0)
    assert path.parent.name == "trash"
    assert len(path.name) == 8 and path.name.isdigit()


def test_self_evaluate_is_static():
    data = confirm_policy.self_evaluate()
    assert data["module"] == "confirm_policy"
    assert set(data["classes"]) == {"spend", "irreversible_delete", "direction_change"}
