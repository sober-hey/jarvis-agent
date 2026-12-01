"""停在 waiting_sir 的后台任务：一封邮件通知，一行邮件放行/重做/取消。

三条不许松的规矩：

* 每一轮暂停只通知一次（同一 task+revision+state_seq 只发一封），重跑不重发；
* 通知只是通知 —— 回信必须来自 Sir 注册邮箱、带一次性凭证、整行精确匹配，
  而且凭证先消费，同一封信重放只会被拒；
* 三个动作都不重放已经发生的外部动作：放行只交付已落盘的产出，重做才重新执行。
所有 key / 状态文件 / socket / 账本都是临时夹具里的东西。
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from email import message_from_bytes, policy
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace

import k1_approval_bridge as bridge
import mail_bridge as mail
import pytest
import task_workers as tw
from task_ledger import TaskLedger

SIR = "sir@example.invalid"
CFG = {"MAIL_FROM": "jarvis@example.invalid", "MAIL_TO": SIR}
REASONS = ["orphaned_attempt_unknown", "review_delivery_uncertain", "review_attempts_exhausted",
           "review_deadline_exceeded", "review_resume_failed", "redteam_rejected",
           "worker_lanes_incomplete", "task_child_timeout", "failed", "unknown", ""]


@pytest.fixture
def rig(tmp_path, monkeypatch):
    root = tmp_path / "loop-data"
    root.mkdir(mode=0o700)
    (root / "engine-home").mkdir(mode=0o700)
    with sqlite3.connect(root / "engine-home" / "state.db") as db:
        db.executescript(
            "CREATE TABLE sessions(id TEXT PRIMARY KEY,source TEXT,started_at REAL,"
            "message_count INTEGER DEFAULT 0);"
            "CREATE TABLE messages(id INTEGER PRIMARY KEY,session_id TEXT,role TEXT,content TEXT,"
            "timestamp REAL,display_metadata TEXT);")
    monkeypatch.setenv("JARVIS_TASK_WORKERS", "1")
    monkeypatch.setenv("JARVIS_TURN_JUDGE", "on")
    monkeypatch.setenv("JARVIS_TASK_REPLY", "on")
    monkeypatch.setenv("JARVIS_REDTEAM_MODE", "shadow")
    monkeypatch.setenv("JARVIS_DELEGATION_MODE", "off")
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
    monkeypatch.setenv("JARVIS_TASK_LEDGER_DB", str(root / "task-ledger.db"))
    monkeypatch.setenv("JARVIS_SIR_EMAIL", SIR)
    monkeypatch.setenv("JARVIS_REDTEAM_RECEIPT_KEY", str(tmp_path / "receipt.key"))
    monkeypatch.delenv("JARVIS_SIR_CONFIRM_MAIL", raising=False)
    monkeypatch.setattr(mail, "STATE", tmp_path / "mail-state.json")
    monkeypatch.setattr(mail, "task_pending", lambda entry: False)
    return SimpleNamespace(root=root, tmp=tmp_path, ledger=TaskLedger(root / "task-ledger.db"),
                           monkeypatch=monkeypatch)


def outbox(rig):
    folder = rig.root / "outbox"
    return sorted(folder.glob("*.eml")) if folder.is_dir() else []


def body_of(path):
    return message_from_bytes(path.read_bytes(), policy=policy.default).get_content()


def pause(rig, *, reason="redteam_rejected", channel="web", title="写周报"):
    """造一条停在 waiting_sir 的任务（真实账本，不执行也不联网）。"""
    tid = tw.submit(rig.ledger, f"msg-{time.time_ns()}", title, channel)
    with rig.ledger.transaction() as db:
        db.execute("UPDATE tasks SET state='waiting_sir',error=?,state_seq=state_seq+1 WHERE task_id=?",
                   (reason, tid))
    return tid


def finished_pause(rig, *, reason="review_deadline_exceeded", channel="web", aid="finished"):
    """停在 waiting_sir，但这次执行其实已经跑完、结果落了盘（只差交付）。"""
    tid = tw.submit(rig.ledger, f"msg-{time.time_ns()}", "写周报", channel)
    rig.ledger.start_attempt(tid, aid)
    rig.ledger.finish_attempt(aid, "completed", text="saved output")
    result = {"text": "saved output", "files": [], "attempt_id": aid, "revision": 1}
    rig.ledger.event(tid, 1, "review_pending", {"attempt_id": aid, "result": result,
                                               "executor_model": ["saved-executor"]})
    with rig.ledger.transaction() as db:
        db.execute("UPDATE tasks SET result_json=?,state='waiting_sir',error=?,state_seq=state_seq+1 "
                   "WHERE task_id=?", (json.dumps(result, ensure_ascii=False), reason, tid))
    return tid


def _letter(line, *, sender=SIR, message_id=None):
    message = EmailMessage()
    message["From"] = sender
    message["Subject"] = "confirm"
    message["Message-ID"] = message_id or "<confirm-7@example.invalid>"
    message.set_content(line)
    return message


def signed_letter(rig, line, *, uid=7, message_id=None, sender=SIR):
    """把一封回信塞进真实收信入口（From 白名单 + 一次性凭证，每封一个新 uid）。"""
    payloads = []
    message = _letter(line, sender=sender, message_id=message_id or f"<confirm-{uid}@example.invalid>")
    rig.monkeypatch.setattr(mail, "fetch_new", lambda *_: [{"uid": uid, "from": sender, "msg": message}])
    mail.inbound(CFG, {"uidvalidity": "1"}, sender=lambda *_: None,
                 call=lambda payload: payloads.append(payload) or {"reply": "received"})
    return payloads[0]


def confirm(rig, line, *, uid=7, message_id=None, sender=SIR, data_root=None, server=None):
    payload = signed_letter(rig, line, uid=uid, message_id=message_id, sender=sender)
    return bridge.sir_confirm_for_email(
        payload, peer_uid=os.geteuid(), data_root=data_root, server=server)


# --------------------------------------------------------------------------
# 通知：一轮暂停一封，按原因说清楚
# --------------------------------------------------------------------------


def test_real_pool_pause_queues_exactly_one_mail_naming_the_task(rig):
    """真实池子：重启后发现上次执行状态不明 → 暂停 → 一封通知，编号即任务号。"""
    running = tw.submit(rig.ledger, "restart-msg", "email work", "email")
    rig.ledger.start_attempt(running, "old-attempt")
    queued = tw.submit(rig.ledger, "queued-msg", "queued work")
    pool = tw.TaskPool(rig.root, rig.ledger, executor=lambda t, *_: {"text": "done"},
                       gate=lambda _: SimpleNamespace(allows=lambda *a: True), resources=lambda: 2,
                       poll_seconds=0.01)
    pool.start()
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not outbox(rig):
            time.sleep(0.01)
        assert rig.ledger.get(running).state == "waiting_sir"
        (draft,) = outbox(rig)
        body = body_of(draft)
        current = rig.ledger.get(running)
        assert draft.name == f"sir-confirm-{running}-r{current.revision}-s{current.state_seq}-1.eml"
        assert f"任务: {running}" in body
        assert re.search(rf"^  放行 {running}$", body, re.M)
        assert re.search(rf"^  重做 {running}$", body, re.M)
        assert re.search(rf"^  取消 {running}$", body, re.M)
        assert "orphaned_attempt_unknown" in body
        assert tw.waiting_label("orphaned_attempt_unknown") in body
        assert draft.stat().st_mode & 0o777 == 0o600
        assert SIR in draft.read_bytes().decode()  # 收件人是配置里的 Sir 地址
        pool.pump()
        pool.pump()
        # 再跑几轮都不重发**这一条暂停**（同一个任务同一轮只一封）。
        # 另一个排队任务跑完若也停下，会有它自己的一封 —— 那是另一条暂停，不是重发。
        assert [p.name for p in outbox(rig)
                if p.name.startswith(f"sir-confirm-{running}-")] == [draft.name]
        second = rig.ledger.get(queued)
        # 第二个任务自己跑了（没被上一条暂停挡住）；socket 交付在这个夹具里没有
        # 服务器，跑完会停在 delivery_unavailable —— 那是交付条件，不是被阻塞。
        assert second.state in {"running", "done"} or second.error == "delivery_unavailable"
    finally:
        pool.stop()


@pytest.mark.parametrize("reason", REASONS)
def test_label_follows_the_reason_not_one_sentence_for_all(rig, reason):
    tid = pause(rig, reason=reason)
    assert tw.notify_paused_tasks(rig.ledger, rig.root)
    (draft,) = outbox(rig)
    assert f"状态: {tw.waiting_label(reason)}" in body_of(draft)
    import task_presentation
    with rig.ledger.connection() as db:
        row = db.execute("SELECT * FROM tasks WHERE task_id=?", (tid,)).fetchone()
        assert task_presentation.review_phase(db, row)["status_label"] == tw.waiting_label(reason)
    assert tw.state_label({"state": "waiting_sir", "error": reason}) == tw.waiting_label(reason)


def test_every_waiting_reason_the_pool_writes_has_its_own_label():
    """原因码不是文案的别名：每个会把任务停进 waiting_sir 的原因都得有自己的一句。

    源码扫描（不靠人记）收两类字面量：写进 ``tasks.error`` 的 UPDATE，和
    transition 到等待态时给的原因。下面这些码同形但**不是**等待原因，显式排除：
      budget_deferred  -> 任务仍 queued，只记 retry_after（明早再跑）
      daemon_restart / sir_redo / company_task_missing -> 写的是 task_attempts.error
      shadow_mirror    -> 建成即 cancelled，永不落 waiting_sir
    """
    source = Path(tw.__file__).read_text(encoding="utf-8")
    written = set(re.findall(r"UPDATE tasks SET[\s\S]{0,300}?error='([a-z_]+)'", source))
    written |= set(re.findall(
        r'transition\([^,]+,\s*(?:"waiting_sir"|"waiting_ceo"|hold|pause\w*)\s*,\s*"([a-z_]+)"',
        source))
    written -= {"budget_deferred", "daemon_restart", "sir_redo", "company_task_missing",
                "shadow_mirror"}
    # 变量传递的原因码（执行结果的失败态、子任务没跑完）在源码里不是字面量。
    written |= {"failed", "unknown", "worker_lanes_incomplete", "task_child_timeout"}
    assert {"redteam_rejected", "review_delivery_uncertain"} <= written
    assert not (written - set(tw.WAITING_REASON_LABELS)), written - set(tw.WAITING_REASON_LABELS)
    labels = [tw.waiting_label(code) for code in sorted(written)]
    assert len(set(labels)) == len(labels), labels  # 一个原因一句，不是共用一句话


def test_unknown_reason_code_is_shown_verbatim_not_guessed():
    label = tw.waiting_label("brand_new_reason")
    assert "brand_new_reason" in label and label != tw.waiting_label("")


def test_status_command_uses_the_same_reason_label(rig):
    pause(rig, reason="review_delivery_uncertain")
    text = tw.route_message(rig.ledger, "status-msg", {"text": "在办什么"},
                            judge=lambda *_: {"kind": "status"})["text"]
    assert tw.waiting_label("review_delivery_uncertain") in text
    assert "结果未知，已暂停，未重跑" not in text  # 不是那句话套所有原因


def test_without_sir_address_nothing_is_mailed_but_the_pause_stands(rig, monkeypatch):
    tid = pause(rig)
    monkeypatch.delenv("JARVIS_SIR_EMAIL", raising=False)
    assert tw.notify_paused_tasks(rig.ledger, rig.root) == []
    assert not outbox(rig)
    monkeypatch.setenv("JARVIS_SIR_EMAIL", SIR)
    monkeypatch.setenv("JARVIS_SIR_CONFIRM_MAIL", "off")
    assert tw.notify_paused_tasks(rig.ledger, rig.root) == []
    assert not outbox(rig)
    assert rig.ledger.get(tid).state == "waiting_sir"


def test_unwritable_outbox_never_breaks_the_pause(rig):
    tid = pause(rig)
    (rig.root / "outbox").write_text("not a directory", encoding="utf-8")
    assert tw.notify_paused_tasks(rig.ledger, rig.root) == []
    assert rig.ledger.get(tid).state == "waiting_sir"
    assert any(e.event == "sir_notice_failed" for e in rig.ledger.events(tid))


# --------------------------------------------------------------------------
# 回信：放行 / 重做 / 取消
# --------------------------------------------------------------------------


def test_release_delivers_the_saved_result_once_and_closes_the_pause(rig):
    tid = finished_pause(rig)
    answer = confirm(rig, f"放行 {tid}")
    assert answer["task"]["state"] == "done"
    assert "已放行" in answer["reply"]
    import chat_launcher
    delivered = [m for m in chat_launcher.read_timeline(rig.root) if "saved output" in m["content"]]
    assert len(delivered) == 1
    assert rig.ledger.get(tid).state == "done"
    assert any(e.event == "sir_released" for e in rig.ledger.events(tid))
    # 第二次放行不是「再放一次」：已经不在等确认，一句话都不动、也不再交付。
    again = confirm(rig, f"放行 {tid}", uid=8, message_id="<again@example.invalid>")
    assert again["error"] == "task_not_waiting"
    assert len([m for m in chat_launcher.read_timeline(rig.root)
                if "saved output" in m["content"]]) == 1


def test_release_with_nothing_handed_over_keeps_the_pause_without_replaying(rig):
    """没有可交付的产出：不放行、不重跑、也不补发，停在原地等 Sir 回「重做」。"""
    tid = pause(rig, reason="orphaned_attempt_unknown")
    answer = confirm(rig, f"放行 {tid}")
    assert answer["task"]["state"] == "waiting_sir"
    assert "没有可交付" in answer["reply"]
    assert rig.ledger.get(tid).state == "waiting_sir"
    assert rig.ledger.attempts(tid) == []  # 没有新 attempt = 没有偷偷重跑
    assert not any(e.event == "sir_released" for e in rig.ledger.events(tid))


def test_release_never_resends_a_result_that_may_have_gone_out(rig):
    import hashlib

    tid = finished_pause(rig, reason="review_delivery_uncertain")
    key = hashlib.sha256(f"{tid}|1|email_send|finished".encode()).hexdigest()
    with rig.ledger.transaction() as db:
        db.execute("INSERT INTO task_effects VALUES(?,?,?,?,1,'planned',?)",
                   (key, tid, 1, "email_send", time.time()))
    answer = confirm(rig, f"放行 {tid}")
    assert "不" in answer["reply"] and "发" in answer["reply"]
    assert rig.ledger.get(tid).state == "done"
    with rig.ledger.connection() as db:
        assert db.execute("SELECT count(*) FROM task_effects WHERE task_id=? AND kind='email_send'",
                          (tid,)).fetchone()[0] == 1


def test_redo_bumps_the_revision_and_really_runs_again(rig):
    tid = tw.submit(rig.ledger, f"msg-{time.time_ns()}", "写周报", "web")
    rig.ledger.start_attempt(tid, "unknown-attempt")
    rig.ledger.finish_attempt("unknown-attempt", "unknown")
    rig.ledger.transition(tid, "waiting_sir", "orphaned_attempt_unknown")
    answer = confirm(rig, f"重做 {tid}")
    assert answer["task"]["revision"] == 2
    assert rig.ledger.get(tid).state == "queued"
    assert rig.ledger.attempt("unknown-attempt").state == "failed"  # 才可能被重新拾起
    assert tid in rig.ledger.recoverable("background")
    pool = tw.TaskPool(rig.root, rig.ledger, executor=lambda t, *_: {"text": "redo result"},
                       gate=lambda _: SimpleNamespace(allows=lambda *a: True), resources=lambda: 2,
                       poll_seconds=0.01)
    pool.pump()
    for thread in list(pool.children.values()):
        thread.join(10)
    assert rig.ledger.get(tid).state == "done"
    assert json.loads(rig.ledger.get(tid).result_json)["text"] == "redo result"


def test_redo_then_a_new_pause_gets_its_own_second_notice(rig):
    tid = pause(rig, reason="redteam_rejected")
    assert tw.notify_paused_tasks(rig.ledger, rig.root)
    first_pause = rig.ledger.get(tid)
    assert confirm(rig, f"重做 {tid}")["task"]["state"] == "queued"
    with rig.ledger.transaction() as db:
        db.execute("UPDATE tasks SET state='waiting_sir',error='review_deadline_exceeded',"
                   "state_seq=state_seq+1 WHERE task_id=?", (tid,))
    assert tw.notify_paused_tasks(rig.ledger, rig.root)
    drafts = outbox(rig)
    second_pause = rig.ledger.get(tid)
    assert [p.name for p in drafts] == [
        f"sir-confirm-{tid}-r{first_pause.revision}-s{first_pause.state_seq}-1.eml",
        f"sir-confirm-{tid}-r{second_pause.revision}-s{second_pause.state_seq}-2.eml",
    ]
    ids = {message_from_bytes(p.read_bytes(), policy=policy.default)["Message-ID"] for p in drafts}
    assert len(ids) == 2  # 两封是两封信，不会被 mail_bridge 的 Message-ID 去重并掉
    assert "第 2 次停下通知" in body_of(drafts[1])


def test_cancel_stops_the_task_and_a_second_letter_does_not_undo_it(rig):
    tid = pause(rig)
    assert confirm(rig, f"取消 {tid}")["task"]["state"] == "cancelled"
    assert rig.ledger.get(tid).state == "cancelled"
    again = confirm(rig, f"取消 {tid}", uid=9, message_id="<cancel2@example.invalid>")
    assert again["error"] == "task_not_active"
    assert rig.ledger.get(tid).state == "cancelled"


def test_unknown_task_number_changes_nothing(rig):
    answer = confirm(rig, "放行 t-0123456789ab")
    assert answer["error"] == "unknown_task"
    assert "没有执行任何动作" in answer["reply"]


def test_quoted_padded_and_foreign_letters_authorize_nothing(rig):
    tid = pause(rig)
    # 引用式的回信根本不是命令：入口返回 None，这封信按普通邮件走，什么都不动。
    assert confirm(rig, f"Sir 说：\n放行 {tid}") is None
    # Padding makes this ordinary mail too: it must stay on the chat path.
    assert confirm(rig, f"放行 {tid} 拜托", uid=10, message_id="<pad@example.invalid>") is None
    # 陌生地址连凭证都拿不到：收信入口直接不放行，命令到不了桥上。
    payloads = []
    rig.monkeypatch.setattr(mail, "fetch_new", lambda *_: [
        {"uid": 11, "from": "stranger@example.invalid",
         "msg": _letter(f"放行 {tid}", sender="stranger@example.invalid", message_id="<f@example.invalid>")}])
    mail.inbound(CFG, {"uidvalidity": "1"}, sender=lambda *_: None,
                 call=lambda payload: payloads.append(payload) or {"reply": "received"})
    assert payloads == []
    assert rig.ledger.get(tid).state == "waiting_sir"


def test_replaying_the_same_letter_is_refused_once_the_credential_is_spent(rig):
    tid = pause(rig)
    payload = signed_letter(rig, f"放行 {tid}")
    # 这条暂停没有可交付产出：放行只回一句说明、状态不动，但凭证已经被消费。
    assert bridge.sir_confirm_for_email(payload, peer_uid=os.geteuid())["task"]["state"] == "waiting_sir"
    replay = bridge.sir_confirm_for_email(payload, peer_uid=os.geteuid())
    assert replay["error"] == "sir_confirm_forbidden"
    assert rig.ledger.get(tid).state == "waiting_sir"


def test_task_number_never_enters_the_execution_approval_ledger(rig):
    tid = pause(rig)
    home = rig.tmp / "home"
    home.mkdir(mode=0o700)
    rig.monkeypatch.setenv("JARVIS_HOME", str(home))
    answer = confirm(rig, f"放行 {tid}", data_root=home)
    # 没有可交付产出 → 停在原地（不放行）；关键是任务编号没进执行审批账本。
    assert answer["task"]["state"] == "waiting_sir"
    assert not [p for p in home.rglob("*") if p.is_file() and "approval" in p.name]


def test_socket_ingress_hands_the_server_through_so_socket_tasks_can_be_released(rig):
    """Sir 的回信走 jarvis_socket 的真入口：命令不进模型，产物回到原对话。"""
    from jarvis_socket import JarvisSocketServer

    server = JarvisSocketServer(db_path=rig.root / "mind.db", inbox_path=rig.root / "inbox.db",
                                socket_path=rig.root / "sock", chat_handler=lambda *_: "在，Sir。")
    server._prepare_inbox()
    chats = []
    rig.monkeypatch.setattr(server, "_enqueue_chat", lambda text: chats.append(text) or "should-not-happen")
    tid = finished_pause(rig, channel="socket")
    payload = signed_letter(rig, f"放行 {tid}")
    answer = server.handle_request(payload, peer_uid=os.geteuid())
    assert answer["task"]["state"] == "done", answer
    assert chats == []  # 命令没有变成一次对话
    with rig.ledger.connection() as db:
        effect = db.execute("SELECT count(*) FROM task_effects WHERE task_id=? AND kind='socket_reply'",
                            (tid,)).fetchone()[0]
    assert effect == 1
    # 再来一封同样的：凭证已花掉，入口拒了，状态不动
    assert server.handle_request(payload, peer_uid=os.geteuid())["error"] == "sir_confirm_forbidden"


# --------------------------------------------------------------------------
# 存量补发
# --------------------------------------------------------------------------


def test_backfill_notices_existing_pauses_once(rig):
    old = [pause(rig, reason="redteam_rejected"), pause(rig, reason="review_delivery_uncertain")]
    assert outbox(rig) == []  # 功能上线前停下的任务：一封通知都没有
    written = tw.notify_paused_tasks(rig.ledger, rig.root, backfill=True)
    assert len(written) == 2
    bodies = "".join(body_of(p) for p in outbox(rig))
    assert all("补发" in body_of(p) for p in outbox(rig))
    assert all(f"任务: {tid}" in bodies for tid in old)
    assert tw.notify_paused_tasks(rig.ledger, rig.root, backfill=True) == []  # 只补一次
    assert len(outbox(rig)) == 2


def test_backfill_script_dry_run_then_apply(rig):
    import importlib.util

    script = Path(tw.__file__).resolve().parents[1] / "scripts" / "sir_notice_backfill.py"
    spec = importlib.util.spec_from_file_location("sir_notice_backfill", script)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    tid = pause(rig)
    assert module.main(["--data-root", str(rig.root), "--dry-run"]) == 0
    assert outbox(rig) == []  # dry-run 不写盘
    assert module.main(["--data-root", str(rig.root)]) == 0
    current = rig.ledger.get(tid)
    assert [p.name for p in outbox(rig)] == [
        f"sir-confirm-{tid}-r{current.revision}-s{current.state_seq}-1.eml"
    ]
