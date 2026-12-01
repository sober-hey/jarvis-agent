"""Go-live shadow round 11 finding: the leap-year step's final text was a worker status report, and it
claimed files the host manifest did not list, yet passed with a medium review hint.

1 CEO prompt: text/code-only steps are pure_text      2 final text = deliverable.md when the host manifest lists it
3 claimed artifact not in host manifest = blocking     4 chatter / "run this script" detection -> redo channel
"""

from __future__ import annotations

import json
import os

import pytest

import ceo
import company_ledger as cl
import company_runner as cr
import redteam_gate as rg
import task_workers as tw
from test_ceo import policy
from test_ceo_integ_contracts import (TEXT, ScriptedReviewer, available_planning_models,  # noqa: F401
                                      plan_two_steps, redteam_on)


def manifest(*rows, extra=""):
    lines = [tw.HOST_MANIFEST_HEADER, "产物文件（主机核验）："]
    lines += [f"- {name} | 100 字节 | sha256=abcdef0123456789…" for name in rows]
    if not rows:
        lines.append("- （job 目录内没有可列的产物文件）")
    lines.append(extra)
    lines.append(tw.ENGINE_RECORD_LABEL + "引擎会话库不存在")
    return "\n".join(lines)


# ------------------------------------------------------------------ 1: CEO prompt

def test_ceo_prompt_says_text_or_code_only_steps_are_pure_text():
    system = ceo.build_messages("写一个函数并给出输出示例", policy=policy())[0]["content"]
    assert "不需要运行也不需要读写文件" in system
    assert "含输出" in system and "pure_text=true" in system
    # the original opt-in limits stay
    assert "只有明确无需工具、无需获取外部数据" in system
    assert "read_only=true 不等于无需工具" in system


# ------------------------------------------------------------------ 2: deliverable file is the final text

BODY = "```python\ndef is_leap_year(y):\n    return y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)\n```\n\n输出：True False True\n"
REPORT = "第 1 步完成。交付物均在任务目录下，`deliverable.md`。"


def test_final_text_prefers_deliverable_file_over_worker_report():
    out = cr.final_result_text([{"index": 0, "status": "ok", "output": REPORT, "deliverable_file": BODY}], "通过")
    assert out.startswith("```python") and "任务目录" not in out and out.endswith("验收结论：通过")


def test_final_text_deliverable_file_keeps_redaction_path_replacement_and_cap(monkeypatch):
    secret = "sk-test-secret-value-1234567890"
    monkeypatch.setattr("subprocess_env.known_credential_values", lambda: [secret], raising=False)
    body = f"代码见下\n```text\n/Volumes/扩展硬盘/软件开发/JARVIS/run/x\n```\n{secret}\n"
    out = cr.final_result_text([{"index": 0, "status": "ok", "output": REPORT, "deliverable_file": body}], "")
    assert "/Volumes/" not in out and cr.INTERNAL_PATH_PLACEHOLDER in out and secret not in out
    big = "字" * (cr.DELIVERABLE_MAX_CHARS + 500)
    out = cr.final_result_text([{"index": 0, "status": "ok", "output": REPORT, "deliverable_file": big}], "", task_id="c-9")
    assert len(out) < cr.DELIVERABLE_MAX_CHARS + 300 and "交付物过长" in out


def test_final_text_without_deliverable_file_is_unchanged():
    out = cr.final_result_text([{"index": 0, "status": "ok", "output": BODY}], "通过")
    assert out.startswith("```python") and "输出：True False True" in out
    for empty in (None, "", "   ", "# lane x\n\n目标: a\n角度: b\n\n"):
        assert cr.final_result_text([{"index": 0, "status": "ok", "output": "成品", "deliverable_file": empty}], "") == "成品"


def _job(tmp_path, name="deliverable.md", data=BODY):
    job = tmp_path / "tasks" / "t-0123456789ab" / "att1"
    job.mkdir(parents=True)
    if name:
        (job / name).write_text(data, encoding="utf-8")
    return job


def test_read_deliverable_file_only_when_listed_and_hash_matches(tmp_path):
    job = _job(tmp_path)
    files = [{**f, "name": "att1/" + f["name"]} for f in tw.collect_files(job)]
    assert tw.read_deliverable_file(job, "att1", files) == BODY
    assert tw.read_deliverable_file(job, "att1", []) == ""                         # not in manifest
    assert tw.read_deliverable_file(job, "att1", [{**files[0], "sha256": "0" * 64}]) == ""   # changed since listing
    (job / "deliverable.md").write_text("改过了", encoding="utf-8")
    assert tw.read_deliverable_file(job, "att1", files) == ""


def test_read_deliverable_file_refuses_symlink_and_oversize(tmp_path):
    job = _job(tmp_path, name=None)
    outside = tmp_path / "secret.md"
    outside.write_text("外部", encoding="utf-8")
    os.symlink(outside, job / "deliverable.md")
    files = [{"name": "att1/deliverable.md", "size": 6, "sha256": "", "mime": "text/markdown"}]
    assert tw.read_deliverable_file(job, "att1", files) == ""
    os.unlink(job / "deliverable.md")
    (job / "deliverable.md").write_text("x" * (tw.MAX_DELIVERABLE_FILE_BYTES + 10), encoding="utf-8")
    files = [{**f, "name": "att1/" + f["name"]} for f in tw.collect_files(job)]
    assert tw.read_deliverable_file(job, "att1", files) == ""


def test_read_deliverable_file_only_top_level_name(tmp_path):
    job = _job(tmp_path, name=None)
    (job / "sub").mkdir()
    (job / "sub" / "deliverable.md").write_text("子目录里的", encoding="utf-8")
    files = [{**f, "name": "att1/" + f["name"]} for f in tw.collect_files(job)]
    assert tw.read_deliverable_file(job, "att1", files) == ""


# ------------------------------------------------------------------ 3: claimed artifacts vs host manifest

LEAP_REPORT = "文件：`leap_year.py`（837 字节）和 `run_exec_report.sh` 已写好。"


def test_claim_of_file_missing_from_host_manifest_is_blocking():
    got = cr.host_claim_violations(LEAP_REPORT, manifest("deliverable.md"))
    assert [v["file"] for v in got] == ["leap_year.py", "run_exec_report.sh"]
    assert all("deliverable.md" in v["fix"] or "清单" in v["fix"] for v in got)


def test_claim_of_file_in_host_manifest_passes_by_path_or_basename():
    assert cr.host_claim_violations("见 `leap_year.py`", manifest("leap_year.py")) == []
    assert cr.host_claim_violations("见 `out/report.csv`", manifest("out/report.csv")) == []
    assert cr.host_claim_violations("见 `report.csv`", manifest("out/report.csv")) == []


def test_claims_inside_code_blocks_and_plain_mentions_are_not_claims():
    text = "代码如下：\n```python\nimport leap_year  # `leap_year.py`\nopen('x.txt')\n```\n另外 leap_year.py 可以自行保存。\n"
    assert cr.host_claim_violations(text, manifest("deliverable.md")) == []
    tilde = "~~~\n`ghost.py`\n~~~\n"
    assert cr.host_claim_violations(tilde, manifest()) == []


@pytest.mark.parametrize("token", ["os.path", "self.name", "a b.py", "v1.2", "`x.exe`", "http://x.com/a.py", "foo()"])
def test_only_backticked_filenames_with_known_extension_count(token):
    assert cr.host_claim_violations(f"用 `{token.strip('`')}` 这个", manifest()) == []


def test_incomplete_manifest_cannot_prove_absence():
    for extra in ("- （另有 3 个文件未逐条列出）", "清单覆盖缺口：scan_entries_over_limit", "（清单已截断）"):
        assert cr.host_claim_violations(LEAP_REPORT, manifest("deliverable.md", extra=extra)) == []
    assert cr.host_claim_violations(LEAP_REPORT, "") == []             # no manifest at all: nothing to compare with


def test_host_check_skips_pure_text_steps_and_non_final_nothing_to_compare():
    plan = {"steps": [{"role": "执行部", "goal": "g", "pure_text": True}]}
    results = [{"index": 0, "status": "ok", "output": LEAP_REPORT, "host_manifest": manifest()}]
    assert cr.host_check_findings(plan, results) == []
    plan = {"steps": [{"role": "执行部", "goal": "g"}]}
    got = cr.host_check_findings(plan, results)
    assert got and got[0]["step_index"] == 0 and got[0]["severity"] == "high"


# ------------------------------------------------------------------ 4: chatter / "run it yourself" detection

REPORT_TEXT = ("第 1 步完成，但有缺口。\n本会话工具集没有终端（只有文件读写、子代理）。我派生了一个子代理。\n"
               "要拿到真实回执，请执行：\n```\nbash run_exec_report.sh\n```\n")


@pytest.mark.parametrize("text", [
    "要拿到真实回执，请执行：\n```\nbash run_exec_report.sh\n```",
    "请你自己运行 run_exec_report.sh 脚本得到结果。",
])
def test_process_chatter_and_run_it_yourself_are_detected(text):
    assert cr.report_style_violations(text), text


@pytest.mark.parametrize("text", [
    BODY,
    # Candidate19: process self-report is reviewer deletion advice, never a deterministic high.
    "本会话工具集没有终端，所以输出是推演的。",
    "我派生了一个子代理，它同样没有 shell。",
    "交付物均在任务目录下。",
    "```python\n# 子代理 = subagent\nprint('本会话工具集')\n```\n",       # inside a fence: user code, not chatter
    "运行方式：`python3 leap_year.py`\n结果 True。",                     # telling how to run the code you were asked for
    "说明：示例输出由规则推演，未实际运行。",
    "Python 的标准库是一套工具集；多智能体里的子代理模式见下文。清理任务目录前先备份。",
])
def test_ordinary_deliverables_are_not_flagged(text):
    assert cr.report_style_violations(text) == []


# ------------------------------------------------------------------ end to end through the real gate

def _service(tmp_path, runner, plan):
    ledger = cl.CompanyLedger(tmp_path / "company.db")
    service = cr.CompanyService(
        root=tmp_path, ledger=ledger, step_runner=runner, redteam=None, policy=None,
        accept=lambda request, results: {"verdict": "pass", "summary": "Sir，已完成。", "issues": [],
                                         "model": "ceo-test", "source": "model"},
        deliver=lambda *args: None, planner=lambda request: plan, autostart=False)
    ack = service.admit(TEXT, "web", identity="web:one")
    service.run_once()
    return ledger.task_detail(ack["task_id"])


def _runner(outputs, manifests, calls, deliverable=None):
    def run(step, context):
        calls.append((context["index"], context["round"]))
        if context["index"] == 0:
            return {"output": "第一步完成", "cost_cny": 0.0}
        pos = min(sum(1 for c in calls if c[0] == 1) - 1, len(outputs) - 1)
        res = {"output": outputs[pos], "cost_cny": 0.0, "host_manifest": manifests[min(pos, len(manifests) - 1)]}
        if deliverable is not None:
            res["deliverable_file"] = deliverable
        return res
    return run


def test_e2e_false_artifact_claim_does_not_pass_even_if_reviewer_says_pass(redteam_on, monkeypatch):
    reviewer = ScriptedReviewer()
    monkeypatch.setattr(rg, "_default_reviewer", lambda policy, *args, **kwargs: reviewer)
    calls = []
    detail = _service(redteam_on, _runner([LEAP_REPORT], [manifest("deliverable.md")], calls), plan_two_steps())
    assert detail["task"]["status"] == "failed"
    assert "审查提示" not in (detail["task"]["result_summary"] or "")
    assert reviewer.calls == []                                 # blocked deterministically, no reviewer call
    fails = [r for r in detail["reviews"] if r["verdict"] == "fail"]
    assert fails and any("leap_year.py" in json.dumps(r["findings"], ensure_ascii=False) for r in fails)


def test_e2e_false_claim_goes_through_redo_channel_and_clean_rewrite_passes(redteam_on, monkeypatch):
    reviewer = ScriptedReviewer()
    monkeypatch.setattr(rg, "_default_reviewer", lambda policy, *args, **kwargs: reviewer)
    calls = []
    runner = _runner([LEAP_REPORT, BODY], [manifest("deliverable.md"), manifest("deliverable.md")], calls)
    detail = _service(redteam_on, runner, plan_two_steps())
    assert detail["task"]["status"] == "done", detail["task"]["result_summary"]
    assert (1, 1) in calls and (1, 2) in calls
    assert detail["task"]["result_summary"].startswith("```python")
    assert reviewer.calls                                        # the real gate only ran on the clean round


def test_e2e_claim_present_in_manifest_still_passes(redteam_on, monkeypatch):
    monkeypatch.setattr(rg, "_default_reviewer", lambda policy, *args, **kwargs: ScriptedReviewer())
    calls = []
    detail = _service(redteam_on, _runner(["见 `deliverable.md`，完成。"], [manifest("deliverable.md")], calls),
                      plan_two_steps())
    assert detail["task"]["status"] == "done", detail["task"]["result_summary"]


def test_e2e_report_style_text_is_sent_back_for_rewrite_not_deleted(redteam_on, monkeypatch):
    reviewer = ScriptedReviewer()
    monkeypatch.setattr(rg, "_default_reviewer", lambda policy, *args, **kwargs: reviewer)
    calls = []
    detail = _service(redteam_on, _runner([REPORT_TEXT, BODY], [manifest()], calls), plan_two_steps())
    assert detail["task"]["status"] == "done", detail["task"]["result_summary"]
    assert (1, 2) in calls
    assert "子代理" not in detail["task"]["result_summary"] and "bash" not in detail["task"]["result_summary"]


def test_e2e_deliverable_file_becomes_final_text_and_report_is_not_shown(redteam_on, monkeypatch):
    monkeypatch.setattr(rg, "_default_reviewer", lambda policy, *args, **kwargs: ScriptedReviewer())
    calls = []
    detail = _service(redteam_on, _runner(["完成，见 `deliverable.md`。"], [manifest("deliverable.md")], calls,
                                          deliverable=BODY), plan_two_steps())
    assert detail["task"]["status"] == "done", detail["task"]["result_summary"]
    assert detail["task"]["result_summary"].startswith("```python")
    assert "见 `deliverable.md`" not in detail["task"]["result_summary"]


def test_deliverable_file_is_not_sent_to_the_round_gate_artifact(monkeypatch):
    seen = {}

    def entry(plan, results, round_, *, host_manifests=None, request=None, **kw):
        seen["results"] = results
        return {"verdict": "error"}

    monkeypatch.setattr(cr, "redteam_gate_entry", lambda: entry)
    cr.default_redteam({"id": "c"}, {"steps": [{"role": "x", "goal": "g"}], "redteam": {"model_id": "m", "effort": "high"}},
                       [{"index": 0, "output": "x", "host_manifest": "M", "deliverable_file": "BIG", "model_id": "m",
                         "model_verified": True}], 1)
    assert seen and "deliverable_file" not in seen["results"][0] and "host_manifest" not in seen["results"][0]


# ------------------------------------------------------------------ 4b: worker brief carries the constraints

def test_step_brief_forbids_status_report_style_for_every_step():
    for step in ({"role": "执行部", "goal": "g"}, {"role": "执行部", "goal": "g", "pure_text": True}):
        brief = cr.build_step_brief(step, {"index": 0, "request": "r"})
        assert "不是工作汇报" in brief and "不要叫 Sir" in brief
        assert "主机清单" in brief and "deliverable.md" in brief
    plain = cr.build_step_brief({"role": "执行部", "goal": "g"}, {"index": 0, "request": "r"})
    assert "直接在回答里给出结果，不必写文件" not in plain          # pure-text wording stays pure-text only
