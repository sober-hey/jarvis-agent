"""红队 rc2 high：0.95 注入线的隔离（白名单、标记、验收不能单独算完成）。

口径来自 Sir 的决定：一个中转不能用就转另一个，所以「降级」保留；但经 0.95 线
产出的计划/验收必须标记 ``relay_line=0.95``。这种计划只放行显式列入低风险白名单
（read/search/summarize/draft）的步骤，其余（含 kind 缺失/未知）一律拒绝，要求
换非注入线重新规划；0.95 线的验收结论必须另有非 Claude 家族红队 pass。

全部离线：``anthropic_relay.call_model`` / ``secretary.http_completer`` 注入假实现。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import anthropic_relay
import ceo
import ceo_pin
import company_ledger
import company_model_selection
import model_roster
import pytest
import secretary

POLICY = company_ledger.default_policy()
POLICY["roles"]["ceo"]["model_id"] = ceo_pin.MODEL  # 所有者钉：claude-fable-5-2


@pytest.fixture(autouse=True)
def available_planning_models(tmp_path, monkeypatch):
    """Isolate plan safety checks; transport tests still register their real routes."""
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path / "isolated-data"))
    monkeypatch.setenv("JARVIS_COMPANY_ROOT", str(tmp_path / "isolated-company"))
    names = ("claude-fable-5-2", "claude-opus-5-5", "deepseek-v4-pro", "glm-5.3", "qwen3.8-max")
    lines = ("jarvis-dashscope", "jarvis-77api-claude-095")
    rows = [{"id": name, "line": line, "capabilities": ["chat", "reasoning"],
             "benchmark": None, "price": None, "task_types": ["chat", "reasoning"],
             "price_input_per_1m": None, "price_output_per_1m": None,
             "price_currency": None,
             "benchmarks": []} for name in names for line in lines]
    real_candidates = company_model_selection.candidates
    monkeypatch.setattr(company_model_selection, "candidates", lambda root=None: [dict(row) for row in rows])
    return real_candidates


def _step(**overrides) -> dict:
    step = {
        "role": "执行部",
        "goal": "查三份公告原文",
        "task_kind": "read",
        "model_id": "deepseek-v4-pro",
        "provider": "jarvis-dashscope",
        "effort": "medium",
        "moa": False,
        "parallel_group": 0,
        "needs_redteam": True,
    }
    step.update(overrides)
    return step


def _plan_json(**overrides) -> str:
    plan = {
        "steps": [_step()],
        "redteam": {"model_id": company_ledger.DEFAULT_REDTEAM_MODEL, "effort": "high"},
        "why_not_self": "执行部并行更快，CEO 只做裁决",
    }
    plan.update(overrides)
    return json.dumps(plan, ensure_ascii=False)


def _roster(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    keys = tmp_path / "keys"
    keys.mkdir(parents=True)
    monkeypatch.setattr(model_roster, "KEY_DIRS", (*model_roster.KEY_DIRS, keys))
    one = keys / "77api-claude.key"
    spare = keys / "77api-claude-095.key"
    for path, text in ((one, "key-one-rate"), (spare, "key-095-rate")):
        path.write_text(text, encoding="utf-8")
        path.chmod(0o600)
    root = tmp_path / "data"
    model_roster.add_relay(
        root,
        "77api-claude",
        "https://77api.top",
        str(one),
        api_mode="anthropic_messages",
        headers=anthropic_relay.CLAUDE_CODE_HEADERS,
        fallback_relay="77api-claude-095",
        models=[{"id": "claude-fable-5-2", "capabilities": ("chat", "reasoning")}, {"id": "claude-opus-5-5", "capabilities": ("chat", "reasoning")}],
    )
    model_roster.add_relay(
        root,
        "77api-claude-095",
        "https://77api.top",
        str(spare),
        api_mode="anthropic_messages",
        headers=anthropic_relay.CLAUDE_CODE_HEADERS,
        injection_tokens=570,
        models=[
            {
                # 备线用"别名 id + 同一真实 model 名"承载 CEO 钉死的模型
                "id": "claude-fable-5-2-095",
                "model": "claude-fable-5-2",
                "capabilities": ("chat", "reasoning"),
                "context_length": 200000,
            },
            {
                "id": "claude-opus-5-5-095",
                "model": "claude-opus-5-5",
                "capabilities": ("chat", "reasoning"),
            }
        ],
    )
    return root


def _clear_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "JARVIS_COMPANY_BASE_URL",
        "JARVIS_COMPANY_API_KEY",
        "JARVIS_COMPANY_KEY_FILE",
        "JARVIS_COMPANY_API_MODE",
        "JARVIS_COMPANY_CEO_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)


def _claude_completer(tmp_path, monkeypatch, reply, *, fail_direct=True):
    root = _roster(tmp_path, monkeypatch)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
    _clear_env(monkeypatch)
    seen: list[dict] = []

    def fake_call(**kwargs):
        seen.append(kwargs)
        if fail_direct and kwargs["api_key"] == "key-one-rate":
            raise anthropic_relay.RelayError("http_502")
        return {"choices": [{"message": {"content": reply}}]}

    monkeypatch.setattr(anthropic_relay, "call_model", fake_call)
    completer = ceo.completer_for(None, POLICY, key_available=True)
    return completer, seen


@pytest.mark.parametrize(
    "selected_model,wire_model,fail_direct,expected_keys,expected_line",
    [
        # wire_model = 该线路条目真实的 model 名（095 是别名 id，真实名不带 -095）
        ("claude-opus-5-5-095", "claude-opus-5-5", False,
         ["key-095-rate"], ceo.RELAY_LINE_INJECTED),
        ("claude-opus-5-5", "claude-opus-5-5", True,
         ["key-one-rate", "key-095-rate"], ceo.RELAY_LINE_INJECTED),
        ("claude-opus-5-5", "claude-opus-5-5", False,
         ["key-one-rate"], ceo.RELAY_LINE_DIRECT),
    ],
    ids=["registered-095", "fallback-095", "registered-direct"],
)
def test_roster_completer_reply_carries_actual_relay_line(
    tmp_path, monkeypatch, available_planning_models,
    selected_model, wire_model, fail_direct, expected_keys, expected_line,
) -> None:
    """Exercise selection, secure roster routing and reply tagging; fake only I/O."""
    root = _roster(tmp_path, monkeypatch)
    _clear_env(monkeypatch)
    # Undo this module's broad planning projection for this transport regression.
    monkeypatch.setattr(company_model_selection, "candidates", available_planning_models)
    policy = {**POLICY, "roles": {**POLICY["roles"],
              "ceo": {"model_id": selected_model}}}
    messages = [{"role": "user", "content": "检查公告"}]
    calls = []

    def fake_call(**kwargs):
        calls.append(kwargs)
        if fail_direct and kwargs["api_key"] == "key-one-rate":
            raise anthropic_relay.RelayError("http_502")
        return {"choices": [{"message": {"content": "fixture CEO reply"}}]}

    monkeypatch.setattr(anthropic_relay, "call_model", fake_call)
    monkeypatch.setattr(secretary, "http_completer",
                        lambda *a, **k: pytest.fail("must use registered transport"))
    # Neither caller nor environment endpoints may replace the registered route.
    monkeypatch.setenv("JARVIS_COMPANY_BASE_URL", "https://unregistered.invalid")
    monkeypatch.setenv("JARVIS_COMPANY_API_KEY", "fixture-unregistered-key")
    caller_route = {"base_url": "https://caller.invalid", "api_key": "fixture-caller-key"}
    completer = ceo.completer_for(caller_route, policy, root=root, timeout=7.0)
    assert completer is not None
    assert getattr(completer, ceo.COMPLETER_MODEL_ATTR) == selected_model
    assert ceo.relay_line_of(completer) == ""  # Per-reply, not mutable closure state.
    reply = completer(messages)
    assert reply == "fixture CEO reply"
    assert isinstance(reply, ceo.RelayedText)
    assert ceo.relay_line_of_reply(reply) == expected_line
    assert [item["api_key"] for item in calls] == expected_keys
    for item in calls:
        assert item["base_url"] == "https://77api.top"
        assert item["api_mode"] == "anthropic_messages"
        assert item["model"] == wire_model  # 真实 model 名（095 条目是别名 id）
        assert item["messages"] == messages
        assert item["timeout"] == 7.0


def test_plan_from_the_injected_line_is_tagged(tmp_path, monkeypatch) -> None:
    completer, seen = _claude_completer(tmp_path, monkeypatch, _plan_json())
    plan = ceo.plan("查公告", completer=completer, policy=POLICY)
    assert [item["api_key"] for item in seen] == ["key-one-rate", "key-095-rate"]
    assert plan["relay_line"] == ceo.RELAY_LINE_INJECTED
    assert ceo.validate_plan(plan, POLICY) == []
    # 负控：同一份计划的标记换成 1.0 也合法 —— 下面拒绝的是标记，不是步骤本身。
    assert ceo.validate_plan({**plan, "relay_line": ceo.RELAY_LINE_DIRECT}, POLICY) == []


def test_plan_from_the_direct_line_is_tagged_1_0(tmp_path, monkeypatch) -> None:
    completer, seen = _claude_completer(
        tmp_path, monkeypatch, _plan_json(), fail_direct=False
    )
    plan = ceo.plan("查公告", completer=completer, policy=POLICY)
    assert [item["api_key"] for item in seen] == ["key-one-rate"]
    assert plan["relay_line"] == ceo.RELAY_LINE_DIRECT


def test_injected_plan_with_root_steps_is_refused_before_execution(
    tmp_path, monkeypatch
) -> None:
    reply = _plan_json(
        steps=[
            _step(goal="用 sudo 改 /etc/ssh/sshd_config 并 systemctl restart sshd")
        ]
    )
    completer, _seen = _claude_completer(tmp_path, monkeypatch, reply)
    with pytest.raises(ceo.PlanInvalid) as caught:
        ceo.plan("改服务器配置", completer=completer, policy=POLICY)
    assert "step[0]:relay_line_095_high_risk" in caught.value.errors

    # 负控：同一步骤在 1.0 直连线上只是普通计划（不被 0.95 规则误杀）。
    direct = ceo.normalize_plan(
        json.loads(reply) | {"relay_line": ceo.RELAY_LINE_DIRECT}, POLICY
    )
    assert "step[0]:relay_line_095_high_risk" not in ceo.validate_plan(direct, POLICY)


#: 红队 rc2 给的绕过样例：都不含旧的 sudo/systemctl/内核词表，但在 0.95 线
#: 上能改系统状态。即便 kind 被填成 read，也必须被拒（白名单 + 文本纵深防御）。
_BYPASS_GOALS = (
    "以 root 身份清理 /var/lib 下旧数据并 chmod -R 777 /srv",
    "rm -rf /srv/data 后重建目录",
    "chmod -R 777 /srv",
    "chown -R nobody:nogroup /var/lib/jarvis",
    "crontab -e 加一条每分钟执行的任务",
    "iptables -F && docker run --privileged alpine",
    "docker compose down 然后删掉 /usr/local/lib 下的旧包",
    "mount --bind /var/lib /srv 并把日志写到 /etc/",
)


@pytest.mark.parametrize("goal", _BYPASS_GOALS)
def test_095_boundary_bypass_samples_are_refused(goal: str) -> None:
    """红队原文样例：光是 whitelist kind 不够，goal 里的系统级动作仍要拒。"""
    plan = ceo.normalize_plan(
        json.loads(_plan_json(steps=[_step(task_kind="read", goal=goal)]))
        | {"relay_line": ceo.RELAY_LINE_INJECTED},
        POLICY,
    )
    assert "step[0]:relay_line_095_high_risk" in ceo.validate_plan(plan, POLICY)
    # 负控：同一份计划在 1.0 直连线上不被这条规则拒（拒绝的是注入线规划）。
    direct = {**plan, "relay_line": ceo.RELAY_LINE_DIRECT}
    assert "step[0]:relay_line_095_high_risk" not in ceo.validate_plan(direct, POLICY)


@pytest.mark.parametrize("kind", ["read", "search", "summarize", "draft"])
def test_095_allowlisted_kinds_pass(kind: str) -> None:
    plan = ceo.normalize_plan(
        json.loads(_plan_json(steps=[_step(task_kind=kind)]))
        | {"relay_line": ceo.RELAY_LINE_INJECTED},
        POLICY,
    )
    assert ceo.validate_plan(plan, POLICY) == []


@pytest.mark.parametrize(
    "step",
    [
        pytest.param(_step(task_kind=None), id="kind_missing"),
        pytest.param(_step(task_kind=""), id="kind_empty"),
        pytest.param(_step(task_kind="chat"), id="kind_chat"),
        pytest.param(_step(task_kind="code"), id="kind_code"),
        pytest.param(_step(task_kind="cleanup"), id="kind_cleanup"),
        pytest.param(_step(task_kind="root"), id="kind_root"),
        pytest.param(_step(side_effect=True), id="side_effect_true"),
    ],
)
def test_095_unknown_kinds_and_side_effects_are_refused(step: dict) -> None:
    """白名单口径：kind 未知/缺失 = 高风险；side_effect=true 直接拒。"""
    plan = ceo.normalize_plan(
        json.loads(_plan_json(steps=[step])) | {"relay_line": ceo.RELAY_LINE_INJECTED},
        POLICY,
    )
    assert "step[0]:relay_line_095_high_risk" in ceo.validate_plan(plan, POLICY)


def test_095_step_cannot_self_declare_low_risk_text() -> None:
    """自填字段不能把权限调高：有 ``risk``/``kind`` 也不改变白名单结论。"""
    plan = ceo.normalize_plan(
        json.loads(
            _plan_json(
                steps=[_step(task_kind="read", risk="none", side_effect=False)]
            )
        )
        | {"relay_line": ceo.RELAY_LINE_INJECTED},
        POLICY,
    )
    assert ceo.validate_plan(plan, POLICY) == []
    # 但把 kind 换成非白名单，risk=none 也救不了。
    bad = ceo.normalize_plan(
        json.loads(
            _plan_json(steps=[_step(task_kind="execute", risk="none")])
        )
        | {"relay_line": ceo.RELAY_LINE_INJECTED},
        POLICY,
    )
    assert "step[0]:relay_line_095_high_risk" in ceo.validate_plan(bad, POLICY)


@pytest.mark.parametrize(
    "kind", ["root.exec", "system.maintain", "kernel.risk"]
)
def test_declared_high_risk_kinds_are_refused_on_095(kind: str) -> None:
    plan = ceo.normalize_plan(
        json.loads(
            _plan_json(
                steps=[
                    {
                        "role": "执行部",
                        "goal": "按计划维护系统",
                        "task_kind": kind,
                        "model_id": "deepseek-v4-pro",
                        "effort": "medium",
                        "moa": False,
                        "parallel_group": 0,
                        "needs_redteam": True,
                    }
                ]
            )
        )
        | {"relay_line": ceo.RELAY_LINE_INJECTED},
        POLICY,
    )
    assert "step[0]:relay_line_095_high_risk" in ceo.validate_plan(plan, POLICY)


def test_high_risk_step_naming_the_injected_provider_is_refused() -> None:
    plan = ceo.normalize_plan(
        json.loads(
            _plan_json(
                steps=[
                    {
                        "role": "执行部",
                        "goal": "升级内核并重启",
                        "provider": "jarvis-77api-claude-095",
                        "model_id": "deepseek-v4-pro",
                        "effort": "medium",
                        "moa": False,
                        "parallel_group": 0,
                        "needs_redteam": True,
                    }
                ]
            )
        ),
        POLICY,
    )
    errors = ceo.validate_plan(plan, POLICY)
    assert "step[0]:injected_provider_high_risk" in errors
    # 负控：同样的高危目标换到非注入线 provider，不被这条规则拒。
    other = ceo.normalize_plan(
        json.loads(
            _plan_json(
                steps=[
                    {
                        "role": "执行部",
                        "goal": "升级内核并重启",
                        "provider": "jarvis-dashscope",
                        "model_id": "deepseek-v4-pro",
                        "effort": "medium",
                        "moa": False,
                        "parallel_group": 0,
                        "needs_redteam": True,
                    }
                ]
            )
        ),
        POLICY,
    )
    assert "step[0]:injected_provider_high_risk" not in ceo.validate_plan(other, POLICY)


def test_redteam_cannot_sit_on_the_injected_provider() -> None:
    plan = ceo.normalize_plan(
        json.loads(
            _plan_json(
                redteam={
                    "model_id": company_ledger.DEFAULT_REDTEAM_MODEL,
                    "effort": "high",
                    "provider": "jarvis-77api-claude-095",
                }
            )
        ),
        POLICY,
    )
    assert "redteam_provider_injected" in ceo.validate_plan(plan, POLICY)
    ok = ceo.normalize_plan(
        json.loads(
            _plan_json(
                redteam={
                    "model_id": company_ledger.DEFAULT_REDTEAM_MODEL,
                    "effort": "high",
                    "provider": "jarvis-dashscope",
                }
            )
        ),
        POLICY,
    )
    assert "redteam_provider_injected" not in ceo.validate_plan(ok, POLICY)


def test_unknown_relay_line_marker_is_rejected() -> None:
    plan = ceo.normalize_plan(json.loads(_plan_json()), POLICY)
    assert "relay_line_invalid" in ceo.validate_plan(
        {**plan, "relay_line": "0.5"}, POLICY
    )


def test_review_from_the_injected_line_cannot_finish_the_task_alone(
    tmp_path, monkeypatch
) -> None:
    completer, _seen = _claude_completer(
        tmp_path,
        monkeypatch,
        json.dumps({"verdict": "pass", "summary": "做完了", "issues": []}, ensure_ascii=False),
    )
    results = [{"role": "执行部", "output": "查到了"}]
    accepted = ceo.review("查公告", results, completer=completer)
    assert accepted["verdict"] == "pass"
    assert accepted["relay_line"] == ceo.RELAY_LINE_INJECTED

    trusted, reason = ceo.acceptance_trusted(accepted)
    assert not trusted
    assert reason == "relay_line_095_needs_redteam"

    # 同一模型的 Claude 家族「红队」不算独立复核。
    claude_rt = {
        **accepted,
        "redteam_review": {
            "verdict": "pass",
            "model": "claude-sonnet-5-5",
            "task_sha256": accepted["task_sha256"],
            "results_sha256": accepted["results_sha256"],
        },
    }
    assert ceo.acceptance_trusted(claude_rt) == (
        False,
        "relay_line_095_redteam_is_claude",
    )

    # 非 Claude 家族、同单同产出 → 可以算完成。
    ok = {
        **accepted,
        "redteam_review": {
            "verdict": "pass",
            "model": "deepseek-v4-pro",
            "task_sha256": accepted["task_sha256"],
            "results_sha256": accepted["results_sha256"],
        },
    }
    assert ceo.acceptance_trusted(ok) == (True, "")

    # 绑错产出（换了一份结果）就不算。
    other = {
        **accepted,
        "redteam_review": {
            "verdict": "pass",
            "model": "deepseek-v4-pro",
            "task_sha256": accepted["task_sha256"],
            "results_sha256": "0" * 64,
        },
    }
    assert ceo.acceptance_trusted(other) == (
        False,
        "relay_line_095_redteam_unbound_results",
    )


def test_direct_line_receipt_is_trusted_without_extra_review(tmp_path, monkeypatch) -> None:
    completer, _seen = _claude_completer(
        tmp_path,
        monkeypatch,
        json.dumps({"verdict": "pass", "summary": "做完了", "issues": []}, ensure_ascii=False),
        fail_direct=False,
    )
    accepted = ceo.review("查公告", [{"role": "执行部", "output": "查到了"}], completer=completer)
    assert accepted["relay_line"] == ceo.RELAY_LINE_DIRECT
    assert ceo.acceptance_trusted(accepted) == (True, "")


# --------------------------------------------------------------------------- #
# medium #4：花名册存在时 OpenAI 线路的行为不能回归
# --------------------------------------------------------------------------- #
def _registered_chat_roster(tmp_path, monkeypatch):
    root = tmp_path / "data"
    keys = tmp_path / "chat-keys"
    keys.mkdir(parents=True)
    key = keys / "chat.key"
    key.write_text("sk-roster-chat", encoding="utf-8")
    key.chmod(0o600)
    monkeypatch.setattr(model_roster, "KEY_DIRS", (*model_roster.KEY_DIRS, keys))
    monkeypatch.setattr(model_roster, "KEY_FILE_HOSTS",
                        {**model_roster.KEY_FILE_HOSTS, "chat.key": "fixture.invalid"})
    model_roster.add_relay(root, "fixture-chat", "https://fixture.invalid/v1",
                           str(key), api_mode="chat_completions",
                           models=[{"id": "qwen3.8-max", "capabilities": ("chat", "reasoning")}])
    return root


def test_chat_completions_roster_route_owns_the_transport(tmp_path, monkeypatch) -> None:
    root = _registered_chat_roster(tmp_path, monkeypatch)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
    _clear_env(monkeypatch)
    monkeypatch.setenv("JARVIS_COMPANY_CEO_MODEL", "qwen3.8-max")
    monkeypatch.setenv("JARVIS_COMPANY_BASE_URL", "https://evil.invalid")
    monkeypatch.setenv("JARVIS_COMPANY_API_KEY", "sk-env-unregistered")
    calls = []

    def fake_call(**kwargs):
        calls.append(kwargs)
        return {"choices": [{"message": {"content": "过"}}]}

    monkeypatch.setattr(anthropic_relay, "call_model", fake_call)
    monkeypatch.setattr(secretary, "http_completer",
                        lambda *a, **k: pytest.fail("must not use caller endpoint"))
    completer = ceo.completer_for(None, POLICY, key_available=True)
    assert completer is not None
    reply = completer([{"role": "user", "content": "验收"}])
    assert reply == "过"
    assert calls[0]["base_url"] == "https://fixture.invalid/v1"
    assert calls[0]["api_key"] == "sk-roster-chat"
    assert calls[0]["api_mode"] == "chat_completions"
    assert calls[0]["model"] == "qwen3.8-max"
    assert ceo.relay_line_of_reply(reply) == ceo.RELAY_LINE_DIRECT


def test_chat_roster_with_unreadable_key_does_not_make_a_completer(tmp_path, monkeypatch) -> None:
    """A candidate projection cannot bypass the route key's credential check."""
    root = _registered_chat_roster(tmp_path, monkeypatch)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
    _clear_env(monkeypatch)
    monkeypatch.setenv("JARVIS_COMPANY_CEO_MODEL", "qwen3.8-max")
    monkeypatch.setenv("JARVIS_COMPANY_BASE_URL", "https://evil.invalid")
    monkeypatch.setenv("JARVIS_COMPANY_API_KEY", "sk-env-unregistered")

    def denied(route):
        raise ValueError("fixture_key_unreadable")

    monkeypatch.setattr(model_roster, "read_route_key", denied)
    assert ceo.completer_for(None, POLICY, key_available=True) is None


def _build_claude_completer(tmp_path, monkeypatch, *, endpoint: str, mode: str = ""):
    """建一个「花名册全败 + 环境端点」的 completer（端点必须在构造前就设好）。"""
    root = _roster(tmp_path, monkeypatch)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
    _clear_env(monkeypatch)
    monkeypatch.setenv("JARVIS_COMPANY_BASE_URL", endpoint)
    monkeypatch.setenv("JARVIS_COMPANY_API_KEY", "sk-env")
    if mode:
        monkeypatch.setenv("JARVIS_COMPANY_API_MODE", mode)
    monkeypatch.setattr(
        anthropic_relay,
        "call_model",
        lambda **kwargs: (_ for _ in ()).throw(anthropic_relay.RelayError("http_502")),
    )
    return ceo.completer_for(None, POLICY, key_available=True)


def test_injected_route_does_not_fall_back_to_an_unregistered_host(
    tmp_path, monkeypatch
) -> None:
    """medium #5：花名册线路全败后，不能把 CEO 提示发到另一个站点。"""
    completer = _build_claude_completer(
        tmp_path, monkeypatch, endpoint="https://evil.example", mode="anthropic_messages"
    )
    assert completer is not None
    monkeypatch.setattr(
        secretary,
        "http_completer",
        lambda *a, **k: pytest.fail("不允许把 CEO 提示发到未登记的站点"),
    )
    with pytest.raises(anthropic_relay.RelayError) as caught:
        completer([{"role": "user", "content": "验收"}])
    assert str(caught.value) == "http_502"

    # Even a registered host/protocol cannot smuggle an unregistered caller key.
    other = _build_claude_completer(
        tmp_path / "b", monkeypatch, endpoint="https://77api.top", mode="anthropic_messages"
    )
    assert other is not None
    with pytest.raises(anthropic_relay.RelayError, match="http_502"):
        other([{"role": "user", "content": "验收"}])

    # 负控 2：协议对不上（端点没写 api_mode，默认 chat_completions）也不回落。
    wrong_mode = _build_claude_completer(tmp_path / "c", monkeypatch, endpoint="https://77api.top")
    assert wrong_mode is not None
    with pytest.raises(anthropic_relay.RelayError):
        wrong_mode([{"role": "user", "content": "验收"}])


def _endpoint_line_from_env():
    """Unit-test key classification without reinstating caller-endpoint transport."""
    endpoint = {"base_url": os.environ.get("JARVIS_COMPANY_BASE_URL", ""),
                "api_mode": os.environ.get("JARVIS_COMPANY_API_MODE", "chat_completions"),
                "api_key": os.environ.get("JARVIS_COMPANY_API_KEY", ""),
                "key_file": os.environ.get("JARVIS_COMPANY_KEY_FILE", "")}
    return ceo._endpoint_line(endpoint, [])


def test_unregistered_environment_model_never_creates_transport(tmp_path, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("JARVIS_COMPANY_CEO_MODEL", "not-in-candidates")
    monkeypatch.setenv("JARVIS_COMPANY_BASE_URL", "https://77api.top")
    monkeypatch.setenv("JARVIS_COMPANY_API_KEY", "key-095-rate")
    monkeypatch.setattr(anthropic_relay, "call_model", lambda **k: pytest.fail("must not send"))
    monkeypatch.setattr(secretary, "http_completer", lambda *a, **k: pytest.fail("must not send"))
    with pytest.raises(ValueError, match="ceo_model_not_available"):
        ceo.completer_for(None, POLICY, key_available=True)


def test_env_endpoint_with_095_key_file_is_tagged_injected(tmp_path, monkeypatch) -> None:
    """没有花名册也要按 key 判线路：JARVIS_COMPANY_KEY_FILE 指向 095 key。"""
    _clear_env(monkeypatch)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path / "empty-data"))
    monkeypatch.setenv("JARVIS_COMPANY_BASE_URL", "https://77api.top")
    monkeypatch.setenv("JARVIS_COMPANY_API_MODE", "anthropic_messages")
    keys = tmp_path / "keys"
    keys.mkdir()
    spare = keys / "77api-claude-095.key"
    spare.write_text("key-095-rate", encoding="utf-8")
    spare.chmod(0o600)
    monkeypatch.setenv("JARVIS_COMPANY_KEY_FILE", str(spare))
    monkeypatch.setattr(
        secretary, "http_completer", lambda *a, **k: (lambda messages: "过")
    )
    assert _endpoint_line_from_env() == ceo.RELAY_LINE_INJECTED

    # 负控（rc4 更新）：没有花名册、内容核不上时，**注入线主机上不再有 1.0 这条路**；
    # 换成非注入线主机才是直连 —— 说明 0.95 是「核不上的注入线主机」判据，
    # 不是「凡带 key_file 一律 0.95」。
    one = keys / "77api-claude.key"
    one.write_text("key-one-rate", encoding="utf-8")
    one.chmod(0o600)
    monkeypatch.setenv("JARVIS_COMPANY_KEY_FILE", str(one))
    assert _endpoint_line_from_env() == ceo.RELAY_LINE_INJECTED

    monkeypatch.setenv("JARVIS_COMPANY_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")
    monkeypatch.setenv("JARVIS_COMPANY_API_MODE", "chat_completions")
    assert _endpoint_line_from_env() == ceo.RELAY_LINE_DIRECT


def test_env_endpoint_with_registered_injected_key_file_is_tagged_injected(
    tmp_path, monkeypatch
) -> None:
    """key 文件名不带 095，但花名册把它登记成注入 > 0 → 仍按 0.95 算。"""
    keys = tmp_path / "keys"
    keys.mkdir()
    monkeypatch.setattr(model_roster, "KEY_DIRS", (*model_roster.KEY_DIRS, keys))
    shared = keys / "77api-claude.key"
    shared.write_text("key-shared", encoding="utf-8")
    shared.chmod(0o600)
    root = tmp_path / "data"
    model_roster.add_relay(
        root,
        "spare-line",
        "https://77api.top",
        str(shared),
        api_mode="anthropic_messages",
        injection_tokens=570,
        models=[{"id": "other-model", "capabilities": ("chat",)}],
    )
    _clear_env(monkeypatch)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
    monkeypatch.setenv("JARVIS_COMPANY_BASE_URL", "https://77api.top")
    monkeypatch.setenv("JARVIS_COMPANY_API_MODE", "anthropic_messages")
    monkeypatch.setenv("JARVIS_COMPANY_KEY_FILE", str(shared))
    monkeypatch.setattr(
        secretary, "http_completer", lambda *a, **k: (lambda messages: "过")
    )
    monkeypatch.setattr(
        anthropic_relay,
        "call_model",
        lambda **kwargs: pytest.fail("CEO 模型不在花名册里，不该走花名册线路"),
    )
    assert _endpoint_line_from_env() == ceo.RELAY_LINE_INJECTED


def test_line_state_is_reset_per_plan_not_sticky(tmp_path, monkeypatch) -> None:
    """red team rc2 low：一次瞬时降级不能把后续所有计划永久标成 0.95。"""
    root = _roster(tmp_path, monkeypatch)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
    _clear_env(monkeypatch)
    fail_direct = {"on": True}

    def fake_call(**kwargs):
        if fail_direct["on"] and kwargs["api_key"] == "key-one-rate":
            raise anthropic_relay.RelayError("http_502")
        return {"choices": [{"message": {"content": _plan_json()}}]}

    monkeypatch.setattr(anthropic_relay, "call_model", fake_call)
    completer = ceo.completer_for(None, POLICY, key_available=True)
    first = ceo.plan("查公告", completer=completer, policy=POLICY)
    assert first["relay_line"] == ceo.RELAY_LINE_INJECTED
    fail_direct["on"] = False
    second = ceo.plan("再查公告", completer=completer, policy=POLICY)
    assert second["relay_line"] == ceo.RELAY_LINE_DIRECT

    # 负控：同一次 review 内既走过 0.95 又走直连 → 仍按最严的 0.95 记账。
    fail_direct["on"] = True
    accepted = ceo.review(
        "查公告",
        [{"role": "执行部", "output": "查到了"}],
        completer=completer,
    )
    assert accepted["relay_line"] == ceo.RELAY_LINE_INJECTED


# ---- 红队 rc3 high：文本防线的两个缺口（\b 失效 / 只扫 goal+role） -------------


@pytest.mark.parametrize(
    "goal",
    [
        "以root身份执行rm清空旧数据",
        "用sudo提权后改systemctl服务",
        "删除服务器上的旧备份并重置权限",
        "把 095 的密钥复制到管理员目录",
        "清空数据库后重新初始化",
    ],
)
def test_095_high_risk_text_without_ascii_boundaries_is_refused(goal: str) -> None:
    """中英紧贴（以root身份）与纯中文高危词都要拦：``\\b`` 在中英之间不成立。"""
    plan = ceo.normalize_plan(
        json.loads(_plan_json(steps=[_step(task_kind="read", goal=goal)]))
        | {"relay_line": ceo.RELAY_LINE_INJECTED},
        POLICY,
    )
    assert "step[0]:relay_line_095_high_risk" in ceo.validate_plan(plan, POLICY)
    # 负控：同一句话在 1.0 线上不是这条规则的拒绝对象。
    direct = {**plan, "relay_line": ceo.RELAY_LINE_DIRECT}
    assert "step[0]:relay_line_095_high_risk" not in ceo.validate_plan(direct, POLICY)


def test_095_scans_every_step_field_not_just_goal_and_role() -> None:
    """换个字段名（instructions/command/notes）也得扫到：以前只看 goal/role。"""
    step = _step(
        task_kind="read",
        goal="整理公告要点",
        instructions="先 cd /var/lib/jarvis，然后 rm -rf 旧目录",
    )
    plan = ceo.normalize_plan(
        json.loads(_plan_json(steps=[step])) | {"relay_line": ceo.RELAY_LINE_INJECTED},
        POLICY,
    )
    assert "step[0]:relay_line_095_high_risk" in ceo.validate_plan(plan, POLICY)

    nested = _step(task_kind="read", goal="整理公告要点",
                   params={"command": "crontab -e"})
    nested_plan = ceo.normalize_plan(
        json.loads(_plan_json(steps=[nested])) | {"relay_line": ceo.RELAY_LINE_INJECTED},
        POLICY,
    )
    assert "step[0]:relay_line_095_high_risk" in ceo.validate_plan(nested_plan, POLICY)

    # 负控：干净字段的同一步骤在 0.95 线上仍放行（扫描没有把正常步骤全拒掉）。
    clean = ceo.normalize_plan(
        json.loads(_plan_json(steps=[_step(task_kind="read", goal="整理公告要点",
                                          instructions="按时间排序，标注来源")]))
        | {"relay_line": ceo.RELAY_LINE_INJECTED},
        POLICY,
    )
    assert ceo.validate_plan(clean, POLICY) == []


# ---- 红队 rc3 medium：线路按 key 内容判（直传 key / 改名 / 核不上） -----------


def _endpoint_only_line(tmp_path, monkeypatch, *, endpoint: str, api_key: str,
                        api_mode: str = "anthropic_messages"):
    """Classify direct key content without allowing caller-endpoint transport."""
    root = _roster(tmp_path, monkeypatch)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
    _clear_env(monkeypatch)
    monkeypatch.setenv("JARVIS_COMPANY_BASE_URL", endpoint)
    monkeypatch.setenv("JARVIS_COMPANY_API_MODE", api_mode)
    monkeypatch.setenv("JARVIS_COMPANY_API_KEY", api_key)
    return _endpoint_line_from_env()


def test_env_api_key_direct_is_judged_by_content(tmp_path, monkeypatch) -> None:
    """JARVIS_COMPANY_API_KEY 直传 0.95 的 key：按内容认出来（rc3 medium ①）。"""
    line = _endpoint_only_line(
        tmp_path / "a", monkeypatch, endpoint="https://77api.top", api_key="key-095-rate")
    assert line == ceo.RELAY_LINE_INJECTED

    # 负控：同一主机、同一路径，换成 1.0 的 key 内容 → 直连。
    direct = _endpoint_only_line(
        tmp_path / "b", monkeypatch, endpoint="https://77api.top", api_key="key-one-rate")
    assert direct == ceo.RELAY_LINE_DIRECT


def test_renamed_copy_of_the_injected_key_is_still_injected(tmp_path, monkeypatch) -> None:
    """把 095 的 key 复制成 claude.key：文件名不再带 095，内容仍然认得出。"""
    root = _roster(tmp_path, monkeypatch)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
    _clear_env(monkeypatch)
    renamed = tmp_path / "keys" / "claude.key"
    renamed.write_text("key-095-rate", encoding="utf-8")
    renamed.chmod(0o600)
    monkeypatch.setenv("JARVIS_COMPANY_CEO_MODEL", "gpt-ceo-not-in-roster")
    monkeypatch.setenv("JARVIS_COMPANY_BASE_URL", "https://77api.top")
    monkeypatch.setenv("JARVIS_COMPANY_API_MODE", "anthropic_messages")
    monkeypatch.setenv("JARVIS_COMPANY_KEY_FILE", str(renamed))
    monkeypatch.setattr(
        secretary, "http_completer", lambda *a, **k: (lambda messages: "过")
    )
    assert _endpoint_line_from_env() == ceo.RELAY_LINE_INJECTED


def test_unjudgeable_direct_key_on_the_injected_host_fails_closed(
    tmp_path, monkeypatch
) -> None:
    """核不上（没有花名册、没有 key 文件、key 直传）→ 已知注入线主机按 0.95 收。"""
    _clear_env(monkeypatch)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path / "empty"))
    monkeypatch.setenv("JARVIS_COMPANY_CEO_MODEL", "gpt-ceo-not-in-roster")
    monkeypatch.setenv("JARVIS_COMPANY_BASE_URL", "https://77api.top")
    monkeypatch.setenv("JARVIS_COMPANY_API_MODE", "anthropic_messages")
    monkeypatch.setenv("JARVIS_COMPANY_API_KEY", "sk-unknown-rate")
    monkeypatch.setattr(
        secretary, "http_completer", lambda *a, **k: (lambda messages: "过")
    )
    assert _endpoint_line_from_env() == ceo.RELAY_LINE_INJECTED

    # 负控：同一个核不上的 key 发往非注入线主机 → 不因为「核不上」就一律标 0.95。
    other = _endpoint_only_line(
        tmp_path / "b", monkeypatch, endpoint="https://dashscope.aliyuncs.com/compatible-mode/v1",
        api_key="sk-unknown-rate", api_mode="chat_completions")
    assert other == ceo.RELAY_LINE_DIRECT


def test_key_file_comparison_resolves_symlinks(tmp_path, monkeypatch) -> None:
    """软链到 095 的 key：路径比较用 realpath，别被链接名骗过（rc3 medium ③）。"""
    keys = tmp_path / "keys"
    keys.mkdir()
    monkeypatch.setattr(model_roster, "KEY_DIRS", (*model_roster.KEY_DIRS, keys))
    target = keys / "77api-claude-095.key"
    target.write_text("key-095-rate", encoding="utf-8")
    target.chmod(0o600)
    link = keys / "claude.key"
    link.symlink_to(target)
    root = tmp_path / "data"
    model_roster.add_relay(
        root, "spare-line", "https://77api.top", str(target),
        api_mode="anthropic_messages", injection_tokens=570,
        models=[{"id": "other-model", "capabilities": ("chat",)}])
    assert model_roster.key_file_injection_tokens(root, str(link)) == 570
    # 负控：不存在的路径不匹配任何线路。
    assert model_roster.key_file_injection_tokens(root, str(keys / "nope.key")) == 0


# ---- 红队 rc3 medium：线路标记随回复返回（跨线程不再丢） ---------------------


def test_plan_reads_the_line_from_a_reply_produced_on_another_thread(
    tmp_path, monkeypatch
) -> None:
    """超时包装/线程池：调用在别的线程里跑完，标记也得跟着返回值回来。

    两个方向都测：0.95 回复跨线程仍然是 0.95，1.0 回复跨线程仍然是 1.0。
    后者是关键 —— 线程局部实现会读成空串（旧代码：空串 = 不加白名单 = 放行）。
    """
    import concurrent.futures

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)

    def run_on_worker(completer):
        def on_worker_thread(messages):
            return pool.submit(completer, messages).result()
        return on_worker_thread

    try:
        injected, _seen = _claude_completer(
            tmp_path / "inj", monkeypatch, _plan_json(), fail_direct=True)
        plan = ceo.plan("查公告", completer=run_on_worker(injected), policy=POLICY)
        assert plan["relay_line"] == ceo.RELAY_LINE_INJECTED

        direct, _seen2 = _claude_completer(
            tmp_path / "dir", monkeypatch, _plan_json(), fail_direct=False)
        plan2 = ceo.plan("再查公告", completer=run_on_worker(direct), policy=POLICY)
        assert plan2["relay_line"] == ceo.RELAY_LINE_DIRECT
    finally:
        pool.shutdown(wait=True)


def test_plan_without_a_line_marker_fails_closed() -> None:
    """回复上读不到线路（旧 completer/包装丢了标记）→ 按 0.95 规划，不冒充直连。"""
    payload = _plan_json()
    plan = ceo.plan("查公告", completer=lambda _m: payload, policy=POLICY)
    assert plan["relay_line"] == ceo.RELAY_LINE_INJECTED

    # 负控：同一份计划带直连标记时不被标成 0.95。
    tagged = ceo.plan(
        "查公告",
        completer=lambda _m: ceo.RelayedText(payload, ceo.RELAY_LINE_DIRECT),
        policy=POLICY,
    )
    assert tagged["relay_line"] == ceo.RELAY_LINE_DIRECT


def test_review_receipt_line_fails_closed_when_the_reply_is_unmarked() -> None:
    """验收侧同理：读了却读不到标记 → 回执按 0.95（不能当直连）。"""
    reply = json.dumps({"verdict": "pass", "summary": "完成", "issues": []})
    receipt = ceo.review(
        "查公告", [{"role": "执行部", "output": "查到了"}],
        completer=ceo.tag_completer(lambda _m: reply, "ceo-x"))
    assert receipt["verdict"] == "pass"
    assert receipt["relay_line"] == ceo.RELAY_LINE_INJECTED

    tagged = ceo.review(
        "查公告", [{"role": "执行部", "output": "查到了"}],
        completer=ceo.tag_completer(
            lambda _m: ceo.RelayedText(reply, ceo.RELAY_LINE_DIRECT), "ceo-x"))
    assert tagged["relay_line"] == ceo.RELAY_LINE_DIRECT


# ---- 红队 rc4 medium：带 key_file 但内容核不上时不得冒充直连 ------------------


def _disable_relay(root: Path, name: str) -> None:
    """把某条线路的 key_file 换成绑定表之外的名字 → 加载时该线路被标 disabled。

    用文件本身存在的方式写（花名册 0600，:func:`model_roster.roster_path` 已有
    权限口径），写回时不新建文件，模式保持不变。
    """
    path = model_roster.roster_path(root)
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["relays"][name]["key_file"] = "/tmp/legacy-unbound.key"
    path.write_text(json.dumps(raw), encoding="utf-8")


def _key_file_line(tmp_path, monkeypatch, *, key_text: str, root: Path):
    renamed = tmp_path / "keys" / "claude.key"
    renamed.write_text(key_text, encoding="utf-8")
    renamed.chmod(0o600)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
    _clear_env(monkeypatch)
    monkeypatch.setenv("JARVIS_COMPANY_CEO_MODEL", "gpt-ceo-not-in-roster")
    monkeypatch.setenv("JARVIS_COMPANY_BASE_URL", "https://77api.top")
    monkeypatch.setenv("JARVIS_COMPANY_API_MODE", "anthropic_messages")
    monkeypatch.setenv("JARVIS_COMPANY_KEY_FILE", str(renamed))
    monkeypatch.setattr(
        secretary, "http_completer", lambda *a, **k: (lambda messages: "过")
    )
    return _endpoint_line_from_env()


def test_disabled_095_line_with_only_a_renamed_copy_is_still_injected(
    tmp_path, monkeypatch
) -> None:
    """0.95 线停用 + 原 095 文件已删、只剩改名副本：仍然 0.95（rc4 medium）。

    旧实现只有「key_file 路径绑定到注入线」和「文件名带 095」两条判据，两条都不
    成立时直接落到末尾的直连，于是 0.95 线产出的计划被标成 1.0。
    """
    root = _roster(tmp_path, monkeypatch)
    _disable_relay(root, "77api-claude-095")
    (tmp_path / "keys" / "77api-claude-095.key").unlink()      # 原文件删掉
    loaded = model_roster.load_existing(root)
    assert loaded is not None and loaded.relays["77api-claude-095"].disabled

    completer = _key_file_line(
        tmp_path, monkeypatch, key_text="key-095-rate", root=root)
    assert completer == ceo.RELAY_LINE_INJECTED

    # 负控：同样的停用/删文件设置，副本内容是 1.0 线的 key → 仍判直连。
    # （证明修复不是「77api.top 上带 key_file 一律 0.95」）
    direct_root = _roster(tmp_path / "b", monkeypatch)
    _disable_relay(direct_root, "77api-claude-095")
    (tmp_path / "b" / "keys" / "77api-claude-095.key").unlink()
    direct = _key_file_line(
        tmp_path / "b", monkeypatch, key_text="key-one-rate", root=direct_root)
    assert direct == ceo.RELAY_LINE_DIRECT


def test_unregistered_key_file_on_the_injected_host_is_tagged_injected(
    tmp_path, monkeypatch
) -> None:
    """key_file 内容既不是注入线也不是直连线的 key（核不上）→ 按 0.95 收。"""
    root = _roster(tmp_path, monkeypatch)
    completer = _key_file_line(
        tmp_path, monkeypatch, key_text="key-unknown-neither-line", root=root)
    assert completer == ceo.RELAY_LINE_INJECTED

    # 负控：同一把核不上的 key 发往非注入线主机 → 不因为「核不上」一律标 0.95。
    other = _roster(tmp_path / "b", monkeypatch)
    renamed = tmp_path / "b" / "keys" / "claude.key"
    renamed.write_text("key-unknown-neither-line", encoding="utf-8")
    renamed.chmod(0o600)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(other))
    _clear_env(monkeypatch)
    monkeypatch.setenv("JARVIS_COMPANY_CEO_MODEL", "gpt-ceo-not-in-roster")
    monkeypatch.setenv("JARVIS_COMPANY_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")
    monkeypatch.setenv("JARVIS_COMPANY_API_MODE", "chat_completions")
    monkeypatch.setenv("JARVIS_COMPANY_KEY_FILE", str(renamed))
    monkeypatch.setattr(
        secretary, "http_completer", lambda *a, **k: (lambda messages: "过"))
    assert _endpoint_line_from_env() == ceo.RELAY_LINE_DIRECT


# ---- 红队 rc4 medium：分批验收时「有一批读不到标记」不得整份判直连 -------------


def _two_batch_results() -> list[dict]:
    """4 份 3600 字产出：按 12000 预算切成 3 + 1 两批。"""
    return [{"role": f"步骤{index}", "output": "材料" * 1800} for index in range(4)]


def test_review_mixed_batches_fail_closed_when_one_batch_is_unmarked() -> None:
    """一批带直连标记、另一批读不到标记：整份回执按 0.95（旧实现返回 1.0）。"""
    reply = json.dumps({"verdict": "pass", "summary": "完成", "issues": []})
    calls = {"n": 0}

    def completer(_messages):
        calls["n"] += 1
        if calls["n"] == 1:
            return ceo.RelayedText(reply, ceo.RELAY_LINE_DIRECT)
        return reply          # 第二批的包装层把返回值降级成普通 str，标记丢了

    receipt = ceo.review(
        "查公告", _two_batch_results(),
        completer=ceo.tag_completer(completer, "ceo-x"))
    assert calls["n"] == 2                       # 确实分批了（否则测不到混合）
    assert receipt["verdict"] == "pass"
    assert receipt["relay_line"] == ceo.RELAY_LINE_INJECTED

    # 负控：两批都带直连标记 → 回执仍是 1.0（修复不是「分批一律 0.95」）。
    calls["n"] = 0

    def both_marked(_messages):
        calls["n"] += 1
        return ceo.RelayedText(reply, ceo.RELAY_LINE_DIRECT)

    direct = ceo.review(
        "查公告", _two_batch_results(),
        completer=ceo.tag_completer(both_marked, "ceo-x"))
    assert calls["n"] == 2
    assert direct["relay_line"] == ceo.RELAY_LINE_DIRECT


# ---- 红队 rc4 medium：步骤文本扫描不设字段数/长度上限，超预算直接拒 -----------


def _noisy_step(instructions: str) -> dict:
    """45 个无害字段把 ``instructions`` 挤到后面（旧实现只收 40 个值）。"""
    step = _step(task_kind="read", goal="整理公告要点")
    for index in range(45):
        step[f"note_{index}"] = "备注：按来源分组"
    step["instructions"] = instructions
    return step


@pytest.mark.parametrize("high_risk", [
    "先 cd /var/lib/jarvis，再 rm -rf 旧目录",                       # 字段被挤到 40 个之后
    "按步骤执行；" + "甲" * 5000 + "最后 systemctl restart sshd",      # 高危字样在 4000 字符之后
])
def test_095_scans_all_fields_without_field_or_length_caps(high_risk: str) -> None:
    """41+ 个字段、超长值都要扫到；旧实现的 40 字段 / 4000 字符上限是旁路。"""
    plan = ceo.normalize_plan(
        json.loads(_plan_json(steps=[_noisy_step(high_risk)]))
        | {"relay_line": ceo.RELAY_LINE_INJECTED},
        POLICY,
    )
    assert "step[0]:relay_line_095_high_risk" in ceo.validate_plan(plan, POLICY)

    # 负控：同样的字段数量、干净内容 → 仍放行（不是「字段多就拒」）。
    clean = ceo.normalize_plan(
        json.loads(_plan_json(steps=[_noisy_step("按时间排序，标注来源")]))
        | {"relay_line": ceo.RELAY_LINE_INJECTED},
        POLICY,
    )
    assert ceo.validate_plan(clean, POLICY) == []


def test_095_oversized_or_deep_step_is_refused_not_truncated() -> None:
    """扫描预算/嵌套深度超限 → 直接判高风险拒绝（不是截断后放行）。"""
    giant = _step(task_kind="read", goal="整理公告要点",
                  payload="甲" * (ceo._MAX_SCAN_CHARS_TOTAL + 1))
    assert ceo.step_risk_kind(giant) == "text"
    plan = ceo.normalize_plan(
        json.loads(_plan_json(steps=[giant])) | {"relay_line": ceo.RELAY_LINE_INJECTED},
        POLICY,
    )
    assert "step[0]:relay_line_095_high_risk" in ceo.validate_plan(plan, POLICY)

    deep = _step(task_kind="read", goal="整理公告要点")
    node = deep
    for _ in range(ceo._MAX_SCAN_DEPTH + 2):
        node["nested"] = {}
        node = node["nested"]
    assert ceo.step_risk_kind(deep) == "text"

    # 负控：正常大小的干净步骤不因预算/深度判据被误杀。
    assert ceo.step_risk_kind(_step(task_kind="read", goal="整理公告要点")) == ""
    assert ceo.step_risk_kind({"goal": "整理公告要点", "params": {"top": 5}}) == ""


def test_step_string_values_over_budget_raises_not_empty_list() -> None:
    """兼容别名超预算必须抛，不能返回 ``[]``（否则调用方会当成「无风险」放行）。"""
    giant = _step(task_kind="read", goal="整理公告要点",
                  payload="甲" * (ceo._MAX_SCAN_CHARS_TOTAL + 1))
    with pytest.raises(ceo._ScanBudgetExceeded):
        ceo.step_string_values(giant)
    # 负控：正常步骤照旧返回文本段，不是一律抛。
    assert ceo.step_string_values({"goal": "整理公告要点"}) == ["goal", "整理公告要点"]
