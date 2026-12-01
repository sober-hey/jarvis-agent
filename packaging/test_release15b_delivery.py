"""release-15b：放行只说账本上真发生的事，没发出去就不许说已交付。

rrel15 medium（放行没发出却告诉 Sir 已交付）+ rrel14b M2/M3（放行回复与事实
不符、email「一封都不再发」缺少落地保证）。全部离线，用临时账本与草稿目录。
"""
from __future__ import annotations

import json
import time

import pytest
import task_workers as tw
from test_sir_confirm2 import confirm, finished_pause, pause, rig  # noqa: F401 - pytest fixture


def _events(ledger, tid, name):
    return [e for e in ledger.events(tid) if e.event == name]


def _timeline_text(root):
    import chat_launcher

    return [m["content"] for m in chat_launcher.read_timeline(root)]


def test_deliver_returns_where_it_stopped(tmp_path, monkeypatch):
    """每一个提前 return 都有自己的名字，调用方不能再把 None 当交付。"""
    ledger = tw.open_ledger(tmp_path)
    web = ledger.get(tw.submit(ledger, "deliver-web", "写周报", "web"))
    socket = ledger.get(tw.submit(ledger, "deliver-socket", "写周报", "socket"))
    email = ledger.get(tw.submit(ledger, "deliver-email", "写周报", "email"))
    monkeypatch.setenv("JARVIS_TASK_REPLY", "off")
    assert tw.deliver(ledger, tmp_path, web, "a" * 32, {"text": "x"}) == "reply_off"
    monkeypatch.setenv("JARVIS_TASK_REPLY", "on")
    # 没有 socket 连接：什么都没发，不能算交付。
    assert tw.deliver(ledger, tmp_path, socket, "b" * 32, {"text": "x"}) == "unavailable"
    assert _events(ledger, socket.task_id, "delivery_failed")
    # email 渠道把发送交给 mail_bridge（持持久化结果 + 放行授权）。
    assert tw.deliver(ledger, tmp_path, email, "c" * 32, {"text": "x"}) == "email"


def test_reply_off_release_is_not_reported_as_delivered(rig, monkeypatch):
    """JARVIS_TASK_REPLY=off 时放行：不写 sir_released、不转终态、如实说没发。"""
    tid = finished_pause(rig)
    monkeypatch.setenv("JARVIS_TASK_REPLY", "off")
    answer = confirm(rig, f"放行 {tid}")
    assert answer["error"] == "release_not_delivered"
    assert "没有交付" in answer["reply"]
    assert rig.ledger.get(tid).state == "waiting_sir"
    assert _events(rig.ledger, tid, "sir_released") == []
    assert "saved output" not in " ".join(_timeline_text(rig.root))
    # 打开开关后可以再放行一次，而且真的只交付一次。
    monkeypatch.setenv("JARVIS_TASK_REPLY", "on")
    again = confirm(rig, f"放行 {tid}", uid=8)
    assert again["task"]["state"] == "done"
    assert "已放行" in again["reply"]
    assert _timeline_text(rig.root).count("saved output") == 1


def test_release_reports_a_concurrent_state_change(rig, monkeypatch):
    """收尾没落到（状态/版本已变）时，回复不许说成已收尾。"""
    tid = finished_pause(rig)
    monkeypatch.setattr(tw, "_close_pause", lambda *a, **k: False)
    answer = confirm(rig, f"放行 {tid}")
    assert answer["task"]["state"] == "waiting_sir"
    assert "已经交付" in answer["reply"] and "状态" in answer["reply"]


def test_email_release_that_may_have_gone_out_cannot_send_again(rig, monkeypatch):
    """只有事件、没有 email_send 行时，放行后 mail_bridge 也不许真发一封。"""
    import mail_bridge as mail

    monkeypatch.setattr(mail, "DATA", rig.root)
    tid = finished_pause(rig, reason="review_delivery_uncertain", channel="email")
    rig.ledger.event(tid, 1, "review_delivery_started", {"attempt_id": "finished"})
    answer = confirm(rig, f"放行 {tid}")
    assert answer["task"]["state"] == "done"
    assert "一封都不再发" in answer["reply"]
    assert _events(rig.ledger, tid, "sir_released") == []
    assert _events(rig.ledger, tid, "sir_closed_no_delivery")
    sent = []
    cfg = {"MAIL_FROM": "jarvis@example.invalid", "MAIL_TO": "sir@example.invalid"}
    assert mail.task_results(cfg, {}, sender=lambda message, _cfg: sent.append(message)) == 0
    assert sent == []


def test_email_preclaim_upgrades_stale_planned_effect(rig):
    import hashlib

    tid = finished_pause(rig, reason="review_delivery_uncertain", channel="email")
    task = {"task_id": tid, "revision": 1}
    key = hashlib.sha256(f"{tid}|1|email_send|finished".encode()).hexdigest()
    with rig.ledger.transaction() as db:
        db.execute("INSERT INTO task_effects VALUES(?,?,?,?,1,'planned',?)",
                   (key, tid, 1, "email_send", time.time() - 3600))
    tw._preclaim_email_effect(rig.ledger, task, "finished")
    with rig.ledger.connection() as db:
        row = db.execute("SELECT state,irrecoverable FROM task_effects WHERE effect_key=?", (key,)).fetchone()
    assert tuple(row) == ("committed", 1)


def test_release_without_usable_output_clears_the_result(rig, monkeypatch):
    """没有可交付产出就收尾：结果一起清掉，mail_bridge 捡不到也发不出。"""
    import mail_bridge as mail

    monkeypatch.setattr(mail, "DATA", rig.root)
    tid = finished_pause(rig, channel="email")
    stale = json.loads(rig.ledger.get(tid).result_json)
    stale["revision"] = 99
    with rig.ledger.transaction() as db:
        db.execute("UPDATE tasks SET result_json=? WHERE task_id=?", (json.dumps(stale), tid))
    answer = confirm(rig, f"放行 {tid}")
    assert answer["task"]["state"] == "waiting_sir"
    assert "没有可交付" in answer["reply"]
    assert rig.ledger.get(tid).state == "waiting_sir"
    assert rig.ledger.get(tid).result_json is None
    assert _events(rig.ledger, tid, "sir_released") == []
    sent = []
    cfg = {"MAIL_FROM": "jarvis@example.invalid", "MAIL_TO": "sir@example.invalid"}
    assert mail.task_results(cfg, {}, sender=lambda message, _cfg: sent.append(message)) == 0
    assert sent == []


def test_unwritable_outbox_records_one_failure_per_pause(rig):
    """outbox 长期不可写：事件按轮去重、重试有退避，task_events 不再无界增长。"""
    tid = pause(rig)
    (rig.root / "outbox").write_text("not a directory", encoding="utf-8")
    for _ in range(6):
        tw.notify_paused_tasks(rig.ledger, rig.root)
    failures = _events(rig.ledger, tid, "sir_notice_failed")
    assert len(failures) == 1
    assert failures[0].payload["state_seq"] == rig.ledger.get(tid).state_seq


def test_failed_notice_retries_after_the_backoff_window(rig, monkeypatch):
    """退避到点后允许再试一次：失败不是永久放弃，只是不再每秒重试。"""
    from task_workers import _WAITING_NOTICE_RETRY_SECONDS

    tid = pause(rig)
    (rig.root / "outbox").write_text("not a directory", encoding="utf-8")
    assert tw.notify_paused_tasks(rig.ledger, rig.root) == []
    with rig.ledger.connection() as db:
        db.execute("UPDATE task_effects SET at=? WHERE task_id=? AND kind='sir_notice'",
                   (time.time() - _WAITING_NOTICE_RETRY_SECONDS - 1, tid))
    tw.notify_paused_tasks(rig.ledger, rig.root)
    assert len(_events(rig.ledger, tid, "sir_notice_failed")) == 1  # 仍是同一轮：只记一次


def test_company_step_release_does_not_claim_a_sir_delivery(rig, monkeypatch):
    """公司计划的中间步骤放行：收尾但如实说不单独发给 Sir。"""
    tid = tw.submit_company_step(
        rig.ledger, "company:c-r15:r1:s0", "只做第一步", task_id="c-r15", index=0, round_=1,
        step={"role": "执行部", "model_id": "deepseek-v4-pro", "effort": "high", "moa": False})
    rig.ledger.start_attempt(tid, "step")
    rig.ledger.finish_attempt("step", "completed", text="中间结果")
    result = {"text": "中间结果", "files": [], "attempt_id": "step", "revision": 1}
    with rig.ledger.transaction() as db:
        db.execute("UPDATE tasks SET result_json=?,state='waiting_sir',error=?,"
                   "state_seq=state_seq+1 WHERE task_id=?",
                   (json.dumps(result, ensure_ascii=False), "review_deadline_exceeded", tid))
    monkeypatch.setenv("JARVIS_TASK_REPLY", "on")
    answer = confirm(rig, f"放行 {tid}")
    assert answer["task"]["state"] == "done"
    assert "中间步骤" in answer["reply"] and "已放行" not in answer["reply"]
    assert _events(rig.ledger, tid, "sir_released") == []
    # The transition reason recorded on the task must not be sir_released either.
    with rig.ledger.connection() as db:
        reasons = [r[0] for r in db.execute(
            "SELECT event FROM task_events WHERE task_id=?", (tid,))]
    assert "sir_released" not in reasons
    assert "sir_closed_company_step" in reasons
    ok, why = rig.ledger.can_deliver(tid, "step")
    assert not ok or why != "released"
    assert "中间结果" not in " ".join(_timeline_text(rig.root))


def test_release_of_unknown_delivery_state_says_so(rig, monkeypatch):
    """发送中途异常：可能已发、可能没发，既不报成功也不重发。"""
    tid = finished_pause(rig)

    def explode(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(tw, "append_timeline", explode)
    answer = confirm(rig, f"放行 {tid}")
    assert answer["error"] == "release_delivery_unknown"
    assert "不确定" in answer["reply"]
    assert rig.ledger.get(tid).state == "waiting_sir"
    assert _events(rig.ledger, tid, "delivery_unknown")
    assert _events(rig.ledger, tid, "sir_released") == []

def test_company_step_release_reports_state_change_when_close_fails(rig, monkeypatch):
    """rrel16i: a failed close (concurrent state change) must not be reported as done."""
    tid = tw.submit_company_step(
        rig.ledger, "company:c-r16:r1:s0", "只做第一步", task_id="c-r16", index=0, round_=1,
        step={"role": "执行部", "model_id": "deepseek-v4-pro", "effort": "high", "moa": False})
    rig.ledger.start_attempt(tid, "step2")
    rig.ledger.finish_attempt("step2", "completed", text="中间结果")
    result = {"text": "中间结果", "files": [], "attempt_id": "step2", "revision": 1}
    with rig.ledger.transaction() as db:
        db.execute("UPDATE tasks SET result_json=?,state='waiting_sir',error=?,"
                   "state_seq=state_seq+1 WHERE task_id=?",
                   (json.dumps(result, ensure_ascii=False), "review_deadline_exceeded", tid))
    monkeypatch.setenv("JARVIS_TASK_REPLY", "on")
    monkeypatch.setattr(tw, "_close_pause", lambda *a, **k: False)
    answer = confirm(rig, f"放行 {tid}")
    assert answer["task"]["state"] != "done"
    assert "已按放行收尾" not in answer["reply"]


def test_delivered_before_close_failure_leaves_no_email_preclaim(rig, monkeypatch):
    """rrel16k: the email preclaim commits only together with a successful close."""
    import hashlib
    tid = finished_pause(rig, reason="review_delivery_uncertain", channel="email")
    monkeypatch.setattr(tw, "_delivered_before", lambda *a, **k: True)
    task = rig.ledger.get(tid)
    real_close = tw._close_pause
    def racing_close(ledger, t, **kw):
        with ledger.transaction() as db:
            db.execute("UPDATE tasks SET state='running' WHERE task_id=?", (tid,))
        return real_close(ledger, t, **kw)
    monkeypatch.setattr(tw, "_close_pause", racing_close)
    answer = confirm(rig, f"放行 {tid}")
    assert answer["task"]["state"] != "done"
    key = hashlib.sha256(f"{tid}|{task.revision}|email_send|finished".encode()).hexdigest()
    with rig.ledger.connection() as db:
        assert db.execute("SELECT 1 FROM task_effects WHERE effect_key=?", (key,)).fetchone() is None
