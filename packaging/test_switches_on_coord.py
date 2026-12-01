"""开关上线（COORD）：parked 的解除在 CEO 失败、进程重启后都能恢复，且超时兜底不永久卡死。"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest


@pytest.fixture()
def root(tmp_path, monkeypatch):
    base = tmp_path / "data"
    base.mkdir(mode=0o700)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(base))
    monkeypatch.setenv("JARVIS_SESSION_MODE", "on")
    monkeypatch.setenv("JARVIS_COORD_MODE", "on")
    return base


CONFLICT = {"kind": "target", "with": "s2", "detail": {}}
CANDIDATE = {"session_id": "s1", "ref": ("task", "t1"), "title": "任务"}


def _conflict_states(root):
    import coord_ledger
    led = coord_ledger.open_ledger(root)
    return [r["state"] for r in led.read("SELECT state FROM conflict_log")]


def _pending_lines(root):
    p = Path(root) / "state" / "session" / "direction_pending.jsonl"
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


def test_parked_recovered_after_ceo_failure_and_restart(root, monkeypatch):
    import coord_ledger
    import conflict_check
    import ceo_judge
    import session_lifecycle

    # CEO 不可用 → 自定 wait，冲突 parked，待重判进入持久队列
    monkeypatch.setattr(ceo_judge, "judge", lambda *a, **k: None)
    led = coord_ledger.open_ledger(root)
    assert conflict_check.handle(root, [dict(CONFLICT)], candidate=dict(CANDIDATE), ledger=led) == "parked"
    assert _conflict_states(root) == ["parked"]
    # 待重判落盘（进程重启后仍能从磁盘恢复）
    assert any(rec.get("kind") == "conflict" for rec in _pending_lines(root))

    # 模拟进程重启后：CEO 这次判 proceed → 解除等待
    monkeypatch.setattr(ceo_judge, "judge",
                        lambda *a, **k: {"decision": "proceed", "reason": "其实不冲突"})
    processed = session_lifecycle.process_direction_pending(root, now=time.time() + 400.0)
    assert processed >= 1
    assert _conflict_states(root) == ["resolved"]
    # 之后任务直接放行（不会再 parked）
    assert conflict_check.handle(root, [dict(CONFLICT)], candidate=dict(CANDIDATE),
                                 ledger=coord_ledger.open_ledger(root)) == "proceed"


def test_parked_timeout_fallback_releases_as_proceed(root, monkeypatch):
    import coord_ledger
    import conflict_check
    import ceo_judge
    import session_lifecycle

    monkeypatch.setattr(ceo_judge, "judge", lambda *a, **k: None)
    led = coord_ledger.open_ledger(root)
    conflict_check.handle(root, [dict(CONFLICT)], candidate=dict(CANDIDATE), ledger=led)
    assert _conflict_states(root) == ["parked"]

    # 未超时不放行
    conflict_check.release_overdue_parked(root, led, now=time.time() + 60.0)
    assert _conflict_states(root) == ["parked"]

    # 超过 COORD_PARK_MAX_S：自动按 proceed 放行，记 self_decided
    now = time.time() + coord_ledger.COORD_PARK_MAX_S + 5
    released = conflict_check.release_overdue_parked(root, led, now=now)
    assert released == 1
    assert _conflict_states(root) == ["resolved"]
    decs = session_lifecycle.load_direction_decisions(root)
    assert any(d.get("kind") == "conflict" and d.get("self_decided") is True
               and d.get("reason") == "parked_timeout_self_decided_proceed" for d in decs)
