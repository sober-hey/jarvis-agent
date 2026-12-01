"""内部通道与 Sir 通道隔离（S1–S5）验收测试。

覆盖 DESIGN「验收」：
* 四条主断言 × 三个分支（orphan / 重试耗尽 / redteam_rejected）；
* user 任务同分支行为不变的回归；
* S3 三种判定（immediate / digest / internal）；
* S2 存量迁移幂等；
* internal_hold 的 CEO 上限 / 不可用分支（mock ceo_judge，不联网）；
* S4 面板/收件箱/通知过滤；S5 归属入口拒收 internal。

负控见 handoff-evidence/internal-channel/negctl.txt（用一个脚本把三条断言点红）。
"""
from __future__ import annotations

import json
import sqlite3
import time
import types
from pathlib import Path

import pytest

import channel_policy
import chat_entry
import escalation_gate
import internal_hold
import internal_intake
import decision_inbox
import session_router
import task_workers as tw
from task_ledger import TaskLedger

SIR_ENV = {"JARVIS_SIR_EMAIL": "sir@example.invalid"}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_TASK_WORKERS", "2")
    monkeypatch.setenv("JARVIS_TURN_JUDGE", "on")
    monkeypatch.setenv("JARVIS_TASK_REPLY", "on")
    monkeypatch.setenv("JARVIS_DELEGATION_MODE", "off")
    # internal-split P2 S2.7：总闸默认已翻 on。本文件断的是 internal_intake/内部单在
    # **Sir 账本**上的旧路径行为（issue 建单/去重/日上限/park），故显式设 off。
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "off")
    monkeypatch.setenv("JARVIS_TASK_LEDGER_DB", str(tmp_path / "task-ledger.db"))
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path))
    (tmp_path / "engine-home").mkdir(mode=0o700)
    with sqlite3.connect(tmp_path / "engine-home/state.db") as db:
        db.executescript(
            "CREATE TABLE sessions(id TEXT PRIMARY KEY,source TEXT,started_at REAL,message_count INTEGER DEFAULT 0);"
            "CREATE TABLE messages(id INTEGER PRIMARY KEY,session_id TEXT,role TEXT,content TEXT,timestamp REAL,display_metadata TEXT);"
        )
    return tmp_path, TaskLedger(tmp_path / "task-ledger.db")


def mkpool(env, execute, redteam=None):
    root, ledger = env
    return tw.TaskPool(
        root, ledger, executor=execute, redteam=redteam,
        gate=lambda _: types.SimpleNamespace(allows=lambda *a: True),
        resources=lambda: 3, poll_seconds=0.01,
    )


def _join(pool):
    for thread in list(pool.children.values()):
        thread.join(10)
        assert not thread.is_alive()


# --------------------------------------------------------------------------- 分支驱动

def drive_orphan(env, channel):
    _, ledger = env
    tid = tw.submit(ledger, f"orphan:{channel}", "internal work", channel)
    ledger.start_attempt(tid, "orphan-a")
    tw.recover_tasks(ledger)
    return tid


def drive_crash(env, channel, monkeypatch):
    monkeypatch.setattr(tw, "MAX_WORKER_CRASH_RETRIES", 0)

    def boom(*a, **k):
        raise RuntimeError("boom")

    _, ledger = env
    tid = tw.submit(ledger, f"crash:{channel}", "work", channel)
    pool = mkpool(env, boom)
    pool.pump()
    _join(pool)
    return tid


def drive_redteam(env, channel, monkeypatch):
    monkeypatch.setenv("JARVIS_REDTEAM_MODE", "on")
    monkeypatch.setattr(tw, "redteam_mode", lambda *a, **k: "on")  # 强制 on，免受跨测试环境污染
    gate = types.SimpleNamespace(mode="on", check=lambda **k: {"report": {}})
    _, ledger = env
    tid = tw.submit(ledger, f"redteam:{channel}", "work", channel)
    pool = mkpool(env, lambda *_: {"text": "done"}, redteam=gate)
    # 直接注入「拦截」回执，绕开回执签名/环境差异，确定性地走到 redteam_rejected 分支。
    blocking = {"mode": "on", "blocked": True, "report": {
        "mode": "on", "verdict": "fail", "severity": "high", "findings": [],
        "review_id": "r1", "reviewer_model": "rev"}}
    monkeypatch.setattr(pool, "_redteam_check", lambda task, result, **k: blocking)
    pool.pump()
    _join(pool)
    return tid


def assert_internal_isolation(root, ledger, tid):
    """四条主断言：不进时间线 / 不进归属 / 不产生 Sir 推送 / 终态不是 waiting_sir。"""
    task = ledger.get(tid)
    # 4) 终态是 waiting_ceo，绝不是 waiting_sir
    assert task.state == "waiting_ceo", task.state
    assert task.state != "waiting_sir"
    # 事件里带 internal_hold（payload 带原因）
    assert any(e.event == "internal_hold" for e in ledger.events(tid)), "missing internal_hold event"
    # 1) 不进 Sir 时间线
    import chat_launcher
    assert chat_launcher.read_timeline(root) == []
    # 3) 不产生给 Sir 的推送/邮件/待办卡
    assert tw.notify_paused_tasks(ledger, root, environ=SIR_ENV) == []
    outbox = Path(root) / "outbox"
    assert list(outbox.rglob("*.eml")) == [] if outbox.exists() else True
    # 面板 / 收件箱视图不可见
    assert channel_policy.visible_to_sir(task) is False
    # 2) 不进归属器输入（S5 护栏）
    res = session_router.route(root, message_key="mk", text="hi", channel="internal:feature_guard")
    assert res.method == "internal_rejected" and res.decision == "new"


def assert_user_unchanged(root, ledger, tid):
    """user 任务走同分支行为与改前逐字等价：终态 waiting_sir，且 Sir 会收到一封停下确认邮件。"""
    task = ledger.get(tid)
    assert task.state == "waiting_sir", task.state
    assert channel_policy.visible_to_sir(task) is True
    paths = tw.notify_paused_tasks(ledger, root, environ=SIR_ENV)
    assert paths, "user 任务停下应该给 Sir 发一封确认邮件（回归）"


@pytest.mark.parametrize("channel,is_internal", [
    ("internal:feature_guard", True),
    ("web", False),
])
def test_orphan_branch(env, channel, is_internal):
    root, ledger = env
    tid = drive_orphan(env, channel)
    if is_internal:
        assert_internal_isolation(root, ledger, tid)
    else:
        assert_user_unchanged(root, ledger, tid)


@pytest.mark.parametrize("channel,is_internal", [
    ("internal:spine", True),
    ("web", False),
])
def test_retry_exhausted_branch(env, channel, is_internal, monkeypatch):
    root, ledger = env
    tid = drive_crash(env, channel, monkeypatch)
    if is_internal:
        task = ledger.get(tid)
        assert task.state == "waiting_ceo"
        assert any("crash" in str(e.payload.get("reason") or "") for e in ledger.events(tid)
                   if e.event == "internal_hold")
        assert_internal_isolation(root, ledger, tid)
    else:
        assert_user_unchanged(root, ledger, tid)


@pytest.mark.parametrize("channel,is_internal", [
    ("internal:feature_guard", True),
    ("web", False),
])
def test_redteam_rejected_branch(env, channel, is_internal, monkeypatch):
    root, ledger = env
    tid = drive_redteam(env, channel, monkeypatch)
    if is_internal:
        assert ledger.get(tid).state == "waiting_ceo"
        assert any(e.event == "redteam_rejected" for e in ledger.events(tid))
        assert_internal_isolation(root, ledger, tid)
    else:
        assert ledger.get(tid).state == "waiting_sir"
        assert any(e.event == "redteam_rejected" for e in ledger.events(tid))


# --------------------------------------------------------------------------- S1 audience

def test_audience_rules():
    assert channel_policy.audience_of_task({"origin_channel": "internal:spine", "delivery_json": "{}"}) == "internal"
    assert channel_policy.audience_of_task({"origin_channel": "feature_guard", "delivery_json": "{}"}) == "internal"
    assert channel_policy.audience_of_task({"origin_channel": "system", "delivery_json": "{}"}) == "internal"
    assert channel_policy.audience_of_task({"origin_channel": "web", "delivery_json": json.dumps({"company_step": {}})}) == "internal"
    assert channel_policy.audience_of_task({"origin_channel": "socket", "delivery_json": json.dumps({"feature_guard": True})}) == "internal"
    assert channel_policy.audience_of_task({"origin_channel": "web", "delivery_json": "{}"}) == "user"
    assert channel_policy.internal_channel("spine") == "internal:spine"
    with pytest.raises(ValueError):
        channel_policy.internal_channel("Bad Source!")


# --------------------------------------------------------------------------- S2 migration

def test_migration_idempotent(env):
    root, ledger = env
    ti = tw.submit(ledger, "mig-i", "internal", "internal:spine")
    tu = tw.submit(ledger, "mig-u", "user", "web")
    with ledger.transaction() as db:
        db.execute("UPDATE tasks SET state='waiting_sir' WHERE task_id IN (?,?)", (ti, tu))
    first = internal_hold.migrate_existing(root, ledger=ledger)
    assert first["migrated"] == 1
    assert ledger.get(ti).state == "waiting_ceo"
    assert ledger.get(tu).state == "waiting_sir"  # user 不动
    second = internal_hold.migrate_existing(root, ledger=ledger)
    assert second["migrated"] == 0
    assert ledger.get(ti).state == "waiting_ceo"
    events = [e for e in ledger.events(ti) if e.event == "migrated_internal_hold"]
    assert len(events) == 1


# --------------------------------------------------------------------------- S2 CEO 裁决

def _waiting_ceo(env, channel="internal:feature_guard"):
    _, ledger = env
    tid = tw.submit(ledger, f"hold:{time.time_ns()}", "internal", channel)
    ledger.start_attempt(tid, f"a-{tid}")
    ledger.transition(tid, "waiting_ceo", "seed")
    return tid


def test_internal_hold_retry_cap(env):
    root, ledger = env
    tid = _waiting_ceo(env)
    calls = []

    def judge(task, system, payload, **k):
        calls.append(task)
        return {"decision": "retry", "reason": "再试一次"}

    s = internal_hold.review(root, ledger=ledger, judge=judge)
    assert s["retry"] == 1 and ledger.get(tid).state == "queued"
    # 模拟再跑又失败：两次强制回到 waiting_ceo，第三次（retried>=2）应自动 cancel
    for _ in range(2):
        with ledger.transaction() as db:
            db.execute("UPDATE tasks SET state='waiting_ceo' WHERE task_id=?", (tid,))
        internal_hold.review(root, ledger=ledger, judge=judge)
    assert ledger.get(tid).state == "cancelled"
    assert len(calls) == 2  # 前两次问 CEO，第三次不再问、直接 cancel


def test_internal_hold_ceo_unavailable_keeps_waiting(env):
    root, ledger = env
    tid = _waiting_ceo(env)

    def unavailable(*a, **k):
        return None

    s = internal_hold.review(root, ledger=ledger, judge=unavailable)
    assert s["unavailable"] >= 1
    assert ledger.get(tid).state == "waiting_ceo"


def test_internal_hold_daily_cap(env):
    root, ledger = env
    tids = [_waiting_ceo(env) for _ in range(3)]

    def done(task, system, payload, **k):
        return {"decision": "done", "reason": "ok"}

    s = internal_hold.review(root, ledger=ledger, judge=done, daily_cap=2)
    assert s["reviewed"] == 2
    kept = [t for t in tids if ledger.get(t).state == "waiting_ceo"]
    assert len(kept) == 1


# --------------------------------------------------------------------------- S3 闸门

def test_escalation_gate_three_verdicts(tmp_path):
    delivered = []

    def deliver(text):
        delivered.append(text)

    v_imm = escalation_gate.submit("spend", "买服务器", source="x", category="spend",
                                   root=tmp_path, deliver=deliver)
    v_int = escalation_gate.submit("evo", "自进化提案", source="evolution", root=tmp_path, deliver=deliver)
    v_dig = escalation_gate.submit("note", "一个小情况", source="misc", root=tmp_path, deliver=deliver)
    assert (v_imm, v_int, v_dig) == ("immediate", "internal", "digest")
    assert delivered == []  # P3：闸门只判定不投递，immediate 投递改由 presenter 承载
    assert escalation_gate.read_today(tmp_path, "internal")
    assert escalation_gate.read_today(tmp_path, "digest")


# --------------------------------------------------------------------------- S4 过滤

def test_decision_inbox_filters_internal(env, monkeypatch):
    root, ledger = env
    ti = tw.submit(ledger, "inbox-i", "internal", "internal:feature_guard")
    tu = tw.submit(ledger, "inbox-u", "user", "web")
    with ledger.transaction() as db:
        db.execute("UPDATE tasks SET state='waiting_sir' WHERE task_id IN (?,?)", (ti, tu))
    opened = []
    monkeypatch.setattr(decision_inbox, "open_item",
                        lambda r, **k: opened.append(k["source_ref"]) or "id")
    monkeypatch.setattr(decision_inbox, "count_open", lambda r: len(opened))
    decision_inbox._scan_task_ledger(root, 10)
    assert ti not in opened
    assert tu in opened


def test_web_panel_query_hides_internal(env):
    root, ledger = env
    ti = tw.submit(ledger, "panel-i", "internal", "internal:feature_guard")
    tu = tw.submit(ledger, "panel-u", "user", "web")
    with ledger.transaction() as db:
        db.execute("UPDATE tasks SET state='running' WHERE task_id IN (?,?)", (ti, tu))
    with ledger.connection() as db:
        rows = db.execute(
            "SELECT task_id,origin_channel,delivery_json FROM tasks "
            "WHERE lane='background' AND state IN ('queued','running','waiting_sir','waiting_ceo')"
        ).fetchall()
        visible = [r["task_id"] for r in rows if channel_policy.visible_to_sir(r)]
    assert ti not in visible
    assert tu in visible


def test_notify_guard_suppresses_internal_waiting_sir(env):
    root, ledger = env
    ti = tw.submit(ledger, "guard-i", "internal", "internal:spine")
    with ledger.transaction() as db:
        # 双保险：即便异常落到 waiting_sir，也不发给 Sir
        db.execute("UPDATE tasks SET state='waiting_sir',error='weird' WHERE task_id=?", (ti,))
    assert tw.notify_paused_tasks(ledger, root, environ=SIR_ENV) == []


# --------------------------------------------------------------------------- S5 归属护栏

def test_session_router_rejects_internal(env):
    root, _ = env
    res = session_router.route(root, message_key="k1", text="hi", channel="internal:spine")
    assert res.decision == "new" and res.method == "internal_rejected"


def test_chat_entry_rejects_internal():
    with pytest.raises(ValueError):
        chat_entry.reject_internal_source("internal:spine")
    assert chat_entry.reject_internal_source("web") == "web"


# --------------------------------------------------------------------------- 内在循环 contact()
# P0 主串线源：inner_runtime outreach_intent → daemon_wiring.contact → outreach。
# 走真实 contact() 路径（假 outreach 记录器 + 假 mind 重放 intent）。

class _FakeStore:
    def __init__(self, payloads):
        self._rows = [{"seq": i + 1, "payload": p} for i, p in enumerate(payloads)]

    def iter_entries(self, category, after_seq=0, **kw):
        return [r for r in self._rows if r["seq"] > after_seq]

    def recent(self, *a, **k):
        return [{"id": "qs-1"}]


class _FakeMind:
    def __init__(self, payloads, questions=None):
        self.store = _FakeStore(payloads)
        self._questions = questions or []

    def reconcile_outreach(self):
        return None

    def questions(self):
        return self._questions


class _FakeOutreach:
    def __init__(self):
        self.enqueued = []

    def enqueue_intent(self, intent, *, now=None):
        self.enqueued.append(intent)
        return str(intent.get("id"))


def _contact(monkeypatch, root, payloads, questions=None):
    """用真实 Wiring.contact() 跑一遍给定 intents；返回 (outreach, submitted)。"""
    import types
    import daemon_wiring
    import internal_intake

    submitted = []

    def fake_submit(_root, title, brief, channel):
        submitted.append((title, channel, brief))
        return f"t-fake-{len(submitted)}"

    monkeypatch.setattr(internal_intake, "_default_submit", fake_submit)
    outreach = _FakeOutreach()
    fake = types.SimpleNamespace(
        root=root,
        outreach=outreach,
        mind=_FakeMind(payloads, questions),
        clock=lambda: 0.0,
        reconciliation_seq=lambda kind: 0,
        checkpoint=lambda kind, seq: None,
        once=lambda key: True,
        log=lambda event, **fields: None,
    )
    fake._intent_audience = types.MethodType(
        lambda self, intent, **kw: daemon_wiring.Wiring._intent_audience(self, intent, **kw), fake
    )
    fake._route_internal_intent = types.MethodType(
        lambda self, intent, **kw: daemon_wiring.Wiring._route_internal_intent(self, intent, **kw),
        fake,
    )
    daemon_wiring.Wiring.contact(fake)
    return outreach, submitted


def _intent(uid, reason, **extra):
    base = {"id": uid, "reason": reason, "evidence": ["e"], "urgency": "normal", "needs_response": False}
    base.update(extra)
    return base


def test_contact_internal_mechanism_not_pushed(env, monkeypatch):
    """内部机器状态（复核通道/沙箱）→ 不调 enqueue_intent，落 internal 账 + 建内部单。"""
    root, _ = env
    outreach, submitted = _contact(monkeypatch, root, [
        _intent("m:1", "独立复核通道连续 24 小时未接通，磁盘查询沙箱 isolation_unavailable"),
    ])
    assert outreach.enqueued == []                     # 不推给 Sir
    assert len(submitted) == 1                          # 建了一张内部修复单
    assert submitted[0][1] == "internal:mind"          # internal:<source>
    recs = escalation_gate.read_today(root, "internal")
    assert recs and recs[0]["verdict"] == "internal"   # internal 账（日报内部事务）


def test_contact_care_is_pushed(env, monkeypatch):
    """关怀/作息类（关于 Sir 本人）→ 照常 enqueue_intent。"""
    root, _ = env
    outreach, submitted = _contact(monkeypatch, root, [
        _intent("c:1", "已过十二点一刻，午间该吃点东西了；这是关怀性质，不需要他回话。"),
    ])
    assert len(outreach.enqueued) == 1
    assert submitted == []


def test_contact_spend_is_immediate(env, monkeypatch):
    """花钱类（Sir 三类）→ immediate，照常投递，不降级为 internal。"""
    root, _ = env
    outreach, submitted = _contact(monkeypatch, root, [
        _intent("s:1", "需要花钱购买一台新服务器，报价约 2 万元"),
    ])
    assert len(outreach.enqueued) == 1 and submitted == []
    assert channel_policy.sir_category_of_text("报价约 2 万元") == "spend"


def test_contact_light_judge_failure_is_internal(env, monkeypatch):
    """规则不确定 + 模型判定不可用（测试进程不联网 → None）→ 保守 internal，不推送。"""
    root, _ = env
    outreach, submitted = _contact(monkeypatch, root, [
        _intent("u:1", "今天有些事情需要理一理，但我不太确定要不要现在说"),
    ])
    assert outreach.enqueued == [] and len(submitted) == 1


def test_contact_internal_dedupe_same_fingerprint(env, monkeypatch):
    """同一 reason 指纹 24h 内只建一张内部单。"""
    root, _ = env
    same = "复核通道 isolation_unavailable，重发无效"
    outreach, submitted = _contact(monkeypatch, root, [
        _intent("d:1", same), _intent("d:2", same),
    ])
    assert outreach.enqueued == []
    assert len(submitted) == 1                          # 两条同指纹只建一张


def _question(qid, text, detail=""):
    return {"question_id": qid, "state": "ask_sir", "text": text, "detail": detail}


def test_contact_internal_question_goes_to_ceo(env, monkeypatch):
    """内部机制类 ask_sir 问题（复核模型分配入口）→ 不问 Sir，转 CEO。"""
    root, _ = env
    outreach, submitted = _contact(monkeypatch, root, [], questions=[
        _question("q1", "复核模型的分配入口应该放在哪里？", detail="复核模型未分配，入口只在 Sir 后台"),
    ])
    assert outreach.enqueued == []
    assert len(submitted) == 1


def test_contact_plain_question_reaches_sir(env, monkeypatch):
    """普通 ask_sir 问题（无内部机制词）→ 照常问 Sir（已过复核门，默认 user）。"""
    root, _ = env
    outreach, submitted = _contact(monkeypatch, root, [], questions=[
        _question("q2", "您希望我把周报放在哪个时间提醒您？"),
    ])
    assert len(outreach.enqueued) == 1 and submitted == []
    assert outreach.enqueued[0]["needs_response"] is True


# --------------------------------------------------------------------------- 中-3 内部修复单成本

def test_internal_order_parked_not_dispatched_until_ceo_retry(env):
    """内部单建后立即转 waiting_ceo：不被 TaskPool 派发（recoverable 取不到），
    CEO retry 后才真正进执行队列。负控：去掉转 waiting_ceo → 本断言变红。"""
    root, ledger = env
    outcome = internal_intake.route(
        _intent("p:1", "独立复核通道连续 24 小时未接通，磁盘查询沙箱 isolation_unavailable"),
        root=root, source="mind")
    tid = outcome["task"]
    assert tid
    task = ledger.get(tid)
    assert task.state == "waiting_ceo", task.state           # 建单即交 CEO 分诊
    assert any(e.event == "internal_hold" for e in ledger.events(tid))
    assert tid not in ledger.recoverable("background")       # 先不进执行队列，不花工人钱

    def judge(task_obj, system, payload, **k):
        return {"decision": "retry", "reason": "值得动手"}

    internal_hold.review(root, ledger=ledger, judge=judge)
    assert ledger.get(tid).state == "queued"
    assert tid in ledger.recoverable("background")           # retry 后才派发


def test_internal_topic_dedupe_different_wording_one_order(env):
    """同话题不同措辞只建一张内部单（话题键去重，而非精确文本）。"""
    root, ledger = env
    a = internal_intake.route(_intent("t:1", "磁盘查询卡在复核通道，复核一直不通"), root=root, source="mind")
    b = internal_intake.route(_intent("t:2", "复核通道仍不通，磁盘那边还是卡着"), root=root, source="mind")
    assert a["duplicate"] is False and a["task"]
    assert b["duplicate"] is True and b["task"] == a["task"]
    assert a["topic"] == b["topic"]                          # 落同一话题键
    with ledger.connection() as db:
        n = db.execute("SELECT count(*) FROM tasks WHERE origin_channel='internal:mind'").fetchone()[0]
    assert n == 1


def test_internal_daily_cap_limits_orders(env, monkeypatch):
    """每个 source 每日建单上限：超出只记 internal 账，不建单。"""
    root, ledger = env
    monkeypatch.setattr(internal_intake, "INTERNAL_INTAKE_DAILY_CAP", 2)
    outs = [internal_intake.route(_intent(f"c:{i}", f"第{i}条内部事项，不含机制词"),
                                  root=root, source="mind")
            for i in range(4)]
    built = [o for o in outs if o.get("task")]
    capped = [o for o in outs if o.get("capped")]
    assert len(built) == 2 and len(capped) == 2
    with ledger.connection() as db:
        n = db.execute("SELECT count(*) FROM tasks WHERE origin_channel='internal:mind'").fetchone()[0]
    assert n == 2                                            # 超限不建单
    recs = escalation_gate.read_today(root, "internal")
    assert len(recs) >= 4                                    # 但每条都记了 internal 账


# --------------------------------------------------------------------------- 低-1 建单→park 间隙
# 建单与转 waiting_ceo 收进同一事务（一步到位）：不在“建 queued → park”之间给任务池
# 留下可派发的窗口。用一个假 pump 在“建单后、park 前”插入调用，断言取不到该单。

def test_low1_no_dispatch_window_between_create_and_park(env, monkeypatch):
    root, ledger = env
    dispatched = []

    def fake_pump():
        # 镜像 TaskPool.pump 的派发过滤：recoverable + dispatch_ready/retry_after 过滤。
        for tid in ledger.recoverable("background"):
            t = ledger.get(tid)
            if (not t.dispatch_ready) or (t.retry_after and t.retry_after > time.time()):
                continue
            dispatched.append(tid)

    real_park = internal_intake._park_for_ceo

    def hook(root_, task_id, moment):
        fake_pump()                  # 模拟另一线程的 pump 恰在“建单后、park 前”跑一次
        return real_park(root_, task_id, moment)

    monkeypatch.setattr(internal_intake, "_park_for_ceo", hook)
    out = internal_intake.route(
        _intent("w:1", "独立复核通道连续 24 小时未接通，磁盘查询沙箱 isolation_unavailable"),
        root=root, source="mind")
    assert out["task"]
    assert dispatched == []                              # 喂隙内取不到可派发的单
    assert ledger.get(out["task"]).state == "waiting_ceo"
    # 建单即带 internal_hold 事件（同一事务写入）
    assert any(e.event == "internal_hold" for e in ledger.events(out["task"]))


# --------------------------------------------------------------------------- 低-3 生产问句到 Sir

def test_low3_production_gap_question_reaches_sir(env, monkeypatch):
    """生产里那条 needs_response 的授权问句（mind:scheduler:gap:4ec…）必须 face 到 Sir。"""
    root, _ = env
    prod = {
        "id": "mind:scheduler:gap:4ec279dab573750d5f6b6756",
        "reason": "paid or security-sensitive; executable VOI is zero",
        "evidence": ["memory:x"],
        "urgency": "normal",
        "needs_response": True,
        "reviewed_question": (
            "我需要你明确授权后，才能操作家里的智能设备。你希望我先做什么？"
            "比如列出已注册设备、关灯或调温度？请给出具体设备与操作，以及允许的范围。"
        ),
    }
    # decide：即便 reason 命中内部机制词（voi/security-sensitive），授权问句仍判 user。
    assert internal_intake.decide(prod, source="mind", default="user") == "user"
    # 走真实 contact() 路径：会被 enqueue 给 Sir，而不是被 internal 化转 CEO。
    outreach, submitted = _contact(monkeypatch, root, [prod])
    assert len(outreach.enqueued) == 1 and submitted == []


# --------------------------------------------------------------------------- 低-4 话题键实体

def test_low4_topic_key_separates_by_entity():
    # 不同实体（磁盘 vs 开发台）即便机制词相同，也落不同话题键 → 各建一单。
    assert internal_intake.topic_key("磁盘查询卡在复核通道", "mind") != \
           internal_intake.topic_key("开发台核对卡在复核通道", "mind")


def test_low4_topic_key_same_entity_same_topic():
    # 同为磁盘的不同措辞，机制词相同 → 落同一话题键（只建一张）。
    assert internal_intake.topic_key("磁盘查询卡在复核通道", "mind") == \
           internal_intake.topic_key("磁盘那边也卡在复核通道，复核一直不通", "mind")


def test_low4_route_builds_two_for_disk_and_devdesk(env):
    root, ledger = env
    a = internal_intake.route(_intent("e:1", "磁盘查询卡在复核通道"), root=root, source="mind")
    b = internal_intake.route(_intent("e:2", "开发台核对卡在复核通道"), root=root, source="mind")
    assert a["task"] and b["task"] and a["task"] != b["task"]
    with ledger.connection() as db:
        n = db.execute("SELECT count(*) FROM tasks WHERE origin_channel='internal:mind'").fetchone()[0]
    assert n == 2


# --------------------------------------------------------------------------- 低-5 面板 LIMIT 配额

def test_low5_panel_limit_not_eaten_by_internal(env):
    """内部单多于 limit 时，Sir 仍拿满 limit 条自己的单（audience 过滤进了 SQL WHERE）。"""
    import web_server
    root, ledger = env
    # 内部单更旧（created_at 更小），若无 SQL 过滤会先占满 active(created_at ASC) 的限额外。
    for i in range(5):
        tid = tw.submit(ledger, f"i-{i}", "internal", "internal:spine",
                        ready=False, initial_state="waiting_ceo")
        with ledger.transaction() as db:
            db.execute("UPDATE tasks SET state='running',created_at=?,updated_at=? WHERE task_id=?",
                       (100.0 + i, 100.0 + i, tid))
    user_ids = []
    for i in range(3):
        tid = tw.submit(ledger, f"u-{i}", "user", "web")
        with ledger.transaction() as db:
            db.execute("UPDATE tasks SET state='running',created_at=?,updated_at=? WHERE task_id=?",
                       (900.0 + i, 900.0 + i, tid))
        user_ids.append(tid)
    where, ordering = web_server.background_task_where("active", include_internal=False)
    with ledger.connection() as db:
        rows = db.execute(
            "SELECT task_id,origin_channel,origin_ref,delivery_json FROM tasks WHERE "
            + where + " ORDER BY " + ordering + " LIMIT ?", (3,)).fetchall()
        visible = [r["task_id"] for r in rows if channel_policy.visible_to_sir(r)]
    assert visible == user_ids                           # Sir 拿满 3 条自己的单
    # include_internal=True 时内部单也照常返回（开关有效，过滤只在默认 Sir 视野）。
    where_all, _ = web_server.background_task_where("active", include_internal=True)
    with ledger.connection() as db:
        n_all = db.execute("SELECT count(*) FROM tasks WHERE " + where_all).fetchone()[0]
    assert n_all == 8
