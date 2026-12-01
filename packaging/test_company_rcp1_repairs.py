"""rcp1 regressions: queries do not select; dispatch binds one CEO identity."""

import json
from types import SimpleNamespace
import ceo
import company_ledger as cl
import redteam_pin
import company_model_selection as selection
import company_runner as runner
import model_roster
import pytest


def row(name, line="direct", model=None):
    return {
        "id": name,
        "model": model or name,
        "line": line,
        "capabilities": ["chat"],
        "benchmark": None,
        "price": None,
    }


def plan():
    return {
        "steps": [
            {
                "role": "worker",
                "goal": "write",
                "model_id": " worker ",
                "effort": "medium",
                "parallel_group": 0,
                "moa": False,
                "needs_redteam": True,
            }
        ],
        "redteam": {
            "model_id": redteam_pin.MODEL,
            "effort": redteam_pin.EFFORT,
            "provider": redteam_pin.PROVIDER,
        },
        "why_not_self": "delegate",
    }


def test_read_query_empty_and_explicit_root_do_not_select_or_audit(monkeypatch, tmp_path):
    roots = []
    monkeypatch.setattr(selection, "bootstrap", lambda *args: pytest.fail("query selected"))
    monkeypatch.setattr(selection, "candidates", lambda root=None: roots.append(root) or [])
    assert ceo.ceo_models(cl.default_policy(), root=tmp_path) == set()
    explicit = cl.default_policy()
    explicit["roles"]["ceo"]["model_id"] = "registered-but-offline"
    assert ceo.ceo_models(explicit, root=tmp_path) == set()
    assert roots == [tmp_path, tmp_path]
    assert not (tmp_path / "company.db").exists()


def test_provider_ambiguity_strip_and_unique_fill(monkeypatch, tmp_path):
    monkeypatch.setattr(
        selection, "candidates", lambda root=None: [row("worker", "one"), row("worker", "two")]
    )
    p = plan()
    assert "step[0]:provider_ambiguous" in ceo.validate_plan(p, cl.default_policy(), root=tmp_path)
    p["steps"][0]["provider"] = " two "
    assert not ceo.validate_plan(p, cl.default_policy(), root=tmp_path)
    assert p["steps"][0]["model_id"] == "worker"
    monkeypatch.setattr(selection, "candidates", lambda root=None: [row("worker", "only")])
    p = plan()
    assert not ceo.validate_plan(p, cl.default_policy(), root=tmp_path)
    assert p["steps"][0]["provider"] == "only"


def test_unknown_price_currency_is_not_cny(monkeypatch):
    entry = SimpleNamespace(
        model="worker",
        relay="direct",
        price={"input": 1, "output": 2},
        capabilities=["chat"],
        key_file="offline",
        base_url="https://invalid",
    )
    monkeypatch.setattr(
        model_roster, "load_existing", lambda root: SimpleNamespace(models={"worker": entry})
    )
    monkeypatch.setattr(model_roster, "_entry_disabled", lambda *args: False)
    monkeypatch.setattr(model_roster, "key_file_problem", lambda *args: "")
    monkeypatch.setattr(selection, "_benchmark_scores", lambda root: {})
    assert selection.candidates("offline")[0]["price_currency"] is None


def test_dispatch_selection_once_and_acceptance_reuses_selected(monkeypatch, tmp_path):
    selections = []
    routes = []
    monkeypatch.setattr(
        ceo,
        "ceo_model",
        lambda policy, **kwargs: selections.append(kwargs["root"]) or "ceo-original",
    )
    monkeypatch.setattr(
        model_roster,
        "model_routes",
        lambda root, model: (
            routes.append((root, model))
            or [
                {
                    "model": model,
                    "base_url": "https://offline.invalid",
                    "api_mode": "chat_completions",
                    "injection_tokens": 0,
                }
            ]
        ),
    )
    monkeypatch.setattr(model_roster, "read_route_key", lambda route: "offline")
    # Both dispatch and acceptance require the selected identity in the roster.
    monkeypatch.setattr(
        selection, "candidates", lambda root=None: [row("worker"), row("ceo-original")]
    )
    monkeypatch.setattr(
        ceo.anthropic_relay,
        "call_model",
        lambda **kwargs: {"choices": [{"message": {"content": json.dumps(plan())}}]},
    )
    complete = ceo.completer_for(policy=cl.default_policy(), root=tmp_path)
    p = ceo.plan("write", completer=complete, policy=cl.default_policy(), root=tmp_path)
    assert p["ceo_model"] == "ceo-original"
    assert p["steps"][0]["ceo_model"] == "ceo-original"
    # Simulate roster/benchmark drift: acceptance cannot bootstrap another CEO.
    monkeypatch.setattr(ceo, "ceo_model", lambda *args, **kwargs: pytest.fail("reselection"))
    accepted_completer = ceo.completer_for(
        policy=cl.default_policy(), root=tmp_path, selected_model=p["ceo_model"]
    )
    assert ceo.completer_model(accepted_completer) == "ceo-original"
    accepted = {
        "model": "ceo-original",
        "task_sha256": ceo.task_digest("write"),
        "results_sha256": ceo.results_digest([]),
    }
    assert (
        runner.acceptance_binding_violation(
            accepted, "write", [], cl.default_policy(), root=tmp_path, selected_model=p["ceo_model"]
        )
        == ""
    )
    assert selections == [tmp_path]
    assert routes == [(tmp_path, "ceo-original")] * 2


def test_m2_memory_negative_reuses_prompt_assertion(monkeypatch, tmp_path):
    """Remove external CLI candidates in memory; the existing prompt test must red."""
    import test_company_r4_m2 as m2
    from pathlib import Path

    source = Path(ceo.__file__)
    before = source.read_bytes()
    policy = m2.routes.__wrapped__(monkeypatch)
    # Equivalent to the pre-M2 roster-only prompt (no production file writes).
    monkeypatch.setattr(ceo, "cli_candidates", lambda policy, *, root=None: [])
    with pytest.raises(AssertionError, match="wb:worker") as red:
        m2.test_prompt_exposes_only_approved_available_cli_and_no_paths(
            policy, monkeypatch, tmp_path
        )
    print("M2 expected RED (existing assertion):", str(red.value)[:500])
    assert source.read_bytes() == before


def test_m3_memory_negative_reuses_binding_assertion(monkeypatch, tmp_path):
    """Bypass only current-inventory binding; the existing identity test must red."""
    import test_company_r4_m3 as m3
    from pathlib import Path

    source = Path(ceo.__file__)
    before = source.read_bytes()
    inventory = m3.inventory.__wrapped__(monkeypatch)
    monkeypatch.setattr(ceo, "model_available", lambda model, *, root=None: True)
    with pytest.raises(AssertionError, match="ceo_model_unregistered") as red:
        m3.test_binding_requires_current_inventory_not_just_plan_string(inventory, tmp_path)
    print("M3 expected RED (existing assertion):", str(red.value)[:500])
    assert source.read_bytes() == before
