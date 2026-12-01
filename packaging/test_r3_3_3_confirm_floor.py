"""A-R3-3.3：三类亲批必须真的拦——命中后判定强制 ask，grant / always_allow 都不得越过。

验收（逐条对应报告 3.3）：always_allow 含删除工具、以及存在匹配 grant 的两种情况下，
``ToolPolicy.check`` 对不可逆删除都返回 ask 且开卡；off 档返回原判定且不开卡。

为什么主用例用 ``sql_exec`` + ``DROP TABLE``：它是唯一在 off 档「原判定 = allow」的不可逆
删除（``rm`` 靠既有 ``warning:deletes_files`` 本来就会 ask），只有它能证明本轮的强制 ask
真的改变了判定，而不是搭旧 warning 的便车；``rm`` 另立一条用例钉住 floor 原因与开卡。
"""

from __future__ import annotations

import json

from pathlib import Path

import pytest

import tool_policy


class _Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture()
def env(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
    monkeypatch.setenv("JARVIS_CONFIRM_POLICY_MODE", "on")
    return root, root / "approvals"


def _policy(state: Path, clock, **config):
    """与生产同一构造方式：state_dir = <data_root>/approvals，卡落在 <data_root>/state/session。"""
    return tool_policy.ToolPolicy.for_data_root(
        state.parent, config=tool_policy.PolicyConfig.from_mapping(config), clock=clock
    )


def _cards(root: Path, source_kind: str | None = None) -> list[dict]:
    import sqlite3

    db = root / "state" / "session" / "session.db"
    if not db.exists():
        return []
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        sql = "SELECT * FROM inbox"
        params: tuple = ()
        if source_kind:
            sql += " WHERE source_kind=?"
            params = (source_kind,)
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _rm_args() -> dict:
    return {"command": "rm -rf /tmp/old-build"}


def _drop_args() -> dict:
    return {"sql": "DROP TABLE t"}


def test_always_allow_cannot_wave_through_irreversible_delete(env):
    """off 档这条本来是 allow（下面的 off 用例证明），on 档必须变成 ask 并开卡。"""
    root, state = env
    clock = _Clock()
    policy = _policy(state, clock, always_allow_tools=["sql_exec"])
    verdict = policy.check("sql_exec", _drop_args(), risk="exec")
    assert verdict.decision == "ask", verdict
    assert "sir_confirm_floor" in verdict.reasons
    cards = _cards(root, "irreversible_delete")
    assert len(cards) == 1 and cards[0]["state"] == "open"
    # 用户可见效果：卡上写的就是「须你亲批后才执行」
    assert "亲批" in cards[0]["title"] + cards[0]["question"]


def test_rm_under_always_allow_carries_the_floor_and_a_card(env):
    """rm 靠旧 warning 本来就会 ask，但本轮必须额外带 floor 原因并开卡，否则卡与行为仍不一致。"""
    root, state = env
    clock = _Clock()
    policy = _policy(state, clock, always_allow_tools=["execute"])
    verdict = policy.check("execute", _rm_args(), risk="exec")
    assert verdict.decision == "ask", verdict
    assert "sir_confirm_floor" in verdict.reasons
    assert len(_cards(root, "irreversible_delete")) == 1


def test_matching_grant_cannot_wave_through_irreversible_delete(env, monkeypatch):
    root, state = env
    clock = _Clock()
    policy = _policy(state, clock)
    first = policy.check("sql_exec", _drop_args(), risk="exec")
    assert first.decision == "ask"
    # Sir 之前点过「以后都允许」：写一条匹配的常驻 grant
    policy.add_grant("sql_exec", first.assessment.target, "always")
    grants = json.loads((state / "grants.json").read_text(encoding="utf-8"))
    assert grants["grants"], "用例需要一条真实 grant，否则证明不了 grant 不能越过"

    # 先证明这条 grant 在 off 档确实能放行（否则本用例没有杀伤力）
    monkeypatch.setenv("JARVIS_CONFIRM_POLICY_MODE", "off")
    granted = _policy(state, clock).check("sql_exec", _drop_args(), risk="exec")
    assert granted.decision == "allow", granted
    assert any(reason.startswith("grant:") for reason in granted.reasons)

    # on 档：同一 grant 不得越过，仍是 ask 且开卡
    monkeypatch.setenv("JARVIS_CONFIRM_POLICY_MODE", "on")
    verdict = _policy(state, clock).check("sql_exec", _drop_args(), risk="exec")
    assert verdict.decision == "ask", verdict
    assert not any(reason.startswith("grant:") for reason in verdict.reasons)
    assert verdict.approval is not None
    assert len(_cards(root, "irreversible_delete")) == 1


def test_off_mode_keeps_the_original_verdict_and_opens_no_card(env, monkeypatch):
    """off 档逐字不变：原来放行的仍放行、原来 ask 的仍 ask，不开卡、不带 floor 原因。"""
    root, state = env
    monkeypatch.setenv("JARVIS_CONFIRM_POLICY_MODE", "off")
    clock = _Clock()

    sql_verdict = _policy(state, clock, always_allow_tools=["sql_exec"]).check(
        "sql_exec", _drop_args(), risk="exec")
    assert sql_verdict.decision == "allow", sql_verdict
    assert "sir_confirm_floor" not in sql_verdict.reasons

    rm_verdict = _policy(state, clock, always_allow_tools=["execute"]).check(
        "execute", _rm_args(), risk="exec")
    assert rm_verdict.decision == "ask", rm_verdict
    assert "sir_confirm_floor" not in rm_verdict.reasons  # 只留旧 warning

    assert _cards(root) == []


def test_spend_call_is_forced_ask_too(env):
    root, state = env
    clock = _Clock()
    policy = _policy(state, clock, always_allow_tools=["pay_invoice"])
    verdict = policy.check("pay_invoice", {"amount": 100, "payee": "shop"}, risk="spend")
    assert verdict.decision == "ask"
    assert "sir_confirm_floor" in verdict.reasons
    assert len(_cards(root, "spend")) == 1


def test_grant_options_are_once_when_floor_hit(env):
    root, state = env
    clock = _Clock()
    policy = _policy(state, clock)
    verdict = policy.check("sql_exec", _drop_args(), risk="exec")
    assert verdict.approval is not None
    assert verdict.approval["grant_options"] == ["once"]
