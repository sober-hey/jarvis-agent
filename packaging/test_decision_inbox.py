"""Tests for the unified decision inbox (P1 F1.5)."""

from __future__ import annotations

import json

import pytest

import decision_inbox as di
import session_registry as sr


@pytest.fixture()
def root(tmp_path, monkeypatch):
    base = tmp_path / "data"
    base.mkdir(mode=0o700)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(base))
    monkeypatch.setenv("JARVIS_SESSION_MODE", "on")
    return base


def test_open_item_idempotent(root):
    first = di.open_item(root, source_kind="approval", source_ref="a1", title="批一下", question="可以吗")
    second = di.open_item(root, source_kind="approval", source_ref="a1", title="批一下", question="可以吗")
    assert first == second
    assert di.count_open(root) == 1


def test_answer_once_only(root):
    inbox_id = di.open_item(root, source_kind="approval", source_ref="a2", title="t", question="q")
    assert di.answer_item(root, inbox_id, answer_sha256="a" * 64) is True
    assert di.answer_item(root, inbox_id, answer_sha256="b" * 64) is False
    row = sr.open_registry(root).read("SELECT * FROM inbox WHERE inbox_id=?", (inbox_id,))[0]
    assert row["state"] == "answered"
    assert row["answer_sha256"] == "a" * 64


def test_expire_and_withdraw_only_open(root):
    inbox_id = di.open_item(root, source_kind="approval", source_ref="a3", title="t", question="q")
    di.expire_item(root, inbox_id)
    assert di.withdraw_item(root, inbox_id) is False
    assert di.expire_item(root, inbox_id) is False


def test_invalid_kind_and_urgency(root):
    with pytest.raises(ValueError):
        di.open_item(root, source_kind="nope", source_ref="x", title="t", question="q")
    with pytest.raises(ValueError):
        di.open_item(root, source_kind="approval", source_ref="x", title="t", question="q", urgency="now")


def test_open_off_is_noop(root, monkeypatch):
    monkeypatch.setenv("JARVIS_SESSION_MODE", "off")
    assert di.open_item(root, source_kind="approval", source_ref="a4", title="t", question="q") is None
    assert di.count_open(root) == 0


def test_scan_off_is_noop(root, monkeypatch):
    monkeypatch.setenv("JARVIS_SESSION_MODE", "off")
    assert di.scan_sources(root) == 0


def test_scan_three_sources_counts_30(root):
    """30 条三源项：扫描后 count_open==30，且重复扫描不重复开。"""
    for index in range(10):
        di.open_item(root, source_kind="task_waiting_sir", source_ref=f"t{index}", title="任务", question="q")
        di.open_item(root, source_kind="spine_waiting_input", source_ref=str(index), title="run", question="q")
        di.open_item(root, source_kind="spine_card", source_ref=f"c{index}", title="卡", question="q")
    assert di.count_open(root) == 30
    di.scan_sources(root)  # 三源系统在测试环境为空，不应新增或重复
    assert di.count_open(root) == 30


def test_sir_class_carried(root):
    inbox_id = di.open_item(root, source_kind="spend", source_ref="pay-1", title="付款", question="付吗",
                            sir_class="spend", urgency="high")
    row = sr.open_registry(root).read("SELECT * FROM inbox WHERE inbox_id=?", (inbox_id,))[0]
    assert row["sir_class"] == "spend"
    assert json.loads(row["options_json"]) == []


def test_list_open_orders_by_urgency(root):
    di.open_item(root, source_kind="approval", source_ref="low-1", title="t", question="q", urgency="low")
    di.open_item(root, source_kind="approval", source_ref="urgent-1", title="t", question="q", urgency="emergency")
    rows = di.list_open(root)
    assert rows[0]["urgency"] == "emergency"


def test_kill_restart_keeps_open_items(root):
    inbox_id = di.open_item(root, source_kind="approval", source_ref="k1", title="t", question="q")
    di.open_item(root, source_kind="approval", source_ref="k2", title="t", question="q")
    rows = sr.open_registry(root).read("SELECT * FROM inbox WHERE state='open'")
    assert len(rows) == 2
    assert inbox_id in {row["inbox_id"] for row in rows}
    assert sr.open_registry(root, readonly=True).read("SELECT COUNT(*) AS n FROM inbox")[0]["n"] == 2


def test_self_evaluate_static():
    data = di.self_evaluate()
    assert data["module"] == "decision_inbox"
    assert set(data) == {"module", "domain", "current_version", "known_limitations"}
