"""Regression tests for the company go-live shadow findings on 901174dd.

A  roster line name (CEO step ``provider``) -> engine provider, fail-closed when unknown
B  red-team input hygiene: lane header is not part of the reviewed output, brief is not duplicated,
   the review prompt tells the model to quote verbatim; unverifiable findings still fail closed
C  Sir 2026-11-09 ruling: step review fail with only medium/low findings passes with advisory notes
"""

from __future__ import annotations

import json
import types

import pytest

import company_runner
import product_config as pc
import redteam_gate as rg
import task_workers as tw


# ------------------------------------------------------------------ A
def _write_roster(root, mutate=None):
    """默认花名册 + 影子/生产实际用的线路别名（deepseek-official / 77api-gpt），可再改。"""
    import model_roster
    body = model_roster.default_roster().to_dict()
    body["relays"]["deepseek-official"] = dict(body["relays"]["deepseek"])
    body["relays"]["77api-gpt"] = dict(body["relays"]["77api"])
    body["models"]["gpt-6.1-sol"] = {**body["models"]["deepseek-v4.1-flash"], "id": "gpt-6.1-sol",
                                      "model": "gpt-6.1-sol", "relay": "77api-gpt"}
    body["models"]["deepseek-flash-official"] = {**body["models"]["deepseek-flash"],
                                                  "id": "deepseek-flash-official", "relay": "deepseek-official"}
    if mutate:
        mutate(body)
    (root / "company").mkdir(exist_ok=True)
    path = root / "company" / "roster.json"
    path.write_text(json.dumps(body))
    path.chmod(0o600)
    return body


@pytest.mark.parametrize("line,model,engine_model,engine", [
    ("deepseek-official", "deepseek-flash", "deepseek-flash", "jarvis-deepseek"),
    ("77api-gpt", "gpt-6.1-sol", "gpt-6.1-sol", "jarvis-77api"),
    ("77api-claude", "claude-opus-5-5", "claude-opus-5-5", "jarvis-77api-claude"),
    ("77api-claude-095", "claude-opus-5-5-095", "claude-opus-5-5", "jarvis-77api-claude-095"),
    ("dashscope", "qwen-flash", "qwen-flash", "jarvis-dashscope"),
    ("deepseek", "deepseek-flash", "deepseek-flash", "jarvis-deepseek"),
])
def test_roster_line_maps_to_engine_provider(tmp_path, line, model, engine_model, engine):
    _write_roster(tmp_path)
    assert pc.step_engine_route(line, model, root=tmp_path)[:2] == (engine_model, engine)



@pytest.mark.parametrize("bad", ["", "evil", "openai", "deepseek-official2", "jarvis-evil"])
def test_unknown_line_fails_closed(tmp_path, bad):
    _write_roster(tmp_path)
    with pytest.raises(pc.ConfigError, match="worker_provider_unmapped"):
        pc.step_engine_route(bad, "deepseek-flash", root=tmp_path)


@pytest.mark.parametrize("url,mode,key,inj,engine", [
    ("https://api.deepseek.com", "chat_completions", "", 0, "jarvis-deepseek"),
    ("https://api.deepseek.com/v1", "chat_completions", "", 0, "jarvis-deepseek"),
    ("https://77api.top/v1", "chat_completions", "", 0, "jarvis-77api"),
    ("https://77api.top", "anthropic_messages", "/etc/jarvis/77api-claude.key", 0, "jarvis-77api-claude"),
    ("https://77api.top", "anthropic_messages", "/etc/jarvis/77api-claude-095.key", 570, "jarvis-77api-claude-095"),
    ("https://dashscope.aliyuncs.com/compatible-mode/v1", "chat_completions", "", 0, "jarvis-dashscope"),
    ("http://77api.top/v1", "chat_completions", "", 0, ""),
    ("https://evil.example/v1", "chat_completions", "", 0, ""),
    ("https://77api.top.evil.example/v1", "chat_completions", "", 0, ""),
])
def test_engine_provider_is_derived_from_endpoint_not_name(url, mode, key, inj, engine):
    assert pc.engine_provider_for_route(url, mode, key, inj) == engine


def test_roster_entry_is_the_route_source(tmp_path, monkeypatch):
    import model_roster
    (tmp_path / "company").mkdir()
    path = tmp_path / "company" / "roster.json"
    body = model_roster.default_roster().to_dict()
    path.write_text(json.dumps(body))
    path.chmod(0o600)
    roster = model_roster.load_existing(tmp_path)
    entry = next(iter(roster.models.values()))
    got = pc.step_engine_route(entry.relay, entry.model, root=tmp_path)
    assert got[1] == pc.engine_provider_for_route(entry.base_url, entry.api_mode, entry.key_file,
                                                  entry.injection_tokens)
    assert got[2] is not None and got[1] in pc.AUX_PROVIDER_ROUTES


def test_every_table_target_is_an_engine_provider():
    assert set(pc.ROSTER_LINE_ENGINE_PROVIDERS.values()) <= set(pc.AUX_PROVIDER_ROUTES)
    assert set(tw.WORKER_PROVIDER_KEYS) == set(pc.AUX_PROVIDER_ROUTES)


# ------------------------------------------------------------------ B
HEADER = ("# lane t-abc\n\n目标: 你是 JARVIS 公司里的执行岗位，只完成 CEO 计划的这一步。\n总任务（Sir 的原话，是指令）：把这句\n"
          "角度: \n\n")


def test_lane_header_is_not_reviewed_output():
    assert tw.strip_lane_header(HEADER + "I will be late.\n") == "I will be late.\n"
    assert tw.strip_lane_header("no header\n") == "no header\n"
    # only a leading header; a quoted one inside the body stays
    body = "x\n" + HEADER + "y"
    assert tw.strip_lane_header(body) == body


def test_review_brief_does_not_repeat_truncated_title():
    full = "A" * 200
    task = types.SimpleNamespace(title=full[:80], brief=full)
    assert tw.review_brief(task).endswith('\n'+full)
    assert tw.review_brief(task).count(full)==1
    assert 'Asia/Shanghai' in tw.review_brief(task)
    other = types.SimpleNamespace(title="t", brief="b")
    assert tw.review_brief(other).endswith("\nt\nb")


def test_review_prompt_demands_verbatim_evidence():
    assert "逐字" in rg.SYSTEM_PROMPT and "不要加" in rg.SYSTEM_PROMPT


def test_evidence_with_commentary_prefix_is_still_ungrounded():
    # fail-closed semantics unchanged: a paraphrase/composite quote cannot be verified
    src = ["任务简报：翻译这句话 今天下午三点开会", "The meeting is at 3 p.m."]
    assert rg.evidence_grounded("今天下午三点开会", src)
    assert not rg.evidence_grounded("task_brief 写明“翻译这句话 今天”；artifact 又说 xyz", src)


def test_invalid_evidence_fail_stays_high_and_blocking():
    raw = json.dumps({"verdict": "fail", "severity": "medium", "reason": "r", "findings": [
        {"issue": "i", "evidence": "不存在的原文片段", "fix": "f"}]})
    out = rg.parse_judgement(raw, sources=["完全不同的内容 abc"])
    assert out["severity"] == "high" and out["reason"].startswith("judgement_content_invalid")
    assert tw.advisory_findings(out) == []
    assert tw.redteam_blocks("on", out, company_step=True) is True


# ------------------------------------------------------------------ C
def report(verdict="fail", severity="medium", findings=None, **extra):
    base = {"mode": "on", "verdict": verdict, "severity": severity,
            "findings": [{"issue": "来源不可核验", "evidence": "来源：常识", "fix": "补来源"}]
            if findings is None else findings,
            "review_id": "rv1", "reviewer_model": "gpt-6.1-sol", "effort": "medium",
            "receipt_verified": True, "reason": "x"}
    base.update(extra)
    return base


def test_medium_only_fail_passes_for_company_step_only():
    r = report()
    assert tw.redteam_blocks("on", r, company_step=True) is False
    assert tw.redteam_blocks("on", r) is True          # non-company tasks unchanged
    assert tw.review_notes(r) == ["来源不可核验"]


def test_low_only_fail_passes():
    assert tw.redteam_blocks("on", report(severity="low"), company_step=True) is False


@pytest.mark.parametrize("severity", ["high", "critical"])
def test_high_or_critical_still_blocks(severity):
    assert tw.redteam_blocks("on", report(severity=severity), company_step=True) is True


def test_a_single_high_finding_inside_medium_report_blocks():
    f = [{"issue": "a", "evidence": "e", "fix": "f"}, {"issue": "b", "evidence": "e", "fix": "f", "severity": "high"}]
    assert tw.redteam_blocks("on", report(findings=f), company_step=True) is True


def test_fail_without_findings_does_not_pass():
    assert tw.redteam_blocks("on", report(findings=[]), company_step=True) is True


def test_judgement_content_invalid_does_not_pass_even_if_medium():
    r = report(reason="judgement_content_invalid:x")
    assert tw.redteam_blocks("on", r, company_step=True) is True


def test_evidence_invalid_finding_does_not_pass():
    f = [{"issue": "a", "evidence": "e", "fix": "f", "evidence_invalid": True}]
    assert tw.redteam_blocks("on", report(findings=f), company_step=True) is True


@pytest.mark.parametrize("patch", [{"receipt_verified": False}, {"receipt_verified": None},
                                   {"artifact_truncated": True}, {"brief_truncated": True},
                                   {"artifact_gap": "unreadable"}, {"injection_signals": ["x"]},
                                   {"mode": "shadow"}, {"review_id": ""}, {"reviewer_model": ""}])
def test_advisory_pass_still_requires_verified_complete_receipt(patch):
    assert tw.redteam_blocks("on", report(**patch), company_step=True) is True


def test_error_verdict_never_passes():
    assert tw.redteam_blocks("on", report(verdict="error", severity="critical"), company_step=True) is True


def test_notes_are_capped_and_truncated():
    f = [{"issue": "问题" * 100 + str(i), "evidence": "e", "fix": "f"} for i in range(5)]
    notes = tw.review_notes(report(findings=f))
    assert len(notes) == 3 and all(len(n) <= tw.MAX_REVIEW_NOTE_CHARS for n in notes)


def test_final_text_gets_one_review_hint_line():
    results = [{"output": "x", "review_notes": ["来源不可核验", "第二条"]}, {"output": "y"}]
    out = company_runner.append_review_hint("结果：快速排序", results)
    assert out.endswith("\n审查提示：来源不可核验；第二条") and out.count("审查提示") == 1
    assert company_runner.append_review_hint("结果", [{"output": "x"}]) == "结果"


# ------------------------------------------------------------------ integration (executor / pool)
from test_task_workers import Allowed, _engine, env, pool  # noqa: E402,F401


@pytest.mark.parametrize("line,engine", [("deepseek-official", "jarvis-deepseek"),
                                         ("deepseek", "jarvis-deepseek")])
def test_executor_maps_ceo_line_to_engine_provider(env, monkeypatch, line, engine):
    import sandbox_backend as linux_sandbox
    import model_roster
    monkeypatch.setattr(model_roster, "key_file_problem", lambda *_: "")
    monkeypatch.setattr(model_roster, "read_key_file", lambda *_: "test-key-value")
    ex, root, ledger, calls = _engine(env)
    _write_roster(root)
    monkeypatch.setattr(linux_sandbox, "available", lambda: True)
    # 真正的门是 delegation_lane.sandbox_available()（Linux=bwrap / macOS=Seatbelt）；
    # 这里要测的是"线路→引擎 provider"映射，所以把沙箱探测按"可用"打桩，
    # 而不是让用例停在本机没有沙箱上。
    import delegation_lane
    monkeypatch.setattr(delegation_lane, "sandbox_available", lambda: True)
    tid = tw.submit_company_step(ledger, f"company:c-{line}:r1:s0", "step", task_id="c-" + line, index=0,
                                 round_=1, step={"role": "执行部", "model_id": "deepseek-flash",
                                                 "provider": line, "effort": "low"})
    job = root / ("job-" + line); job.mkdir()
    ex(ledger.get(tid), "prompt", job, Allowed())
    payload = json.loads((job / "task.json").read_text())
    assert payload["provider"] == engine and payload["model"] == "deepseek-flash"


def test_executor_unknown_line_is_not_dispatched(env, monkeypatch):
    import chat_launcher
    import sandbox_backend as linux_sandbox
    ex, root, ledger, calls = _engine(env)
    _write_roster(root)
    monkeypatch.setattr(linux_sandbox, "available", lambda: True)
    # 真正的门是 delegation_lane.sandbox_available()（Linux=bwrap / macOS=Seatbelt）；
    # 这里要测的是"线路→引擎 provider"映射，所以把沙箱探测按"可用"打桩，
    # 而不是让用例停在本机没有沙箱上。
    import delegation_lane
    monkeypatch.setattr(delegation_lane, "sandbox_available", lambda: True)
    tid = tw.submit_company_step(ledger, "company:c-bad:r1:s0", "step", task_id="c-bad", index=0, round_=1,
                                 step={"role": "执行部", "model_id": "deepseek-flash",
                                       "provider": "mystery-line", "effort": "low"})
    job = root / "job-bad"; job.mkdir()
    calls.clear()
    with pytest.raises(chat_launcher.NotDispatched, match="worker_provider_unmapped"):
        ex(ledger.get(tid), "prompt", job, Allowed())
    assert not calls and not (job / "task.json").exists()


class _FakeGate:
    mode = "on"

    def __init__(self, report_fn):
        self.report_fn = report_fn

    def check(self, *, task_brief, artifact, executor_model="", job_id="", attempt="", **_):
        return {"report": self.report_fn(), "reviewed": True}


def _run_company_step(env, monkeypatch, rep):
    root, ledger = env
    monkeypatch.setenv("JARVIS_REDTEAM_MODE", "on")
    monkeypatch.setattr(tw, "_verify_receipt", lambda *a, **k: {"valid": True, "fields": {}})
    tid = tw.submit_company_step(ledger, "company:c-z:r1:s0", "step", task_id="c-z", index=0, round_=1,
                                 step={"role": "执行部", "model_id": "m", "effort": "low", "side_effect": False})
    p = pool(env, lambda task, prompt, directory, decision: {"text": "ok"}, redteam=_FakeGate(lambda: rep))
    p.pump(); p.children[tid].join(10)
    task = ledger.get(tid)
    return task, [e.event for e in ledger.events(tid)] if hasattr(ledger, "events") else []


def test_pool_medium_only_step_is_done_with_notes_persisted(env, monkeypatch):
    task, _ = _run_company_step(env, monkeypatch, report())
    assert task.state == "done"
    result = json.loads(task.result_json)
    assert result["review_notes"] == ["来源不可核验"] and result["redteam"]["severity"] == "medium"


@pytest.mark.parametrize("rep", [report(severity="high"), report(findings=[]),
                                 report(reason="judgement_content_invalid:x", severity="high")])
def test_pool_non_advisory_step_still_goes_to_waiting_sir(env, monkeypatch, rep):
    task, _ = _run_company_step(env, monkeypatch, rep)
    if tw.correctable_review_rejection(rep):
        assert task.state == "queued" and task.revision == 2
        assert task.result_json is None
    else:
        assert task.state == "waiting_sir" and task.error == "redteam_rejected"
        assert "review_notes" not in json.loads(task.result_json)


# ------------------------------------------------------------------ B2: JSON-escaped artifact vs plain quote
def test_evidence_matches_json_escaped_artifact_text():
    art = rg.coerce_artifact({"text": '比"1 天"更短\n第二行 C:\\x', "files": []})
    assert '\\"' in art                       # the reviewer sees the JSON-escaped form
    assert rg.evidence_grounded('比"1 天"更短', [art])
    assert rg.evidence_grounded('比"1 天"更短\n第二行', [art])
    assert rg.evidence_grounded('第二行 C:\\x', [art])
    assert not rg.evidence_grounded('比"2 天"更短', [art])        # still verbatim-only
    assert not rg.evidence_grounded('cd "/Volumes/.../x"', [art])  # elision inside path is not a quote
