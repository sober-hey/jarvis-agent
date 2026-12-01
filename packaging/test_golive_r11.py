"""候选 11：模型推荐表接入 CEO 规划（参考、不强制）+ 最终文本“审查提示”压短去重。

测试里的推荐表全部是夹具里现写的假数据（类别 key / 模型名都是随意取的）：产品代码不得写死
任何“类别 → 模型”对应关系，推荐表整份替换后行为不变。
"""

from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path

import pytest

import ceo
import company_ledger as cl
import company_model_selection
import company_runner as cr
import model_recommendations as mr
import redteam_pin
import task_workers as tw
from test_company_runner import (
    DELIVERED_TEXT,
    FINAL_TEXT,
    admit,
    make_service,
    plan_two_steps,
    recording_runner,
)

HERE = Path(__file__).resolve().parent
# 计划里用到的执行型号（含 glm-5.3）和被钉死的红队型号都必须在册，
# 否则服务会停在"计划准备"（model_not_available），测不到后面的审计事件。
ROSTER = (
    "alpha-1",
    "beta-2",
    "gamma-3",
    "deepseek-v4-pro",
    "deepseek-flash",
    "claude-opus-5-5",
    "claude-fable-5-2",
    "gpt-6.1-sol",
    "glm-5.3",
    cl.DEFAULT_REDTEAM_MODEL,
)


@pytest.fixture(autouse=True)
def roster_and_env(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("JARVIS_COMPANY_ROOT", str(tmp_path))
    monkeypatch.delenv("JARVIS_COMPANY_CEO_MODEL", raising=False)
    monkeypatch.delenv(mr.ENV_PATH, raising=False)
    rows = [
        {
            "id": name,
            "line": line,
            "capabilities": ["chat", "reasoning"],
            "task_types": ["chat", "reasoning"],
            "benchmarks": [],
            "benchmark": None,
            "price": None,
            "price_currency": None,
            "price_input_per_1m": None,
            "price_output_per_1m": None,
        }
        for name in ROSTER
        for line in ("test-direct", "dashscope")
    ]
    monkeypatch.setattr(
        company_model_selection, "candidates", lambda root=None: [dict(r) for r in rows]
    )


def today_minus(days=0):
    return (dt.date.today() - dt.timedelta(days=days)).isoformat()


def table(verified=None, **over):
    body = {
        "schema_version": 1,
        "verified_at": verified or today_minus(0),
        "source_urls": {"S1": "https://example.invalid/a"},
        "models": [
            {"id": "alpha-1", "available": True, "price": {"input": 1.0, "output": 5.0}},
            {"id": "beta-2", "available": True, "price": "UNKNOWN"},
            {"id": "gamma-3", "available": False, "price": {"input": 0.1, "output": 0.2}},
            {"id": "ghost-9", "available": True, "price": {"input": 9, "output": 9}},
        ],
        "categories": [
            {
                "key": "zz_cat",
                "label": "随便取的类别",
                "primary": "alpha-1",
                "secondary": ["beta-2", "gamma-3"],
                "budget": "ghost-9",
                "confidence": "中",
            },
            {
                "key": "yy_cat",
                "label": "另一类",
                "primary": "gamma-3",
                "secondary": [],
                "budget": None,
            },
        ],
    }
    body.update(over)
    return body


def put(tmp_path, monkeypatch, body, name="rec.json"):
    path = tmp_path / name
    path.write_text(
        body if isinstance(body, str) else json.dumps(body, ensure_ascii=False), encoding="utf-8"
    )
    monkeypatch.setenv(mr.ENV_PATH, str(path))
    return path


def policy():
    p = cl.default_policy()
    p["roles"]["ceo"]["model_id"] = "claude-opus-5-5"  # 载入时会被所有者钉回
    # 红队钉死成 deepseek-v4.1-flash 后，执行侧再用 deepseek 家族就是"自审"，
    # 计划会在校验阶段被拒（这是想要的），所以夹具的执行侧要换到别的家族。
    p["roles"]["executor"]["model_id"] = "gpt-6.1-sol"
    p["redteam"]["model_id"] = cl.DEFAULT_REDTEAM_MODEL
    return p


def sys_prompt(tmp_path):
    return ceo.build_messages("整理一份清单", policy=policy(), root=tmp_path)[0]["content"]


# ------------------------------------------------------------------ 1: load / validate
def test_load_ok_and_default_file_ships_and_validates(tmp_path, monkeypatch):
    put(tmp_path, monkeypatch, table())
    res = mr.load(tmp_path)
    assert res["status"] == "ok" and res["verified_at"] == today_minus(0)
    # 随产品发布的默认文件：结构校验通过（内容不断言——整份会被替换）。
    default = json.loads(mr.DEFAULT_PATH.read_text(encoding="utf-8"))
    assert mr.validate_table(default) == ""


def test_missing_everywhere_is_missing_not_crash(tmp_path, monkeypatch):
    monkeypatch.setattr(mr, "DEFAULT_PATH", tmp_path / "nope" / "x.json")
    res = mr.load(tmp_path / "emptyroot")
    assert res["status"] == "missing" and res["table"] is None


@pytest.mark.parametrize(
    "content", ["{not json", "[]", "", '"str"', json.dumps({"schema_version": 1})]
)
def test_corrupt_files_are_corrupt(tmp_path, monkeypatch, content):
    put(tmp_path, monkeypatch, content)
    assert mr.load(tmp_path)["status"] == "corrupt"


def test_binary_garbage_is_corrupt(tmp_path, monkeypatch):
    path = tmp_path / "bin.json"
    path.write_bytes(b"\xff\xfe\x00garbage")
    monkeypatch.setenv(mr.ENV_PATH, str(path))
    assert mr.load(tmp_path)["status"] == "corrupt"


@pytest.mark.parametrize(
    "patch",
    [
        {"schema_version": 2},
        {"schema_version": True},
        {"schema_version": None},
        {"verified_at": "not-a-date"},
        {"verified_at": None},
        {"categories": []},
        {"categories": [{"key": "a", "primary": 5}]},
        {"categories": [{"key": "a"}, {"key": "a"}]},
        {"models": [{"id": "x", "available": "yes"}]},
    ],
)
def test_schema_violations_are_corrupt(tmp_path, monkeypatch, patch):
    put(tmp_path, monkeypatch, table(**patch))
    assert mr.load(tmp_path)["status"] == "corrupt"


def test_expired_after_30_days_but_30_is_ok(tmp_path, monkeypatch):
    put(tmp_path, monkeypatch, table(verified=today_minus(30)))
    assert mr.load(tmp_path)["status"] == "ok"
    put(tmp_path, monkeypatch, table(verified=today_minus(31)))
    res = mr.load(tmp_path)
    assert res["status"] == "expired" and res["verified_at"] == today_minus(31)


def test_far_future_verified_at_is_corrupt(tmp_path, monkeypatch):
    put(
        tmp_path, monkeypatch, table(verified=(dt.date.today() + dt.timedelta(days=40)).isoformat())
    )
    assert mr.load(tmp_path)["status"] == "corrupt"


def test_override_order_env_then_data_root_then_default(tmp_path, monkeypatch):
    root = tmp_path / "root"
    (root / "company").mkdir(parents=True)
    (root / "company" / mr.FILENAME).write_text(
        json.dumps(table(verified=today_minus(1))), encoding="utf-8"
    )
    assert mr.load(root)["path"] == str(root / "company" / mr.FILENAME)
    put(tmp_path, monkeypatch, table(verified=today_minus(2)), "env.json")
    assert mr.load(root)["path"].endswith("env.json")
    # 第一个存在的文件说了算：损坏的覆盖文件不会悄悄回退到默认表
    put(tmp_path, monkeypatch, "{bad", "env.json")
    assert mr.load(root)["status"] == "corrupt"


def test_load_never_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(
        mr, "candidate_paths", lambda root=None: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    assert mr.load(tmp_path)["status"] == "corrupt"


# ------------------------------------------------------------------ 2: prompt injection
def test_prompt_intersects_roster_and_drops_unavailable(tmp_path, monkeypatch):
    put(tmp_path, monkeypatch, table())
    block = mr.render_prompt_block(mr.load(tmp_path), ["alpha-1", "beta-2", "gamma-3"])
    assert "zz_cat" in block and "首选 alpha-1 $1/5" in block
    assert "beta-2 价未知" in block  # 价格未知就写未知
    assert "gamma-3 $" not in block  # available=false 剔除
    assert "ghost-9 $" not in block  # 花名册里没有 -> 剔除
    assert "已剔除" in block and "ghost-9" in block and "gamma-3" in block
    assert "yy_cat" in block.split("无可派模型的类别：")[1]  # 整类无可派模型被标出


def test_prompt_block_is_what_build_messages_carries(tmp_path, monkeypatch):
    put(tmp_path, monkeypatch, table())
    system = sys_prompt(tmp_path)
    assert "模型推荐表" in system and "zz_cat" in system and "task_category" in system
    assert "model_choice_reason" in system
    assert "ghost-9 $" not in system


def test_no_category_or_model_mapping_is_hardcoded_in_product_code():
    for name in ("model_recommendations.py", "ceo.py"):
        text = (HERE / name).read_text(encoding="utf-8")
        for token in (
            "web_research",
            "frontend",
            "review_debug",
            "mechanical",
            "writing_zh",
            "image_gen",
        ):
            assert token not in text, (name, token)
    text = (HERE / "model_recommendations.py").read_text(encoding="utf-8")
    assert not re.search(r"(claude|gpt|gemini|deepseek|qwen)[-\w.]*\d", text)


def test_replacing_the_table_changes_the_prompt_without_code_change(tmp_path, monkeypatch):
    put(tmp_path, monkeypatch, table())
    assert "zz_cat" in sys_prompt(tmp_path)
    other = table(categories=[{"key": "qq_other", "label": "全新分类", "primary": "alpha-1"}])
    put(tmp_path, monkeypatch, other)
    system = sys_prompt(tmp_path)
    assert "qq_other" in system and "zz_cat" not in system


def test_prompt_block_length_is_capped(tmp_path, monkeypatch):
    cats = [
        {
            "key": f"cat_{i}",
            "label": "很长的标签" * 5,
            "primary": "alpha-1",
            "secondary": ["beta-2"],
            "budget": "alpha-1",
            "confidence": "高",
        }
        for i in range(200)
    ]
    put(tmp_path, monkeypatch, table(categories=cats))
    block = mr.render_prompt_block(mr.load(tmp_path), list(ROSTER))
    assert len(block) <= mr.MAX_BLOCK_CHARS and "cat_0" in block


@pytest.mark.parametrize("kind", ["missing", "corrupt", "expired"])
def test_unavailable_table_still_plans_and_prompt_says_so(tmp_path, monkeypatch, kind):
    if kind == "missing":
        monkeypatch.setattr(mr, "DEFAULT_PATH", tmp_path / "nope" / "x.json")
    elif kind == "corrupt":
        put(tmp_path, monkeypatch, "{bad")
    else:
        put(tmp_path, monkeypatch, table(verified=today_minus(45)))
    system = sys_prompt(tmp_path)
    assert "推荐表不可用" in system
    assert {"missing": "缺失", "corrupt": "损坏", "expired": "已过期"}[kind] in system
    assert "zz_cat" not in system
    assert system.count("推荐表不可用") == 1


def test_internal_error_in_block_building_degrades_to_notice(tmp_path, monkeypatch):
    monkeypatch.setattr(
        mr, "render_prompt_block", lambda *a, **k: (_ for _ in ()).throw(ValueError("x"))
    )
    assert "推荐表不可用" in sys_prompt(tmp_path)


# ------------------------------------------------------------------ 3: plan fields / validation stay unchanged
def two_step_plan(**step_over):
    def step(model, goal, group):
        s = {
            "role": "执行部",
            "goal": goal,
            "model_id": model,
            "provider": "dashscope",
            "effort": "low",
            "moa": False,
            "parallel_group": group,
            "needs_redteam": True,
        }
        s.update(step_over)
        return s

    return {
        "steps": [step("alpha-1", "做甲", 0), step("beta-2", "做乙", 1)],
        # 红队 provider/effort 必须逐字等于所有者钉住的那一档
        # 评审身份只能来自 redteam_pin；计划不得自行更换供应商或强度。
        "redteam": {
            "model_id": cl.DEFAULT_REDTEAM_MODEL,
            "effort": redteam_pin.EFFORT,
            "provider": redteam_pin.PROVIDER,
        },
        "why_not_self": "可并行",
    }


def completer_for(plan):
    payload = json.dumps(plan, ensure_ascii=False)
    return lambda messages: ceo.RelayedText(payload, ceo.RELAY_LINE_DIRECT)


def test_unknown_or_missing_category_does_not_reject_the_plan(tmp_path, monkeypatch):
    put(tmp_path, monkeypatch, table())
    plan = two_step_plan(task_category="not-in-table", model_choice_reason="r")
    del plan["steps"][1]["task_category"]
    out = ceo.plan("做事", completer=completer_for(plan), policy=policy(), root=tmp_path)
    assert [s["model_id"] for s in out["steps"]] == ["alpha-1", "beta-2"]


def test_model_outside_roster_is_still_rejected(tmp_path, monkeypatch):
    put(tmp_path, monkeypatch, table())
    plan = two_step_plan(task_category="zz_cat", model_choice_reason="r")
    plan["steps"][0]["model_id"] = "ghost-9"
    with pytest.raises(ceo.PlanInvalid) as err:
        ceo.plan("做事", completer=completer_for(plan), policy=policy(), root=tmp_path)
    assert "step[0]:model_not_available" in err.value.errors


def test_non_recommended_model_is_allowed_with_a_reason(tmp_path, monkeypatch):
    put(tmp_path, monkeypatch, table())
    plan = two_step_plan(task_category="zz_cat", model_choice_reason="这步要长上下文")
    plan["steps"][0]["model_id"] = "deepseek-flash"
    out = ceo.plan("做事", completer=completer_for(plan), policy=policy(), root=tmp_path)
    assert out["steps"][0]["model_id"] == "deepseek-flash"
    assert out["steps"][0]["model_choice_reason"] == "这步要长上下文"


# ------------------------------------------------------------------ 4: audit (pure function)
def audit(tmp_path, monkeypatch, steps, body=None):
    put(tmp_path, monkeypatch, body or table())
    return mr.audit_steps({"steps": steps}, mr.load(tmp_path))


def test_audit_hit_tiers_and_verified_at(tmp_path, monkeypatch):
    a = audit(
        tmp_path,
        monkeypatch,
        [
            {"task_category": "zz_cat", "model_id": "alpha-1"},
            {"task_category": "zz_cat", "model_id": "beta-2"},
            {"task_category": "zz_cat", "model_id": "ghost-9"},
        ],
    )
    assert a["verified_at"] == today_minus(0) and a["table_status"] == "ok"
    assert [(r["recommended_hit"], r["tier"]) for r in a["steps"]] == [
        (True, "primary"),
        (True, "secondary"),
        (True, "budget"),
    ]
    assert a["warnings"] == []


def test_audit_warns_for_non_recommended_without_reason_only(tmp_path, monkeypatch):
    a = audit(
        tmp_path,
        monkeypatch,
        [
            {"task_category": "zz_cat", "model_id": "deepseek-flash"},
            {"task_category": "zz_cat", "model_id": "deepseek-flash", "model_choice_reason": "  "},
            {
                "task_category": "zz_cat",
                "model_id": "deepseek-flash",
                "model_choice_reason": "需要速度",
            },
        ],
    )
    assert [(w["index"], w["code"]) for w in a["warnings"]] == [
        (0, "non_recommended_without_reason"),
        (1, "non_recommended_without_reason"),
    ]
    assert [r["recommended_hit"] for r in a["steps"]] == [False, False, False]


def test_audit_warns_for_unknown_and_missing_category(tmp_path, monkeypatch):
    a = audit(
        tmp_path,
        monkeypatch,
        [
            {"task_category": "nope", "model_id": "alpha-1"},
            {"model_id": "alpha-1"},
            {"task_category": 5, "model_id": "alpha-1"},
        ],
    )
    assert [w["code"] for w in a["warnings"]] == [
        "task_category_unknown",
        "task_category_missing",
        "task_category_missing",
    ]
    assert all(r["recommended_hit"] is None for r in a["steps"])


def test_audit_with_unavailable_table_has_no_hit_claims(tmp_path, monkeypatch):
    put(tmp_path, monkeypatch, "{bad")
    a = mr.audit_steps(
        {"steps": [{"task_category": "x", "model_id": "alpha-1"}]}, mr.load(tmp_path)
    )
    assert a["table_status"] == "corrupt" and a["verified_at"] is None
    assert a["steps"][0]["recommended_hit"] is None and a["warnings"] == []


def test_audit_survives_garbage_plans(tmp_path, monkeypatch):
    put(tmp_path, monkeypatch, table())
    for plan in (None, [], {"steps": "x"}, {"steps": [1, None]}):
        assert mr.audit_steps(plan, mr.load(tmp_path))["steps"] == []


# ------------------------------------------------------------------ 5: events through the real service
def events(ledger, kind):
    with ledger.connection() as db:
        return [
            json.loads(r[0])
            for r in db.execute(
                "SELECT detail_json FROM decisions WHERE kind=? ORDER BY at", (kind,)
            ).fetchall()
        ]


def run_service(tmp_path, plan):
    service, ledger, delivered = make_service(tmp_path, plan=plan, runner=recording_runner([]))
    ack = admit(service)
    assert service.run_once() is True
    return ack, ledger, delivered


def test_service_records_audit_event_per_step_and_warnings(tmp_path, monkeypatch):
    put(tmp_path, monkeypatch, table())
    plan = plan_two_steps()
    plan["steps"][0].update(task_category="zz_cat", model_choice_reason="r")
    plan["steps"][0]["model_id"] = "alpha-1"
    plan["steps"][1].update(task_category="zz_cat")  # 第二步的型号非推荐且无理由
    ack, ledger, delivered = run_service(tmp_path, plan)
    assert ledger.task_detail(ack["task_id"])["task"]["status"] == "done"
    [rec] = events(ledger, "model_recommendation_audit")
    assert rec["task_id"] == ack["task_id"] and rec["verified_at"] == today_minus(0)
    # 型号从计划里取（plan_two_steps 的第二步型号会随夹具变），不写死具体名字。
    assert [(r["task_category"], r["model_id"], r["recommended_hit"]) for r in rec["steps"]] == [
        ("zz_cat", plan["steps"][0]["model_id"], True),
        ("zz_cat", plan["steps"][1]["model_id"], False),
    ]
    warns = events(ledger, "model_recommendation_warning")
    assert [w["code"] for w in warns] == ["non_recommended_without_reason"] and warns[0][
        "index"
    ] == 1
    assert events(ledger, "model_recommendation_unavailable") == []


@pytest.mark.parametrize("kind", ["corrupt", "expired"])
def test_service_with_bad_table_runs_normally_and_logs_unavailable(tmp_path, monkeypatch, kind):
    put(tmp_path, monkeypatch, "{bad" if kind == "corrupt" else table(verified=today_minus(60)))
    ack, ledger, delivered = run_service(tmp_path, plan_two_steps())
    assert ledger.task_detail(ack["task_id"])["task"]["status"] == "done"
    assert delivered and delivered[0][2] == DELIVERED_TEXT
    [row] = events(ledger, "model_recommendation_unavailable")
    assert row["status"] == kind and row["task_id"] == ack["task_id"]


def test_ledger_failure_in_audit_never_breaks_execution(tmp_path, monkeypatch):
    class Boom:
        def decide(self, *a, **k):
            raise RuntimeError("db down")

    put(tmp_path, monkeypatch, table())
    out = ceo.record_recommendation_audit(plan_two_steps(), Boom(), "c-1", root=tmp_path)
    assert len(out["steps"]) == 2


# ------------------------------------------------------------------ 6: review hint shortening
A = "时间表达保持相对说法，读者无法确认延期后的具体日期，建议改成绝对日期。"
A2 = "时间表达保持相对说法，读者无法确认延期后的具体日期，建议改成绝对日期"  # 同句缺句号
A3 = "改写保留了相对时间，读者可能无法确认延期后的具体日期，建议使用绝对日期。"  # 高重合改述
B = "三个示例输出没有实际运行回执。"
C = "函数未处理负数年份。"
D = "第四条不应出现。"


def hint_of(*notes, extra=()):
    out = cr.append_review_hint("结果", [{"output": "x", "review_notes": list(notes)}], extra)
    return out.split("\n审查提示：")[1] if "\n审查提示：" in out else ""


def test_duplicate_notes_collapse_to_one():
    hint = hint_of(A, A2, A3, B)
    assert hint.count("绝对日期") == 1 and B.rstrip("。") in hint


def test_duplicate_across_steps_and_extra_collapse():
    out = cr.append_review_hint(
        "结果", [{"output": "x", "review_notes": [A]}, {"output": "y", "review_notes": [A2]}], [A3]
    )
    assert out.count("绝对日期") == 1


def test_containment_counts_as_duplicate_and_longer_wins():
    short = "没有实际运行回执"
    hint = hint_of(short, B)
    assert hint.count("运行回执") == 1 and "三个示例输出" in hint


def test_distinct_notes_are_all_kept_up_to_three():
    hint = hint_of(A, B, C, D)
    assert "第四条" not in hint
    assert hint.count("；") == 2 and "负数年份" in hint


def test_each_note_at_most_120_and_total_at_most_300():
    seeds = ["函数对负数年份没有处理", "示例输出缺少运行回执", "时间说法保持相对没有换成绝对"]
    long_notes = [("问题" + str(i) + "：" + (seed + "，") * 12) for i, seed in enumerate(seeds)]
    hint = hint_of(*long_notes)
    parts = hint.split("；")
    assert len(parts) == 3 and all(len(p) <= 120 for p in parts)
    assert len(hint) <= 300 and "…" not in hint


def test_total_cap_with_three_near_limit_sentences():
    base = hint_of(
        "第一条意见，" + "内容" * 25 + "。",
        "第二条意见，" + "细节" * 25 + "。",
        "第三条意见，" + "证据" * 25 + "。",
    )
    assert len(base) <= 300 and base.count("；") == 2
    big = [
        "条目甲" + "子丑寅卯辰巳午未申酉" * 11 + "。",
        "条目乙" + "天地玄黄宇宙洪荒日月" * 11 + "。",
        "条目丙" + "金木水火土风雷山泽云" * 11 + "。",
    ]  # 每条 ≈ 113 字，合计 > 300
    assert sum(map(len, big)) > 300
    hint = hint_of(*big)
    assert len(hint) <= 300 and hint.count("；") == 2


def test_short_notes_unchanged_and_no_hint_without_notes():
    assert cr.append_review_hint("结果", [{"output": "x"}]) == "结果"
    assert hint_of("来源不可核验", "第二条") == "来源不可核验；第二条"


def test_dedupe_helper_keeps_order_and_ignores_blank():
    assert cr.dedupe_review_notes([B, "", "  ", C, B]) == [B, C]


def test_high_risk_blocking_is_unchanged():
    base = {
        "mode": "on",
        "verdict": "fail",
        "severity": "high",
        "review_id": "r",
        "reviewer_model": "m",
        "findings": [{"issue": "严重", "evidence": "e", "fix": "f", "severity": "high"}],
        "receipt_verified": True,
        "reason": "x",
    }
    assert tw.redteam_blocks("on", base, company_step=True) is True
    assert tw.advisory_findings(base) == []
    adv = dict(base, severity="medium", findings=[{"issue": "小问题", "evidence": "e", "fix": "f"}])
    assert tw.redteam_blocks("on", adv, company_step=True) is False
