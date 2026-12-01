"""company 非 MoA 路径的模型分诊埋点 e2e（验收报告第 2 轮 §4 第 4 条）。

从真实入口 ``CompanyService._step_runner`` 进入，验证：
- 开关 ``JARVIS_ROUTER_MODEL_MODE`` 打开时，执行器真正开跑之前对步骤提示文本做一次分诊，
  并在 coord.db 的 ``model_route_decisions`` 落一行（幂等键 = task_id + 步骤下标）；
- off（默认）时 coord.db 不建、不落行、执行照常。

全程不打真模型：把 ``model_router.triage``（分诊步骤里唯一出模型的函数）打桩，
只校验「埋点被调用 + 账本有行」。
"""

from __future__ import annotations

import sqlite3

import pytest

import company_ledger as cl
import company_runner
import model_router


def _make_service(root, runner):
    """最小可用的 CompanyService，注入步骤执行器，不自动起线程、不连真模型。"""
    ledger = cl.CompanyLedger(root / "company.db")
    return company_runner.CompanyService(
        root=root,
        ledger=ledger,
        step_runner=runner,
        redteam=lambda *a, **k: {"verdict": "pass", "reviewer_model": "rt", "findings": []},
        accept=lambda request, results: {
            "verdict": "pass", "summary": "ok", "issues": [], "model": "ceo-test", "source": "model"},
        deliver=lambda *a, **k: None,
        policy=cl.default_policy(),
        autostart=False,
    )


def _non_moa_step():
    return {"role": "执行部", "goal": "找到三份公告原文", "model_id": "gpt-6.1-sol",
            "provider": "dashscope", "effort": "medium", "moa": False,
            "parallel_group": 0, "needs_redteam": True}


def _coord_db(root):
    return root / "state" / "coord" / "coord.db"


def test_non_moa_step_records_triage_decision_when_router_on(tmp_path, monkeypatch):
    """开关 on：真实入口 _step_runner 触发埋点，coord.db.model_route_decisions 落一行。"""
    monkeypatch.setenv("JARVIS_ROUTER_MODEL_MODE", "on")

    triage_calls = []

    def fake_triage(text, *, root=None):
        # 分诊函数打桩：不打真模型，单独记录被调用与收到的提示文本。
        triage_calls.append(text)
        return {"kind": "extract", "difficulty": "中", "confidence": 0.9,
                "task_domain": "extract", "complexity": 0.2, "risk": "中",
                "cost_sensitivity": "中"}

    monkeypatch.setattr(model_router, "triage", fake_triage)

    executed = []

    def runner(step, context):
        executed.append((dict(step), dict(context)))
        return {"output": "执行部完成", "cost_cny": 0.0}

    service = _make_service(tmp_path, runner)
    step = _non_moa_step()
    result = service._step_runner(step, {"task_id": "c-triage", "index": 0,
                                         "request": "帮我把三份公告整理成一张对照表"})

    # 1) 埋点被调用一次，且收到的是本步提示文本（含步骤目标）。
    assert len(triage_calls) == 1
    assert "找到三份公告原文" in triage_calls[0]
    # 2) 执行照常，执行器照旧被真实调用。
    assert len(executed) == 1 and result["output"] == "执行部完成"

    # 3) coord.db 里确有对应分诊决策行，幂等键 = task_id + 步骤下标。
    db_path = _coord_db(tmp_path)
    assert db_path.exists(), "on 档应在 coord.db 落分诊账"
    with sqlite3.connect(str(db_path)) as db:
        rows = db.execute(
            "SELECT idem_key, tier, reason_code, features_json "
            "FROM model_route_decisions WHERE idem_key = ?",
            ("company_step_triage:c-triage:0",),
        ).fetchall()
    assert len(rows) == 1, f"应恰好一行分诊账，实际 {rows!r}"
    idem_key, _tier, reason_code, features_json = rows[0]
    assert idem_key == "company_step_triage:c-triage:0"
    # features 落盘即分诊产物（打桩值可见），证明写的是本次分诊结果而非静态映射。
    assert "input_sha16" in features_json
    assert reason_code != "off_static"


def test_non_moa_step_off_writes_nothing_and_executes(tmp_path, monkeypatch):
    """off（默认）负控：coord.db 不建、不落行、执行照常；分诊函数绝不被调用。"""
    monkeypatch.setenv("JARVIS_ROUTER_MODEL_MODE", "off")

    triage_calls = []

    def fake_triage(text, *, root=None):  # pragma: no cover - off 时不该被调到
        triage_calls.append(text)
        return {"task_domain": "other"}

    monkeypatch.setattr(model_router, "triage", fake_triage)

    executed = []

    def runner(step, context):
        executed.append(dict(context))
        return {"output": "off 档照常执行", "cost_cny": 0.0}

    service = _make_service(tmp_path, runner)
    result = service._step_runner(_non_moa_step(),
                                  {"task_id": "c-off", "index": 0, "request": "随便"})

    # 执行照常。
    assert result["output"] == "off 档照常执行"
    assert len(executed) == 1
    # 分诊函数未被调用；coord.db 未建；无行可写。
    assert triage_calls == []
    assert not _coord_db(tmp_path).exists(), "off 档不得建 coord.db"
