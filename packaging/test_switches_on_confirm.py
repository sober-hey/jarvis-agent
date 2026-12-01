"""开关上线（CONFIRM_POLICY）：降为 ask 后下游真的等 Sir（不执行），且与三类亲批规则一致。"""

from __future__ import annotations

import pytest

import tool_policy
import tool_router


def _router(data, root, confirm_mode):
    policy = tool_policy.ToolPolicy.for_data_root(
        data,
        config=tool_policy.PolicyConfig.from_mapping(
            {"rules": [{"tool": "execute", "match": {"command": "rm build.txt"}, "action": "allow"}]}),
    )
    router = tool_router.ToolRouter(
        allowed_roots=[root], repo_root=root, data_root=data, policy=policy)
    calls = []

    def fake(**kwargs):
        calls.append(kwargs)
        return {"stdout": "ran", "stderr": "", "exit_code": 0, "duration_ms": 0.0, "launched": True}

    router.registry["execute"]["callable"] = fake
    return router, calls


@pytest.fixture()
def env(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    root = tmp_path / "ws"
    root.mkdir(mode=0o700)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(data))
    return data, root


def test_confirm_on_downstream_waits_then_approve_executes_once(env, monkeypatch):
    data, root = env
    monkeypatch.setenv("JARVIS_CONFIRM_POLICY_MODE", "on")
    router, calls = _router(data, root, "on")
    held = router.route("execute", {"command": "rm build.txt", "cwd": str(root)})
    # 命中不可逆删除：判定强制 ask，下游返回 awaiting_approval 且**没有执行**
    assert held["status"] == "awaiting_approval", held
    assert calls == []
    # Sir 亲批后才执行一次
    aid = held["approval"]["approval_id"]
    done = router.approve(aid)
    assert done["status"] == "completed", done
    assert len(calls) == 1


def test_confirm_off_runs_per_rule_without_card(env, monkeypatch):
    data, root = env
    monkeypatch.setenv("JARVIS_CONFIRM_POLICY_MODE", "off")
    router, calls = _router(data, root, "off")
    # 显式 allow 规则在 off 档可越过 deletes 警告 → 直接执行；不带亲批 floor、不开卡（旧行为）。
    v = router.route("execute", {"command": "rm build.txt", "cwd": str(root)})
    assert v["status"] == "completed", v
    assert "sir_confirm_floor" not in (v.get("policy", {}).get("reasons") or [])
    assert len(calls) == 1
    # 没有 confirm 卡（spend/irreversible_delete 卡都不该开）
    db = data / "state" / "session" / "session.db"
    if db.exists():
        import sqlite3
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            assert conn.execute("SELECT count(*) FROM inbox").fetchone()[0] == 0
        finally:
            conn.close()
