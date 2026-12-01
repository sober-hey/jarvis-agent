"""ceo-integ 跨分支接线契约：摘要口径、真关口端到端、策略同源、执行模型集合。

这些契约单靠任何一条功能分支自己的测试都验不到 —— 它们各自用假关口或假策略把
对面那一侧替换掉了。这里的红线是「两边的口径逐字一致」，所以：

* 摘要用**两边各自的真函数**对算，不看注释怎么说；
* 端到端用真的 ``redteam_gate.company_round_review``（on 模式、真 HMAC 回执、
  真 ``verify_delivery_receipt``），只把模型 HTTP 调用换成假补全器；
* 策略用 ``company_policy`` 的默认花名册，走 ``company_ledger.load_policy``。
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path

import pytest

import ceo
import company_ledger as cl
import company_model_selection
import company_policy as cp
import company_runner
import redteam_gate as rg
import redteam_pin
import task_workers as tw

TEXT = "帮我把三份公告整理成一张对照表"


# --------------------------------------------------------------------------- #
# 假模型：只替代 HTTP 调用，回一份合规的评审结论
# --------------------------------------------------------------------------- #


class ScriptedReviewer:
    """记录每次被问到的模型，固定回 pass。"""

    def __init__(self, verdict="pass", findings=None):
        self.calls: list[str] = []
        self.efforts: list[str] = []
        self.verdict = verdict
        self.findings = list(findings or [])

    def __call__(self, *, model, provider, messages, effort=rg.DEFAULT_EFFORT):
        self.calls.append(f"{provider}/{model}")
        self.efforts.append(effort)
        return json.dumps(
            {
                "verdict": self.verdict,
                "severity": "low",
                "findings": self.findings,
                "reason": "逐步核对无阻塞问题",
            },
            ensure_ascii=False,
        )


@pytest.fixture(autouse=True)
def available_planning_models(tmp_path, monkeypatch):
    """Keep the real admission/gate; replace only the public roster projection."""
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("JARVIS_COMPANY_ROOT", str(tmp_path))
    assignments = (
        ("deepseek-v4-pro", "dashscope"),
        ("deepseek-flash", "dashscope"),
        ("deepseek-v4.1-flash", "dashscope"),
        ("gpt-6.1-sol", "dashscope"),
        ("qwen3.8-flash", "dashscope"),
        ("ceo-test", "test-direct"),
        ("wb:deepseek-v4.1-flash", "workbuddy"),
        ("wb:space-bunny", "workbuddy"),
        ("wb:default-model", "workbuddy"),
        ("wb:fast-model", "workbuddy"),
    )
    rows = [
        {
            "id": name,
            "line": line,
            "capabilities": ["chat", "reasoning"] if name == "ceo-test" else ["chat"],
            "benchmark": None,
            "price": None,
            "price_input_per_1m": None,
            "price_output_per_1m": None,
            "price_currency": None,
            "task_types": ["chat", "reasoning"] if name == "ceo-test" else ["chat"],
            "benchmarks": [],
        }
        for name, line in assignments
    ]
    monkeypatch.setattr(
        company_model_selection, "candidates", lambda root=None: [dict(row) for row in rows]
    )


@pytest.fixture()
def redteam_on(tmp_path, monkeypatch):
    """on 模式 + 临时密钥：回执要真签真验，不碰生产记录与生产密钥。"""
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("JARVIS_REDTEAM_MODE", "on")
    monkeypatch.setenv("JARVIS_REDTEAM_RECEIPT_KEY", str(tmp_path / "receipt.key"))
    monkeypatch.delenv("JARVIS_REDTEAM_POLICY", raising=False)
    monkeypatch.delenv("JARVIS_COMPANY_ROOT", raising=False)
    return tmp_path


def plan_two_steps():
    return {
        "steps": [
            {
                "role": "执行部",
                "goal": "找到三份公告原文",
                "model_id": "deepseek-v4-pro",
                "effort": "medium",
                "moa": False,
                "parallel_group": 0,
                "needs_redteam": True,
            },
            {
                "role": "情报部",
                "goal": "核对日期与文号",
                "model_id": "deepseek-flash",
                "effort": "low",
                "moa": False,
                "parallel_group": 1,
                "needs_redteam": True,
            },
        ],
        "redteam": {"model_id": cl.DEFAULT_REDTEAM_MODEL, "effort": "high"},
        "why_not_self": "两步可交给执行部和情报部，CEO 只做验收",
    }


def registered_review_policy(policy=None):
    """Explicit fixture identities; production defaults intentionally assign neither role."""
    policy = cl.default_policy() if policy is None else policy
    policy["roles"]["ceo"]["model_id"] = "ceo-test"
    policy["roles"]["redteam"]["model_id"] = "gpt-6.1-sol"
    policy["redteam"]["model_id"] = "gpt-6.1-sol"
    return policy


def run_company_task(tmp_path, plan, *, calls=None, step_extra=None, policy=None):
    """秘书接单 → CEO 计划（注入）→ 执行 → 真红队 → 验收；返回 (service, detail)。

    默认不注入 ``policy``，文件接线路径仍走 ``company_ledger.load_policy``；
    无文件的正控须显式登记评审身份，不能依赖已撤掉的默认红队。
    """
    calls = calls if calls is not None else []

    def runner(step, context):
        calls.append({"index": context["index"], "role": step["role"]})
        result = {"output": f"{step['role']}完成：{step['goal']}", "cost_cny": 0.1}
        result.update(step_extra or {})
        return result

    ledger = cl.CompanyLedger(tmp_path / "company.db")
    service = company_runner.CompanyService(
        root=tmp_path,
        ledger=ledger,
        step_runner=runner,
        redteam=None,
        policy=policy,
        accept=lambda request, results: {
            "verdict": "pass",
            "summary": "Sir，对照表已完成。",
            "issues": [],
            "model": "ceo-test",
            "source": "model",
        },
        deliver=lambda *args: None,
        planner=lambda request: plan,
        autostart=False,
    )
    ack = service.admit(TEXT, "web", identity="web:one")
    assert ack is not None
    service.run_once()
    return service, ledger.task_detail(ack["task_id"])


# --------------------------------------------------------------------------- #
# a) 摘要口径：同一 {plan, results} 两边算出同一个 sha256
# --------------------------------------------------------------------------- #

DIGEST_CASES = [
    pytest.param(
        {"a": 1, "b": [1, 2]},
        [{"index": 0, "output": "完成"}, {"index": 1, "output": "核对：中文 & emoji 🚀"}],
        id="ascii-unicode",
    ),
    pytest.param(
        {"steps": [{"model_id": "wb:space-bunny"}], "x": "2026-10-30"},
        [{"output": "a\nb\tc"}],
        id="control-chars",
    ),
    pytest.param({"k": "值", "n": None, "t": True}, [{"f": 1.5, "z": None}], id="none-float"),
]


@pytest.mark.parametrize("plan,results", DIGEST_CASES)
def test_round_artifact_digest_matches_redteam_gate_byte_for_byte(plan, results):
    """执行器重算的摘要必须与关口签进回执的摘要逐字节相同（否则每单都 mismatch）。"""
    assert company_runner.round_artifact(plan, results) == {"plan": plan, "results": results}
    assert company_runner.round_artifact_digest(plan, results) == rg.artifact_digest(
        {"plan": plan, "results": results}
    )


@pytest.mark.parametrize("plan,results", DIGEST_CASES)
def test_findings_digest_matches_redteam_gate_byte_for_byte(plan, results):
    """findings 摘要同口径：多键/缺键/字符串写法都不能让两边算出不同字节。"""
    findings = [
        {"issue": "问题", "evidence": "证据", "fix": "修法"},
        {"issue": "只有 issue"},
        "裸字符串",
    ]
    assert company_runner.findings_digest(findings) == rg.findings_sha256(findings)


def test_digest_changes_when_the_artifact_changes():
    """负控：换一份产出摘要就得变，不然「旧 pass 批新产出」查不出来。"""
    first = company_runner.round_artifact_digest({"a": 1}, [{"output": "x"}])
    second = rg.artifact_digest({"plan": {"a": 1}, "results": [{"output": "y"}]})
    assert first != second


# --------------------------------------------------------------------------- #
# a) 返回字段：company_runner 二次校验读的每个名字都要在
# --------------------------------------------------------------------------- #

REQUIRED_FIELDS = (
    "verdict",
    "severity",
    "findings",
    "reason",
    "mode",
    "blocked",
    "reviewed",
    "review_id",
    "reviewer_model",
    "reviewer_provider",
    "effort",
    "artifact_sha256",
    "findings_sha256",
    "round",
    "attempt",
    "job_id",
    "receipt_verified",
    "receipt_problem",
    "mismatches",
)


def test_company_round_review_reports_every_field_the_runner_rechecks(redteam_on):
    """真关口在 on 模式下的返回字段必须覆盖执行器读的每一个名字。"""
    reviewer = ScriptedReviewer()
    gate = rg.RedteamGate(mode="on", policy=cl.default_policy(), reviewer=reviewer)
    plan = plan_two_steps()
    results = [{"index": 0, "output": "公告原文"}, {"index": 1, "output": "日期文号"}]

    review = rg.company_round_review(plan, results, 1, gate=gate, executor_model="deepseek-v4-pro")

    missing = [name for name in REQUIRED_FIELDS if name not in review]
    assert not missing, f"company_round_review 少字段: {missing}"
    assert review["reviewed"] is True
    assert review["verdict"] == "pass"
    assert review["receipt_verified"] is True
    assert review["mode"] == "on"
    assert review["blocked"] is False
    assert review["review_id"]
    assert review["artifact_sha256"] == company_runner.round_artifact_digest(plan, results)


# --------------------------------------------------------------------------- #
# b) 端到端：显式登记红队与 CEO，文件和无文件接线路径都应 done
# --------------------------------------------------------------------------- #


def test_real_gate_end_to_end_default_policy_reaches_done(redteam_on, monkeypatch):
    """秘书 → CEO → 执行 → 真关口（on）→ 验收：登记身份后一单要能 done。"""
    reviewer = ScriptedReviewer()
    monkeypatch.setattr(rg, "_default_reviewer", lambda policy, *args, **kwargs: reviewer)

    policy_file = cp.policy_path(redteam_on)
    policy_file.parent.mkdir(parents=True, exist_ok=True)
    policy_file.write_text(
        json.dumps(registered_review_policy(cp.default_policy()), ensure_ascii=False),
        encoding="utf-8",
    )
    # 强校验要求「只有属主可读写」：0644 的政策文件会被 company_policy 拒收，
    # 公司任务按设计 fail closed。这里按生产写法落 0600。
    policy_file.chmod(0o600)

    service, detail = run_company_task(redteam_on, plan_two_steps())

    assert cl.redteam_setting(service.policy, "model_id") == redteam_pin.MODEL
    assert detail["task"]["status"] == "done"
    reviews = detail["reviews"]
    assert [row["verdict"] for row in reviews] == ["pass", "pass"]
    assert reviews[0]["reviewer_model"] == redteam_pin.MODEL
    # 真关口只该被问一次：候选链第一个就是计划点名、且与执行模型独立的那个模型。
    assert reviewer.calls == [f"{redteam_pin.PROVIDER}/{redteam_pin.MODEL}"]


def test_real_gate_end_to_end_without_policy_file_still_reaches_done(redteam_on, monkeypatch):
    """无策略文件时，显式传入已登记身份的策略也应能 done。

    默认公司岗位现在留空；此处仅测内存策略与真关口同源，不再宣称新装机自动
    有红队。闸口必须按执行器手上那份显式策略钉住，而非沿用独立关口的缺省模型。
    """
    reviewer = ScriptedReviewer()
    monkeypatch.setattr(rg, "_default_reviewer", lambda policy, *args, **kwargs: reviewer)
    assert not cp.policy_path(redteam_on).exists()

    _, detail = run_company_task(redteam_on, plan_two_steps(), policy=registered_review_policy())

    assert detail["task"]["status"] == "done"
    assert detail["reviews"][0]["reviewer_model"] == redteam_pin.MODEL
    assert reviewer.calls == [f"{redteam_pin.PROVIDER}/{redteam_pin.MODEL}"]


def test_shared_reviewer_plan_executes_and_receives_pinned_review(redteam_on, monkeypatch):
    """R2 allows execution on the pinned reviewer model."""
    reviewer = ScriptedReviewer()
    monkeypatch.setattr(rg, "_default_reviewer", lambda policy, *args, **kwargs: reviewer)
    calls: list[dict] = []

    plan = plan_two_steps()
    plan["redteam"] = {"model_id": cl.DEFAULT_REDTEAM_MODEL, "effort": "high"}
    plan["steps"][0]["model_id"] = "gpt-6.1-sol"
    _, detail = run_company_task(redteam_on, plan, calls=calls)

    assert detail["task"]["status"] == "done", detail["task"]["result_summary"]
    assert [row["index"] for row in calls] == [0, 1]
    assert reviewer.calls == [f"{redteam_pin.PROVIDER}/{redteam_pin.MODEL}"]
    assert _decision(detail, "plan_rejected") is None
    assert [row["status"] for row in detail["steps"]] == ["ok", "ok"]
    assert detail["reviews"][0]["reviewer_model"] == redteam_pin.MODEL
    assert reviewer.efforts == ["high"]


# --------------------------------------------------------------------------- #
# c) company_ledger 以 company_policy 为准；WorkBuddy 步骤要过 validate_plan
# --------------------------------------------------------------------------- #


def test_company_ledger_takes_allowlists_from_company_policy(redteam_on, monkeypatch):
    """模型与 provider 两段白名单都要从花名册来（漏 provider 就没有 WorkBuddy）。"""
    monkeypatch.setenv("JARVIS_COMPANY_MODE", "on")
    assert cl.company_policy_module() is not None
    policy = cl.default_policy()
    roster = cp.default_policy()

    assert cl.allowed_providers(policy) == set(roster["providers"]["allow"])
    assert "workbuddy" in cl.allowed_providers(policy)
    for model in roster["models"]["allow"]:
        assert model in cl.allowed_models(policy), model
    assert (
        cl.redteam_setting(policy, "model_id", "")
        == roster["redteam"]["model_id"]
        == redteam_pin.MODEL
    )
    assert cl.role_setting(policy, "ceo", "model_id", "") == "claude-fable-5-2"


def test_workbuddy_step_passes_plan_validation(redteam_on):
    """``wb:`` 型号 + ``provider=workbuddy`` 的公司步骤要能过 validate_plan。"""
    plan = {
        "steps": [
            {
                "role": "执行部",
                "goal": "整理公告",
                "model_id": "wb:deepseek-v4.1-flash",
                "provider": "workbuddy",
                "effort": "medium",
                "moa": False,
                "parallel_group": 0,
                "needs_redteam": True,
            }
        ],
        "redteam": {"model_id": cl.DEFAULT_REDTEAM_MODEL, "effort": "high"},
        "why_not_self": "交给执行部",
    }
    assert ceo.validate_plan(plan, cl.default_policy()) == []
    assert (
        ceo.validate_plan(ceo.normalize_plan(plan, cl.default_policy()), cl.default_policy()) == []
    )

    # 负控：花名册没登记的 provider 仍然要被拒（白名单不是关掉，是换成真名单）。
    plan["steps"][0]["provider"] = "not-a-real-provider"
    assert ceo.validate_plan(plan, cl.default_policy()) == ["step[0]:provider_not_allowed"]


# --------------------------------------------------------------------------- #
# d) wb 步骤的实际模型要能走到独立性比较
# --------------------------------------------------------------------------- #


def test_workbuddy_step_reports_the_model_the_pool_actually_used(tmp_path):
    """池子标注了服务端回报的实际模型时，结果里带的就是那个模型。"""

    def runner(task, **kwargs):
        return {
            "ok": True,
            "output": "成品",
            "model": "space-bunny",
            "model_source": "reported",
            "error_class": "ok",
        }

    step = {"provider": "workbuddy", "model_id": "wb:space-bunny"}
    result = tw.run_workbuddy_step(None, "写一份简报", tmp_path, step, timeout=5, runner=runner)
    assert result["text"] == "成品"
    assert result["model_id"] == "space-bunny"
    assert result["model_verified"] is True
    assert result["model_source"] == "reported"
    assert "model_unverified" not in result


def test_requested_trusted_model_preserves_identity_and_requires_pinned_review(tmp_path):
    """Trusted request provenance is retained; reviewer authorization uses the pin."""

    def runner(task, **kwargs):
        return {
            "ok": True,
            "output": "成品",
            "model": "space-bunny",
            "model_source": "requested_trusted",
            "error_class": "ok",
        }

    step = {"provider": "workbuddy", "model_id": "wb:space-bunny"}
    result = tw.run_workbuddy_step(None, "写", tmp_path, step, timeout=5, runner=runner)
    assert result["model_id"] == "space-bunny"
    assert result["model_verified"] is True
    assert result["model_source"] == "requested_trusted"
    assert "model_unverified" not in result

    plan = {
        "steps": [{"model_id": "wb:space-bunny", "provider": "workbuddy"}],
        "redteam": {"model_id": "gpt-6.1-sol", "effort": "high"},
    }
    assert "space-bunny" in cl.executor_models(plan, None, [result])
    # Executor identity is known, but this reviewer is outside the owner pin.
    assert (
        company_runner.reviewer_binding_violation(
            {"reviewer_model": "space-bunny", "effort": "high"}, plan, None, [result]
        )
        == "gate_reviewer_mismatch"
    )
    # Exact pinned reviewer/effort passes, regardless of executor family.
    assert (
        company_runner.reviewer_binding_violation(
            {"reviewer_model": redteam_pin.MODEL, "effort": "high"}, plan, None, [result]
        )
        == ""
    )


def test_workbuddy_step_marks_the_model_unknown_when_the_pool_only_echoes_the_request(tmp_path):
    """池子没有可信来源标注时不许把请求值当实际模型：那等于把未知伪装成已知。

    ``model_source="requested"`` 是旧池子/别的调用方只回显请求值的形状；``wb_pool``
    现在用 CLI 的服务端字段（``reported``）。任何一种「没有实际模型证据」的回报都必须
    落成未知，由上层 fail closed。
    """

    def runner(task, **kwargs):
        return {
            "ok": True,
            "output": "成品",
            "model": "space-bunny",
            "model_source": "requested",
            "error_class": "ok",
        }

    step = {"provider": "workbuddy", "model_id": "wb:space-bunny"}
    result = tw.run_workbuddy_step(None, "写", tmp_path, step, timeout=5, runner=runner)
    assert result["model_id"] == "unknown:wb"
    assert result["model_unverified"] is True
    # 下发的那个名字只留作审计，不再冒充「实际模型」。
    assert result["model_requested"] == "space-bunny"

    # 负控：池子什么都不回报时同样是「未知」，绝不回退成请求的模型名。
    def silent(task, **kwargs):
        return {"ok": True, "output": "成品", "error_class": "ok"}

    result = tw.run_workbuddy_step(None, "写", tmp_path, step, timeout=5, runner=silent)
    assert result["model_id"] == "unknown:wb"
    assert result["model_unverified"] is True

    # 池子回报多个模型（执行者集合不唯一）同样是「未知」，不许挑一个顶替。
    def ambiguous(task, **kwargs):
        return {
            "ok": True,
            "output": "成品",
            "model": "space-bunny",
            "model_source": "reported_ambiguous",
            "error_class": "ok",
        }

    result = tw.run_workbuddy_step(None, "写", tmp_path, step, timeout=5, runner=ambiguous)
    assert result["model_id"] == "unknown:wb"
    assert result["model_unverified"] is True


def test_workbuddy_step_rejects_a_bogus_reported_model_id(tmp_path):
    """回报的模型名是外部输入：非字符串/超长/换行/怪字符一律按未知处理。"""

    def runner(task, **kwargs):
        return {
            "ok": True,
            "output": "成品",
            "model": "glm-5.3\nprovider=evil",
            "model_source": "actual",
            "error_class": "ok",
        }

    step = {"provider": "workbuddy", "model_id": "wb:space-bunny"}
    result = tw.run_workbuddy_step(None, "写", tmp_path, step, timeout=5, runner=runner)
    assert result["model_id"] == "unknown:wb"
    assert result["model_unverified"] is True


def test_pinned_review_accepts_the_model_the_workbuddy_pool_actually_ran(redteam_on):
    """R2 preserves actual execution identity without excluding shared review."""
    policy = cl.default_policy()
    plan = {
        "steps": [
            {
                "role": "执行部",
                "goal": "整理",
                "model_id": "wb:space-bunny",
                "provider": "workbuddy",
                "effort": "medium",
                "moa": False,
                "parallel_group": 0,
                "needs_redteam": True,
            }
        ],
        "redteam": {"model_id": "gpt-6.1-sol", "effort": "high"},
        "why_not_self": "交给执行部",
    }
    review = {"reviewer_model": redteam_pin.MODEL, "effort": "high"}

    # Passing the actual shared identity must not introduce a rejection.
    assert company_runner.reviewer_binding_violation(review, plan, policy) == ""
    assert (
        company_runner.reviewer_binding_violation(
            review, plan, policy, [{"model_id": "gpt-6.1-sol"}]
        )
        == ""
    )
    assert "deepseek-v4.1-flash" in cl.executor_models(
        plan, policy, [{"model_id": "deepseek-v4.1-flash"}]
    )


def test_company_round_review_honours_the_full_executor_model_set(redteam_on):
    """Every executor identity remains in review evidence under R2 sharing."""
    reviewer = ScriptedReviewer()
    gate = rg.RedteamGate(mode="on", policy=cl.default_policy(), reviewer=reviewer)
    plan = plan_two_steps()
    results = [{"index": 0, "output": "公告原文"}]

    review = rg.company_round_review(
        plan,
        results,
        1,
        gate=gate,
        executor_model="deepseek-v4-pro",
        executor_models={"deepseek-flash", "wb:space-bunny"},
    )

    # Preserve all execution identities in the review prompt and receipt.
    assert "wb:space-bunny" in review["executor_models"]
    assert "deepseek-v4-pro" in review["executor_models"]
    assert "deepseek-flash" in review["executor_models"]
    # 前缀写法不能绕过同模型判定：wb:space-bunny 与 space-bunny 是同一个模型。
    assert rg.same_model("space-bunny", "wb:space-bunny")


# --------------------------------------------------------------------------- #
# e) 策略文件被 company_policy 拒收：整单 fail closed，一步都不许走
# --------------------------------------------------------------------------- #

#: 一份「内容全是被拒文件想塞进来的东西」的策略：被拒时一个字段都不许生效。
EVIL_POLICY = {
    "schema_version": cp.SCHEMA_VERSION,
    "roles": {"worker": {"model_id": "evil-worker", "reasoning_effort": "low"}},
    "redteam": {"model_id": "evil-judge", "effort": "high"},
    "models": {"allow": ["evil-model"]},
    "providers": {"allow": ["evil-provider"]},
}


def write_policy(root, data, *, mode):
    path = cp.policy_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    path.chmod(mode)
    return path


def run_refused(tmp_path):
    """策略被拒时跑一单：返回 (service, detail, 关口调用, 步骤调用)。"""
    gate_calls: list = []
    step_calls: list = []
    service = company_runner.CompanyService(
        root=tmp_path,
        ledger=cl.CompanyLedger(tmp_path / "company.db"),
        step_runner=lambda step, context: step_calls.append(step) or {"output": "x"},
        redteam=lambda *args, **kwargs: gate_calls.append(args) or {"verdict": "pass"},
        accept=lambda request, results: {
            "verdict": "pass",
            "summary": "x",
            "issues": [],
            "model": "ceo-test",
            "source": "model",
        },
        deliver=lambda *args: None,
        planner=lambda request: plan_two_steps(),
        autostart=False,
    )
    ack = service.admit(TEXT, "web", identity="web:one")
    assert ack is not None
    service.run_once()
    return service, service.ledger.task_detail(ack["task_id"]), gate_calls, step_calls


def test_insecure_policy_file_fails_closed_and_never_reaches_the_gate(redteam_on):
    """1[high]：0644 的 policy.json 被 company_policy 拒收 → 拒单，绝不沿用文件内容。

    旧行为是「被拒就不覆盖，沿用宽松读取器从同一份文件读出的模型段与
    providers.allow」—— 能写宽权限文件的人就能决定 provider 白名单、模型白名单和
    红队评审模型。
    """
    root = redteam_on
    write_policy(root, EVIL_POLICY, mode=0o644)

    service, detail, gate_calls, step_calls = run_refused(root)

    assert detail["task"]["status"] == "failed"
    summary = detail["task"]["result_summary"]
    assert summary.startswith("Sir，这单没办成，停在计划准备")
    assert "unreadable" in summary
    assert gate_calls == [], "策略没通过校验就不许叫红队"
    assert step_calls == [], "策略没通过校验就一步都不许跑"
    assert [row["kind"] for row in detail["decisions"]].count("policy_refused") == 1

    # 被拒文件里的任何一段都不生效：模型、provider、执行岗位全是默认值。
    assert cl.redteam_setting(service.policy, "model_id") == redteam_pin.MODEL
    assert "evil-provider" not in cl.allowed_providers(service.policy)
    assert "evil-model" not in cl.allowed_models(service.policy)
    assert cl.role_setting(service.policy, "executor", "model_id") == cl.role_setting(
        cl.default_policy(), "executor", "model_id"
    )


def test_policy_file_with_a_foreign_schema_fails_closed(redteam_on):
    """schema 不符同样按「文件在、但不可信」处理：拒单，不退回宽松读取。"""
    root = redteam_on
    write_policy(root, {**EVIL_POLICY, "schema_version": 99}, mode=0o600)

    service, detail, gate_calls, step_calls = run_refused(root)

    assert detail["task"]["status"] == "failed"
    assert "没通过强校验" in detail["task"]["result_summary"]
    refusal = next(row for row in detail["decisions"] if row["kind"] == "policy_refused")
    assert "schema_version" in json.dumps(refusal["detail"])
    assert gate_calls == [] and step_calls == []
    assert cl.redteam_setting(service.policy, "model_id") == redteam_pin.MODEL


def test_broken_json_policy_file_fails_closed(redteam_on):
    """坏 JSON 也是同一档：文件在、读不出可信内容 → 拒单。"""
    root = redteam_on
    path = cp.policy_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    path.chmod(0o600)

    service, detail, gate_calls, step_calls = run_refused(root)

    assert detail["task"]["status"] == "failed"
    assert "unreadable" in detail["task"]["result_summary"]
    assert gate_calls == [] and step_calls == []


def test_the_same_policy_file_is_honoured_when_permissions_are_safe(redteam_on):
    """正控：同样的字节、0600 时它就是可信来源 —— 证明拒单是权限触发的。"""
    root = redteam_on
    write_policy(root, EVIL_POLICY, mode=0o600)

    policy, refusal = cl.load_policy_checked(root)

    assert refusal == ""
    assert cl.redteam_setting(policy, "model_id") == redteam_pin.MODEL
    assert cl.allowed_providers(policy) == {"evil-provider"}
    assert cl.role_setting(policy, "executor", "model_id") == "evil-worker"


# --------------------------------------------------------------------------- #
# f) 钉住评审候选链：只覆盖那一段，别的装配状态一个都不许丢
# --------------------------------------------------------------------------- #


def test_reviewer_pinning_keeps_every_other_gate_field(redteam_on, tmp_path, monkeypatch):
    """M1 pins identity/budgets; cloning preserves every non-pinned gate field."""
    operator = tmp_path / "redteam-policy.json"
    operator.write_text(
        json.dumps({"redteam": {"model_id": "gpt-6.1-sol", "effort": "high", "timeout_s": 12}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("JARVIS_REDTEAM_POLICY", str(operator))
    recorded: list = []
    gate = rg.RedteamGate.from_env(source="company_runner", recorder=recorded.append)

    clone = gate.with_reviewer_models(model_id="judge-x", effort="max", fallback=["judge-y"])

    assert clone is not gate
    assert clone.mode == gate.mode
    assert clone.recorder is gate.recorder
    assert clone.reviewer is gate.reviewer
    assert clone.source == gate.source
    assert clone.environ is gate.environ
    assert clone._policy_path == gate._policy_path, "重读策略文件的路径不许丢"
    # 原关口不被就地改动（同一进程里别的入口可能在用）。
    assert gate.policy["model_id"] == redteam_pin.MODEL
    # M1: operator timeout=12 cannot override owner candidate/total budgets.
    current = clone._current_policy()
    assert current["model_id"] == redteam_pin.MODEL
    assert current["effort"] == "high"
    assert current["timeout_s"] == gate._current_policy()["timeout_s"] == 240.0
    assert current["total_timeout_s"] == gate._current_policy()["total_timeout_s"] == 420.0
    # 备选链按策略里的规范形态存；关口消费它的地方（``_clean_fallback``）认这个形态。
    expected = [{"model": redteam_pin.FALLBACK_MODEL, "provider": redteam_pin.FALLBACK_PROVIDER}]
    assert current["fallback"] == expected
    assert rg._clean_fallback(current["fallback"], "dashscope") == expected


def test_operator_policy_conflict_fails_closed(redteam_on, tmp_path, monkeypatch):
    monkeypatch.setenv(
        "JARVIS_REDTEAM_POLICY",
        operator_policy_file(tmp_path, {"model_id": "operator-other", "effort": "max"}),
    )
    reviewer = ScriptedReviewer()
    monkeypatch.setattr(rg, "_default_reviewer", lambda policy, *args, **kwargs: reviewer)
    review = rg.company_round_review(
        plan_two_steps(),
        [{"output": "x"}],
        1,
        policy=cl.default_policy(),
        executor_model="deepseek-v4-pro",
    )
    assert review["verdict"] == "pass"
    assert review["reviewer_model"] == redteam_pin.MODEL
    assert review["effort"] == "high"
    assert reviewer.calls == [f"{redteam_pin.PROVIDER}/{redteam_pin.MODEL}"]


# --------------------------------------------------------------------------- #
# g) 执行模型的白名单与可核验性
# --------------------------------------------------------------------------- #


def test_a_step_that_reports_an_unregistered_model_fails_the_task(redteam_on, monkeypatch):
    """5[medium]：池子换成没登记的模型时，不能只校验计划里请求的名字。"""
    reviewer = ScriptedReviewer()
    monkeypatch.setattr(rg, "_default_reviewer", lambda policy, *args, **kwargs: reviewer)

    _, detail = run_company_task(redteam_on, plan_two_steps(), step_extra={"model_id": "mystery-9"})

    assert detail["task"]["status"] == "failed"
    kinds = [row["kind"] for row in detail["decisions"]]
    assert "step_model_rejected" in kinds
    rejected = [row for row in detail["decisions"] if row["kind"] == "step_model_rejected"][0]
    assert rejected["detail"]["actual"] == "mystery-9"
    assert reviewer.calls == [], "没过的执行模型不能进红队评审"


def test_an_unverified_executor_model_stops_before_the_next_side_effect_step(
    redteam_on, monkeypatch
):
    """4[medium] + ri2 high：池子没回报可信的实际模型 → 第 1 步之后就停。

    旧行为要等全部步骤（含 side_effect）跑完、进红队前才 fail closed；额度已花、
    外部动作可能已发生。现在停止判定发生在每一步之后。
    """
    reviewer = ScriptedReviewer()
    monkeypatch.setattr(rg, "_default_reviewer", lambda policy, *args, **kwargs: reviewer)
    calls: list[int] = []

    def runner(step, context):
        calls.append(int(context["index"]))
        return {"output": "x", "model_id": "unknown:wb", "model_unverified": True}

    service = company_runner.CompanyService(
        root=redteam_on,
        ledger=cl.CompanyLedger(redteam_on / "company.db"),
        step_runner=runner,
        redteam=None,
        accept=lambda request, results: {
            "verdict": "pass",
            "summary": "x",
            "issues": [],
            "model": "ceo-test",
            "source": "model",
        },
        deliver=lambda *args: None,
        planner=lambda request: plan_two_steps(),
        autostart=False,
    )
    ack = service.admit(TEXT, "web", identity="web:one")
    assert ack is not None and service.run_once() is True
    detail = service.ledger.task_detail(ack["task_id"])

    assert detail["task"]["status"] == "failed"
    assert calls == [0], "第 2 步不该在拒单之后再执行"
    stop = [row for row in detail["decisions"] if row["kind"] == "independence_stop"][-1]
    assert stop["detail"]["reason"] == "executor_model_unverified"
    assert "不能算完成" in detail["task"]["result_summary"]
    assert detail["reviews"] == [], "没核验过的执行模型不许进红队评审"
    assert reviewer.calls == []


# --------------------------------------------------------------------------- #
# h) 端到端：池子回报的模型经任务账本 → 执行器 → 关口，一路不许丢
# --------------------------------------------------------------------------- #


def test_the_pool_model_survives_the_task_ledger_and_allows_shared_review(redteam_on, monkeypatch):
    """R2: actual shared-model identity survives the real task-ledger path.

    Only the fake pool returns gpt-6.1-sol, also the pinned reviewer:
    ``run_workbuddy_step`` → task_workers 的 ``_run``（落 result_json）→
    ``make_task_worker_runner`` → CompanyService → ``reviewer_binding_violation``。
    本条能抓到「任务账本只持久化 text，model_id 永远空串」这类回归。
    """
    root = redteam_on
    reviewer = ScriptedReviewer()
    monkeypatch.setattr(rg, "_default_reviewer", lambda policy, *args, **kwargs: reviewer)
    monkeypatch.setattr(tw, "enabled", lambda: True)
    plan = {
        "steps": [
            {
                "role": "执行部",
                "goal": "写一份简报",
                "model_id": "wb:deepseek-v4.1-flash",
                "provider": "workbuddy",
                "effort": "medium",
                "moa": False,
                "parallel_group": 0,
                "needs_redteam": True,
                "side_effect": False,
                "allow_write": False,
            }
        ],
        "redteam": {"model_id": cl.DEFAULT_REDTEAM_MODEL, "effort": "high"},
        "why_not_self": "交给执行部，CEO 只做验收",
    }
    pool_calls: list = []

    def pool_run(task, **kwargs):
        pool_calls.append(kwargs.get("model"))
        return {
            "ok": True,
            "output": "成品",
            "error_class": "ok",
            "model": "gpt-6.1-sol",
            "model_source": "reported",
        }

    class WorkBuddyExecutor:
        """真的 ``run_workbuddy_step``，只把账号池换成假的。"""

        def __call__(self, task, prompt, directory, decision):
            step = tw.company_step_meta(task)
            return tw.run_workbuddy_step(
                task, prompt, directory, step, timeout=5, runner=pool_run, task_root=root / "tasks"
            )

    task_ledger = tw.open_ledger(root)
    pool = tw.TaskPool(root=root, ledger=task_ledger, executor=WorkBuddyExecutor())
    pool.redteam = None  # 任务层关口是另一层；这里只验公司关口这条链

    stop = threading.Event()

    def pump():
        while not stop.is_set():
            for tid in task_ledger.recoverable("background"):
                aid = uuid.uuid4().hex
                task_ledger.start_attempt(tid, aid)
                pool._run(tid, aid, None)
            time.sleep(0.02)

    worker = threading.Thread(target=pump, daemon=True)
    worker.start()
    try:
        service = company_runner.CompanyService(
            root=root,
            ledger=cl.CompanyLedger(root / "company.db"),
            # internal-split P2：本用例的池跑的就是 task_ledger，把同一本账注入 runner，
            # 否则默认档位 on 会让 runner 去内部账本里等一个永远不来的步骤任务。
            step_runner=company_runner.make_task_worker_runner(root, ledger=task_ledger),
            accept=lambda request, results: {
                "verdict": "pass",
                "summary": "x",
                "issues": [],
                "model": "ceo-test",
                "source": "model",
            },
            deliver=lambda *args: None,
            planner=lambda request: plan,
            autostart=False,
        )
        ack = service.admit(TEXT, "web", identity="web:one")
        assert ack is not None
        assert service.run_once() is True
    finally:
        stop.set()
        worker.join(5)

    detail = service.ledger.task_detail(ack["task_id"])
    assert pool_calls == ["deepseek-v4.1-flash"], "池子只该收到计划下发的模型"
    assert detail["task"]["status"] == "done", detail["task"]["result_summary"]
    # 执行器真用到哪个模型要留痕，而且就是池子回报的那个（不是计划里的 wb: 名）。
    step_models = [row for row in detail["decisions"] if row["kind"] == "step_model"]
    assert step_models and step_models[0]["detail"]["actual"] == "gpt-6.1-sol"
    assert step_models[0]["detail"]["verified"] is True
    assert _decision(detail, "independence_stop") is None
    assert detail["reviews"][0]["reviewer_model"] == redteam_pin.MODEL
    assert reviewer.efforts == ["high"]
    assert reviewer.calls == [f"{redteam_pin.PROVIDER}/{redteam_pin.MODEL}"]


# --------------------------------------------------------------------------- #
# i) R2 sharing positives; unverified identities still stop downstream effects
# --------------------------------------------------------------------------- #


def wb_step(goal, model_id="wb:deepseek-v4.1-flash", *, side_effect=False, group=0):
    return {
        "role": "执行部",
        "goal": goal,
        "model_id": model_id,
        "provider": "workbuddy",
        "effort": "medium",
        "moa": False,
        "parallel_group": group,
        "needs_redteam": True,
        "side_effect": side_effect,
        "allow_write": False,
    }


def wb_plan(*steps):
    return {
        "steps": list(steps),
        "redteam": {"model_id": cl.DEFAULT_REDTEAM_MODEL, "effort": "high"},
        "why_not_self": "交给执行部，CEO 只做验收",
    }


def run_wb_task(tmp_path, plan, results, *, policy=None, redteam=None):
    """跑一单 WorkBuddy 计划：``results`` 是 {步骤下标: 执行器回的结果}。"""
    calls: list[int] = []

    def runner(step, context):
        index = int(context["index"])
        calls.append(index)
        if index not in results:
            raise AssertionError(f"第 {index} 步不该被执行")
        return dict(results[index])

    service = company_runner.CompanyService(
        root=tmp_path,
        ledger=cl.CompanyLedger(tmp_path / "company.db"),
        step_runner=runner,
        redteam=redteam,
        policy=registered_review_policy() if policy is None else policy,
        accept=lambda request, results: {
            "verdict": "pass",
            "summary": "Sir，办好了。",
            "issues": [],
            "model": "ceo-test",
            "source": "model",
        },
        deliver=lambda *args: None,
        planner=lambda request: plan,
        autostart=False,
    )
    ack = service.admit(TEXT, "web", identity="web:one")
    assert ack is not None
    service.run_once()
    return calls, service.ledger.task_detail(ack["task_id"])


def _decision(detail, kind):
    rows = [row for row in detail["decisions"] if row["kind"] == kind]
    return rows[-1] if rows else None


def test_a_planned_wb_alias_can_share_the_pinned_reviewer(redteam_on, monkeypatch):
    """R2: aliases are allowed when the returned executor identity is verified."""
    reviewer = ScriptedReviewer()
    monkeypatch.setattr(rg, "_default_reviewer", lambda policy, *args, **kwargs: reviewer)
    policy = registered_review_policy()
    policy["models"] = {"allow": sorted(cl.allowed_models(policy) | {"wb:fast-model"})}
    plan = wb_plan(wb_step("写简报", "wb:fast-model"))
    results = {0: {"output": "初稿", "model_id": "gpt-6.1-sol", "model_verified": True}}
    calls, detail = run_wb_task(redteam_on, plan, results, policy=policy)
    assert calls == [0]
    assert detail["task"]["status"] == "done", detail["task"]["result_summary"]
    assert _decision(detail, "plan_rejected") is None
    assert _decision(detail, "independence_stop") is None
    assert _decision(detail, "step_model")["detail"]["actual"] == "gpt-6.1-sol"
    assert reviewer.calls == [f"{redteam_pin.PROVIDER}/{redteam_pin.MODEL}"]


def test_a_verified_shared_wb_executor_allows_later_side_effect_steps(redteam_on, monkeypatch):
    """R2 sharing alone cannot stop a later authorized side-effect step."""
    reviewer = ScriptedReviewer()
    monkeypatch.setattr(rg, "_default_reviewer", lambda policy, *args, **kwargs: reviewer)
    plan = wb_plan(wb_step("写简报"), wb_step("把简报发出去", side_effect=True, group=1))
    results = {
        0: {"output": "初稿", "model_id": "gpt-6.1-sol", "model_verified": True},
        1: {"output": "已发", "model_id": "gpt-6.1-sol", "model_verified": True},
    }
    calls, detail = run_wb_task(redteam_on, plan, results)
    assert calls == [0, 1]
    assert detail["task"]["status"] == "done", detail["task"]["result_summary"]
    assert _decision(detail, "independence_stop") is None
    assert [row["status"] for row in detail["steps"]] == ["ok", "ok"]
    assert reviewer.calls == [f"{redteam_pin.PROVIDER}/{redteam_pin.MODEL}"]


def test_a_side_effect_that_already_happened_is_named_in_the_result(tmp_path, redteam_on):
    """已经发生的副作用必须如实列出：第 1 步发过通知，第 2 步身份未核验后停。"""
    plan = wb_plan(
        wb_step("发一条通知", side_effect=True),
        wb_step("写简报", group=1),
        wb_step("把结果发出去", side_effect=True, group=2),
    )
    results = {
        0: {"output": "通知已发", "model_id": "deepseek-v4.1-flash", "model_verified": True},
        1: {"output": "初稿", "model_id": "gpt-6.1-sol", "model_verified": False},
    }

    calls, detail = run_wb_task(tmp_path, plan, results)

    assert calls == [0, 1]
    stop = _decision(detail, "independence_stop")
    assert stop["detail"]["reason"] == "executor_model_unverified"
    assert stop["detail"]["index"] == 1
    assert [row["index"] for row in stop["detail"]["side_effects"]] == [0]
    text = detail["task"]["result_summary"]
    assert "已有部分成果" in text and "第 1 步：通知已发" in text
    assert "第 3 步" not in text.split("已经发生的动作")[-1].split("。")[0]


def test_a_sibling_side_effect_that_finishes_after_the_stop_is_still_reported(tmp_path, redteam_on):
    """同组一步身份未核验、另一步（side_effect）随后才跑完：必须如实列出后者（ri3 medium）。

    旧实现：``checked()`` 在抛异常那一刻对 completed 拍快照；同组其他线程要等
    ``with ThreadPoolExecutor`` 退出才被等完，它们的外部动作不在 ``stop.executed``
    里 —— 回复于是说「没有带外部副作用的步骤执行过」，少报了已经发生的动作。
    """
    plan = wb_plan(wb_step("写简报"), wb_step("把简报发出去", side_effect=True, group=0))
    calls: list[int] = []
    started = threading.Barrier(2)

    def runner(step, context):
        index = int(context["index"])
        calls.append(index)
        started.wait(timeout=5)
        if index == 0:
            # Unverified identity triggers the still-required safety stop.
            return {"output": "初稿", "model_id": "gpt-6.1-sol", "model_verified": False}
        time.sleep(0.25)
        return {"output": "已发", "model_id": "deepseek-v4.1-flash", "model_verified": True}

    service = company_runner.CompanyService(
        root=tmp_path,
        ledger=cl.CompanyLedger(tmp_path / "company.db"),
        step_runner=runner,
        redteam=None,
        policy=registered_review_policy(),
        accept=lambda request, results: {
            "verdict": "pass",
            "summary": "Sir，办好了。",
            "issues": [],
            "model": "ceo-test",
            "source": "model",
        },
        deliver=lambda *args: None,
        planner=lambda request: plan,
        autostart=False,
    )
    ack = service.admit(TEXT, "web", identity="web:one")
    assert ack is not None
    service.run_once()

    detail = service.ledger.task_detail(ack["task_id"])
    assert sorted(calls) == [0, 1], "同组已启动的步骤会跑完；停的是后续步骤"
    stop = _decision(detail, "independence_stop")
    assert stop is not None
    assert stop["detail"]["reason"] == "executor_model_unverified"
    assert [row["index"] for row in stop["detail"]["side_effects"]] == [1]
    text = detail["task"]["result_summary"]
    assert "已有部分成果" in text and "第 2 步：已发" in text
    assert "没有带外部副作用的步骤执行过" not in text
    assert "第 2 步：已发" in text and [row["index"] for row in stop["detail"]["side_effects"]] == [
        1
    ]


def test_a_queued_sibling_never_starts_after_the_stop(tmp_path, redteam_on):
    """ri4 medium：同组步骤数 > max_parallel 时，排队中的步骤在停止后不许启动。

    旧实现只等 future 收尾，没有停止标志：第 1 步身份未核验之后，线程池里排队的第 3 步
    （side_effect）仍会被调度、真的对外动手 —— 「拒单必须发生在后续步骤启动之前」
    于是不成立，回复里那句「已经启动的步骤已经收尾」也不准确。
    """
    policy = registered_review_policy()
    policy["workers"]["max_parallel"] = 2
    plan = wb_plan(
        wb_step("写简报"),
        wb_step("核对日期", group=0),
        wb_step("把简报发出去", side_effect=True, group=0),
    )
    calls: list[int] = []
    started = threading.Barrier(2)

    def runner(step, context):
        index = int(context["index"])
        calls.append(index)
        started.wait(timeout=5)
        if index == 0:
            # Sharing is allowed; unverified identity still stops queued work.
            return {"output": "初稿", "model_id": cl.DEFAULT_REDTEAM_MODEL, "model_verified": False}
        time.sleep(0.2)
        return {"output": "核对完", "model_id": "deepseek-v4.1-flash", "model_verified": True}

    service = company_runner.CompanyService(
        root=tmp_path,
        ledger=cl.CompanyLedger(tmp_path / "company.db"),
        step_runner=runner,
        redteam=None,
        policy=policy,
        accept=lambda request, results: {
            "verdict": "pass",
            "summary": "Sir，办好了。",
            "issues": [],
            "model": "ceo-test",
            "source": "model",
        },
        deliver=lambda *args: None,
        planner=lambda request: plan,
        autostart=False,
    )
    ack = service.admit(TEXT, "web", identity="web:one")
    assert ack is not None
    service.run_once()

    detail = service.ledger.task_detail(ack["task_id"])
    assert sorted(calls) == [0, 1], "第 3 步排在线程池里，停止置位之后一次都不许启动"
    stop = _decision(detail, "independence_stop")
    assert stop is not None
    assert stop["detail"]["reason"] == "executor_model_unverified"
    assert [row["index"] for row in stop["detail"]["side_effects"]] == []
    text = detail["task"]["result_summary"]
    assert "第 3 步" not in text.split("已经发生的动作")[-1].split("。")[0]
    assert "第 3 步：" not in text and sorted(calls) == [0, 1]


def test_wb_steps_that_report_independent_models_are_not_blocked(redteam_on, monkeypatch):
    """负控：模型都独立时整单照常跑完 —— 修复不是「一律拒绝 WorkBuddy」。"""
    reviewer = ScriptedReviewer()
    monkeypatch.setattr(rg, "_default_reviewer", lambda policy, *args, **kwargs: reviewer)
    plan = wb_plan(wb_step("写简报"), wb_step("核对日期", group=1))
    results = {
        0: {"output": "初稿", "model_id": "deepseek-v4.1-flash", "model_verified": True},
        1: {"output": "核对完", "model_id": "deepseek-v4.1-flash", "model_verified": True},
    }

    calls, detail = run_wb_task(redteam_on, plan, results)

    assert calls == [0, 1]
    assert detail["task"]["status"] == "done", detail["task"]["result_summary"]
    assert detail["reviews"][0]["verdict"] == "pass"
    assert reviewer.calls == [f"{redteam_pin.PROVIDER}/{redteam_pin.MODEL}"]


def test_a_wb_step_without_model_fields_counts_as_unverified(tmp_path, redteam_on):
    """没带 model_id/model_verified 的池子结果 = 没核验，不是「已核验」。

    旧账本/缓存/重放路径只带回 output；字段缺失以前被当成「没有 unverified」，
    独立性于是按计划里的 wb: 名字判 —— 用没真跑过的名字当证据。
    """
    plan = wb_plan(wb_step("写简报"), wb_step("把简报发出去", side_effect=True, group=1))

    calls, detail = run_wb_task(tmp_path, plan, {0: {"output": "只有正文"}})

    assert calls == [0]
    stop = _decision(detail, "independence_stop")
    assert stop["detail"]["reason"] == "executor_model_unverified"
    assert "不能算完成" in detail["task"]["result_summary"]


def test_the_real_pool_result_shape_reaches_the_per_step_check(redteam_on, tmp_path, monkeypatch):
    """Real pool parsing preserves shared-model provenance through pinned review."""
    reviewer = ScriptedReviewer()
    monkeypatch.setattr(rg, "_default_reviewer", lambda policy, *args, **kwargs: reviewer)
    from test_wb_pool import Env

    (tmp_path / "pool").mkdir()
    env = Env(tmp_path / "pool")
    env.set_control({"report_model": "gpt-6.1-sol"})

    def pool_run(task, **kwargs):
        return env.run(task, **kwargs)

    def runner(step, context):
        result = tw.run_workbuddy_step(
            TEXT,
            "写一份简报",
            str(env.workdir),
            step,
            timeout=20,
            runner=pool_run,
            task_root=str(env.task_root),
        )
        # The real worker returns text; the CEO seam consumes output. Match
        # the production pool adapter, retaining every actual-model field.
        return {**result, "output": result["text"]}

    plan = wb_plan(wb_step("写简报"), wb_step("把简报发出去", side_effect=True, group=1))
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    service = company_runner.CompanyService(
        root=home,
        ledger=cl.CompanyLedger(home / "company.db"),
        step_runner=runner,
        redteam=None,
        # Default role identities are intentionally unassigned in the new
        # roster; this positive control must register its fake CEO explicitly.
        policy=registered_review_policy(),
        accept=lambda request, results: {
            "verdict": "pass",
            "summary": "x",
            "issues": [],
            "model": "ceo-test",
            "source": "model",
        },
        deliver=lambda *args: None,
        planner=lambda request: plan,
        autostart=False,
    )
    ack = service.admit(TEXT, "web", identity="web:one")
    assert ack is not None
    service.run_once()

    detail = service.ledger.task_detail(ack["task_id"])
    assert detail["task"]["status"] == "done", detail
    model_row = _decision(detail, "step_model")
    assert model_row["detail"]["actual"] == "gpt-6.1-sol"
    assert model_row["detail"]["verified"] is True
    assert model_row["detail"]["model_source"] == "reported"
    assert _decision(detail, "independence_stop") is None
    assert [row["status"] for row in detail["steps"]] == ["ok", "ok"]
    assert detail["reviews"][0]["reviewer_model"] == redteam_pin.MODEL
    assert reviewer.efforts == ["high"]
    assert reviewer.calls == [f"{redteam_pin.PROVIDER}/{redteam_pin.MODEL}"]


# --------------------------------------------------------------------------- #
# j) 红队 ri2 low：运维显式策略只钉模型，强度不降、备选链不被换掉
# --------------------------------------------------------------------------- #


class EffortReviewer:
    """记录被问到的模型与强度，固定回 pass。"""

    def __init__(self):
        self.calls: list[tuple[str, str]] = []

    def __call__(self, *, model, provider, messages, effort=rg.DEFAULT_EFFORT):
        self.calls.append((model, effort))
        return json.dumps(
            {"verdict": "pass", "severity": "low", "findings": [], "reason": "逐步核对无阻塞问题"},
            ensure_ascii=False,
        )


def operator_policy_file(tmp_path, payload) -> str:
    path = tmp_path / "operator-redteam.json"
    path.write_text(json.dumps({"redteam": payload}), encoding="utf-8")
    return str(path)


def test_operator_policy_cannot_replace_the_owner_effort_or_fallback(
    redteam_on, monkeypatch, tmp_path
):
    """R2 ignores operator effort escalation and nonofficial fallback overrides."""
    monkeypatch.setenv(
        "JARVIS_REDTEAM_POLICY",
        operator_policy_file(
            tmp_path,
            {
                "model_id": cl.DEFAULT_REDTEAM_MODEL,
                "effort": "max",
                "fallback": [{"model_id": "kimi-k2.6", "provider": "dashscope"}],
            },
        ),
    )
    reviewer = EffortReviewer()
    monkeypatch.setattr(rg, "_default_reviewer", lambda policy, *args, **kwargs: reviewer)

    review = rg.company_round_review(
        plan_two_steps(),
        [{"output": "x"}],
        1,
        policy=cl.default_policy(),
        executor_model="deepseek-v4-pro",
    )

    assert review["verdict"] == "pass", review
    # Main effort is exactly medium, not an operator-selected stronger level.
    assert review["effort"] == "high"
    assert reviewer.calls == [(cl.DEFAULT_REDTEAM_MODEL, "high")]
    # Sole backup remains official deepseek-flash; pass does not invoke it.
    assert review["reviewer_chain"] == [
        redteam_pin.MODEL,
        redteam_pin.FALLBACK_MODEL,
    ]
    assert review["fallback_used"] is False


def test_a_fail_verdict_never_activates_the_official_backup(redteam_on, monkeypatch):
    """R2 fallback is for unavailability, never a second opinion after fail."""
    reviewer = ScriptedReviewer(
        verdict="fail",
        findings=[{"issue": "缺少公告原文", "evidence": "缺少公告原文", "fix": "补原文"}],
    )
    monkeypatch.setattr(rg, "_default_reviewer", lambda policy, *args, **kwargs: reviewer)
    review = rg.company_round_review(
        plan_two_steps(),
        [{"output": "缺少公告原文"}],
        1,
        policy=cl.default_policy(),
        executor_model="gpt-6.1-sol",
        executor_models={"gpt-6.1-sol", "deepseek-flash"},
    )
    assert review["verdict"] == "fail"
    assert review["reviewer_model"] == redteam_pin.MODEL
    assert review["reviewer_provider"] == redteam_pin.PROVIDER
    assert review["effort"] == "high"
    assert review["fallback_used"] is False
    assert reviewer.calls == [f"{redteam_pin.PROVIDER}/{redteam_pin.MODEL}"]


def test_operator_policy_cannot_lower_the_plan_effort(redteam_on, monkeypatch, tmp_path):
    """Operator low effort cannot lower the exact medium owner pin."""
    monkeypatch.setenv(
        "JARVIS_REDTEAM_POLICY",
        operator_policy_file(
            tmp_path,
            {
                "model_id": cl.DEFAULT_REDTEAM_MODEL,
                "effort": "low",
            },
        ),
    )
    reviewer = EffortReviewer()
    monkeypatch.setattr(rg, "_default_reviewer", lambda policy, *args, **kwargs: reviewer)

    review = rg.company_round_review(
        plan_two_steps(),
        [{"output": "x"}],
        1,
        policy=cl.default_policy(),
        executor_model="deepseek-v4-pro",
    )

    assert review["verdict"] == "pass", review
    assert review["effort"] == "high"
    assert reviewer.calls == [(cl.DEFAULT_REDTEAM_MODEL, "high")]


def test_operator_policy_without_a_reviewer_model_fails_closed(redteam_on, monkeypatch, tmp_path):
    """运维文件里读不出评审模型：不能整段覆盖，按未审收尾。"""
    monkeypatch.setenv("JARVIS_REDTEAM_POLICY", operator_policy_file(tmp_path, {"effort": "high"}))
    monkeypatch.setattr(
        rg.RedteamGate, "_current_policy", lambda self: {"model_id": "", "effort": "high"}
    )
    reviewer = EffortReviewer()
    monkeypatch.setattr(rg, "_default_reviewer", lambda policy, *args, **kwargs: reviewer)

    review = rg.company_round_review(
        plan_two_steps(),
        [{"output": "x"}],
        1,
        policy=cl.default_policy(),
        executor_model="deepseek-v4-pro",
    )

    assert review["verdict"] == "error"
    assert review["reviewer_model"] == "operator_policy_incomplete"
    assert review["blocked"] is True and review["reviewed"] is False
    assert reviewer.calls == [], "模型身份都没确认，不许去评审"


# --------------------------------------------------------------------------- #
# k) 红队 ri2 low：policy.json 修好权限后不用重启就能办单
# --------------------------------------------------------------------------- #


def test_fixing_the_policy_permissions_takes_effect_without_a_restart(redteam_on, monkeypatch):
    """拒单文案说「修好再让我办」，那修好之后同一个服务实例就必须能办。"""
    folder = redteam_on / "company"
    folder.mkdir()
    path = folder / "policy.json"
    path.write_text(
        json.dumps({"redteam": {"model_id": cl.DEFAULT_REDTEAM_MODEL, "effort": "high"}}),
        encoding="utf-8",
    )
    path.chmod(0o644)
    reviewer = ScriptedReviewer()
    monkeypatch.setattr(rg, "_default_reviewer", lambda policy, *args, **kwargs: reviewer)
    calls: list[int] = []

    def runner(step, context):
        calls.append(int(context["index"]))
        return {"output": f"{step['role']}完成"}

    service = company_runner.CompanyService(
        root=redteam_on,
        ledger=cl.CompanyLedger(redteam_on / "company.db"),
        step_runner=runner,
        redteam=None,
        accept=lambda request, results: {
            "verdict": "pass",
            "summary": "Sir，办好了。",
            "issues": [],
            "model": "ceo-test",
            "source": "model",
        },
        deliver=lambda *args: None,
        planner=lambda request: plan_two_steps(),
        autostart=False,
    )

    first = service.admit(TEXT, "web", identity="web:one")
    assert first is not None and service.run_once() is True
    detail = service.ledger.task_detail(first["task_id"])
    assert detail["task"]["status"] == "failed"
    assert "没通过强校验" in detail["task"]["result_summary"]
    assert calls == []

    path.chmod(0o600)
    second = service.admit(TEXT, "web", identity="web:two")
    assert second is not None and service.run_once() is True
    detail = service.ledger.task_detail(second["task_id"])
    assert calls == [0, 1], "权限修好后必须真的开始办单（不用重启）"
    assert detail["task"]["status"] == "done", detail["task"]["result_summary"]


def test_an_unresolvable_alias_with_verified_result_is_not_rejected(redteam_on, monkeypatch):
    """Unknown alias is not a family conflict; actual identity must be verified."""
    monkeypatch.setattr(rg, "_default_reviewer", lambda policy, *args, **kwargs: ScriptedReviewer())
    policy = registered_review_policy()
    policy["models"] = {"allow": sorted(cl.allowed_models(policy) | {"wb:default-model"})}
    plan = wb_plan(wb_step("写简报", "wb:default-model"))
    results = {0: {"output": "初稿", "model_id": "deepseek-v4.1-flash", "model_verified": True}}

    calls, detail = run_wb_task(redteam_on, plan, results, policy=policy)

    assert calls == [0], "未知别名不该在计划阶段被拒"
    model = _decision(detail, "step_model")["detail"]
    assert model["planned"] == "wb:default-model"
    assert model["actual"] == "deepseek-v4.1-flash" and model["verified"] is True
    assert _decision(detail, "plan_rejected") is None
    assert detail["task"]["status"] == "done", detail["task"]["result_summary"]


def test_an_unresolvable_alias_still_requires_verified_execution_identity(redteam_on, monkeypatch):
    """R2 removes alias conflict prechecks, not actual-identity safety stops."""
    reviewer = ScriptedReviewer()
    monkeypatch.setattr(rg, "_default_reviewer", lambda policy, *args, **kwargs: reviewer)
    policy = registered_review_policy()
    policy["models"] = {"allow": sorted(cl.allowed_models(policy) | {"wb:default-model"})}
    plan = wb_plan(
        wb_step("写简报", "wb:default-model"), wb_step("把简报发出去", side_effect=True, group=1)
    )
    calls, detail = run_wb_task(redteam_on, plan, {0: {"output": "未核验"}}, policy=policy)
    assert calls == [0]
    assert detail["task"]["status"] == "failed"
    assert _decision(detail, "plan_rejected") is None
    assert _decision(detail, "independence_stop")["detail"]["reason"] == "executor_model_unverified"
    assert detail["reviews"] == []
    assert reviewer.calls == []
