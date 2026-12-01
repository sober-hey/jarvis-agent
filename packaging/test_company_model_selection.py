"""Offline ranking evidence; fixtures cannot affect non-test routes."""

from types import SimpleNamespace
import pytest
import company_model_selection as selection
import company_policy
import model_roster
import ceo
import redteam_pin


def test_bootstrap_uses_evaluation_price_and_capability(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_COMPANY_MODE", "on")
    rows = []
    for name, quality, price, caps in (
        ("cheap-thinker", 80, 1, ["reasoning"]),
        ("expensive-thinker", 81, 100, ["reasoning"]),
        ("chat-only", 100, 0, ["chat"]),
    ):
        rows.append(
            {
                "id": name,
                "line": "offline",
                "capabilities": caps,
                "task_types": caps,
                "benchmark": {"ceo": quality},
                "benchmarks": [{"score": quality}],
                "price": {"input_cny_per_mtok": price, "output_cny_per_mtok": price},
                "price_currency": "CNY",
                "price_input_per_1m": price,
                "price_output_per_1m": price,
            }
        )
    monkeypatch.setattr(selection, "candidates", lambda root=None: rows)
    # 默认策略里 CEO 已被所有者钉死（claude-fable-5-2）：钉死的型号不在册时 bootstrap
    # 必须如实拒绝，而不是自己挑一个"性价比最高"的当 CEO。
    with pytest.raises(ValueError, match="ceo_model_not_available"):
        selection.bootstrap(company_policy.default_policy(), tmp_path)
    # 只有 CEO 岗位**未指派**时，才轮到按能力/价格排序挑人（这条才是本用例要验的）。
    policy = company_policy.default_policy()
    policy["roles"]["ceo"] = {"model_id": "", "fallback_model_id": None, "reasoning_effort": "high"}
    assert selection.bootstrap(policy, tmp_path) == "cheap-thinker"


def test_catalogue_unknown_prices_remain_unknown(monkeypatch, tmp_path):
    entry = SimpleNamespace(
        relay="offline",
        capabilities=("chat",),
        price=None,
        key_file="/offline-not-real/fixture.key",
        base_url="https://fixture.invalid",
    )
    roster = SimpleNamespace(models={"one": entry})
    monkeypatch.setattr(model_roster, "load_existing", lambda root: roster)
    monkeypatch.setattr(model_roster, "_entry_disabled", lambda *args: False)
    monkeypatch.setattr(model_roster, "key_file_problem", lambda *args: "")
    monkeypatch.setattr(selection, "_benchmark_scores", lambda root: {"one": {"ceo": 91}})
    summary = selection.summary(selection.candidates(tmp_path))
    assert summary == [
        {
            "id": "one",
            "line": "offline",
            "capabilities": ["chat"],
            "benchmark": {"ceo": 91},
            "price": "未知",
        }
    ]


@pytest.mark.parametrize(
    "executor", ["gpt-6.1-sol", "77api:GPT-6.1-SOL", "gpt-6.1", "deepseek-flash"]
)
def test_selection_allows_shared_executor_without_eligibility_flag(monkeypatch, tmp_path, executor):
    monkeypatch.setattr(
        selection, "candidates", lambda root=None: [{"id": executor, "line": "77api-gpt"}]
    )
    plan = {
        "steps": [
            {
                "role": "worker",
                "goal": "read",
                "model_id": executor,
                "provider": "77api-gpt",
                "effort": "medium",
                "moa": False,
                "parallel_group": 0,
                "needs_redteam": True,
            }
        ],
        "redteam": {
            "model_id": redteam_pin.MODEL,
            "provider": redteam_pin.PROVIDER,
            "effort": redteam_pin.EFFORT,
        },
        "why_not_self": "delegate",
    }
    assert ceo.validate_plan(plan, company_policy.default_policy(), root=tmp_path) == []


def test_absent_roster_does_not_initialize_seed_file(monkeypatch, tmp_path):
    monkeypatch.setattr(model_roster, "default_data_root", lambda: tmp_path)
    assert selection.candidates(tmp_path) == []
    assert not model_roster.roster_path(tmp_path).exists()
    with pytest.raises(ValueError, match="roster_no_available_models"):
        selection.bootstrap(company_policy.default_policy(), tmp_path)


def test_validation_redteam_and_provider_bound_to_same_route(monkeypatch, tmp_path):
    monkeypatch.setattr(
        selection,
        "candidates",
        lambda root=None: [
            {"id": "alpha-model", "line": "line-a"},
            {"id": "beta-model", "line": "line-b"},
        ],
    )
    plan = {
        "steps": [
            {
                "role": "worker",
                "goal": "read",
                "model_id": "alpha-model",
                "provider": "line-b",
                "effort": "medium",
                "moa": False,
                "parallel_group": 0,
                "needs_redteam": True,
            }
        ],
        "redteam": {"model_id": "unknown-model", "effort": "high"},
        "why_not_self": "delegate",
    }
    errors = ceo.validate_plan(plan, company_policy.default_policy(), root=tmp_path)
    assert "step[0]:model_provider_not_available" in errors
    assert "redteam_model_not_allowed" in errors
