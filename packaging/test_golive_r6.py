"""Regression tests for the go-live shadow round 2 findings on c5d31b1f (review wiring).

1 round review brief carries Sir's original request   2 host-generated artifact manifest as evidence
3 redo/next step gets prior review findings            4 round-level medium-only pass (Sir ruling extended)
5 CEO prompt: simple pure-text task = 1 step           6 current date/time in worker and review briefs
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import types

import pytest

import ceo
import company_ledger as cl
import company_runner as cr
import redteam_gate as rg
import task_workers as tw

SIR = "把这段话改写得更简洁：我们想要在此通知大家，由于近期天气状况不佳，原定于本周五举行的户外团队建设活动将会被延期。"


# ------------------------------------------------------------------ 1 + 6: round brief
class _CapGate:
    mode = "on"
    environ = None

    def __init__(self):
        self.seen = {}

    def review(self, brief, artifact, **kw):
        self.seen = {"brief": brief, "artifact": artifact, **kw}
        return {"verdict": "pass", "severity": "none", "findings": [], "review_id": "r", "reviewer_model": "m"}


def _round(request, plan=None, **kw):
    gate = _CapGate()
    rg.company_round_review(plan or {"steps": []}, [{"output": "x"}], 1, gate=gate, request=request, **kw)
    return gate.seen


def test_round_brief_contains_sir_original_request_not_placeholder():
    seen = _round(SIR)
    assert SIR in seen["brief"]
    assert "(计划里没有写明目标)" not in seen["brief"]


def test_round_brief_without_request_keeps_old_placeholder():
    assert "(计划里没有写明目标)" in _round(None)["brief"]


def test_round_brief_has_current_time_cst():
    assert re.search(r"当前日期时间：\d{4}-\d\d-\d\d \d\d:\d\d CST \(UTC\+08:00\)，星期[一二三四五六日]", _round(SIR)["brief"])


def test_round_brief_long_request_up_to_cap_is_given_in_full():
    text = "长" * rg.ROUND_REQUEST_MAX_CHARS
    seen = _round(text)
    assert text in seen["brief"] and len(seen["brief"]) <= rg.MAX_TASK_BRIEF_CHARS


def test_runner_passes_sir_request_to_gate_kwargs_only_when_accepted():
    def with_req(plan, results, round_, *, request=None): ...
    def without(plan, results, round_): ...
    assert cr._redteam_gate_kwargs(with_req, {}, request=SIR) == {"request": SIR}
    assert cr._redteam_gate_kwargs(without, {}, request=SIR) == {}


def test_call_redteam_passes_request_to_new_callbacks_and_keeps_old_signatures():
    got = {}

    def new(task, plan, results, round_, *, request=None):
        got["r"] = request
        return {}

    def old(plan, results, round_):
        got["old"] = True
        return {}

    cr.call_redteam(new, {}, {}, [], 1, request=SIR)
    cr.call_redteam(old, {}, {}, [], 1, request=SIR)
    assert got == {"r": SIR, "old": True}


def test_step_brief_has_sir_text_and_time_and_no_receipt_copy_rule():
    brief = cr.build_step_brief({"role": "执行部", "goal": "g"}, {"index": 0, "request": SIR})
    assert SIR in brief and "当前日期时间（Asia/Shanghai，主机注入）：" in brief and "CST" in brief
    assert "不要在产出里抄写工具回执" in brief and "主机" in brief


def test_pure_text_step_brief_says_answer_inline():
    pure = cr.build_step_brief({"role": "执行部", "goal": "g", "pure_text": True}, {"index": 0, "request": SIR})
    other = cr.build_step_brief({"role": "执行部", "goal": "g"}, {"index": 0, "request": SIR})
    assert "直接在回答里给出结果，不必写文件" in pure and "直接在回答里给出结果" not in other


# ------------------------------------------------------------------ 3: prior review findings reach the next step
def test_next_step_brief_carries_prior_review_findings_bounded():
    finding = {"issue": "时间推断无依据", "evidence": "不足一个工作日", "fix": "删除"}
    ctx = {"index": 1, "request": SIR,
           "prior_results": [{"role": "执行部", "output": "稿", "review_findings": [finding]}]}
    brief = cr.build_step_brief({"role": "执行部", "goal": "g"}, ctx)
    assert "时间推断无依据" in brief and "不足一个工作日" in brief
    ctx["prior_results"][0]["review_findings"] = [{"issue": "长" * 5000}]
    out = cr.build_step_brief({"role": "执行部", "goal": "g"}, ctx)
    assert len(out) < 4000 + 2500


def test_redo_brief_carries_redteam_findings_original_text_bounded():
    findings = [{"issue": "来源不可核验", "evidence": "来源：常识", "fix": "补来源"}]
    brief = cr.build_step_brief({"role": "执行部", "goal": "g"}, {"index": 0, "request": SIR, "findings": findings})
    assert "来源不可核验" in brief and "<<<REDTEAM-FINDINGS>>>" in brief
    big = cr.build_step_brief({"role": "执行部", "goal": "g"},
                              {"index": 0, "request": SIR, "findings": [{"issue": "x" * 9000}]})
    assert big.count("x") <= cr.FINDINGS_MAX_CHARS


def test_advisory_pass_keeps_finding_text_for_next_step():
    rep = {"mode": "on", "verdict": "fail", "severity": "medium", "review_id": "r", "reviewer_model": "m",
           "receipt_verified": True, "reason": "x",
           "findings": [{"issue": "来源不可核验", "evidence": "来源：常识", "fix": "补来源"}]}
    out = tw.review_findings_text(rep)
    assert out == [{"issue": "来源不可核验", "evidence": "来源：常识", "fix": "补来源"}]
    assert tw.review_findings_text({**rep, "severity": "high"}) == []


# ------------------------------------------------------------------ 4: round-level medium pass
def _round_report(plan, results, **over):
    base = {
        "verdict": "fail", "severity": "medium", "reviewed": True, "mode": "on", "blocked": True,
        "review_id": "rtg-1", "reviewer_model": "gpt-6.1-sol", "effort": "medium", "round": 1,
        "receipt_verified": True, "reason": "x",
        "findings": [{"issue": "来源不可核验", "evidence": "来源：常识", "fix": "补来源"}],
        "artifact_sha256": cr.round_artifact_digest(plan, results),
    }
    base["findings_sha256"] = cr.findings_digest(base["findings"])
    base.update(over)
    if "findings" in over:
        base["findings_sha256"] = cr.findings_digest(base["findings"])
    return base


def _run_round_advisory(monkeypatch, **over):
    plan = {"steps": [{"role": "执行部", "goal": "g", "model_id": "deepseek-v4.1-flash",
                       "provider": "dashscope", "effort": "low", "needs_redteam": True}],
            "redteam": {"model_id": "gpt-6.1-sol", "effort": "high", "provider": "77api"}}
    results = [{"index": 0, "output": "稿", "model_id": "deepseek-v4.1-flash", "model_verified": True}]
    rep = _round_report(plan, results, **over)
    monkeypatch.setattr(cr, "reviewer_binding_violation", lambda *a, **k: "")
    return cr._round_advisory_pass(dict(rep), {}, plan, results, 1, plan["redteam"], None, ["deepseek-v4.1-flash"])


def test_round_medium_only_fail_passes_with_notes(monkeypatch):
    out = _run_round_advisory(monkeypatch)
    assert out["verdict"] == "pass" and out["round_raw_verdict"] == "fail"
    assert out["review_notes"] == ["来源不可核验"] and out["blocked"] is False


def test_round_low_only_fail_passes(monkeypatch):
    assert _run_round_advisory(monkeypatch, severity="low")["verdict"] == "pass"


@pytest.mark.parametrize("over", [
    {"severity": "high"}, {"severity": "critical"}, {"findings": []},
    {"reason": "judgement_content_invalid:x"}, {"receipt_verified": False},
    {"findings": [{"issue": "a", "evidence": "e", "fix": "f", "evidence_invalid": True}]},
    {"findings": [{"issue": "a", "evidence": "e", "fix": "f", "severity": "high"}]},
    {"injection_signals": ["x"]}, {"artifact_truncated": True}, {"brief_truncated": True},
    {"verdict": "error", "severity": "critical"}, {"mode": "shadow"},
    {"artifact_sha256": "0" * 64}, {"reviewed": False},
])
def test_round_non_advisory_still_blocks(monkeypatch, over):
    assert _run_round_advisory(monkeypatch, **over)["verdict"] != "pass"


def test_round_pass_requires_reviewer_binding(monkeypatch):
    plan = {"steps": []}
    results = [{"output": "x"}]
    rep = _round_report(plan, results)
    monkeypatch.setattr(cr, "reviewer_binding_violation", lambda *a, **k: "gate_reviewer_not_independent")
    assert cr._round_advisory_pass(dict(rep), {}, plan, results, 1, {}, None, []) ["verdict"] == "fail"


def test_final_text_gets_round_hint():
    out = cr.append_review_hint("结果", [{"output": "x"}], ["轮级提示"])
    assert out.endswith("审查提示：轮级提示")


# ------------------------------------------------------------------ 2: host manifest
def _job(tmp_path, with_db=True, calls=2):
    job = tmp_path / "tasks" / "t-0123456789ab" / "att1"
    (job / "hermes-home").mkdir(parents=True)
    (job / "out.txt").write_text("改写稿：通知大家，因天气不佳，周五活动延期。", encoding="utf-8")
    (job / "big.txt").write_text("B" * 5000, encoding="utf-8")
    if with_db:
        db = sqlite3.connect(job / "hermes-home" / "state.db")
        db.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, role TEXT, content TEXT,"
                   " tool_call_id TEXT, tool_calls TEXT, tool_name TEXT)")
        for i in range(calls):
            db.execute("INSERT INTO messages(role,tool_calls) VALUES('assistant',?)", (json.dumps(
                [{"id": f"c{i}", "function": {"name": "write_file", "arguments": json.dumps({"path": "out.txt"})}}]),))
            db.execute("INSERT INTO messages(role,tool_call_id,tool_name,content) VALUES('tool',?,?,?)",
                       (f"c{i}", "write_file", json.dumps({"bytes_written": 55, "verified": True})))
        db.commit()
        db.close()
    return job


def _entries(job):
    files = tw.collect_files(job)
    # same safe reader as the review path
    task = types.SimpleNamespace(task_id="t-0123456789ab")
    entries, problems = tw._review_file_evidence(job.parent.parent.parent, task,
                                                 [{**f, "name": "att1/" + f["name"]} for f in files])
    return entries, problems


def test_host_manifest_lists_paths_bytes_sha_and_small_bodies(tmp_path):
    job = _job(tmp_path)
    entries, problems = _entries(job)
    text = tw.host_manifest(job, entries, problems)
    sha = hashlib.sha256((job / "out.txt").read_bytes()).hexdigest()[:16]
    assert text.startswith(tw.HOST_MANIFEST_HEADER)
    assert "out.txt" in text and f"{len((job / 'out.txt').read_bytes())} 字节" in text and sha in text
    assert "正文：改写稿" in text
    assert "big.txt" in text and "正文：BBB" not in text          # big file: no body excerpt
    assert "共 2 次工具调用" in text and "工具 write_file" in text and "bytes_written" in text


def test_host_manifest_without_session_db_says_so(tmp_path):
    job = _job(tmp_path, with_db=False)
    text = tw.host_manifest(job, *_entries(job))
    assert "引擎会话库不存在" in text


def test_host_manifest_refuses_symlinked_session_db(tmp_path):
    job = _job(tmp_path, with_db=False)
    outside = tmp_path / "outside.db"
    outside.write_bytes(b"x")
    os.symlink(outside, job / "hermes-home" / "state.db")
    assert "读取受限" in tw.host_manifest(job, *_entries(job))


def test_host_manifest_is_bounded_below_evidence_cap(tmp_path):
    job = _job(tmp_path, calls=200)
    for i in range(60):
        (job / f"f{i}.txt").write_text("x" * 50, encoding="utf-8")
    text = tw.host_manifest(job, *_entries(job))
    assert len(text) <= tw.MANIFEST_MAX_CHARS < rg.MAX_EVIDENCE_CHARS
    assert "共 200 次工具调用" in text and "只列前" in text


def test_host_manifest_marks_unreadable_files(tmp_path):
    job = _job(tmp_path)
    entries, problems = _entries(job)
    entries[0]["skipped"] = "unreadable"
    assert "未读取：unreadable" in tw.host_manifest(job, entries, ["out.txt"])


def test_review_prompt_trusts_host_manifest_and_new_rules():
    assert "主机核验产物清单" in rg.SYSTEM_PROMPT and "不是工人自述" in rg.SYSTEM_PROMPT
    assert "当前日期时间以 task_brief" in rg.SYSTEM_PROMPT
    # still adversarial / unverifiable-claims-fail rule untouched
    assert "无法验证的声明，一律判 fail" in rg.SYSTEM_PROMPT


def test_manifest_travels_as_evidence_not_artifact():
    gate = _CapGate()
    rg.company_round_review({"steps": []}, [{"output": "x"}], 1, gate=gate, request=SIR,
                            host_manifests={0: tw.HOST_MANIFEST_HEADER + "\n- a.txt | 3 字节"})
    assert "a.txt" in gate.seen["evidence"] and "第 1 步" in gate.seen["evidence"]
    assert "host_manifest" not in json.dumps(gate.seen["artifact"], ensure_ascii=False)


def test_manifest_total_over_cap_is_trimmed_not_truncation_flagged():
    gate = _CapGate()
    big = {i: tw.HOST_MANIFEST_HEADER + "\n" + ("行" * 5200) for i in range(4)}
    rg.company_round_review({"steps": []}, [{"output": "x"}], 1, gate=gate, host_manifests=big)
    assert len(gate.seen["evidence"]) <= rg.MAX_EVIDENCE_CHARS


def test_default_redteam_moves_host_manifest_out_of_digested_results(monkeypatch):
    seen = {}

    def entry(plan, results, round_, *, host_manifests=None, request=None, **kw):
        seen.update(results=results, hm=host_manifests, request=request)
        return {"verdict": "error"}

    mod = types.ModuleType("redteam_gate")
    mod.company_round_review = entry
    mod.RedteamGate = type("RedteamGate", (), {})
    monkeypatch.setitem(__import__("sys").modules, "redteam_gate", mod)
    plan = {"steps": [], "redteam": {"model_id": "gpt-6.1-sol", "effort": "high"}}
    cr.default_redteam({"id": "c"}, plan, [{"index": 0, "output": "x", "host_manifest": "M", "model_id": "m",
                                            "model_verified": True}], 1, request=SIR)
    assert seen["hm"] == {0: "M"} and "host_manifest" not in seen["results"][0] and seen["request"] == SIR


# ------------------------------------------------------------------ 5: CEO prompt
def test_ceo_prompt_tells_simple_pure_text_tasks_to_use_one_step():
    msgs = ceo.build_messages("改写一句话", policy=cl.default_policy())
    system = msgs[0]["content"]
    assert "纯文本、单一产出的简单任务" in system and "只用 1 步" in system and "pure_text=true" in system


def test_validate_plan_hard_limits_unchanged():
    assert ceo.MAX_STEPS == 12


# ------------------------------------------------------------------ end to end (real gate, scripted reviewer)
from test_ceo_integ_contracts import (TEXT as E2E_TEXT, ScriptedReviewer, available_planning_models,  # noqa: E402,F401
                                      plan_two_steps, redteam_on, run_company_task)


class _CapReviewer(ScriptedReviewer):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.messages = []

    def __call__(self, *, model, provider, messages, effort=rg.DEFAULT_EFFORT):
        self.messages.append(messages)
        return super().__call__(model=model, provider=provider, messages=messages, effort=effort)


def _medium_fail_reviewer(severity="medium", findings=None):
    r = _CapReviewer(verdict="fail", findings=findings if findings is not None else [
        {"issue": "来源不可核验", "evidence": "找到三份公告原文", "fix": "补来源"}])
    orig = r.__call__

    def call(**kw):
        raw = json.loads(orig(**kw))
        raw["severity"] = severity
        return json.dumps(raw, ensure_ascii=False)

    wrapper = _CapReviewer.__new__(_CapReviewer)
    wrapper.__dict__ = r.__dict__
    wrapper.__class__ = type("W", (_CapReviewer,), {"__call__": lambda self, **kw: call(**kw)})
    return wrapper


def test_e2e_round_review_sees_sir_request_and_medium_fail_passes_with_hint(redteam_on, monkeypatch):
    reviewer = _medium_fail_reviewer()
    monkeypatch.setattr(rg, "_default_reviewer", lambda policy, *args, **kwargs: reviewer)
    _, detail = run_company_task(redteam_on, plan_two_steps())
    import pathlib as _pl, json as _json
    _pl.Path("/tmp/jarvis-tests/r6b.txt").write_text(_json.dumps(
        {"reviews": detail.get("reviews"), "task": detail["task"].get("result_summary")},
        ensure_ascii=False, default=str)[:3000], encoding="utf-8")
    assert detail["task"]["status"] == "done", detail["task"]["result_summary"]
    assert detail["task"]["result_summary"].endswith("审查提示：来源不可核验")
    prompt = "\n".join(m["content"] for m in reviewer.messages[0])
    assert E2E_TEXT in prompt and "(计划里没有写明目标)" not in prompt
    assert any(d["kind"] == "round_review_advisory_passed" for d in detail["decisions"])
    assert [r["verdict"] for r in detail["reviews"]][0] == "pass"
    raw = next(row for row in detail["reviews"][0]["findings"] if "raw_verdict" in row)
    assert raw["raw_verdict"] == "fail" and raw["advisory_pass"] is True


@pytest.mark.parametrize("severity", ["high", "critical"])
def test_e2e_round_high_still_blocks(redteam_on, monkeypatch, severity):
    reviewer = _medium_fail_reviewer(severity=severity)
    monkeypatch.setattr(rg, "_default_reviewer", lambda policy, *args, **kwargs: reviewer)
    _, detail = run_company_task(redteam_on, plan_two_steps())
    assert detail["task"]["status"] == "failed"
    assert "审查提示" not in (detail["task"]["result_summary"] or "")


def test_e2e_round_ungrounded_evidence_still_blocks(redteam_on, monkeypatch):
    reviewer = _medium_fail_reviewer(findings=[{"issue": "x", "evidence": "原文里根本没有这句话abc", "fix": "f"}])
    monkeypatch.setattr(rg, "_default_reviewer", lambda policy, *args, **kwargs: reviewer)
    _, detail = run_company_task(redteam_on, plan_two_steps())
    assert detail["task"]["status"] == "failed"


def test_e2e_round_fail_without_findings_still_blocks(redteam_on, monkeypatch):
    reviewer = _medium_fail_reviewer(findings=[])
    monkeypatch.setattr(rg, "_default_reviewer", lambda policy, *args, **kwargs: reviewer)
    _, detail = run_company_task(redteam_on, plan_two_steps())
    assert detail["task"]["status"] == "failed"


def test_e2e_round_manifest_reaches_reviewer_as_evidence(redteam_on, monkeypatch):
    reviewer = _CapReviewer()
    monkeypatch.setattr(rg, "_default_reviewer", lambda policy, *args, **kwargs: reviewer)
    manifest = tw.HOST_MANIFEST_HEADER + "\n产物文件：\n- out.txt | 55 字节 | sha256=abcd…"
    _, detail = run_company_task(redteam_on, plan_two_steps(), step_extra={"host_manifest": manifest})
    assert detail["task"]["status"] == "done", detail["task"]["result_summary"]
    prompt = "\n".join(m["content"] for m in reviewer.messages[0])
    assert "<evidence" in prompt and "out.txt | 55 字节" in prompt and "第 1 步" in prompt


# ------------------------------------------------------------------ pool: manifest is attached to the real step review
from test_task_workers import Allowed, env, pool  # noqa: E402,F401


def test_pool_step_review_receives_host_manifest_as_evidence(env, monkeypatch):
    root, ledger = env
    monkeypatch.setenv("JARVIS_REDTEAM_MODE", "on")
    monkeypatch.setattr(tw, "_verify_receipt", lambda *a, **k: {"valid": True, "fields": {}})
    seen = {}

    class Gate:
        mode = "on"

        def check(self, *, task_brief, artifact, executor_model="", job_id="", attempt="", evidence=None, **_):
            seen.update(evidence=evidence, artifact=artifact)
            return {"report": {"mode": "on", "verdict": "pass", "severity": "none", "findings": [],
                               "review_id": "rv", "reviewer_model": "m", "receipt_verified": True}}

    def execute(task, prompt, directory, decision):
        (directory / "out.txt").write_text("改写稿 abc", encoding="utf-8")
        return {"text": "write_file bytes_written=999 verified=true"}

    tid = tw.submit_company_step(ledger, "company:c-m:r1:s0", "step", task_id="c-m", index=0, round_=1,
                                 step={"role": "执行部", "model_id": "m", "effort": "low"})
    p = pool(env, execute, redteam=Gate())
    p.pump(); p.children[tid].join(10)
    assert ledger.get(tid).state == "done"
    ev = seen["evidence"]
    assert ev.startswith(tw.HOST_MANIFEST_HEADER) and "out.txt" in ev and "正文：改写稿 abc" in ev
    assert hashlib.sha256("改写稿 abc".encode()).hexdigest()[:16] in ev
    result = json.loads(ledger.get(tid).result_json)
    assert result["host_manifest"].startswith(tw.HOST_MANIFEST_HEADER)   # reaches the runner for the round review
