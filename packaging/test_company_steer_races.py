"""Steering concurrency and durability edge cases, without live models."""
from copy import deepcopy
import json
import pytest
import company_steer as cs
from test_company_runner import catalogued_company_models, make_service, TEXT
from test_company_steer_e2e import Loop

@pytest.fixture(autouse=True)
def steering(monkeypatch, catalogued_company_models):
    monkeypatch.setenv("JARVIS_COMPANY_STEER", "on")


def test_input_received_during_replanning_is_not_consumed_with_old_batch(tmp_path):
    loop = Loop(tmp_path)
    loop.steer("one", "先修改第二步")
    def replan(prompt, plan):
        loop.steer("two", "再补来源")
        return {"steps": deepcopy(loop.initial["steps"])}
    cs.before_step(loop.ledger, loop.task_id, loop.initial, TEXT, {}, replan)
    assert [r["msg_id"] for r in cs.pending(loop.ledger, loop.task_id)] == ["two"]
    assert cs.revision(loop.ledger, loop.task_id) == 2


def test_two_inputs_coalesce_and_old_plan_history_reaches_ceo(tmp_path):
    loop = Loop(tmp_path)
    loop.steer("a", "甲")
    loop.steer("b", "乙")
    loop.run()
    assert len(loop.prompts) == 2
    assert loop.prompts[1].index("甲") < loop.prompts[1].index("乙")
    assert "旧计划" in loop.prompts[1] and "历次引导" in loop.prompts[1]
    assert cs.status(loop.ledger, loop.task_id)["replan_count"] == 1
    assert cs.revision(loop.ledger, loop.task_id) == 2


def test_persisted_request_survives_restart_without_request_map(tmp_path):
    loop = Loop(tmp_path)
    loop.steer("restart", "第二步改生效日期")
    service, ledger, delivered = make_service(tmp_path, plan=deepcopy(loop.replacement),
                                            runner=loop.execute, redteam=loop.review, accept=loop.accept)
    assert service.requests == {}
    service.process(loop.task_id)
    assert ledger.get_task(loop.task_id)["status"] == "done"
    assert not cs.pending(ledger, loop.task_id)


def test_delivery_queues_then_creates_linked_followup(tmp_path):
    loop = Loop(tmp_path)
    receipts = []
    def deliver(task_id, channel, text):
        loop.delivered.append((task_id, channel, text))
        if "验收结论：Sir，验收完成" in text:
            receipts.append(loop.service.steer(task_id, "发送之后补来源", "during-send"))
    loop.service._deliver = deliver
    loop.run()
    assert receipts[0]["status"] == "queued"
    tasks = loop.ledger.list_tasks()
    assert len(tasks) == 2
    child = next(t for t in tasks if t["id"] != loop.task_id)
    assert cs.status(loop.ledger, child["id"])["parent_task_id"] == loop.task_id
    assert not cs.pending(loop.ledger, loop.task_id)


def test_reordering_completed_effect_does_not_assign_new_effect_key(tmp_path):
    loop = Loop(tmp_path)
    old = deepcopy(loop.initial)
    old["steps"][0].update(side_effect=True, goal="发送一次邮件")
    new = deepcopy(old)
    new["steps"] = [new["steps"][1], new["steps"][0], new["steps"][2]]
    candidate, conflict, required, blocked = cs._system_plan(old, new,
        {0: {"output": "已发", "side_effect": True, "idempotency_key": loop.task_id + ":s0"}})
    assert 1 in blocked
    assert candidate["_steer_reuse_map"]["1"] == 0


def test_failed_replan_during_review_discards_old_review(tmp_path):
    loop = Loop(tmp_path)
    loop.replan_error = RuntimeError("model unavailable")
    loop.on_review = lambda *a: loop.steer() if len(loop.reviews) == 1 else None
    detail = loop.run()
    assert detail["task"]["status"] == "done"
    assert len(loop.reviews) == 2
    assert not any(r["reviewer_model"] == "review-1" for r in detail["reviews"])


def test_end_to_end_example_emits_original_ledger_and_replies(tmp_path):
    loop = Loop(tmp_path)
    loop.after_first_step()
    detail = loop.run()
    loop.assert_done(detail)
    example = {"executions": loop.executions, "ack": loop.receipts[0]["text"],
               "replan_reply": loop.delivered[0][2], "task_id": loop.task_id,
               "inbox": loop.inbox(), "decisions": detail["decisions"],
               "result": detail["task"]["result_summary"]}
    print("COMPANY_STEER_E2E=" + json.dumps(example, ensure_ascii=False))
