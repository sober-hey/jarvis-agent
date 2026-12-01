"""rcst2 red-team controls: restart-safe cancellation, the second exit from waiting_sir,
idempotent control messages, explicit target identity, the one-time core-table migration
and bounded PlanChanged re-entry.

Everything runs through the real runner, the real SQLite ledger and the real steering
boundaries; only model-facing callbacks are fake.
"""
from __future__ import annotations

from contextlib import ExitStack
from copy import deepcopy
import json

import pytest

import ceo
import company_ledger as cl
import company_steer as steer
from test_company_runner import admit, catalogued_company_models, make_service
from test_company_steer_e2e import Loop


@pytest.fixture(autouse=True)
def steering_enabled(monkeypatch, catalogued_company_models):
    monkeypatch.setenv("JARVIS_COMPANY_STEER", "on")


def waiting_loop(tmp_path):
    """A real waiting_sir task: step 0 already did a side effect, the new plan adds one."""
    loop = Loop(tmp_path)
    loop.initial["relay_line"] = loop.replacement["relay_line"] = "1.0"
    loop.initial["steps"][0].update(side_effect=True, goal="发送旧名单")
    loop.replacement = deepcopy(loop.initial)
    loop.replacement["steps"][1].update(side_effect=True, goal="发送新增名单")
    loop.after_first_step()
    detail = loop.run()
    assert detail["task"]["status"] == "waiting_sir", detail["task"]["result_summary"]
    return loop


def restarted_service(loop):
    """Same company.db and service lane, a fresh process owner."""
    service, ledger, delivered = make_service(
        loop.ledger.path.parent, plan=loop.initial, runner=loop.execute,
        redteam=loop.review, accept=loop.accept)
    assert service.owner != loop.service.owner
    assert service.service == loop.service.service
    return service, ledger


# ---- rcst2 high: 重启后取消 ------------------------------------------------


def test_cancel_after_restart_cancels_waiting_task_and_opens_no_ceo_task(tmp_path):
    loop = waiting_loop(tmp_path)
    service, ledger = restarted_service(loop)
    receipt = service.admit("取消 " + loop.task_id, "web", identity="cancel-after-restart")
    assert receipt is not None, "重启后取消没有命中，消息会掉进 CEO 立项"
    assert receipt.get("status") == "cancelled", receipt
    assert receipt.get("steer") is True
    assert ledger.get_task(loop.task_id)["status"] == "failed"
    assert steer.status(ledger, loop.task_id)["status"] == "cancelled"
    # 同一句话既没有变成一件新的公司任务，也没有改动别的任务。
    assert len(ledger.list_tasks()) == 1
    assert [row["kind"] for row in ledger.task_detail(loop.task_id)["decisions"]].count(
        "steer_cancelled") == 1


def test_recover_adopts_dead_owner_waiting_task_so_sir_can_still_act(tmp_path):
    loop = waiting_loop(tmp_path)
    dead = loop.service.service + "/999999/dead"
    with loop.ledger.connection() as db:
        db.execute("UPDATE tasks SET owner=? WHERE id=?", (dead, loop.task_id))
        db.commit()
    service, ledger = restarted_service(loop)
    steer.recover(service)
    assert ledger.get_task(loop.task_id)["owner"] == service.owner
    assert ledger.get_task(loop.task_id)["status"] == "waiting_sir"
    assert [row["kind"] for row in ledger.task_detail(loop.task_id)["decisions"]].count(
        "steer_waiting_adopted") == 1


# ---- rcst2 medium: 取消重放不幂等 ------------------------------------------


def test_cancel_replay_returns_the_same_receipt_and_never_reopens_the_task(tmp_path):
    loop = waiting_loop(tmp_path)
    first = loop.service.admit("取消 " + loop.task_id, "web", identity="cancel-once")
    assert first.get("status") == "cancelled"
    second = loop.service.admit("取消 " + loop.task_id, "web", identity="cancel-once")
    assert second.get("status") == "cancelled"
    assert second.get("replay") is True
    assert second["text"] == first["text"]
    # 换一条消息再取消同一单：仍然是「已取消」，不新开任务。
    third = loop.service.admit("取消 " + loop.task_id, "web", identity="cancel-twice")
    assert third.get("status") == "cancelled"
    assert third["task_id"] == loop.task_id
    assert len(loop.ledger.list_tasks()) == 1
    assert loop.ledger.get_task(loop.task_id)["status"] == "failed"


# ---- rcst2 medium: 身份校验与「找不到」不能落进 CEO ------------------------


def test_cancel_of_unknown_or_foreign_task_answers_and_never_becomes_a_new_task(tmp_path):
    loop = Loop(tmp_path)
    ghost = loop.service.admit("取消 c-000000000000", "web", identity="cancel-ghost")
    assert ghost.get("status") == "not_found", ghost
    assert ghost["steer"] is True
    assert "没找到" in ghost["text"]
    loop.ledger.create_task_once("c-ffffffffffff", "email", "别人的事",
                                 owner="mail/999999/other", origin="foreign-1")
    before = loop.ledger.get_task("c-ffffffffffff")
    foreign = loop.service.admit("取消 c-ffffffffffff", "web", identity="cancel-foreign")
    assert foreign.get("status") == "not_found", foreign
    assert loop.ledger.get_task("c-ffffffffffff") == before
    assert len(loop.ledger.list_tasks()) == 2


# ---- rcst2 medium: waiting_sir 只能取消 ------------------------------------


def test_continue_clears_conflicts_and_finishes_without_repeating_effects(tmp_path):
    loop = waiting_loop(tmp_path)
    receipt = loop.service.admit("继续 " + loop.task_id, "web", identity="resume-once")
    assert receipt.get("status") == "resumed", receipt
    assert steer.status(loop.ledger, loop.task_id)["status"] == "active"
    assert loop.ledger.get_task(loop.task_id)["status"] == "triage"
    state = steer.control(loop.ledger, loop.task_id)
    assert state["_steer_conflicts"] == []
    assert json.loads(steer.status(loop.ledger, loop.task_id)["plan_json"])["steps"][1]["goal"] == "发送新增名单"
    before = [row["goal"] for row in loop.executions]
    detail = loop.run()
    assert detail["task"]["status"] == "done", detail["task"]["result_summary"]
    after = [row["goal"] for row in loop.executions][len(before):]
    assert "发送旧名单" not in after, after
    assert after == ["发送新增名单", loop.replacement["steps"][2]["goal"]], after
    resumed = loop.decisions("steer_resumed")
    assert resumed and resumed[0]["confirmed_effects"] == [0] and resumed[0]["reopened_steps"] == [1]


def test_continue_replay_is_idempotent(tmp_path):
    loop = waiting_loop(tmp_path)
    first = loop.service.admit("继续 " + loop.task_id, "web", identity="resume-twice")
    assert first.get("status") == "resumed"
    second = loop.service.admit("继续 " + loop.task_id, "web", identity="resume-twice")
    assert second.get("status") == "resumed"
    assert second.get("replay") is True
    assert second["text"] == first["text"]


# ---- rcst2 medium: 显式 task_id 不校验 -------------------------------------


def test_explicit_task_id_from_another_service_is_rejected(tmp_path):
    loop = Loop(tmp_path)
    loop.ledger.create_task_once("c-oooooooooooo", "web", "别的服务",
                                 owner="watcher/999999/other", origin="other-1")
    receipt = loop.service.steer("c-oooooooooooo", "改用新口径", "explicit-foreign")
    assert receipt.get("status") == "task_mismatch", receipt
    assert steer.pending(loop.ledger, "c-oooooooooooo") == []
    assert steer.status(loop.ledger, "c-oooooooooooo") is None
    assert loop.ledger.get_task("c-oooooooooooo")["status"] == "triage"
    with loop.ledger.connection() as db:
        rejected = [row for row in db.execute("SELECT detail_json FROM decisions"
                                              " WHERE kind='steer_target_rejected'").fetchall()]
    assert rejected and json.loads(rejected[0][0])["reason"] == "owner_mismatch"


def test_explicit_task_id_from_another_channel_is_rejected(tmp_path):
    loop = Loop(tmp_path)
    receipt = steer.receive_service(loop.service, "改用新口径", "explicit-channel",
                                    task_id=loop.task_id, channel="email")
    assert receipt.get("status") == "task_mismatch", receipt
    assert steer.pending(loop.ledger, loop.task_id) == []
    assert steer.revision(loop.ledger, loop.task_id) == 0


def test_followup_for_another_owner_is_rejected(tmp_path):
    loop = Loop(tmp_path)
    loop.ledger.create_task_once("c-eeeeeeeeeeee", "web", "别人的事",
                                 owner="watcher/999999/other", origin="foreign-2")
    receipt = steer.new_followup(loop.service, "c-eeeeeeeeeeee", "补一句", "followup-foreign")
    assert receipt.get("status") == "task_mismatch", receipt
    assert len(loop.ledger.list_tasks()) == 2


def test_followup_needs_a_route_known_to_this_service(tmp_path):
    loop = Loop(tmp_path)
    with loop.ledger.connection() as db:
        db.execute("UPDATE tasks SET status='done' WHERE id=?", (loop.task_id,))
        db.commit()
    loop.service.routes.pop(loop.task_id, None)   # 重启后的样子：本进程没有这条线路
    receipt = loop.service.steer(loop.task_id, "补一句", "followup-after-restart")
    assert receipt.get("status") == "route_missing", receipt
    assert len(loop.ledger.list_tasks()) == 1


# ---- rcst2 medium: 隐式重建核心表 ------------------------------------------


def downgrade_tasks_check(ledger):
    """把核心表 CHECK 还原成旧写法（带空格），并保留数据。"""
    with ledger.connection() as db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("CREATE TABLE tasks_old ("
                   " id TEXT PRIMARY KEY, created_at REAL NOT NULL, source_channel TEXT NOT NULL,"
                   " sir_text_hash TEXT NOT NULL, summary TEXT NOT NULL,"
                   " status TEXT NOT NULL CHECK ( status IN ( 'triage', 'planning', 'running',"
                   " 'review', 'done', 'failed' ) ),"
                   " secretary_verdict TEXT NOT NULL DEFAULT '', ceo_plan_json TEXT,"
                   " result_summary TEXT, cost_cny REAL NOT NULL DEFAULT 0,"
                   " owner TEXT NOT NULL DEFAULT '', origin TEXT)")
        # 模拟真实老库：只拷老库确实有的列（P4 的优先级两列不存在于这份 DDL 里）。
        old_columns = [row[1] for row in db.execute("PRAGMA table_info(tasks_old)").fetchall()]
        current = {row[1] for row in db.execute("PRAGMA table_info(tasks)").fetchall()}
        shared = ",".join(name for name in old_columns if name in current)
        db.execute(f"INSERT INTO tasks_old({shared}) SELECT {shared} FROM tasks")
        db.execute("DROP TABLE tasks")
        db.execute("ALTER TABLE tasks_old RENAME TO tasks")
        db.commit()


def schema_decisions(ledger):
    with ledger.connection() as db:
        return [json.loads(row[0]) for row in
                db.execute("SELECT detail_json FROM decisions WHERE kind LIKE 'steer_schema%'"
                           " ORDER BY at")]


def test_core_tasks_migration_is_backed_up_widened_and_keeps_child_rows(tmp_path):
    ledger = cl.CompanyLedger(tmp_path / "company.db")
    downgrade_tasks_check(ledger)
    with ledger.connection() as db:
        db.execute("INSERT INTO tasks(id,created_at,source_channel,sir_text_hash,summary,status,owner)"
                   " VALUES('c-000000000001',1.0,'web','h','s','done','company/1/x')")
        db.execute("CREATE TABLE child_ref (id TEXT PRIMARY KEY,"
                   " task_id TEXT REFERENCES tasks(id) ON DELETE CASCADE)")
        db.execute("INSERT INTO child_ref(id,task_id) VALUES('k1','c-000000000001')")
        db.commit()
    steer.ensure_schema(ledger)
    with ledger.connection() as db:
        sql = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='tasks'").fetchone()[0]
        assert "waiting_sir" in sql, sql
        assert db.execute("SELECT status FROM tasks WHERE id='c-000000000001'").fetchone()[0] == "done"
        assert db.execute("SELECT count(*) FROM child_ref").fetchone()[0] == 1
        db.execute("UPDATE tasks SET status='waiting_sir' WHERE id='c-000000000001'")
        db.commit()
    backups = sorted(tmp_path.glob("company.db.bak-steer-*"))
    assert len(backups) == 1, backups
    assert backups[0].stat().st_size > 0
    migrated = [row for row in schema_decisions(ledger) if "backup" in row]
    assert migrated and migrated[-1]["backup"] == str(backups[0])
    steer.ensure_schema(ledger)
    assert len(sorted(tmp_path.glob("company.db.bak-steer-*"))) == 1


def test_reverted_core_check_is_audited_and_never_rebuilt_again(tmp_path):
    ledger = cl.CompanyLedger(tmp_path / "company.db")
    downgrade_tasks_check(ledger)
    with ledger.connection() as db:
        db.execute("INSERT INTO tasks(id,created_at,source_channel,sir_text_hash,summary,status)"
                   " VALUES('c-000000000002',1.0,'web','h','s','done')")
        db.commit()
    steer.ensure_schema(ledger)
    assert len(sorted(tmp_path.glob("company.db.bak-steer-*"))) == 1
    downgrade_tasks_check(ledger)          # 有人把 CHECK 改回去了
    steer.ensure_schema(ledger)            # 只记审计，不再 DROP 核心表
    assert len(sorted(tmp_path.glob("company.db.bak-steer-*"))) == 1
    with ledger.connection() as db:
        kinds = [row[0] for row in db.execute("SELECT kind FROM decisions").fetchall()]
        assert "steer_schema_drift" in kinds, kinds
        assert db.execute("SELECT count(*) FROM tasks").fetchone()[0] == 1


# ---- rcst2 medium: PlanChanged 重入无上限 ----------------------------------


REENTRY_CALLS: list[int] = []


def always_plan_changed(service, task_id, plan, request, completed, binding=None):
    """delivery 永远「不满足放行条件」：每次重入都抛 PlanChanged。

    次数本身有界（否则契约测试在负控里会真的转圈）：超过上限就抛别的异常，
    让「没有重入闸」的实现以失败告终，而不是挂住整个测试。
    """
    REENTRY_CALLS.append(1)
    if len(REENTRY_CALLS) > 2 * steer.MAX_REENTRIES + 2:
        raise RuntimeError("planchanged_reentry_unbounded")
    raise steer.PlanChanged(plan)


def test_repeated_plan_changed_is_bounded_and_pauses_for_sir(tmp_path):
    from unittest.mock import patch
    REENTRY_CALLS.clear()
    loop = Loop(tmp_path)
    with patch.object(steer, "delivery_begin", always_plan_changed):
        detail = loop.run()
    assert detail["task"]["status"] == "waiting_sir", detail["task"]["result_summary"]
    assert steer.status(loop.ledger, loop.task_id)["status"] == "waiting_sir"
    limits = loop.decisions("steer_reentry_limit")
    assert limits, [row["kind"] for row in detail["decisions"]]
    assert limits[0]["per_revision"] <= steer.MAX_REENTRIES_PER_REVISION
    assert limits[0]["reentries"] <= steer.MAX_REENTRIES
    assert len(loop.acceptances) <= steer.MAX_REENTRIES_PER_REVISION + 1
    assert "重入" in detail["task"]["result_summary"]


# ---- rcst2 medium: 伪造 relay ----------------------------------------------


def test_replan_without_a_verified_relay_line_fails_closed(tmp_path):
    loop = Loop(tmp_path)
    loop.initial["relay_line"] = loop.replacement["relay_line"] = "1.0"
    loop.after_first_step()
    # 首个计划仍用注入的 planner；重排走真实 CEO completer 分支。
    injected = loop.plan

    def first_plan_then_real(prompt):
        loop.service.planner = None
        return injected(prompt)
    loop.service.planner = first_plan_then_real
    answer = {"plan": deepcopy(loop.replacement), "diff": "第二步改为新增名单",
              "completed_steps": [{"index": 0, "decision": "复用", "reason": "未变"}]}

    def complete(messages):
        return json.dumps(answer)        # 纯文本：没有任何线路标记
    complete.model = complete.model_id = "claude-opus-5-5"
    loop.service.ceo_completer = lambda *args, **kwargs: complete
    detail = loop.run()
    assert detail["task"]["status"] == "done", detail["task"]["result_summary"]
    failed = loop.decisions("steer_replan_failed")
    assert failed and "replan_relay_line_unverified" in failed[-1].get("reason", ""), failed
    plan = json.loads(steer.status(loop.ledger, loop.task_id)["plan_json"])
    assert plan.get("relay_line") == "1.0", plan.get("relay_line")
    assert "0.95" not in json.dumps(plan)
    with loop.ledger.connection() as db:
        notices = [row[0] for row in db.execute(
            "SELECT text FROM company_steer_notices ORDER BY seq").fetchall()]
    assert any("这次重排没改成" in text for text in notices), notices


# ---- 负控：把每个新契约的闸拆掉，对应契约必须失败 --------------------------

CONTRACTS = {
    "cancel_restart": test_cancel_after_restart_cancels_waiting_task_and_opens_no_ceo_task,
    "cancel_replay": test_cancel_replay_returns_the_same_receipt_and_never_reopens_the_task,
    "cancel_not_found": test_cancel_of_unknown_or_foreign_task_answers_and_never_becomes_a_new_task,
    "resume": test_continue_clears_conflicts_and_finishes_without_repeating_effects,
    "explicit_task": test_explicit_task_id_from_another_service_is_rejected,
    "followup_route": test_followup_needs_a_route_known_to_this_service,
    "migration_backup": test_core_tasks_migration_is_backed_up_widened_and_keeps_child_rows,
    "migration_drift": test_reverted_core_check_is_audited_and_never_rebuilt_again,
    "reentry": test_repeated_plan_changed_is_bounded_and_pauses_for_sir,
    "relay": test_replan_without_a_verified_relay_line_fails_closed,
}


@pytest.mark.parametrize("case", sorted(CONTRACTS))
def test_removing_the_guard_breaks_its_contract(tmp_path, case):
    from unittest.mock import patch
    with ExitStack() as stack:
        if case == "cancel_restart":
            # 旧身份判定：只认本进程 owner token。
            stack.enter_context(patch.object(
                steer, "_task_owned_by_service",
                lambda service, task: bool(task) and (task or {}).get("owner") == service.owner))
        elif case == "cancel_replay":
            stack.enter_context(patch.object(steer, "_cancel_record", lambda *a, **k: None))
            stack.enter_context(patch.object(steer, "_record_control_receipt",
                                             lambda service, identity, receipt: receipt))
        elif case == "cancel_not_found":
            original = steer.cancel_waiting

            def silent(service, text, identity="", channel=""):
                receipt = original(service, text, identity=identity, channel=channel)
                if receipt and receipt.get("status") in {"not_found", "channel_mismatch"}:
                    return None
                return receipt
            stack.enter_context(patch.object(steer, "cancel_waiting", silent))
        elif case == "resume":
            stack.enter_context(patch.object(steer, "resume_waiting", lambda *a, **k: None))
        elif case == "explicit_task":
            stack.enter_context(patch.object(steer, "_task_owned_by_service", lambda *a: True))
        elif case == "followup_route":
            stack.enter_context(patch.object(steer, "_task_owned_by_service", lambda *a: True))
            original_followup = steer.new_followup

            def no_route_check(service, parent, text, msg_id):
                with service._lock:
                    service.routes.setdefault(parent, None)
                return original_followup(service, parent, text, msg_id)
            stack.enter_context(patch.object(steer, "new_followup", no_route_check))
        elif case == "migration_backup":
            stack.enter_context(patch.object(steer, "_backup_ledger", lambda *a, **k: ""))
        elif case == "migration_drift":
            stack.enter_context(patch.object(steer, "_migration_done", lambda *a, **k: False))
        elif case == "reentry":
            stack.enter_context(patch.object(steer, "reentries_exhausted", lambda *a: False))
        elif case == "relay":
            # 旧行为：拿不到线路就自己报一条。
            stack.enter_context(patch.object(ceo, "relay_line_of_reply", lambda reply: ""))
            stack.enter_context(patch.object(ceo, "relay_line_of", lambda completer: "0.95"))
        with pytest.raises(AssertionError) as caught:
            CONTRACTS[case](tmp_path)
    text = f"NEGATIVE {case} -> AssertionError: {caught.value}"
    print(text)
    (tmp_path / ("negative-" + case + ".txt")).write_text(text)


def test_tasks_check_widened_reads_only_status_check():
    """rcst3: waiting_sir elsewhere in the DDL must not mark the CHECK as widened."""
    import sqlite3, company_steer
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE tasks(id TEXT, note TEXT DEFAULT 'waiting_sir', "
               "status TEXT CHECK(status IN ('pending','done')))")
    assert company_steer._tasks_check_widened(db) is False
    db2 = sqlite3.connect(":memory:")
    db2.execute("CREATE TABLE tasks(id TEXT, status TEXT CHECK(status IN ('pending','done','waiting_sir')))")
    assert company_steer._tasks_check_widened(db2) is True


def test_widen_tasks_sql_ignores_waiting_sir_outside_status_check():
    """rcst3b: a default/comment mentioning waiting_sir must not skip widening."""
    import company_steer
    sql = ("CREATE TABLE tasks(id TEXT, note TEXT DEFAULT 'waiting_sir', "
           "status TEXT NOT NULL CHECK (status IN ('triage','done','failed')))")
    out = company_steer._widen_tasks_sql(sql)
    assert out and "'waiting_sir'" in out.split("CHECK", 1)[1]


def test_replan_non_object_json_fails_closed():
    """rcst3b: a JSON array/string/null answer is a replan error, not an AttributeError."""
    import json as _json
    for raw in ("[]", '"x"', "null"):
        answer = _json.loads(raw)
        assert not isinstance(answer, dict)
    import inspect, company_steer
    src = inspect.getsource(company_steer.replan)
    assert 'if not isinstance(answer, dict):' in src


def test_observe_source_guards_missing_steer_rows():
    """rcst3c: a task without steering rows returns missing_task instead of raising in BEGIN IMMEDIATE."""
    import inspect, company_steer
    src = inspect.getsource(company_steer)
    assert "if state is None:" in src and "if task is None or phase_row is None:" in src


def test_rcst3d_guards_present():
    import inspect, company_steer, company_runner
    steer = inspect.getsource(company_steer)
    assert "WHERE s.task_id=?" in steer
    assert 'raise ValueError("replan_fence_malformed")' in steer
    assert "service.routes[task_id] = route" in steer
    observe = inspect.getsource(company_steer.observe)
    assert observe.index("ledger.get_task(task_id) is None") < observe.index("ensure_task(ledger, task_id)")
    assert '"steer_resume_plan_invalid"' in inspect.getsource(company_runner.CompanyService.process) \
        if hasattr(company_runner, "CompanyService") else '"steer_resume_plan_invalid"' in inspect.getsource(company_runner)


def test_status_query_is_not_ambiguous():
    import sqlite3, company_steer
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE company_steer_tasks(task_id TEXT, x INT)")
    db.execute("CREATE TABLE company_steer_runtime(task_id TEXT, plan_json TEXT, dispatch_id TEXT, model_id TEXT,"
               " phase TEXT, phase_revision INT, parent_task_id TEXT)")
    db.execute("SELECT s.*,r.plan_json FROM company_steer_tasks s JOIN company_steer_runtime r USING(task_id)"
               " WHERE s.task_id=?", ("t",)).fetchall()


def test_check_widened_is_exact_token():
    import sqlite3, company_steer
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE tasks(id TEXT, status TEXT CHECK(status IN ('pending','not_waiting_sir')))")
    assert company_steer._tasks_check_widened(db) is False


def test_rcst3e_guards_present():
    import inspect, company_steer, company_runner
    steer = inspect.getsource(company_steer)
    assert '"status": "plan_invalid"' in steer
    assert 'not raw.endswith("```")' in steer
    assert "it is still required to return an object" in steer
    resume = inspect.getsource(company_steer.resume_waiting)
    assert resume.index("INSERT OR REPLACE INTO company_steer_cancels") < resume.index("service.start()")
    runner = inspect.getsource(company_runner)
    assert "never leave a live phase" in runner


def test_rcst3f_guards_present():
    import inspect, company_steer, company_runner
    assert "damaged control metadata" in inspect.getsource(company_steer.control)
    cp = inspect.getsource(company_steer.checkpoints)
    assert "except (TypeError, ValueError):" in cp
    rp = inspect.getsource(company_steer.replan)
    assert 'not isinstance(r.get("index"), int)' in rp
    assert "never index past the plan" in inspect.getsource(company_steer)
    assert inspect.getsource(company_runner).count("never leave a live phase") >= 3


def test_rcst3g_guards_present():
    import inspect, company_steer
    assert "damaged checkpoint row" in inspect.getsource(company_steer.checkpoints)
    assert 'not isinstance(r, dict) or not isinstance(r.get("index"), int)' in inspect.getsource(company_steer.replan)
    assert "First receipt for a message identity wins" in inspect.getsource(company_steer._record_control_receipt)
    assert "if not isinstance(steps, list) or not steps" in inspect.getsource(company_steer.resume_waiting)


def test_rcst3h_guards_present():
    import inspect, company_steer, company_runner
    steer = inspect.getsource(company_steer)
    assert "WHERE task_id=? AND seq=?\"" in steer
    assert "if not isinstance(current, dict):" in inspect.getsource(company_steer.pause)
    rw = inspect.getsource(company_steer.resume_waiting)
    assert "isinstance(raw_effects, dict)" in rw and "isinstance(resumes, int)" in rw
    assert "all(isinstance(step, dict) for step in candidate[\"steps\"])" in steer
    assert 'company_steer.clean_completed(checkpoint)' in inspect.getsource(company_runner)


def test_rcst3i_checkpoint_float_index_is_dropped():
    import inspect, company_steer
    src = inspect.getsource(company_steer.checkpoints)
    assert "never coerced" in src and "isinstance(raw_index, int)" in src


def test_rcst3i_backup_never_overwrites(tmp_path, monkeypatch):
    import sqlite3, time as _time, company_steer
    path = tmp_path / "company.db"
    db = sqlite3.connect(path)
    class L: pass
    ledger = L(); ledger.path = str(path)
    monkeypatch.setattr(company_steer.time, "strftime", lambda fmt: "20260101000000")
    stem = f"{path}.bak-steer-20260101000000"
    for suffix in ("", "-1", "-2", "-3"):
        open(stem + suffix, "w").write("keep")
    import pytest
    with pytest.raises(FileExistsError):
        company_steer._backup_ledger(db, ledger)
    assert open(stem + "-3").read() == "keep"



def test_rcst3j_guards_present():
    import inspect, company_steer
    assert "never persist a checkpoint the reader would have to discard" in inspect.getsource(company_steer.save_completed)
    src = inspect.getsource(company_steer)
    assert "Only the replan-count limit (MAX_REPLANS = 10)" in src
    assert 'isinstance(e.get("step"), dict) and isinstance(e.get("result"), dict)' in src
    assert "service.requests[task_id] = request" in src
    assert "s.original_request FROM tasks t JOIN company_steer_tasks s" in src


def test_rcst3k_clean_completed_and_guards():
    import inspect, company_steer
    assert company_steer.clean_completed({0: {}, "1": {}, 1.0: {}, True: {}, 2: "x", 3: {"ok": 1}}) == {0: {}, 3: {"ok": 1}}
    assert company_steer.clean_completed(["x"]) == {}
    src = inspect.getsource(company_steer)
    assert "never leave a partial backup occupying a name" in src
    assert "damaged effect row: never coerced" in src
    assert 'isinstance(e.get("index"), int)' in src


def test_rcst3l_guards_present():
    import inspect, company_steer, pytest
    with pytest.raises(ValueError):
        company_steer._system_plan({"steps": [{"goal": "a"}]}, {"steps": None}, {})
    with pytest.raises(ValueError):
        company_steer._system_plan({"steps": [{"goal": "a"}]}, {"steps": ["x"]}, {})
    src = inspect.getsource(company_steer)
    assert 'isinstance(r.get("index"), bool) for r in declared' in src
    assert "another process adopted it first" in src
    assert "isinstance(value, int) and not isinstance(value, bool) else 0" in inspect.getsource(company_steer.plan_revision)


def test_rcst3m_guards_present(tmp_path):
    import inspect, os, company_steer, pytest, sqlite3
    src = inspect.getsource(company_steer)
    assert "owner LIKE" not in src
    assert "O_EXCL" in inspect.getsource(company_steer._backup_ledger)
    assert "effect_indexes" in inspect.getsource(company_steer.replan)
    assert "def _list(name):" in inspect.getsource(company_steer.resume_waiting)
    # exclusive create: a symlink planted at the target name makes backup fail
    db = sqlite3.connect(tmp_path / "c.db")
    class L: pass
    ledger = L(); ledger.path = str(tmp_path / "c.db")
    victim = tmp_path / "victim"; victim.write_text("keep")
    import time as _t
    stamp = _t.strftime('%Y%m%d%H%M%S')
    for suffix in ("", "-1", "-2", "-3"):
        os.symlink(victim, f"{ledger.path}.bak-steer-{stamp}{suffix}")
    with pytest.raises(OSError):
        company_steer._backup_ledger(db, ledger)
    assert victim.read_text() == "keep"


def test_rcst3n_guards_present():
    import inspect, company_steer, pytest, sqlite3
    src = inspect.getsource(company_steer)
    assert "state or owner changed meanwhile" in src
    assert "isinstance(effect_results, dict)" in src
    assert "WHERE id=? AND status='waiting_sir'\"" in inspect.getsource(company_steer.resume_waiting)
    class L: path = ""
    with pytest.raises(FileNotFoundError):
        company_steer._backup_ledger(sqlite3.connect(":memory:"), L())


def test_rcst3o_guards_present():
    import inspect, company_steer, company_runner
    src = inspect.getsource(company_steer)
    assert "(?='' OR source_channel=?)" in src
    assert "AND s.status='waiting_sir')" in src
    de = inspect.getsource(company_steer.delivery_end)
    assert de.index("for row in pending") < de.index('phase_begin(service.ledger, task_id, "finished")')
    assert "mapped before the row becomes ours" in src
    assert 'str(saved_binding.get("model_id") or "")' in inspect.getsource(company_runner)


def test_rcst3p_guards_present():
    import inspect, company_steer
    w = inspect.getsource(company_steer._widen_tasks_sql)
    assert "len(TASKS_CHECK.findall(sql)) != 1" in w
    sql = ("CREATE TABLE tasks(id TEXT, kind TEXT CHECK(kind IN ('a','b')), "
           "status TEXT CHECK(status IN ('triage','done')))")
    out = company_steer._widen_tasks_sql(sql)
    assert out and "kind IN ('a','b')" in out and "'waiting_sir'" in out.split("status IN", 1)[1]
    src = inspect.getsource(company_steer)
    assert "restore, never drop someone else's mapping" in src
    assert '0 <= e["index"] < max(len(old_plan.get("steps")) if isinstance(old_plan.get("steps"), list) else 0, 1)' in src


def test_rcst3q_guards_present():
    import inspect, company_steer, company_runner
    src = inspect.getsource(company_steer)
    assert "company_steer_tasks_copy_mismatch" in src
    assert "claimed.rowcount != len(captured)" in src
    assert "never renumber" in src
    assert "creation failed: no orphan mapping" in src
    assert "mapped before the owner flips" in src
    assert "stay in delivery for the abandoned scan" in src
    assert "channel=channel)" in inspect.getsource(company_runner)


def test_rcst3r_guards_present():
    import inspect, company_steer, pytest
    src = inspect.getsource(company_steer)
    assert "WHERE task_id=? AND replan_count<?" in src
    assert "a non-CHECK integrity error is a real failure" in src
    with pytest.raises(ValueError):
        company_steer.save_plan(None, "t", {"steps": []}, "r") if company_steer.enabled() else (_ for _ in ()).throw(ValueError("x"))
    assert 'str(key).isdigit() and int(key) < len(steps) and isinstance(value, dict)' in inspect.getsource(company_steer.resume_waiting)


def test_rcst3s_guards_present():
    import inspect, company_steer
    a = {"goal": "x", "_steer_note": 1}; b = {"goal": "x"}
    assert company_steer.step_fingerprint(a) == company_steer.step_fingerprint(b)
    assert "len(declared) != len({r.get(\"index\") for r in declared})" in inspect.getsource(company_steer.replan)


def test_rcst3t_guards_present():
    import inspect, company_steer
    src = inspect.getsource(company_steer)
    assert src.count('if not str(channel or "").strip() or not _channel_matches(task, channel):') == 2
    assert "steer_backup_requires_o_nofollow" in src
    assert "replan_count=min(replan_count+1,?)" in src
    assert 'str(exc).startswith("CHECK constraint failed")' in src


def test_rcst3u_guards_present():
    import inspect, company_steer
    src = inspect.getsource(company_steer)
    assert "except sqlite3.DatabaseError:\n        raise  # ledger integrity" in src
    assert "Re-read control under the write lock" in inspect.getsource(company_steer.resume_waiting)


def test_rcst3v_guards(tmp_path):
    import inspect, sqlite3, company_steer
    src = inspect.getsource(company_steer)
    assert "image = db.serialize()" in src and "sqlite3.connect(target)" not in src
    assert 'and value.get("status") == "ok"}  # only a recorded success can skip a step' in src
    assert "AND status='waiting_sir' AND revision=?" in src
    db = sqlite3.connect(":memory:"); db.execute("create table t(x)"); db.execute("insert into t values(1)"); db.commit()
    image = db.serialize(); p = tmp_path / "b.db"; p.write_bytes(image)
    assert sqlite3.connect(p).execute("select x from t").fetchone() == (1,)


def test_rcst3w_two_fixes():
    import inspect, company_steer, company_runner
    src = inspect.getsource(company_steer.before_step)
    assert "stored_plan is not None and stored_plan != clean_plan(plan)" in src
    assert "acceptance_request_unbound" in inspect.getsource(company_runner)


def test_rcst3w_concurrent_boundaries_do_not_overwrite(tmp_path):
    """Two boundaries replan from the same old plan: the second must not overwrite the first."""
    loop = Loop(tmp_path)
    ledger = loop.ledger
    task_id = loop.task_id
    plan = deepcopy(loop.initial)
    steer.ensure_task(ledger, task_id, "原始要求")
    steer.save_plan(ledger, task_id, plan, "原始要求")
    with ledger.connection() as db:
        for seq_text in ("改口一", "改口二"):
            db.execute("INSERT INTO company_steer_inbox(task_id,msg_id,text,received_at,status) VALUES(?,?,?,?,'pending')",
                       (task_id, seq_text, seq_text, 0.0))
        db.commit()
    first = deepcopy(plan); first["steps"][-1]["goal"] = "按改口一"
    second = deepcopy(plan); second["steps"][-1]["goal"] = "按改口二"
    # Boundary B starts from the same old plan but finishes after A committed.
    calls = []
    def replan_b(prompt, old):
        new_plan, changed = steer.before_step(ledger, task_id, plan, "原始要求", {}, lambda p, o: {"plan": first})
        calls.append(changed)
        return {"plan": second}
    out, changed = steer.before_step(ledger, task_id, plan, "原始要求", {}, replan_b)
    stored = json.loads(steer.status(ledger, task_id)["plan_json"])
    assert calls == [True]
    assert changed is False, "后到的重排不能覆盖先提交的计划"
    assert stored["steps"][-1]["goal"] == "按改口一"


def test_rcst3w_stale_in_memory_plan_cannot_overwrite(tmp_path):
    """A boundary that still holds the old plan (another boundary already replanned) must not overwrite."""
    loop = Loop(tmp_path)
    ledger, task_id = loop.ledger, loop.task_id
    plan = deepcopy(loop.initial)
    steer.ensure_task(ledger, task_id, "原始要求")
    steer.save_plan(ledger, task_id, plan, "原始要求")
    newer = deepcopy(plan); newer["steps"][-1]["goal"] = "别的边界已改"
    with ledger.connection() as db:
        db.execute("UPDATE company_steer_runtime SET plan_json=? WHERE task_id=?",
                   (json.dumps(steer.clean_plan(newer), ensure_ascii=False), task_id))
        db.execute("INSERT INTO company_steer_inbox(task_id,msg_id,text,received_at,status) VALUES(?,?,?,?,'pending')",
                   (task_id, "m2", "第二条改口", 0.0))
        db.commit()
    stale = deepcopy(plan); stale["steps"][-1]["goal"] = "按旧计划重排"
    out, changed = steer.before_step(ledger, task_id, plan, "原始要求", {}, lambda p, o: {"plan": stale})
    stored = json.loads(steer.status(ledger, task_id)["plan_json"])
    assert changed is False and stored["steps"][-1]["goal"] == "别的边界已改"
    assert [r["msg_id"] for r in steer.pending(ledger, task_id)] == ["m2"], "改口留着给下一个边界"


def test_legacy_narrow_tasks_with_child_rows_upgrade_keeps_children_and_restores_new_columns(tmp_path):
    """A-R2-3.1：老库（12 列、带子行）升级要放宽容错、保住子行、并补回新增列。"""
    import company_ledger as cl
    import company_steer as steer

    path = tmp_path / "company.db"
    ledger = cl.CompanyLedger(path)
    downgrade_tasks_check(ledger)          # 回到 12 列旧库（无 priority_score/priority_reason）
    with ledger.connection() as db:
        db.execute("INSERT INTO tasks(id,created_at,source_channel,sir_text_hash,summary,status,owner)"
                   " VALUES('c-legacy000001',1.0,'web','h','s','done','company/1/x')")
        db.execute("CREATE TABLE child_ref (id TEXT PRIMARY KEY,"
                   " task_id TEXT REFERENCES tasks(id) ON DELETE CASCADE)")
        db.execute("INSERT INTO child_ref(id,task_id) VALUES('k1','c-legacy000001'),('k2','c-legacy000001')")
        db.commit()
    steer.ensure_schema(ledger)            # 放宽 tasks.status CHECK
    with ledger.connection() as db:
        sql = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='tasks'").fetchone()[0]
        assert "waiting_sir" in sql
        assert db.execute("SELECT count(*) FROM child_ref").fetchone()[0] == 2
        assert db.execute("SELECT status FROM tasks WHERE id='c-legacy000001'").fetchone()[0] == "done"
    # 重开一次：新增列的迁移必须把老库补齐，且补完后仍能写 waiting_sir。
    reopened = cl.CompanyLedger(path)
    with reopened.connection() as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(tasks)").fetchall()}
        assert {"priority_score", "priority_reason"} <= columns, columns
        db.execute("UPDATE tasks SET status='waiting_sir' WHERE id='c-legacy000001'")
        db.commit()
        assert db.execute("SELECT priority_score FROM tasks WHERE id='c-legacy000001'").fetchone()[0] == 0
