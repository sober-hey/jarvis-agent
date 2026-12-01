"""R4：跨 Session 冲突升级、事项指令澄清、灰区归属都改交 CEO 裁决（不问 Sir）。

覆盖任务第 1–4 项与第 7 项：
(a) 冲突升级：CEO 判 wait → 后者等待（parked，有决策记录、不开卡）；CEO 判 proceed →
    放行并在下一轮「解除等待」；CEO 失败 → 自定 wait 且入待重判队列；队列重判后判 proceed
    → 冲突解除等待（conflict_log 记 resolved/ceo_proceed）；
(b) 事项指令澄清：CEO 判 defer → 事项状态变化；CEO 失败 → 状态不动且入队列；队列重判后
    按 CEO 裁决执行；
(c) 日报把冲突与事项指令两类计入且数字可溯源；
(d) off 档行为不变（coord off / items off 都不判定、不入队、不开卡）；
(e) 灰区归属：route() 当场按最高分候选归属、绝不调 CEO；后台 tick 由 CEO 改判不同的
    Session 时用 session.ref_moved 改挂这条消息的引用。

全部 monkeypatch ceo_judge.judge / light_judge.judge / session_router.lexical_candidates 与时钟，
不联网、不碰生产库。
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest

import ceo_judge
import conflict_check
import coord_ledger
import item_ledger
import light_judge
import session_lifecycle
import session_registry
import session_router
from item_ledger import ItemLedger
from reminder_engine import ReminderEngine, cst_date


# --------------------------------------------------------------------------- helpers
def _session_db(root: Path) -> Path:
    return Path(root) / "state" / "session" / "session.db"


def _inbox_rows(root: Path) -> list[dict]:
    db = _session_db(root)
    if not db.exists():
        return []
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM inbox").fetchall()]
    finally:
        conn.close()


def _pending_path(root: Path) -> Path:
    return Path(root) / "state" / "session" / "direction_pending.jsonl"


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def _open_pending(root: Path, kind: str | None = None) -> list[dict]:
    latest: dict[str, dict] = {}
    done = {d.get("done") for d in _read_jsonl(_pending_path(root)) if "done" in d}
    for line in _read_jsonl(_pending_path(root)):
        if "done" in line:
            continue
        if kind is not None and str(line.get("kind") or "") != kind:
            continue
        latest[str(line.get("key"))] = line
    return [v for k, v in latest.items() if k not in done]


def _decisions(root: Path) -> list[dict]:
    return session_lifecycle.load_direction_decisions(Path(root))


def _conflict_rows(root: Path) -> list[dict]:
    ledger = coord_ledger.open_ledger(root)
    return ledger.read("SELECT * FROM conflict_log ORDER BY at")


def _seed_session(root: Path, title: str = "甲", *, goal: str = "") -> str:
    return session_registry.open_registry(root).create(title=title, kind="project", goal=goal)


@pytest.fixture()
def root(tmp_path, monkeypatch):
    base = tmp_path / "data"
    base.mkdir(mode=0o700)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(base))
    monkeypatch.setenv("JARVIS_COORD_MODE", "on")
    monkeypatch.setenv("JARVIS_SESSION_MODE", "on")
    monkeypatch.setenv("JARVIS_ITEMS_MODE", "on")
    monkeypatch.setenv("JARVIS_SESSION_ROUTER_MODE", "on")
    monkeypatch.setenv("JARVIS_REMINDER_MODE", "on")
    # 默认 CEO 不可用（绝不联网）；个别用例自行覆盖。
    monkeypatch.setattr(ceo_judge, "judge", lambda *a, **k: None)
    session_registry.open_registry(base)  # 建库，保证 inbox 表可断言
    return base


CONFLICT = {"kind": "target", "with": "s-other", "detail": {"shared_files": ["/data/a.txt"]}}
CANDIDATE = {"ref": ("company_step", "c-1:s0"), "session_id": "company:c-1",
             "goal": "改 A 文件", "files": ["/data/a.txt"], "steps": ["company:c-1:s0:r1"]}


# --------------------------------------------------------------------------- (a) 冲突升级
def test_a1_ceo_wait_parks_and_never_opens_card(root, monkeypatch):
    calls = []

    def judge(task, system, payload, **kwargs):
        calls.append(payload)
        return {"decision": "wait", "reason": "同一文件会互相覆盖"}

    monkeypatch.setattr(ceo_judge, "judge", judge)
    ledger = coord_ledger.open_ledger(root)

    verdict = conflict_check.handle(root, [dict(CONFLICT)], candidate=dict(CANDIDATE),
                                    ledger=ledger)

    assert verdict == "parked"
    assert calls and calls[0]["a"]["goal"] == "改 A 文件"
    assert calls[0]["conflicts"][0]["kind"] == "target"
    rows = _conflict_rows(root)
    assert [r["state"] for r in rows] == ["parked"]
    decs = [d for d in _decisions(root) if d.get("kind") == "conflict"]
    assert decs and decs[-1]["decision"] == "wait" and decs[-1]["decided_by"] == "ceo"
    # 不再开卡问 Sir
    assert _inbox_rows(root) == []
    # 判得出就不入待重判队列
    assert _open_pending(root, "conflict") == []


def test_a2_ceo_proceed_wait_released_next_round(root, monkeypatch):
    calls = []

    def judge(task, system, payload, **kwargs):
        calls.append(payload)
        return {"decision": "proceed", "reason": "只是目标相近，不互相破坏"}

    monkeypatch.setattr(ceo_judge, "judge", judge)
    ledger = coord_ledger.open_ledger(root)

    first = conflict_check.handle(root, [dict(CONFLICT)], candidate=dict(CANDIDATE),
                                  ledger=ledger)
    assert first == "proceed"
    rows = _conflict_rows(root)
    assert [r["state"] for r in rows] == ["resolved"]
    assert "ceo_proceed" in rows[0]["detail_json"]
    decs = [d for d in _decisions(root) if d.get("kind") == "conflict"]
    assert decs[-1]["decision"] == "proceed" and decs[-1]["decided_by"] == "ceo"

    # 下一轮同一冲突：已判 proceed → 直接放行，不再问 CEO
    before = len(calls)
    second = conflict_check.handle(root, [dict(CONFLICT)], candidate=dict(CANDIDATE),
                                   ledger=ledger)
    assert second == "proceed"
    assert len(calls) == before
    assert _inbox_rows(root) == []


def test_a3_ceo_unavailable_self_decided_wait_and_pending(root, monkeypatch):
    monkeypatch.setattr(ceo_judge, "judge", lambda *a, **k: None)
    ledger = coord_ledger.open_ledger(root)

    verdict = conflict_check.handle(root, [dict(CONFLICT)], candidate=dict(CANDIDATE),
                                    ledger=ledger)

    assert verdict == "parked"  # 自定 wait（等待不丢任何东西、可回退）
    rows = _conflict_rows(root)
    assert [r["state"] for r in rows] == ["parked"]
    pending = _open_pending(root, "conflict")
    assert len(pending) == 1
    assert pending[0]["payload"]
    # 决策记录等队列重判完再写（同一件事不重复计数）
    assert [d for d in _decisions(root) if d.get("kind") == "conflict"] == []
    assert _inbox_rows(root) == []


def test_a4_queue_rejudge_proceed_releases_wait(root, monkeypatch):
    monkeypatch.setattr(ceo_judge, "judge", lambda *a, **k: None)
    ledger = coord_ledger.open_ledger(root)
    assert conflict_check.handle(root, [dict(CONFLICT)], candidate=dict(CANDIDATE),
                                 ledger=ledger) == "parked"
    assert [r["state"] for r in _conflict_rows(root)] == ["parked"]

    # 后台 tick：CEO 这次判 proceed → 解除等待
    monkeypatch.setattr(ceo_judge, "judge",
                        lambda *a, **k: {"decision": "proceed", "reason": "其实不冲突"})
    now = time.time() + 400.0
    processed = session_lifecycle.process_direction_pending(root, now=now)
    assert processed == 1

    rows = _conflict_rows(root)
    assert [r["state"] for r in rows] == ["resolved"]
    assert "ceo_proceed" in rows[0]["detail_json"]
    decs = [d for d in _decisions(root) if d.get("kind") == "conflict"]
    assert decs[-1]["decided_by"] == "ceo" and decs[-1]["self_decided"] is False
    assert _open_pending(root, "conflict") == []
    # 之后这条步骤直接放行
    monkeypatch.setattr(ceo_judge, "judge", lambda *a, **k: (_ for _ in ()).throw(AssertionError))
    assert conflict_check.handle(root, [dict(CONFLICT)], candidate=dict(CANDIDATE),
                                 ledger=ledger) == "proceed"


def test_a5_queue_three_failures_keep_wait(root, monkeypatch):
    # 已申报的语义变化：旧→新。旧：3 次 CEO 失败后永久 parked（可能卡死任务）。
    # 新（任务3）：parked 超 COORD_PARK_MAX_S 自动按 proceed 放行，绝不永久卡死；
    # 超时前仍保持 parked 等待（不丢任何东西），超时后才放行。
    monkeypatch.setattr(ceo_judge, "judge", lambda *a, **k: None)
    ledger = coord_ledger.open_ledger(root)
    conflict_check.handle(root, [dict(CONFLICT)], candidate=dict(CANDIDATE), ledger=ledger)
    assert [r["state"] for r in _conflict_rows(root)] == ["parked"]

    # 超时前（< COORD_PARK_MAX_S）重判仍失败：保持 parked，不永久放行
    session_lifecycle.process_direction_pending(root, now=time.time() + 300.0)
    assert [r["state"] for r in _conflict_rows(root)] == ["parked"]  # 保持等待

    # 超过 COORD_PARK_MAX_S：超时兜底按 proceed 放行，记录 self_decided，任务不再卡死
    released = conflict_check.release_overdue_parked(
        root, ledger, now=time.time() + coord_ledger.COORD_PARK_MAX_S + 1)
    assert released == 1
    rows = _conflict_rows(root)
    assert [r["state"] for r in rows] == ["resolved"]
    assert "timeout_proceed" in rows[0]["detail_json"]
    decs = [d for d in _decisions(root) if d.get("kind") == "conflict"]
    assert any(d["self_decided"] is True and d["reason"] == "parked_timeout_self_decided_proceed"
               for d in decs), decs


# --------------------------------------------------------------------------- (b) 事项指令
def _make_item(root: Path, *, sid: str, title: str = "修 NAS 脚本") -> str:
    return ItemLedger(root).create_item(type="todo", title=title, session_id=sid,
                                        confidence=1.0)


def test_b1_ceo_defers_item_status_changes(root, monkeypatch):
    sid = _seed_session(root)
    iid = _make_item(root, sid=sid)
    monkeypatch.setattr(light_judge, "judge", lambda *a, **k: None)  # 解析不确定

    payloads = []

    def judge(task, system, payload, **kwargs):
        payloads.append(payload)
        return {"action": "defer", "item_id": iid, "reason": "Sir 说先放一放"}

    monkeypatch.setattr(ceo_judge, "judge", judge)
    ledger = ItemLedger(root)

    out = item_ledger.apply_sir_command(ledger, "那个先放一放", session_hint=sid, root=root)

    assert out["needs_clarify"] is False
    assert ledger.get(iid)["status"] == "deferred"
    assert payloads and payloads[0]["sir_text"] == "那个先放一放"
    assert payloads[0]["open_items"][0]["item_id"] == iid
    assert _open_pending(root, "item_command") == []
    assert _inbox_rows(root) == []


def test_b2_ceo_unavailable_keeps_status_and_enqueues(root, monkeypatch):
    sid = _seed_session(root)
    iid = _make_item(root, sid=sid)
    monkeypatch.setattr(light_judge, "judge", lambda *a, **k: None)
    monkeypatch.setattr(ceo_judge, "judge", lambda *a, **k: None)
    ledger = ItemLedger(root)

    out = item_ledger.apply_sir_command(ledger, "那个先放一放", session_hint=sid, root=root)

    assert out["needs_clarify"] is True
    assert ledger.get(iid)["status"] == "active"  # 状态不动
    pending = _open_pending(root, "item_command")
    assert len(pending) == 1
    assert _inbox_rows(root) == []


def test_b3_queue_rejudge_executes_ceo_action(root, monkeypatch):
    sid = _seed_session(root)
    iid = _make_item(root, sid=sid)
    monkeypatch.setattr(light_judge, "judge", lambda *a, **k: None)
    monkeypatch.setattr(ceo_judge, "judge", lambda *a, **k: None)
    ledger = ItemLedger(root)
    item_ledger.apply_sir_command(ledger, "那个不做了", session_hint=sid, root=root)
    assert ledger.get(iid)["status"] == "active"

    monkeypatch.setattr(ceo_judge, "judge",
                        lambda *a, **k: {"action": "cancel", "item_id": iid, "reason": "取消"})
    now = time.time() + 400.0
    assert session_lifecycle.process_direction_pending(root, now=now) == 1

    assert ledger.get(iid)["status"] == "canceled"  # 只改状态、不是删除
    decs = [d for d in _decisions(root) if d.get("kind") == "item_command"]
    assert decs[-1]["decided_by"] == "ceo" and decs[-1]["self_decided"] is False
    assert _open_pending(root, "item_command") == []


def test_b4_queue_three_failures_keep_status(root, monkeypatch):
    sid = _seed_session(root)
    iid = _make_item(root, sid=sid)
    monkeypatch.setattr(light_judge, "judge", lambda *a, **k: None)
    monkeypatch.setattr(ceo_judge, "judge", lambda *a, **k: None)
    ledger = ItemLedger(root)
    item_ledger.apply_sir_command(ledger, "那个不做了", session_hint=sid, root=root)

    now = time.time()
    for _ in range(3):
        now += 8000.0
        session_lifecycle.process_direction_pending(root, now=now)

    assert ledger.get(iid)["status"] == "active"  # 保持原状
    assert _open_pending(root, "item_command") == []
    decs = [d for d in _decisions(root) if d.get("kind") == "item_command"]
    assert decs[-1]["self_decided"] is True
    assert decs[-1]["reason"] == "item_command_failed_3x_keep_status"


# --------------------------------------------------------------------------- (c) 日报计数
def test_c_digest_counts_conflict_and_item_command(root):
    now = 1_700_000_000.0
    dec_path = Path(root) / "state" / "session" / "direction_decisions.jsonl"
    dec_path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {"at": now, "session_id": "c-1", "decision": "wait", "reason": "ceo",
         "self_decided": False, "kind": "conflict", "decided_by": "ceo"},
        {"at": now, "session_id": "c-2", "decision": "proceed", "reason": "ceo",
         "self_decided": False, "kind": "conflict", "decided_by": "ceo"},
        {"at": now, "session_id": "s-1", "decision": "deferred", "reason": "ceo",
         "self_decided": False, "kind": "item_command", "decided_by": "ceo"},
        {"at": now, "session_id": "s-2", "decision": "none",
         "reason": "item_command_failed_3x_keep_status", "self_decided": True,
         "kind": "item_command", "decided_by": "self"},
    ]
    dec_path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                        encoding="utf-8")

    led = ItemLedger(root)
    eng = ReminderEngine(root, led, clock=lambda: now)
    text, numbers = eng.compose_digest(now)

    expected = ("JARVIS 自行处理：今日归属 0 项、方向变化 0 项、研究推送 0 项、"
                "冲突 2 项、事项指令 2 项（其中 CEO 裁决 3、兜底自定 1）")
    assert expected in text, text
    assert "待确认的新事项：0 项" in text  # 只告知，不进待确认
    import re

    for token in re.findall(r"\d+", text):
        assert token in numbers, f"number {token} not traceable in:\n{text}"
    assert numbers["2"] in {"decision.conflict", "decision.item_command", "decision.ceo"}


# --------------------------------------------------------------------------- (d) off 档
def test_d_off_modes_no_judge_no_queue_no_card(root, monkeypatch):
    sid = _seed_session(root)
    iid = _make_item(root, sid=sid)

    def boom(*a, **k):
        raise AssertionError("off 档不许调 CEO")

    monkeypatch.setattr(ceo_judge, "judge", boom)
    monkeypatch.setattr(light_judge, "judge", lambda *a, **k: None)
    monkeypatch.setenv("JARVIS_COORD_MODE", "off")
    monkeypatch.setenv("JARVIS_ITEMS_MODE", "off")

    ledger = coord_ledger.open_ledger(root)
    assert conflict_check.handle(root, [dict(CONFLICT)], candidate=dict(CANDIDATE),
                                 ledger=ledger) == "proceed"
    out = item_ledger.apply_sir_command(ItemLedger(root), "那个先放一放",
                                        session_hint=sid, root=root)
    assert out["needs_clarify"] is True
    assert ItemLedger(root).get(iid)["status"] == "active"
    assert not _pending_path(root).exists()
    assert _inbox_rows(root) == []
    assert _conflict_rows(root) == []


# --------------------------------------------------------------------------- (e) 灰区归属
def _mk_sessions(root: Path) -> tuple[str, str]:
    a = _seed_session(root, "甲")
    b = _seed_session(root, "乙")
    return a, b


def test_e1_route_gray_never_calls_ceo(root, monkeypatch):
    a, b = _mk_sessions(root)
    monkeypatch.setattr(session_router, "lexical_candidates",
                        lambda conn, text, **k: {a: 1.0, b: 0.99})
    monkeypatch.setattr(ceo_judge, "judge",
                        lambda *args, **k: (_ for _ in ()).throw(AssertionError("热路径不许调 CEO")))
    started = time.monotonic()
    rr = session_router.route(Path(root), message_key="mk-gray", text="随便", channel="web")
    elapsed = time.monotonic() - started

    assert rr.decision == "assign" and rr.session_id == a
    assert rr.method == "gray_spot"
    assert elapsed < 5.0  # 返回耗时不依赖 CEO
    pending = _open_pending(root, "attribution")
    assert len(pending) == 1
    payload = json.loads(pending[0]["payload"])
    assert payload["message_key"] == "mk-gray" and payload["spot_session_id"] == a
    assert set(payload["candidate_ids"]) == {a, b}
    assert _inbox_rows(root) == []


def test_e2_tick_ceo_reassigns_message_ref(root, monkeypatch):
    a, b = _mk_sessions(root)
    monkeypatch.setattr(session_router, "lexical_candidates",
                        lambda conn, text, **k: {a: 1.0, b: 0.99})
    monkeypatch.setattr(ceo_judge, "judge",
                        lambda *args, **k: (_ for _ in ()).throw(AssertionError))
    rr = session_router.route(Path(root), message_key="mk-move", text="随便", channel="web")
    assert rr.session_id == a
    reg = session_registry.open_registry(root)
    assert reg.resolve_ref("timeline_msg", "mk-move:0")["session_id"] == a

    monkeypatch.setattr(ceo_judge, "judge",
                        lambda *args, **k: {"session_id": b, "reason": "更像乙"})
    now = time.time() + 400.0
    assert session_lifecycle.process_direction_pending(root, now=now) == 1

    moved = reg.resolve_ref("timeline_msg", "mk-move:0")
    assert moved["session_id"] == b  # 引用被改挂（session.ref_moved）
    decs = [d for d in _decisions(root) if d.get("kind") == "attribution"]
    assert decs and decs[-1]["decided_by"] == "ceo" and decs[-1]["session_id"] == b
    assert _open_pending(root, "attribution") == []


def test_e3_tick_three_failures_keep_spot(root, monkeypatch):
    a, b = _mk_sessions(root)
    monkeypatch.setattr(session_router, "lexical_candidates",
                        lambda conn, text, **k: {a: 1.0, b: 0.99})
    monkeypatch.setattr(ceo_judge, "judge", lambda *args, **k: None)
    rr = session_router.route(Path(root), message_key="mk-keep", text="随便", channel="web")
    assert rr.session_id == a

    now = time.time()
    for _ in range(3):
        now += 8000.0
        session_lifecycle.process_direction_pending(root, now=now)

    reg = session_registry.open_registry(root)
    assert reg.resolve_ref("timeline_msg", "mk-keep:0")["session_id"] == a  # 保留当场归属
    decs = [d for d in _decisions(root) if d.get("kind") == "attribution"]
    assert decs[-1]["self_decided"] is True
    assert decs[-1]["reason"] == "attribution_failed_3x_self_decided_kept_spot"
    assert _open_pending(root, "attribution") == []
