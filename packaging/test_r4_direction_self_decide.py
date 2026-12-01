"""R4：方向变化判定失败由 JARVIS 自己处理到底，且 Sir 原话不再弹确认卡。

覆盖（对应任务第 5 步 a–f）：
(a) judge 两次失败 → 不产生任何 status=proposed 事项、不开 inbox 卡、pending 文件有一行；
(b) judge 首次失败二次成功 → 不进 pending、正常分叉；
(c) Upkeep tick 三次退避后兜底为延续，goal_version+1、direction_notes 含原话、
    decisions 文件有 self_decided=true；
(d) Sir 来源的分叉在存在在办任务时不开 direction_change 卡；JARVIS 来源（initiated_by 默认）仍开卡；
(e) 日报在当日有决策时出现该行且数字可溯源，无决策时日报与改前逐字一致；
(f) off 档：零文件、零行为变化。

全部用 monkeypatch 替换 light_judge.judge 与时钟，不联网、不碰生产库。
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

import item_ledger
import ceo_judge
import light_judge
import session_lifecycle
import session_registry
from item_ledger import ItemLedger
from reminder_engine import ReminderEngine, cst_date


# --------------------------------------------------------------------------- helpers
def _inbox_rows(root: Path, source_kind: str) -> list[dict]:
    db = Path(root) / "state" / "session" / "session.db"
    if not db.exists():
        return []
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(
            "SELECT inbox_id,source_kind,source_ref,state,sir_class FROM inbox "
            "WHERE source_kind=? AND state='open'", (source_kind,)).fetchall()]
    finally:
        conn.close()


def _make_session(root: Path, title: str, kind: str = "project", *, goal: str = "",
                  now: float | None = None) -> str:
    return session_registry.open_registry(root).create(title=title, kind=kind, goal=goal, now=now)


def _pending_path(root: Path) -> Path:
    return Path(root) / "state" / "session" / "direction_pending.jsonl"


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def _pending_records(root: Path) -> list[dict]:
    return _read_jsonl(_pending_path(root))


def _latest_pending(root: Path) -> dict | None:
    latest = None
    for line in _pending_records(root):
        if "done" in line:
            continue
        latest = line
    return latest


def _card(root: Path, sid: str) -> dict:
    row = session_registry.open_registry(root).get(sid) or {}
    return json.loads(row.get("summary_json") or "{}")


@pytest.fixture()
def root(tmp_path, monkeypatch):
    base = tmp_path / "data"
    base.mkdir(mode=0o700)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(base))
    monkeypatch.setenv("JARVIS_SESSION_MODE", "on")
    monkeypatch.setenv("JARVIS_CONFIRM_POLICY_MODE", "on")
    monkeypatch.setenv("JARVIS_ITEMS_MODE", "on")
    monkeypatch.setenv("JARVIS_SESSION_ARCHIVE_MODE", "off")
    monkeypatch.setenv("JARVIS_REMINDER_MODE", "on")
    # 轻判定失败会带上下文问 CEO；默认 CEO 也不可用（避免联网），个别用例可覆盖。
    monkeypatch.setattr(ceo_judge, "judge", lambda *a, **k: None)
    monkeypatch.setitem(sys.modules, "memory_bus", None)
    # 默认无在办任务，避免真实 company_runner 副作用；个别用例自行覆写。
    import company_runner
    monkeypatch.setattr(company_runner, "_active_company_task_for_session", lambda r, s: None)
    return base


def _dir_item(text: str, source_ref: str = "tl:s:1") -> dict:
    return {"kind": "direction_change", "title": text, "sir_text": text, "source_ref": source_ref}


FORK_ALL_FALSE = {"goals_kept": False, "deliverable_kept": False,
                  "arch_kept": False, "deps_kept": False, "reason": "换题材"}


# --------------------------------------------------------------------------- (a)
def test_a_judge_twice_fail_no_item_no_card_pending_line(root, monkeypatch):
    sid = _make_session(root, "漫剧", goal="拍第三集")
    calls = {"n": 0}

    def judge(*a, **k):
        calls["n"] += 1
        return None

    monkeypatch.setattr(light_judge, "judge", judge)

    ledger = ItemLedger(root)
    item_ledger.on_extracted(ledger, [_dir_item("换个方向")], root=root, session_id=sid)

    # assess 内部重试一次：两次都失败
    assert calls["n"] == 2, calls
    # 不产生任何 status=proposed 事项
    assert ledger.read("SELECT * FROM items WHERE status='proposed'") == []
    # 不开 direction_change 卡
    assert _inbox_rows(root, "direction_change") == []
    # pending 文件恰有一行待重判记录
    records = _pending_records(root)
    assert len(records) == 1, records
    assert records[0]["session_id"] == sid and records[0]["text"] == "换个方向"
    assert records[0]["attempts"] == 0


# --------------------------------------------------------------------------- (b)
def test_b_first_fail_second_ok_no_pending_forks(root, monkeypatch):
    sid = _make_session(root, "漫剧", goal="拍第三集")
    seq = [None, dict(FORK_ALL_FALSE)]
    calls = {"n": 0}

    def judge(*a, **k):
        idx = calls["n"]
        calls["n"] += 1
        return seq[idx] if idx < len(seq) else dict(FORK_ALL_FALSE)

    monkeypatch.setattr(light_judge, "judge", judge)

    ledger = ItemLedger(root)
    item_ledger.on_extracted(ledger, [_dir_item("不拍漫剧了改做纪录片")], root=root, session_id=sid)

    # 首次失败、二次成功：不进 pending
    assert calls["n"] == 2, calls
    assert _pending_records(root) == []
    # 正常分叉：原 Session dormant、生成子 Session、无待确认卡
    reg = session_registry.open_registry(root)
    assert reg.get(sid)["state"] == "dormant"
    assert len(reg.read("SELECT * FROM sessions WHERE parent_session_id=?", (sid,))) == 1
    assert _inbox_rows(root, "direction_change") == []


# --------------------------------------------------------------------------- (b2) CEO fallback
def test_b2_light_twice_fail_ceo_decides_no_pending(root, monkeypatch):
    """轻判定两次失败后带上下文问 CEO；CEO 判出方向变化 → 正常分叉、不进 pending。"""
    sid = _make_session(root, "漫剧", goal="拍第三集")
    light_calls = {"n": 0}
    ceo_calls = {"n": 0}

    def light(*a, **k):
        light_calls["n"] += 1
        return None

    def ceo(*a, **k):
        ceo_calls["n"] += 1
        # 断言 CEO payload 里带上了 summary 卡与 Sir 原话等上下文
        payload = a[2]
        assert payload["context"]["sir_text"] == "改拍纪录片"
        assert "summary_card" in payload["context"]
        return dict(FORK_ALL_FALSE)

    monkeypatch.setattr(light_judge, "judge", light)
    monkeypatch.setattr(ceo_judge, "judge", ceo)

    ledger = ItemLedger(root)
    item_ledger.on_extracted(ledger, [_dir_item("改拍纪录片")], root=root, session_id=sid)

    assert light_calls["n"] == 2, light_calls
    assert ceo_calls["n"] == 1, ceo_calls
    assert _pending_records(root) == []
    reg = session_registry.open_registry(root)
    assert reg.get(sid)["state"] == "dormant"
    assert len(reg.read("SELECT * FROM sessions WHERE parent_session_id=?", (sid,))) == 1


# --------------------------------------------------------------------------- (c)
def test_c_upkeep_three_backoffs_then_self_decide_continue(root, monkeypatch):
    sid = _make_session(root, "漫剧", goal="拍第三集")
    now0 = 1_000_000.0
    monkeypatch.setattr(light_judge, "judge", lambda *a, **k: None)

    key = session_lifecycle.record_direction_pending(root, session_id=sid,
                                                     text="改拍纪录片，从头来", now=now0)
    assert key

    clock = [now0 + session_lifecycle.DIRECTION_RETRY_BACKOFF[0]]
    upkeep = session_lifecycle.Upkeep(root, clock=lambda: clock[0])

    # 第 1 次退避（+300s）
    upkeep.tick()
    assert _latest_pending(root)["attempts"] == 1
    # 第 2 次退避（+1800s）
    clock[0] = _latest_pending(root)["next_at"]
    upkeep.tick()
    assert _latest_pending(root)["attempts"] == 2
    # 第 3 次退避仍失败 → 兜底为“延续”
    clock[0] = _latest_pending(root)["next_at"]
    upkeep.tick()

    card = _card(root, sid)
    assert int(card.get("goal_version", 1)) >= 2, card
    assert "改拍纪录片，从头来" in (card.get("direction_notes") or []), card

    decisions = session_lifecycle.load_direction_decisions(root)
    assert any(d["self_decided"] is True and d["decision"] == "continue" for d in decisions), decisions
    assert any(d["reason"] == "judge_failed_3x_self_decided_continue" for d in decisions)
    # 已追加 done 标记，不再重复处理
    assert any("done" in line for line in _pending_records(root))
    assert _latest_pending(root)["attempts"] == 2  # 原行不改，最后一条非 done 行仍是第 3 次前的状态
    assert session_lifecycle.process_direction_pending(root, now=clock[0] + 10 ** 9) == 0


# --------------------------------------------------------------------------- (g) research push
def test_g1_research_push_ceo_approve_writes(root, monkeypatch):
    r = _make_session(root, "研究", kind="research")
    dev = _make_session(root, "开发", goal="落地")
    session_lifecycle.link_research(root, research_session_id=r, dev_session_ids=[dev])
    monkeypatch.setattr(ceo_judge, "judge", lambda *a, **k: {"apply": True, "reason": "相关"})
    applied = session_lifecycle.push_research(root, research_session_id=r, conclusion={"finding": "x"})
    assert applied == [dev]
    # 不开 research_push 卡
    assert _inbox_rows(root, "research_push") == []
    # 决定进 decisions（kind=research_push, decided_by=ceo）
    decs = session_lifecycle.load_direction_decisions(root)
    assert any(d.get("kind") == "research_push" and d["decision"] == "applied"
               and d["decided_by"] == "ceo" for d in decs), decs
    # 来源保留、写入后 confirmed_by 置位
    links = session_registry.open_registry(root).read(
        "SELECT * FROM session_links WHERE from_id=? AND rel='research_for'", (r,))
    assert all(l["confirmed_by"] == "sir" for l in links)


def test_g2_research_push_ceo_fail_3x_self_decided_skip(root, monkeypatch):
    r = _make_session(root, "研究2", kind="research")
    dev = _make_session(root, "开发2")
    session_lifecycle.link_research(root, research_session_id=r, dev_session_ids=[dev])
    monkeypatch.setattr(ceo_judge, "judge", lambda *a, **k: None)
    applied = session_lifecycle.push_research(root, research_session_id=r, conclusion={"finding": "y"})
    assert applied == []
    recs = _pending_records(root)
    assert len(recs) == 1 and recs[0]["kind"] == "research_push"
    # 三次退避后兜底：不写入
    session_lifecycle.process_direction_pending(root, now=recs[0]["next_at"])
    assert _latest_pending(root)["attempts"] == 1
    session_lifecycle.process_direction_pending(root, now=_latest_pending(root)["next_at"])
    assert _latest_pending(root)["attempts"] == 2
    session_lifecycle.process_direction_pending(root, now=_latest_pending(root)["next_at"])
    decs = session_lifecycle.load_direction_decisions(root)
    assert any(d.get("kind") == "research_push" and d["self_decided"] is True
               and d["reason"] == "research_push_failed_3x_self_decided_skip" for d in decs), decs
    assert session_registry.open_registry(root).resolve_ref("memory", f"research:{r}") is None


# --------------------------------------------------------------------------- (d)
def test_d_direction_change_never_opens_card(root, monkeypatch):
    """direction_change 一律不问 Sir：Sir 原话与 JARVIS 自发分叉都直接执行、都不开卡。"""
    import company_runner

    monkeypatch.setattr(company_runner, "_active_company_task_for_session",
                        lambda r, s: "c-live")
    monkeypatch.setattr(light_judge, "judge", lambda *a, **k: dict(FORK_ALL_FALSE))
    fork = {"continuity": {"目标": False, "交付物": False, "架构": True, "依赖": True}, "changed": 2}

    # Sir 来源（真实热路径 on_extracted）+ 有在办任务：不开卡、直接分叉
    sid_sir = _make_session(root, "A")
    ledger = ItemLedger(root)
    item_ledger.on_extracted(ledger, [_dir_item("不拍漫剧改纪录片")], root=root, session_id=sid_sir)
    reg = session_registry.open_registry(root)
    assert reg.get(sid_sir)["state"] == "dormant"
    assert len(reg.read("SELECT * FROM sessions WHERE parent_session_id=?", (sid_sir,))) == 1

    # JARVIS 来源（initiated_by 默认）+ 有在办任务：也不开卡、直接分叉
    sid_jarvis = _make_session(root, "B")
    res2 = session_lifecycle.apply_direction(root, session_id=sid_jarvis, assessment=fork)
    assert res2["decision"] == "fork" and res2["confirm_needed"] is False
    assert reg.get(sid_jarvis)["state"] == "dormant"
    assert len(reg.read("SELECT * FROM sessions WHERE parent_session_id=?", (sid_jarvis,))) == 1

    # 全程没有 direction_change 卡
    assert _inbox_rows(root, "direction_change") == []


# --------------------------------------------------------------------------- (e)
def _expected_empty_digest(day: str) -> str:
    return "\n".join([
        f"JARVIS 日报 {day}",
        "今天要拍板的事：0 项",
        "紧急事项：0 项",
        "重要事项：0 项",
        "停滞提醒与推动建议：0 项",
        "普通待办：0 项",
        "待确认的新事项：0 项",
    ])


def test_e1_no_decisions_digest_verbatim_unchanged(root):
    now = 1_700_000_000.0
    led = ItemLedger(root)
    eng = ReminderEngine(root, led, clock=lambda: now)
    text, numbers = eng.compose_digest(now)

    day = cst_date(now)
    assert text == _expected_empty_digest(day), repr(text)
    assert "JARVIS 自行处理" not in text


def test_e2_with_decisions_digest_line_traceable(root):
    now = 1_700_000_000.0
    # 手工落当日决策：归属一条(CEO)、方向一条(自定)、研究推送一条(CEO)
    dec_path = root / "state" / "session" / "direction_decisions.jsonl"
    dec_path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {"at": now, "session_id": "s-a", "decision": "assign", "reason": "ceo",
         "self_decided": False, "kind": "attribution", "decided_by": "ceo"},
        {"at": now, "session_id": "s-b", "decision": "continue",
         "reason": "judge_failed_3x_self_decided_continue", "self_decided": True,
         "kind": "direction", "decided_by": "self"},
        {"at": now, "session_id": "s-c", "decision": "applied", "reason": "ceo",
         "self_decided": False, "kind": "research_push", "decided_by": "ceo"},
    ]
    dec_path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                        encoding="utf-8")

    led = ItemLedger(root)
    eng = ReminderEngine(root, led, clock=lambda: now)
    text, numbers = eng.compose_digest(now)

    expected = ("JARVIS 自行处理：今日归属 1 项、方向变化 1 项、研究推送 1 项、"
                "冲突 0 项、事项指令 0 项（其中 CEO 裁决 2、兜底自定 1）")
    assert expected in text, text
    # 这是告知行，绝不出现在“待确认的新事项”处
    assert "待确认的新事项：0 项" in text
    # 每个数字都可溯源
    import re
    for token in re.findall(r"\d+", text):
        assert token in numbers, f"number {token} not traceable in:\n{text}"


# --------------------------------------------------------------------------- (f)
def test_f_off_mode_zero_files_zero_behavior(root, monkeypatch):
    # 先建 Session（此时模式仍 on），随后切到 off，验证方向变化链路零行为零文件。
    sid = _make_session(root, "漫剧", goal="拍第三集")
    calls = {"n": 0}

    def judge(*a, **k):
        calls["n"] += 1
        return None

    monkeypatch.setattr(light_judge, "judge", judge)
    monkeypatch.setenv("JARVIS_SESSION_MODE", "off")

    ledger = ItemLedger(root)
    item_ledger.on_extracted(ledger, [_dir_item("换个方向")], root=root, session_id=sid)

    # 零行为：判定器一次都没被调
    assert calls["n"] == 0
    # 零文件：不建 pending/decisions
    assert not _pending_path(root).exists()
    assert not (root / "state" / "session" / "direction_decisions.jsonl").exists()
    # 不入事项、不开卡
    assert ledger.read("SELECT * FROM items") == []
    assert _inbox_rows(root, "direction_change") == []

    # Upkeep tick 在 off 档也不建文件、不动事
    upkeep = session_lifecycle.Upkeep(root, clock=lambda: 1_000_000.0)
    upkeep.tick()
    assert not _pending_path(root).exists()
    assert not (root / "state" / "session" / "direction_decisions.jsonl").exists()
