"""Go-live shadow round 6 finding: Sir received the CEO acceptance verdict, not the deliverable.

1 final text = worker's deliverable body (+ one-line verdict)   2 internal headers / paths / receipts stripped
3 long deliverable truncated with a pointer to the full copy     4 review hints end on a sentence boundary, max 3
5 fall back to the verdict when no step produced text            6 CEO prompt: last step is the deliverable
"""

from __future__ import annotations

import pytest

import ceo
import company_ledger as cl
import company_runner as cr
import task_workers as tw
from test_company_runner import catalogued_company_models, make_service, plan_two_steps  # noqa: F401 (autouse roster fixture)

LEAP_CODE = (
    "```python\n"
    "def is_leap_year(year: int) -> bool:\n"
    "    return (year % 4 == 0 and year % 100 != 0) or (year % 400 == 0)\n"
    "\n"
    "print(is_leap_year(2024), is_leap_year(1900), is_leap_year(2000))\n"
    "```\n\n运行输出：\n\n```text\nTrue False True\n```\n"
)
VERDICT = "函数逻辑正确，覆盖闰年规则，符合要求。"
REQUEST = "写一个 Python 函数判断闰年，并给出 3 个调用例子（含输出）。"


def one_step_plan():
    plan = plan_two_steps()
    plan["steps"] = plan["steps"][:1]
    return plan


def two_step_plan():
    return plan_two_steps()


def accept_with(summary=VERDICT):
    return lambda request, results: {"verdict": "pass", "summary": summary, "issues": [],
                                     "model": "ceo-test", "source": "model"}


def run(tmp_path, outputs, plan=None, summary=VERDICT):
    seq = list(outputs)

    def runner(step, context):
        return {"output": seq[context["index"]], "cost_cny": 0.0}

    service, ledger, delivered = make_service(
        tmp_path, plan=plan or one_step_plan(), runner=runner, accept=accept_with(summary))
    ack = service.admit(REQUEST, "web", identity="web:r7")
    assert service.run_once() is True
    detail = ledger.task_detail(ack["task_id"])
    assert detail["task"]["status"] == "done", detail["task"]["result_summary"]
    return detail["task"]["result_summary"], delivered, detail


# ------------------------------------------------------------------ 1: deliverable reaches Sir
def test_final_text_contains_worker_deliverable_not_only_verdict(tmp_path):
    text, delivered, _ = run(tmp_path, [LEAP_CODE])
    assert "def is_leap_year(year: int) -> bool:" in text
    assert "True False True" in text
    assert text.rstrip().endswith("验收结论：" + VERDICT)
    assert delivered and delivered[0][2] == text            # what Sir gets == what the ledger stores


def test_deliverable_is_worker_text_verbatim_not_rewritten_by_ceo(tmp_path):
    body = "通知：因天气不佳，本周五的户外活动延期至下周同一时间。"
    text, _, _ = run(tmp_path, [body], summary="改写简洁，符合要求。")
    assert text.startswith(body)
    assert text == body + "\n\n验收结论：改写简洁，符合要求。"


def test_multi_step_delivers_last_producing_step(tmp_path):
    text, _, _ = run(tmp_path, ["第一步的草稿：不要给 Sir", "最终成品：三条待办排序如下"], plan=two_step_plan())
    assert text.startswith("最终成品：三条待办排序如下")
    assert "草稿" not in text


def test_old_behaviour_would_have_returned_verdict_only():
    # RED anchor: the verdict alone must not be accepted as the final text when an output exists.
    assert cr.final_result_text([{"index": 0, "status": "ok", "output": LEAP_CODE}], VERDICT).startswith("```python")


# ------------------------------------------------------------------ 2: internals stripped
def test_lane_header_paths_receipts_stripped_but_user_code_kept(tmp_path):
    raw = (
        "# lane abc\n\n目标: 写闰年函数\n角度: 直接\n\n"
        "第 1 步交付（执行部）：闰年函数\n\n"
        "```python\nPATH = '/data/leap.txt'\ndef f(y):\n    return y % 4 == 0\n```\n"
        "已写入 /Volumes/扩展硬盘/软件开发/JARVIS/run/acceptance/x/tasks/t-0123456789ab/att1/result.md\n"
        "- 工具 terminal 参数摘要：ls → 返回摘要：ok\n"
        "引擎会话库共 0 次工具调用\n"
        "- out.txt | 55 字节 | sha256=abcdef0123456789…\n"
        "收尾说明：函数按能被 4 整除判断。\n"
    )
    text, _, _ = run(tmp_path, [raw])
    assert "# lane" not in text and "目标:" not in text and "角度:" not in text
    assert "第 1 步交付" not in text
    assert "/Volumes/" not in text and "result.md" not in text and "tasks/t-0123" not in text
    assert "参数摘要" not in text and "引擎会话库" not in text and "sha256=" not in text
    assert "PATH = '/data/leap.txt'" in text and "def f(y):" in text      # user code untouched
    assert "收尾说明：函数按能被 4 整除判断。" in text


def test_credential_values_are_redacted(monkeypatch):
    import subprocess_env
    subprocess_env.register_secret("sk-live-0123456789abcdef")
    out = cr.deliverable_text("结果 sk-live-0123456789abcdef 结束")
    assert "sk-live-0123456789abcdef" not in out and "[REDACTED]" in out


def test_blank_or_non_text_output_gives_empty_deliverable():
    assert cr.deliverable_text("") == "" and cr.deliverable_text(None) == "" and cr.deliverable_text("   \n") == ""
    assert cr.deliverable_text("# lane x\n\n目标: a\n角度: b\n\n") == ""


# ------------------------------------------------------------------ 3: long deliverable
def test_long_deliverable_truncated_with_pointer_to_full_copy(tmp_path):
    body = "\n".join(f"第{i}行：" + "内容" * 20 for i in range(400))
    assert len(body) > cr.DELIVERABLE_MAX_CHARS
    text = cr.final_result_text([{"index": 0, "status": "ok", "output": body}], VERDICT, task_id="c-1")
    assert "交付物过长" in text and "c-1" in text and "第 1 步" in text and f"共 {len(body)} 字" in text
    assert len(text) < cr.DELIVERABLE_MAX_CHARS + 600
    shown = text.split("\n\n（交付物过长")[0]
    assert shown.splitlines()[-1].startswith("第") and shown.splitlines()[-1].endswith("内容")   # cut on a line boundary


# ------------------------------------------------------------------ 5: fallback
def test_no_usable_output_falls_back_to_verdict_only():
    assert cr.final_result_text([], VERDICT) == VERDICT
    assert cr.final_result_text([{"index": 0, "status": "ok", "output": "# lane x\n\n目标: a\n角度: b\n\n"}], VERDICT) == VERDICT


def test_blank_verdict_returns_body_only():
    assert cr.final_result_text([{"index": 0, "status": "ok", "output": "成品"}], "  ") == "成品"


# ------------------------------------------------------------------ 4: review hints never cut mid-sentence
LONG_ONE = ("改写本身基本符合目标，但将原句中“本周五”和“下周同一时间”的相对时间表达原样保留，"
            "截至简报给定的星期一 2026-11-09，这分别指 2026-11-13 和 2026-11-20，文本未明确具体日期。"
            "读者可能无法确认延期日期，建议改写成绝对日期。")
LONG_NOCUT = "产出只有执行部给出的改写" + "，没有 CEO 最终把关或红队核验的执行记录" * 12


def test_hint_keeps_whole_sentences_and_has_no_midsentence_ellipsis():
    note = tw.bounded_note(LONG_ONE)
    assert len(note) <= tw.MAX_REVIEW_NOTE_CHARS
    assert note.endswith("。") and "…" not in note
    assert LONG_ONE.startswith(note)                       # a clean prefix made of whole sentences


def test_hint_short_note_unchanged():
    assert tw.bounded_note("来源不可核验") == "来源不可核验"


def test_hint_single_overlong_sentence_is_closed_with_explicit_mark_not_ellipsis():
    note = tw.bounded_note(LONG_NOCUT)
    assert len(note) <= tw.MAX_REVIEW_NOTE_CHARS
    assert note.endswith(tw.REVIEW_NOTE_CUT_MARK) and "…" not in note


def test_review_notes_from_report_use_sentence_bounded_text_max_three():
    findings = [{"issue": LONG_ONE + str(i), "evidence": "e", "fix": "f"} for i in range(5)]
    report = {"verdict": "fail", "severity": "medium", "findings": findings}
    notes = tw.review_notes(report)
    assert len(notes) == 3 and all(len(n) <= tw.MAX_REVIEW_NOTE_CHARS and "…" not in n for n in notes)


def test_append_review_hint_bounds_each_note_and_caps_three():
    results = [{"output": "x", "review_notes": [LONG_ONE, LONG_NOCUT]}]
    out = cr.append_review_hint("结果", results, ["函数没有处理负数年份的输入。", "第四条"])  # r11: 重复条目先去重，故第三条改为独立意见
    hint = out.split("\n审查提示：")[1]
    assert "…" not in hint
    parts = hint.split("；")
    assert "第四条" not in hint
    assert parts[-1].endswith(("。", tw.REVIEW_NOTE_CUT_MARK)) and "。；" not in hint
    assert hint.count(tw.REVIEW_NOTE_CUT_MARK) == 1


def test_final_text_has_deliverable_verdict_and_hint_in_order(tmp_path):
    text = cr.append_review_hint(
        cr.final_result_text([{"index": 0, "status": "ok", "output": LEAP_CODE}], VERDICT),
        [{"output": "x", "review_notes": ["三个示例输出没有实际运行回执。"]}])
    assert text.index("def is_leap_year") < text.index("验收结论：") < text.index("审查提示：")
    assert text.endswith("审查提示：三个示例输出没有实际运行回执。")


# ------------------------------------------------------------------ 6: CEO prompt
def test_ceo_prompt_says_last_step_is_the_deliverable():
    system = ceo.build_messages("改写一句话", policy=cl.default_policy())[0]["content"]
    assert "最后一步的产出会原样作为交付物交给 Sir" in system


# ------------------------------------------------------------------ shadow findings on 38dd247f (real worker output)
REAL_LEAP = (
    "第 1 步（执行部）交付物\n\n一、完整代码（可直接运行）\n\n```python\ndef is_leap_year(y):\n    return y % 4 == 0\n```\n\n"
    "文件已保存于：\n"
    "/Volumes/扩展硬盘/软件开发/JARVIS/run/acceptance/x/ROOT/tasks/t-072174dd97fe/7ffcb81a/leap_year.py\n"
    "（838 字节，写入后自动语法检查结果 ok，无语法错误）\n\n二、示例\n\n"
    "```bash\ncd \"/Volumes/扩展硬盘/软件开发/JARVIS/run/acceptance/x/ROOT/tasks/t-072174dd97fe/7ffcb81a\"\npython3 leap_year.py\n```\n"
    "本步只做闰年函数。\n")


def test_real_worker_output_header_saved_label_and_file_meta_are_removed():
    out = cr.deliverable_text(REAL_LEAP)
    assert not out.startswith("第 1 步") and out.startswith("一、完整代码")
    assert "文件已保存于" not in out and "838 字节" not in out and "/Volumes/" not in out
    assert "def is_leap_year(y):" in out and "python3 leap_year.py" in out and "本步只做闰年函数。" in out


def test_standalone_step_header_line_removed_but_prose_with_step_word_kept():
    assert cr.deliverable_text("第 2 步（文案部）交付物\n\n正文") == "正文"
    assert cr.deliverable_text("第 3 步我们先排序。").endswith("我们先排序。")


def test_hint_join_has_no_period_semicolon():
    out = cr.append_review_hint("结果", [{"output": "x", "review_notes": ["甲说明。", "乙说明。", "丙说明。"]}])
    assert "。；" not in out and out.endswith("甲说明；乙说明；丙说明。")
