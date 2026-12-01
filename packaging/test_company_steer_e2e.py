"""Acceptance tests through the real company process/step loop and SQLite ledger.

Only model-facing planner, executor, redteam and acceptance callbacks are fake.
No steering boundaries, checkpoint selection or revision fences are mocked.
"""
from __future__ import annotations

from copy import deepcopy
import json

import pytest

import company_steer
from test_company_runner import (
    TEXT, admit, catalogued_company_models, make_service, plan_two_steps,
)


@pytest.fixture(autouse=True)
def steering_enabled(monkeypatch, catalogued_company_models):
    monkeypatch.setenv("JARVIS_COMPANY_STEER", "on")


def three_steps():
    plan = plan_two_steps()
    plan["steps"].append({**deepcopy(plan["steps"][1]),
                          "goal": "汇总成最终对照表", "parallel_group": 2})
    return plan


class Loop:
    """Record actual executor/reviewer inputs without bypassing the runner."""

    def __init__(self, tmp_path, plan=None):
        self.initial = deepcopy(plan if plan is not None else three_steps())
        self.replacement = deepcopy(self.initial)
        self.replacement["steps"][1]["goal"] = "按新口径核对生效日期"
        self.executions = []
        self.reviews = []
        self.acceptances = []
        self.prompts = []
        self.receipts = []
        self.on_step = self.on_review = self.on_accept = None
        self.replan_error = None
        self.replan_answer = None
        self.service, self.ledger, self.delivered = make_service(
            tmp_path, plan=self.initial, runner=self.execute,
            redteam=self.review, accept=self.accept)
        self.service.planner = self.plan
        self.task_id = admit(self.service)["task_id"]

    def plan(self, prompt):
        self.prompts.append(prompt)
        if not prompt.startswith("Sir 新指令（置顶"):
            return deepcopy(self.initial)
        if self.replan_error:
            raise self.replan_error
        if self.replan_answer:
            return self.replan_answer(prompt)
        return {"plan": deepcopy(self.replacement), "diff": "第二步改为生效日期",
                "completed_steps": [{"index": 0, "decision": "复用", "reason": "未变"}]}

    def execute(self, step, context):
        self.executions.append({"index": context["index"], "goal": step["goal"],
                                "side_effect": context.get("side_effect", False),
                                "idempotency_key": context.get("idempotency_key", "")})
        if self.on_step:
            self.on_step(step, context)
        return {"output": "完成：" + step["goal"], "cost_cny": 0.01}

    def review(self, task, plan, results, round_):
        self.reviews.append({"plan": deepcopy(plan), "results": deepcopy(results)})
        number = len(self.reviews)
        if self.on_review:
            self.on_review(task, plan, results)
        return {"verdict": "pass", "reviewer_model": f"review-{number}", "findings": []}

    def accept(self, request, results):
        self.acceptances.append(deepcopy(results))
        number = len(self.acceptances)
        if self.on_accept:
            self.on_accept(request, results)
        return {"verdict": "pass", "summary": f"Sir，验收完成-{number}。", "issues": [],
                "model": f"accept-{number}", "source": "model"}

    def steer(self, msg_id="correction-1", text="第二步改用生效日期", expected_revision=None):
        receipt = self.service.steer(self.task_id, text, msg_id, expected_revision)
        self.receipts.append(receipt)
        return receipt

    def after_first_step(self):
        def inject(step, context):
            if len(self.executions) == 1:
                self.steer()
        self.on_step = inject

    def run(self):
        self.service.process(self.task_id)
        return self.ledger.task_detail(self.task_id)

    def assert_done(self, detail):
        assert detail["task"]["status"] == "done", detail["task"]["result_summary"]
        assert company_steer.pending(self.ledger, self.task_id) == []
        assert self.receipts and self.receipts[0]["status"] == "queued", self.receipts

    def decisions(self, kind):
        return [row["detail"] for row in self.ledger.task_detail(self.task_id)["decisions"]
                if row["kind"] == kind]

    def inbox(self):
        with self.ledger.connection() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM company_steer_inbox WHERE task_id=? ORDER BY seq", (self.task_id,))]


def test_step_boundary_replans_remaining_three_step_work_without_repeating_step_zero(tmp_path):
    loop = Loop(tmp_path)
    loop.after_first_step()
    detail = loop.run()
    loop.assert_done(detail)
    assert [(row["index"], row["goal"]) for row in loop.executions] == [
        (0, loop.initial["steps"][0]["goal"]),
        (1, loop.replacement["steps"][1]["goal"]),
        (2, loop.replacement["steps"][2]["goal"])]
    assert len(loop.prompts) == 2
    assert "第二步改用生效日期" in loop.prompts[1]
    assert TEXT in loop.prompts[1] and "已完成步骤及产出" in loop.prompts[1]
    assert "完成：" + loop.initial["steps"][0]["goal"] in loop.prompts[1]
    state = company_steer.status(loop.ledger, loop.task_id)
    assert state["revision"] == state["replan_count"] == 1
    assert json.loads(state["plan_json"])["steps"][1]["goal"] == loop.replacement["steps"][1]["goal"]
    assert len(loop.acceptances) == 1
    assert loop.delivered[-1][2] == "完成：汇总成最终对照表\n\n验收结论：Sir，验收完成-1。"


def test_correction_during_redteam_invalidates_old_pass_and_reviews_new_artifacts(tmp_path):
    loop = Loop(tmp_path)
    loop.on_review = lambda *args: loop.steer() if len(loop.reviews) == 1 else None
    detail = loop.run()
    loop.assert_done(detail)
    assert len(loop.reviews) == 2
    assert loop.reviews[0]["plan"]["steps"][1]["goal"] == loop.initial["steps"][1]["goal"]
    assert loop.reviews[1]["plan"]["steps"][1]["goal"] == loop.replacement["steps"][1]["goal"]
    assert len(loop.acceptances) == 1
    assert loop.acceptances[0][1]["output"] == "完成：" + loop.replacement["steps"][1]["goal"]
    assert not any(row["verdict"] == "pass" and row["reviewer_model"] == "review-1"
                   for row in detail["reviews"]), detail["reviews"]
    assert any(row["reviewer_model"] == "review-2" for row in detail["reviews"])
    assert [row["phase"] for row in loop.decisions("steer_phase_stale")] == ["redteam"]
    assert loop.decisions("steer_revision_invalidated")


def test_correction_during_acceptance_discards_old_acceptance_and_accepts_again(tmp_path):
    loop = Loop(tmp_path)
    loop.on_accept = lambda *args: loop.steer() if len(loop.acceptances) == 1 else None
    detail = loop.run()
    loop.assert_done(detail)
    assert len(loop.acceptances) == len(loop.reviews) == 2
    assert loop.acceptances[0][1]["output"] != loop.acceptances[1][1]["output"]
    assert loop.acceptances[1][1]["output"] == "完成：" + loop.replacement["steps"][1]["goal"]
    assert not any(row["reviewer_model"] == "accept-1" for row in detail["reviews"])
    assert any(row["reviewer_model"] == "accept-2" for row in detail["reviews"])
    assert detail["task"]["result_summary"] == "完成：汇总成最终对照表\n\n验收结论：Sir，验收完成-2。"
    assert all(text != "Sir，验收完成-1。" for _, _, text in loop.delivered)
    assert [row["phase"] for row in loop.decisions("steer_phase_stale")] == ["acceptance"]


def test_conflicting_completed_external_effect_is_not_reexecuted_and_sir_gets_note(tmp_path):
    plan = three_steps()
    plan["steps"][0].update(side_effect=True, goal="向名单甲发送通知")
    loop = Loop(tmp_path, plan)
    loop.replacement["steps"][0]["goal"] = "改向名单乙发送通知"
    loop.after_first_step()
    detail = loop.run()
    assert detail["task"]["status"] == "waiting_sir"
    assert not loop.reviews and not loop.acceptances
    effect_calls = [row for row in loop.executions if row["side_effect"]]
    assert len(effect_calls) == 1, loop.executions
    assert effect_calls[0]["goal"] == "向名单甲发送通知"
    assert effect_calls[0]["idempotency_key"] == f"{loop.task_id}:s0"
    assert all(row["goal"] != "改向名单乙发送通知" for row in loop.executions)
    notes = [text for _, _, text in loop.delivered if "副作用" in text]
    assert notes and "Sir" in notes[0] and "向名单甲发送通知" in notes[0]
    assert "不重做" in notes[0] and "冲突" in notes[0]
    assert loop.decisions("steer_replanned")[0]["blocked_side_effect_steps"] == [0]


@pytest.mark.parametrize("processed_before_restart", [False, True], ids=["pending", "processed"])
def test_duplicate_message_is_durable_across_reopened_ledger(tmp_path, processed_before_restart):
    loop = Loop(tmp_path)
    first = loop.steer("stable-message")
    assert first["status"] == "queued"
    if processed_before_restart:
        loop.assert_done(loop.run())
    prior = company_steer.status(loop.ledger, loop.task_id)
    old_rows = loop.inbox()
    service, ledger, delivered = make_service(tmp_path, plan=deepcopy(loop.initial),
        runner=loop.execute, redteam=loop.review, accept=loop.accept)
    assert ledger is not loop.ledger
    loop.service, loop.ledger = service, ledger
    duplicate = service.steer(loop.task_id, "第二步改用生效日期", "stable-message")
    assert duplicate["duplicate"] is True
    assert company_steer.status(ledger, loop.task_id)["revision"] == prior["revision"]
    assert loop.inbox() == old_rows
    assert len(ledger.list_tasks()) == 1
    if not processed_before_restart:
        # Existing process() contract requires its in-memory original request.
        service.requests[loop.task_id] = TEXT
        service.planner = lambda prompt: deepcopy(loop.replacement)
        detail = loop.run()
        assert detail["task"]["status"] == "done", detail["task"]["result_summary"]
        assert company_steer.status(ledger, loop.task_id)["replan_count"] == 1
        assert len(loop.inbox()) == 1 and loop.inbox()[0]["status"] == "processed"
        assert len(delivered) == 2  # steering notice plus the final report


@pytest.mark.parametrize("active_count", [0, 2])
def test_receive_without_task_id_requires_unambiguous_active_task(tmp_path, active_count):
    service, ledger, _ = make_service(tmp_path, plan=three_steps())
    tasks = [admit(service, f"web:ambiguous-{i}")["task_id"] for i in range(active_count)]
    receipt = service.steer("", "第二步改用生效日期", "ambiguous-message")
    assert receipt["status"] == "ambiguous", receipt
    assert "指明" in receipt["text"]
    assert len(ledger.list_tasks()) == active_count
    assert all(company_steer.pending(ledger, task) == [] for task in tasks)


def test_receive_without_task_id_routes_the_only_active_task(tmp_path):
    loop = Loop(tmp_path)
    receipt = loop.service.steer("", "第二步改用生效日期", "single-message")
    loop.receipts.append(receipt)
    assert receipt["task_id"] == loop.task_id and receipt["status"] == "queued"
    loop.assert_done(loop.run())
    assert loop.executions[1]["goal"] == loop.replacement["steps"][1]["goal"]


def test_finished_task_correction_creates_idempotent_linked_followup_and_runs_it(tmp_path):
    loop = Loop(tmp_path)
    original = loop.run()
    assert original["task"]["status"] == "done", original
    original_summary = original["task"]["result_summary"]
    first = loop.steer("late-message", "请补上来源链接")
    second = loop.steer("late-message", "请补上来源链接")
    assert first["task_id"] != loop.task_id
    assert first["parent_task_id"] == loop.task_id
    assert second["task_id"] == first["task_id"]
    assert len(loop.ledger.list_tasks()) == 2
    state = company_steer.status(loop.ledger, first["task_id"])
    assert state["parent_task_id"] == loop.task_id
    assert loop.task_id in state["original_request"] and "请补上来源链接" in state["original_request"]
    loop.service.process(first["task_id"])
    child = loop.ledger.task_detail(first["task_id"])
    assert child["task"]["status"] == "done", child["task"]["result_summary"]
    assert loop.ledger.get_task(loop.task_id)["result_summary"] == original_summary
    assert len(loop.ledger.task_detail(loop.task_id)["steps"]) == 3


@pytest.mark.parametrize("failure", ["exception", "invalid-plan"])
def test_failed_replan_keeps_original_plan_and_delivers_notice_then_final(tmp_path, failure):
    loop = Loop(tmp_path)
    if failure == "exception":
        loop.replan_error = RuntimeError("fake planner unavailable")
    else:
        loop.replan_answer = lambda prompt: {"plan": {"steps": []}, "diff": "invalid"}
    loop.after_first_step()
    detail = loop.run()
    loop.assert_done(detail)
    assert [row["goal"] for row in loop.executions] == [row["goal"] for row in loop.initial["steps"]]
    assert len(loop.prompts) == 2
    assert loop.inbox()[0]["status"] == "failed"
    assert loop.decisions("steer_replan_failed")
    assert not loop.decisions("steer_replanned")
    assert loop.delivered[0][2] == company_steer.FAILED_NOTE
    assert loop.delivered[-1][2] == "完成：汇总成最终对照表\n\n验收结论：Sir，验收完成-1。"
    assert len(loop.delivered) == 2


def test_ten_replans_stop_at_waiting_sir_without_eleventh_planner_call(tmp_path):
    loop = Loop(tmp_path)
    serial = {"value": 0}

    def replan(prompt):
        serial["value"] += 1
        plan = deepcopy(loop.initial)
        plan["steps"][1]["goal"] = f"修订口径-{serial['value']}"
        return {"plan": plan, "diff": "按新指令修改第二步"}

    def steer_each_attempt(step, context):
        loop.steer(f"storm-{len(loop.executions)}", f"继续修改-{len(loop.executions)}")

    loop.replan_answer = replan
    loop.on_step = steer_each_attempt
    detail = loop.run()
    state = company_steer.status(loop.ledger, loop.task_id)
    assert state["status"] == "waiting_sir", state
    assert state["replan_count"] == 10
    assert serial["value"] == 10 and len(loop.prompts) == 11
    assert detail["task"]["status"] != "done"
    assert "waiting_sir" in detail["task"]["result_summary"]
    assert len(company_steer.pending(loop.ledger, loop.task_id)) == 1
    assert loop.executions
    assert all(row["index"] != 2 for row in loop.executions)
    assert loop.reviews == loop.acceptances == []
    assert all("验收完成" not in text for _, _, text in loop.delivered)


def test_stale_expected_revision_does_not_replace_accepted_correction(tmp_path):
    loop = Loop(tmp_path)
    first = loop.steer("revision-first", expected_revision=0)
    stale = loop.steer("revision-stale", "这条版本已过期", expected_revision=0)
    assert first["status"] == "queued" and first["revision"] == 1
    assert stale["status"] == "revision_mismatch" and stale["revision"] == 1
    assert [row["msg_id"] for row in loop.inbox()] == ["revision-first"]
    loop.assert_done(loop.run())
    assert "这条版本已过期" not in loop.prompts[1]


def test_off_mode_runs_original_plan_without_steering_tables_or_notices(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_COMPANY_STEER", "off")
    loop = Loop(tmp_path)
    loop.after_first_step()
    detail = loop.run()
    assert detail["task"]["status"] == "done", detail["task"]["result_summary"]
    assert loop.receipts == [None]
    assert len(loop.prompts) == 1
    assert [row["goal"] for row in loop.executions] == [row["goal"] for row in loop.initial["steps"]]
    assert len(loop.reviews) == len(loop.acceptances) == 1
    assert loop.delivered == [(loop.task_id, "web", "完成：汇总成最终对照表\n\n验收结论：Sir，验收完成-1。")]
    with loop.ledger.connection() as db:
        tables = [row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'company_steer_%'")]
    assert tables == []
    assert not loop.decisions("steer_replanned")
