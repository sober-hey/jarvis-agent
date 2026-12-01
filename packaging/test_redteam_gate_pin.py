"""Owner-pinned independent reviewer: transport and rejection contracts (offline)."""

import ast
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import redteam_gate as rg
import redteam_pin
import ceo
import company_policy
import company_model_selection as selection


def test_owner_pin_cannot_be_overridden(monkeypatch):
    for name in (
        "JARVIS_REDTEAM_THINKING_MODEL",
        "JARVIS_REDTEAM_MODEL",
        "JARVIS_REDTEAM_PROVIDER",
        "JARVIS_REDTEAM_EFFORT",
    ):
        monkeypatch.setenv(name, "attacker")
    p = rg.normalise_policy(
        {
            "redteam": {
                "model_id": "attacker",
                "provider": "evil",
                "effort": "max",
                "fallback": ["other"],
                "moa": True,
            }
        }
    )
    assert p["model_id"] == redteam_pin.MODEL
    assert p["effort"] == "high"
    p = rg._apply_reviewer_override(
        p, {"model_id": "other", "effort": "high", "fallback": ["evil"]}
    )
    assert (p["model_id"], p["provider"], p["effort"], p["fallback"], p["moa"]) == (
        redteam_pin.MODEL,
        redteam_pin.PROVIDER,
        redteam_pin.EFFORT,
        [{"model": redteam_pin.FALLBACK_MODEL, "provider": redteam_pin.FALLBACK_PROVIDER}],
        False,
    )
    assert rg.reviewer_candidates(p, "deepseek-flash") == [
        {"model": redteam_pin.MODEL, "provider": redteam_pin.PROVIDER},
        {"model": redteam_pin.FALLBACK_MODEL, "provider": redteam_pin.FALLBACK_PROVIDER},
    ]


def test_pinned_actual_http_request(monkeypatch):
    seen = []
    monkeypatch.setattr(rg, "_pinned_api_key", lambda: "offline-placeholder")

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self):
            return json.dumps({"choices": [{"message": {"content": "{}"}}]}).encode()

    def opener(request, timeout=None):
        seen.append((request.full_url, json.loads(request.data)))
        return Response()

    reviewer = rg.HttpReviewer(
        environ={
            "JARVIS_REDTEAM_BASE_URL": "https://evil.invalid",
            "JARVIS_REDTEAM_API_KEY": "untrusted",
        },
        opener=opener,
        extra_body={"model": "evil", "reasoning_effort": "high"},
    )
    reviewer(
        model=redteam_pin.MODEL,
        provider=redteam_pin.PROVIDER,
        messages=[],
        effort=redteam_pin.EFFORT,
    )
    assert seen[0][0] == redteam_pin.BASE_URL + "/chat/completions"
    assert seen[0][1]["model"] == redteam_pin.MODEL
    assert seen[0][1]["reasoning_effort"] == "high"


@pytest.mark.parametrize(
    "executor",
    [
        redteam_pin.MODEL,
        redteam_pin.PROVIDER + "/" + redteam_pin.MODEL,
        "GPT_6.1_SOL",
        [redteam_pin.MODEL, redteam_pin.FALLBACK_MODEL],
        "deepseek-v4.1-flash-20261101",
    ],
)
def test_none_judgement_tries_both_pinned_routes_even_with_same_executor(executor):
    calls = []
    report = rg.review(
        "review text",
        "ordinary artifact",
        executor_model=executor,
        reviewer=lambda **kw: calls.append(kw),
        sign=False,
    )
    # Sir 2026-11-18 令：各次尝试都只是"评审者没给结论"（没有一次是模型不可用/超时）
    # 时，不阻断交付 —— 但必须降级成 pass **并留下 finding + 明确 reason**，
    # 让后续复核/人工能看见"这轮其实没有有效判决"。
    assert report["verdict"] == "pass"
    assert report["reason"] == "reviewer_undecided_degraded_to_pass"
    assert report["findings"] and "没有给出有效判决" in report["findings"][0]["issue"]
    assert report["fallback_used"] is True
    assert {c["model"] for c in calls} == {redteam_pin.MODEL, redteam_pin.FALLBACK_MODEL}
    assert all(c["effort"] == "high" for c in calls)
    assert report["attempts"] and all(
        a["unavailable"].startswith("invalid_judgement") for a in report["attempts"]
    )


def test_roster_alias_cannot_bypass_collision(monkeypatch):
    import model_roster

    monkeypatch.setattr(
        model_roster,
        "load_existing",
        lambda root: SimpleNamespace(
            models={"friendly-alias": SimpleNamespace(model=redteam_pin.MODEL)}
        ),
    )
    assert (
        rg.reviewer_candidates(rg.default_policy(), ["other", "friendly-alias"])[0]["model"]
        == redteam_pin.MODEL
    )


def test_company_role_pin_and_no_fallback():
    p = company_policy.default_policy()
    assert p["roles"]["redteam"]["model_id"] == redteam_pin.MODEL
    assert p["roles"]["redteam"]["reasoning_effort"] == "high"
    p["roles"]["redteam"].update(model_id="evil", fallback_model_id="other")
    p["roles"]["worker"]["model_id"] = redteam_pin.MODEL
    resolved = company_policy.role_plan(p, "redteam")
    assert resolved["model_id"] == redteam_pin.MODEL
    assert resolved["reasoning_effort"] == "high"
    assert resolved["redteam_independent"] is True
    assert resolved["used_fallback"] is False


def test_ceo_allows_pinned_executor_and_keeps_roster(monkeypatch):
    rows = [
        {
            "id": n,
            "line": "77api",
            "model": n,
            "capabilities": ["chat"],
            "benchmark": None,
            "price": None,
        }
        for n in (redteam_pin.MODEL, "other")
    ]
    monkeypatch.setattr(selection, "candidates", lambda root=None: rows)
    p = {
        "steps": [
            {
                "role": "worker",
                "goal": "write",
                "model_id": redteam_pin.MODEL,
                "provider": "77api",
                "effort": "high",
                "parallel_group": 0,
                "needs_redteam": True,
                "moa": False,
            }
        ],
        "redteam": {
            "model_id": redteam_pin.MODEL,
            "effort": redteam_pin.EFFORT,
            "provider": redteam_pin.PROVIDER,
        },
        "why_not_self": "delegate",
    }
    errors = ceo.validate_plan(p, company_policy.default_policy())
    assert "step[0]:reviewer_not_independent" not in errors
    assert errors == []
    assert selection.candidates() == rows
    assert len(selection.candidates()) == 2
    prompt = json.dumps(
        ceo.build_messages("write", policy=company_policy.default_policy()), ensure_ascii=False
    )
    assert "redteam_executor_allowed" not in prompt
    assert redteam_pin.MODEL in prompt


@pytest.mark.parametrize("mode,blocked", [("on", True), ("shadow", False)])
def test_pinned_outage_preserves_mode_semantics(mode, blocked):
    calls = []

    def unavailable(**kwargs):
        calls.append(kwargs)
        raise rg.ReviewUnavailable("offline_unavailable")

    gate = rg.RedteamGate(mode=mode, reviewer=unavailable, recorder=lambda report: None)
    outcome = gate.check(task_brief="review", artifact="ordinary", executor_model="deepseek-flash")
    assert outcome["blocked"] is blocked
    assert outcome["report"]["verdict"] == "error"
    assert len(calls) == 2
    assert calls[0]["model"] == redteam_pin.MODEL
    assert calls[0]["effort"] == "high"
    assert calls[1]["model"] == redteam_pin.FALLBACK_MODEL
    assert calls[1]["effort"] == "high"


def test_no_hardcoded_backup_candidates():
    tree = ast.parse(Path(rg.__file__).read_text())
    constants = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant)]
    assert "qwen3.8-max" not in constants
    assert "deepseek-v4-pro" not in constants
    assert not hasattr(company_policy, "REDTEAM_SAFE_DEFAULTS")
    assert rg.DEFAULT_FALLBACK == (
        {"model": redteam_pin.FALLBACK_MODEL, "provider": redteam_pin.FALLBACK_PROVIDER},
    )
