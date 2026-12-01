"""test_model_router —— F6.4/F6.5/F6.6 分层路由的单元测试（逐步追加）。"""

from __future__ import annotations


def _cand(model_id, tier, cost, valid=True, excluded_reason=""):
    return {"model_id": model_id, "tier": tier, "quality": 0.8, "cost_cny": cost,
            "capabilities": (), "valid": valid, "excluded_reason": excluded_reason}


def _view(*cands):
    import model_router as mr

    return mr.RosterView(candidates=tuple(cands))


# --------------------------------------------------------------- S6.4.1

def test_mechanical_task_picks_cheapest_lightweight():
    import model_router as mr

    view = _view(_cand("A", "lightweight", 0.01), _cand("B", "lightweight", 0.02),
                 _cand("C", "main", 0.10))
    dec = mr.route({"task_domain": "extract", "complexity": 0.1, "risk": "低"}, view)
    assert dec.chosen_model == "A"
    assert dec.reason_code == "mechanical_light"


def test_high_risk_goes_to_brain_and_flags_side_effects(monkeypatch):
    import confirm_policy

    import model_router as mr

    monkeypatch.setattr(confirm_policy, "classify", lambda action: "spend")
    view = _view(_cand("L", "lightweight", 0.01), _cand("B1", "brain", 2.0))
    dec = mr.route({"risk": "高", "complexity": 0.4}, view)
    assert dec.tier == "brain"
    assert dec.side_effects is True


def test_complex_above_threshold_defers_to_brain():
    import model_router as mr

    view = _view(_cand("C", "main", 0.1))
    dec = mr.route({"complexity": 0.95, "risk": "低", "task_domain": "plan"}, view)
    assert dec.reason_code == "complex_to_brain"
    assert dec.chosen_model is None


def test_key_group_mismatch_candidate_never_selected():
    import model_router as mr

    view = _view(
        _cand("BAD", "main", 0.001, valid=False, excluded_reason="key_group_mismatch"),
        _cand("GOOD", "main", 0.5),
    )
    for _ in range(50):
        dec = mr.route({"complexity": 0.4, "risk": "低", "task_domain": "write"}, view)
        assert dec.chosen_model != "BAD"
        assert dec.chosen_model == "GOOD"


def test_ceo_and_redteam_pinned_models_excluded(tmp_path, monkeypatch):
    import ceo_pin
    import model_roster
    import redteam_pin

    import model_router as mr

    class _Entry:
        def __init__(self, model):
            self.model = model

    class _Roster:
        def __init__(self):
            self.models = {
                "m-mid": _Entry("gpt-6.1-sol"),
                "m-ceo": _Entry(ceo_pin.MODEL),
                "m-red": _Entry(getattr(redteam_pin, "MODEL", "redteam-x")),
            }

    monkeypatch.setattr(model_roster, "load", lambda root: _Roster())
    monkeypatch.setattr(model_roster, "model_routes", lambda root, mid: [{"base_url": "u"}])
    monkeypatch.setattr(model_roster, "read_route_key", lambda route: "k")
    view = mr.build_roster_view(tmp_path)
    ids = {c["model_id"] for c in view.candidates}
    assert "m-ceo" not in ids
    assert "m-red" not in ids
    assert "m-mid" in ids


def test_no_candidate_returns_none_not_guess():
    import model_router as mr

    view = _view(_cand("X", "main", 0.1, valid=False, excluded_reason="key_group_mismatch"))
    dec = mr.route({"complexity": 0.4, "risk": "低", "task_domain": "other"}, view)
    assert dec.chosen_model is None
    assert dec.reason_code == "no_candidate"


def test_triage_stubbed_returns_none_softly(monkeypatch):
    import light_judge

    import model_router as mr

    monkeypatch.setattr(light_judge, "judge", lambda *a, **k: None)
    assert mr.triage("hello", root=None) is None


# --------------------------------------------------------------- S6.4.2

def _rows(root):
    import resource_monitor

    return resource_monitor.open_ledger(root).read("SELECT * FROM model_route_decisions")


def test_decision_recomputable_100_percent():
    import model_router as mr

    view = _view(_cand("A", "lightweight", 0.01), _cand("B", "main", 0.2))
    feats = {"task_domain": "write", "complexity": 0.4, "risk": "低"}
    first = mr.route(feats, view)
    for _ in range(100):
        again = mr.route(feats, view)
        assert again.chosen_model == first.chosen_model
        assert again.reason_code == first.reason_code


def test_key_group_mismatch_selected_zero_times(tmp_path, monkeypatch):
    import model_roster

    import model_router as mr

    monkeypatch.setenv("JARVIS_ROUTER_MODEL_MODE", "on")
    monkeypatch.setattr(mr, "triage",
                        lambda text, root=None: {"task_domain": "write", "complexity": 0.4,
                                                 "risk": "低", "confidence": 0.9})
    view = _view(_cand("BAD", "main", 0.001, valid=False, excluded_reason="key_group_mismatch"),
                 _cand("GOOD", "main", 0.5))
    monkeypatch.setattr(mr, "build_roster_view", lambda root, policy=None: view)
    monkeypatch.setattr(model_roster, "model_routes", lambda root, mid: [{"base_url": "u"}])
    monkeypatch.setattr(model_roster, "read_route_key", lambda route: "k")
    for _ in range(20):
        mr.decide_and_record(tmp_path, "do a write task")
    rows = _rows(tmp_path)
    assert rows
    assert all(r["chosen_model"] != "BAD" for r in rows)


def test_decision_persisted_with_policy_version(tmp_path, monkeypatch):
    import model_roster

    import model_router as mr

    monkeypatch.setenv("JARVIS_ROUTER_MODEL_MODE", "on")
    monkeypatch.setattr(mr, "triage",
                        lambda text, root=None: {"task_domain": "extract", "complexity": 0.1,
                                                 "risk": "低", "confidence": 0.9})
    view = _view(_cand("A", "lightweight", 0.01))
    monkeypatch.setattr(mr, "build_roster_view", lambda root, policy=None: view)
    monkeypatch.setattr(model_roster, "model_routes", lambda root, mid: [{"base_url": "u"}])
    monkeypatch.setattr(model_roster, "read_route_key", lambda route: "k")
    mr.decide_and_record(tmp_path, "extract fields", policy_version=3)
    rows = _rows(tmp_path)
    assert len(rows) == 1
    assert rows[0]["policy_version"] == 3
    assert rows[0]["features_json"]
    assert rows[0]["chosen_model"] == "A"


def test_self_evaluate_has_contract():
    import model_router as mr

    meta = mr.self_evaluate()
    for key in ("module", "domain", "current_version", "known_limitations"):
        assert key in meta


# --------------------------------------------------------------- S6.5.1

def _esc_rows(root):
    import resource_monitor

    return resource_monitor.open_ledger(root).read("SELECT * FROM escalation_events ORDER BY at")


def test_cascade_escalates_on_failed_light(tmp_path, monkeypatch):
    import model_router as mr

    monkeypatch.setenv("JARVIS_ROUTER_MODEL_MODE", "on")

    def attempt(tier):
        return {"assert_pass": tier != "lightweight"}

    out = mr.run_cascade(tmp_path, {"attempt": attempt, "route_id": "r-x"})
    assert out["passed"] is True
    assert out["final_tier"] == "main"
    kinds = [e["kind"] for e in _esc_rows(tmp_path)]
    assert "escalate" in kinds


def test_side_effect_step_never_redone(tmp_path, monkeypatch):
    import model_router as mr

    monkeypatch.setenv("JARVIS_ROUTER_MODEL_MODE", "on")
    calls = {"n": 0}

    def attempt(tier):
        calls["n"] += 1
        return {"assert_pass": False}

    out = mr.run_cascade(tmp_path, {"attempt": attempt}, side_effect_done=True)
    assert calls["n"] == 1  # 绝不重做
    rows = _esc_rows(tmp_path)
    assert any(int(r["side_effect"]) == 1 for r in rows)


def test_two_tiers_fail_goes_to_brain(tmp_path, monkeypatch):
    import model_router as mr

    monkeypatch.setenv("JARVIS_ROUTER_MODEL_MODE", "on")
    out = mr.run_cascade(tmp_path, {"attempt": lambda tier: {"assert_pass": False}})
    assert out["final_tier"] == "brain"
    assert out["passed"] is False


# --------------------------------------------------------------- S6.5.2

def test_recalibrate_proposes_new_policy_version_from_replay(tmp_path, monkeypatch):
    import model_router as mr

    monkeypatch.setenv("JARVIS_ROUTER_MODEL_MODE", "on")
    # 预置一条 policy_version=3 的升档事件
    mr._record_escalation(tmp_path, route_id="r-1", kind="escalate", from_tier="lightweight",
                          to_tier="main", confidence=0.5, pv=3)
    mr._record_escalation(tmp_path, route_id="r-1", kind="selfcheck_pass", from_tier="main",
                          confidence=0.9, pv=3)
    out = mr.recalibrate(tmp_path)
    assert out["candidate_policy_version"] >= 4
    assert out["report_path"]


def test_recalibrate_never_publishes_directly(tmp_path, monkeypatch):
    import model_router as mr

    monkeypatch.setenv("JARVIS_ROUTER_MODEL_MODE", "on")
    before = len(_rows(tmp_path)) if _rows(tmp_path) else 0
    mr.recalibrate(tmp_path)
    after = len(_rows(tmp_path)) if _rows(tmp_path) else 0
    assert before == after


# --------------------------------------------------------------- S6.6

def _res_decisions(root, kind):
    import resource_monitor

    return resource_monitor.open_ledger(root).read(
        "SELECT * FROM resource_decisions WHERE kind=?", (kind,)
    )


def test_warn_downgrades_but_does_not_block(tmp_path, monkeypatch):
    import model_router as mr

    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "on")
    monkeypatch.setattr(mr, "_day_cost", lambda root: mr.BUDGET_DAY * 0.9)
    gate = mr.budget_gate(tmp_path)
    assert gate["level"] == "warn"
    assert gate["downgrade"] is True
    assert gate["allow"] is True  # 不做预算拦截


def test_over_day_pauses_only_autonomous(tmp_path, monkeypatch):
    import model_router as mr

    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "on")
    monkeypatch.setattr(mr, "_day_cost", lambda root: mr.BUDGET_DAY * 1.5)
    auto = mr.budget_gate(tmp_path, autonomous=True)
    sir = mr.budget_gate(tmp_path, autonomous=False)
    assert auto["level"] == "paused" and auto["allow"] is False
    assert sir["allow"] is True  # Sir 发起继续


def test_cost_anomaly_pauses_single_task_and_alerts(tmp_path, monkeypatch):
    import model_router as mr

    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "on")
    traces = [{"run_id": "r1", "purpose": "p"}] * (mr.COST_REPEAT_THRESHOLD + 1)
    hit = mr.detect_cost_anomaly(tmp_path, traces=traces)
    assert hit is not None and hit["subject"] == "r1:p"
    assert len(_res_decisions(tmp_path, "pause")) >= 1


def test_off_mode_never_pauses(tmp_path, monkeypatch):
    import model_router as mr

    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "off")
    monkeypatch.setattr(mr, "_day_cost", lambda root: mr.BUDGET_DAY * 100)
    gate = mr.budget_gate(tmp_path, autonomous=True)
    assert gate["level"] == "normal" and gate["allow"] is True


def test_economy_proposal_uses_roster_swap_and_has_cost_delta(tmp_path, monkeypatch):
    import model_roster

    import model_router as mr

    monkeypatch.setattr(model_roster, "propose_swap",
                        lambda *a, **k: {"change_id": "c1"})
    out = mr.propose_economy(tmp_path, role="worker", current_model="cheap-a",
                             cheaper_model="cheap-b",
                             evidence={"before_cost": 1.0, "after_cost": 0.5})
    assert out["swap"]["change_id"] == "c1"
    assert out["cost_delta"] == 0.5
    assert len(_res_decisions(tmp_path, "model_swap_proposal")) >= 1


def test_spend_involved_goes_to_inbox(tmp_path, monkeypatch):
    import confirm_policy
    import decision_inbox
    import model_roster

    import model_router as mr

    monkeypatch.setattr(model_roster, "propose_swap", lambda *a, **k: {"change_id": "c2"})
    monkeypatch.setattr(confirm_policy, "classify", lambda action: "spend")
    calls = []
    monkeypatch.setattr(decision_inbox, "open_item",
                        lambda root, **kw: calls.append(kw) or "q-1")
    out = mr.propose_economy(tmp_path, role="worker", current_model="a",
                             cheaper_model="b",
                             evidence={"new_vendor": True, "before_cost": 2.0, "after_cost": 1.0})
    assert out["inbox"] is True
    assert calls and calls[0]["sir_class"] == "spend"
