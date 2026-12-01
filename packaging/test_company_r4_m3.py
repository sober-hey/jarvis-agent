"""Task-scoped trusted dispatch binding; all models and attacks are memory-only."""

import json
import pytest
import ceo_pin
import ceo
import company_ledger as cl
import redteam_pin
import company_model_selection as selection
import company_runner as runner
import model_roster


def plan():
    return {
        "why_not_self": "delegate",
        "steps": [
            {
                "role": "worker",
                "goal": "write",
                "model_id": "worker",
                "provider": "direct",
                "effort": "medium",
                "parallel_group": 0,
                "moa": False,
                "needs_redteam": True,
            }
        ],
        # 红队由所有者钉死：型号/线路/强度都必须用钉死值
        "redteam": {
            "model_id": redteam_pin.MODEL,
            "provider": redteam_pin.PROVIDER,
            "effort": redteam_pin.EFFORT,
        },
    }


@pytest.fixture
def inventory(monkeypatch):
    rows = [
        {"id": n, "line": "direct", "capabilities": ["chat"], "benchmark": None, "price": None}
        for n in (ceo_pin.MODEL, "worker", "other")
    ]
    monkeypatch.setattr(selection, "candidates", lambda root=None: rows)
    return rows


def test_unknown_selected_identity_is_rejected_before_route_lookup(
    inventory, monkeypatch, tmp_path
):
    monkeypatch.setattr(
        model_roster, "model_routes", lambda *a: pytest.fail("unknown route lookup")
    )
    with pytest.raises(Exception, match="ceo_model_unregistered"):
        ceo.completer_for(policy=cl.default_policy(), root=tmp_path, selected_model="forged")


def test_binding_requires_current_inventory_not_just_plan_string(inventory, tmp_path):
    accepted = {
        "model": "forged",
        "task_sha256": ceo.task_digest("write"),
        "results_sha256": ceo.results_digest([]),
    }
    assert (
        runner.acceptance_binding_violation(
            accepted, "write", [], cl.default_policy(), root=tmp_path, selected_model="forged"
        )
        == "ceo_model_unregistered"
    )
    policy = cl.default_policy()
    policy["roles"]["ceo"]["model_id"] = "forged"
    assert "forged" not in ceo.ceo_models(policy, root=tmp_path)


@pytest.mark.parametrize("where", ["plan", "step"])
@pytest.mark.parametrize("value", ["forged", "other", "", None, 17])
def test_raw_reply_identity_mismatch_is_rejected(inventory, tmp_path, where, value):
    payload = plan()
    target = payload if where == "plan" else payload["steps"][0]
    target["ceo_model"] = value
    complete = ceo.tag_completer(
        lambda messages: ceo.RelayedText(json.dumps(payload), relay_line=ceo.RELAY_LINE_DIRECT),
        ceo_pin.MODEL,
    )
    with pytest.raises(ceo.PlanInvalid, match="ceo_model_mismatch"):
        ceo.plan("write", completer=complete, policy=cl.default_policy(), root=tmp_path)


@pytest.mark.parametrize("tagged", [False, True])
def test_missing_identity_is_system_bound_or_untrusted_removed(inventory, tmp_path, tagged):
    payload = plan()
    if not tagged:
        payload["ceo_model"] = "forged"
        payload["steps"][0]["ceo_model"] = "forged"
    complete = lambda messages: ceo.RelayedText(
        json.dumps(payload), relay_line=ceo.RELAY_LINE_DIRECT
    )
    if tagged:
        complete = ceo.tag_completer(complete, ceo_pin.MODEL)
    result = ceo.plan("write", completer=complete, policy=cl.default_policy(), root=tmp_path)
    for target in [result, *result["steps"]]:
        if tagged:
            assert target["ceo_model"] == ceo_pin.MODEL
        else:
            assert "ceo_model" not in target


def run_service(
    monkeypatch,
    tmp_path,
    *,
    injected=False,
    mutate=False,
    delete_binding=False,
    forged=None,
    mutation_field="plan",
):
    payload = plan()
    if forged:
        (payload if forged == "plan" else payload["steps"][0])["ceo_model"] = "other"
    ledger = cl.CompanyLedger(root=tmp_path)
    service = runner.CompanyService(
        root=tmp_path,
        ledger=ledger,
        policy=cl.default_policy(),
        planner=(lambda request: payload) if injected else None,
        autostart=False,
        step_runner=lambda step, context: {"output": "done", "cost_cny": 0},
        redteam=lambda *a: {"verdict": "pass", "reviewer_model": "offline", "findings": []},
        deliver=lambda *a: None,
    )
    selections = []

    def completer(route=None, *, selected_model=""):
        selections.append(selected_model)

        def complete(messages):
            return ceo.RelayedText(json.dumps(payload), relay_line=ceo.RELAY_LINE_DIRECT)

        return ceo.tag_completer(complete, selected_model or ceo_pin.MODEL)

    monkeypatch.setattr(service, "ceo_completer", completer)
    accepted_models = []

    def review(request, results, *, completer):
        model = ceo.completer_model(completer)
        accepted_models.append(model)
        return {
            "verdict": "pass",
            "source": "model",
            "summary": "done",
            "issues": [],
            "model": model,
            "task_sha256": ceo.task_digest(request),
            "results_sha256": ceo.results_digest(results),
        }

    monkeypatch.setattr(ceo, "review", review)
    if mutate or delete_binding:
        original = service._redteam_round

        def attacked(task, p, results, round_, request=None):
            if mutate:
                (p if mutation_field == "plan" else p["steps"][0])["ceo_model"] = "other"
            ledger.set_plan(task["id"], p)
            if delete_binding:
                with ledger.connection() as db:
                    db.execute("DELETE FROM decisions WHERE kind='ceo_dispatch_bound'")
                    db.commit()
            return original(task, p, results, round_, request)

        monkeypatch.setattr(service, "_redteam_round", attacked)
    task_id = ledger.create_task("web", "write", owner=service.owner)
    service._process(dict(ledger.get_task(task_id)), "write")
    return ledger, task_id, selections, accepted_models


@pytest.mark.parametrize("injected", [False, True])
def test_dispatch_ledger_owns_acceptance_not_mutable_plan(
    inventory, monkeypatch, tmp_path, injected
):
    ledger, task_id, selections, accepted = run_service(monkeypatch, tmp_path, injected=injected)
    assert accepted == [ceo_pin.MODEL]
    assert selections == ["", ceo_pin.MODEL]
    with ledger.connection() as db:
        rows = db.execute(
            "SELECT detail_json FROM decisions WHERE kind='ceo_dispatch_bound'"
        ).fetchall()
    assert len(rows) == 1
    binding = json.loads(rows[0][0])
    assert binding["task_id"] == task_id
    assert binding["model_id"] == ceo_pin.MODEL
    assert binding["task_sha256"] == ceo.task_digest("write")
    assert ledger.get_task(task_id)["status"] == "done"


@pytest.mark.parametrize("injected", [False, True])
@pytest.mark.parametrize("where", ["plan", "step"])
@pytest.mark.parametrize("phase", ["planning", "acceptance"])
def test_identity_mismatch_fails_closed_with_audit(
    inventory, monkeypatch, tmp_path, injected, where, phase
):
    ledger, task_id, selections, accepted = run_service(
        monkeypatch,
        tmp_path,
        injected=injected,
        forged=where if phase == "planning" else None,
        mutate=phase == "acceptance",
        mutation_field=where,
    )
    assert ledger.get_task(task_id)["status"] == "failed"
    assert accepted == []
    assert selections == [""]
    with ledger.connection() as db:
        rows = db.execute(
            "SELECT kind,detail_json FROM decisions WHERE kind IN "
            "('ceo_dispatch_bound','ceo_plan_rejected') ORDER BY rowid"
        ).fetchall()
        if phase == "planning":
            assert (
                db.execute("SELECT COUNT(*) FROM steps WHERE task_id=?", (task_id,)).fetchone()[0]
                == 0
            )
    assert [r[0] for r in rows] == ["ceo_dispatch_bound", "ceo_plan_rejected"]
    audit = json.loads(rows[1][1])
    assert audit["task_id"] == task_id
    assert audit["errors"] == ["ceo_model_mismatch"]
    assert audit["phase"] == phase


@pytest.mark.parametrize(
    "field,value",
    [("task_id", "different-task"), ("task_sha256", "wrong-digest"), ("model_id", "other")],
)
def test_dispatch_row_tampering_cannot_rebind_identity(inventory, tmp_path, field, value):
    ledger = cl.CompanyLedger(root=tmp_path)
    binding = {
        "task_id": "task",
        "task_sha256": ceo.task_digest("write"),
        "model_id": ceo_pin.MODEL,
    }
    decision = ledger.decide("ceo", "ceo_dispatch_bound", binding)
    assert (
        runner.dispatch_bound_model(ledger, decision, "task", "write", ceo_pin.MODEL, root=tmp_path)
        == ceo_pin.MODEL
    )
    binding[field] = value
    # Deliberate attack only on this disposable test database, never production.
    with ledger.connection() as db:
        db.execute("UPDATE decisions SET detail_json=? WHERE id=?", (json.dumps(binding), decision))
        db.commit()
    assert (
        runner.dispatch_bound_model(ledger, decision, "task", "write", ceo_pin.MODEL, root=tmp_path)
        == ""
    )


def test_lost_dispatch_row_stops_before_acceptance_model(inventory, monkeypatch, tmp_path):
    ledger, task_id, selections, accepted = run_service(monkeypatch, tmp_path, delete_binding=True)
    assert accepted == []
    assert selections == [""]
    assert ledger.get_task(task_id)["status"] == "failed"


def test_missing_or_now_unavailable_dispatch_is_rejected(inventory, tmp_path):
    ledger = cl.CompanyLedger(root=tmp_path)
    assert (
        runner.dispatch_bound_model(
            ledger, "missing", "task", "write", ceo_pin.MODEL, root=tmp_path
        )
        == ""
    )
    decision = ledger.decide(
        "ceo",
        "ceo_dispatch_bound",
        {"task_id": "task", "task_sha256": ceo.task_digest("write"), "model_id": ceo_pin.MODEL},
    )
    inventory[:] = [r for r in inventory if r["id"] != ceo_pin.MODEL]
    assert (
        runner.dispatch_bound_model(ledger, decision, "task", "write", ceo_pin.MODEL, root=tmp_path)
        == ""
    )
