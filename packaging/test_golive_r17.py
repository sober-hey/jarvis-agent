"""Candidate17: bounded planning repair and advisory source research contracts."""

import copy, json
import pytest
import ceo
import company_model_selection
import redteam_pin
import task_workers as tw
import search as shared
from test_ceo import policy, valid_plan, available_planning_models


@pytest.mark.parametrize(
    "field,value",
    [("error", ""), ("error", None), ("title", None), ("title", 17), ("title", {}), ("title", [])],
)
def test_fetch_protocol_rejects_explicit_errors_and_nonstring_title(field, value):
    body = {"title": "Public", "content": "body"}
    body[field] = value
    assert not shared._ds_fetch_success(200, body)
    assert not tw._host_fetch_protocol_success(200, body)


def test_fetch_real_success_shape_has_no_error():
    assert shared._ds_fetch_success(200, {"title": "Public", "content": "body"})


def test_plan_validation_failure_replans_once_with_exact_reason(available_planning_models):
    bad = valid_plan()
    bad["redteam"]["model_id"] = "deepseek-v4.1-flash"
    calls = []

    def complete(messages):
        calls.append(messages)
        return ceo.RelayedText(
            json.dumps(bad if len(calls) == 1 else valid_plan()), ceo.RELAY_LINE_DIRECT
        )

    result = ceo.plan("查公告", completer=complete, policy=policy())
    assert len(calls) == 2
    assert "redteam_model_not_allowed" in str(calls[1])
    assert result["redteam"]["model_id"] == redteam_pin.MODEL


def test_invalid_plan_repair_is_bounded(available_planning_models):
    bad = valid_plan()
    bad["redteam"]["model_id"] = "deepseek-v4.1-flash"
    calls = []

    def complete(messages):
        calls.append(messages)
        return ceo.RelayedText(json.dumps(bad), ceo.RELAY_LINE_DIRECT)

    with pytest.raises(ceo.PlanInvalid, match="redteam_model_not_allowed"):
        ceo.plan("查公告", completer=complete, policy=policy())
    assert len(calls) == 2


def test_prompt_example_uses_pinned_redteam_and_advisory_prior_art(available_planning_models):
    system = ceo.build_messages("小咖啡店推文", policy=policy())[0]["content"]
    example = json.loads(system[system.index("{\n") : system.index("\n}") + 2])
    assert example["redteam"] == {
        "model_id": redteam_pin.MODEL,
        "provider": redteam_pin.PROVIDER,
        "effort": redteam_pin.EFFORT,
    }
    assert "不设数量硬门槛" in system and "不阻塞后续" in system
    assert "最终成品引用" in system


def test_missing_recommendation_does_not_escape_plan(available_planning_models, monkeypatch):
    monkeypatch.setattr(ceo.model_recommendations, "load", lambda root=None: None)
    draft = valid_plan()
    result = ceo.plan(
        "查公告",
        completer=lambda messages: ceo.RelayedText(json.dumps(draft), ceo.RELAY_LINE_DIRECT),
        policy=policy(),
    )
    assert [step["goal"] for step in result["steps"]] == [step["goal"] for step in draft["steps"]]


def test_prior_art_auto_skip_for_single_low_effort_pure_text_plan(available_planning_models):
    plan = valid_plan(
        steps=[
            {
                "role": "执行部",
                "goal": "改写这句话",
                "model_id": "deepseek-flash",
                "provider": "test-direct",
                "effort": "low",
                "moa": False,
                "parallel_group": 0,
                "needs_redteam": True,
                "pure_text": True,
                "task_category": "wr_polish",
            }
        ]
    )
    recommendation = {"table": {"categories": [{"key": "wr_polish", "prior_art_kind": "creative"}]}}
    assert ceo.complete_missing_prior_art(plan, recommendation) == {
        "action": "skip",
        "reason": "系统判定：单步低难度纯文本任务",
    }
    assert plan["prior_art_skip_reason"] == "系统判定：单步低难度纯文本任务"
    assert len(plan["steps"]) == 1


def test_prior_art_auto_inserts_recommended_web_reference_step(
    available_planning_models, monkeypatch
):
    plan = valid_plan()
    plan["steps"][0]["task_category"] = "wr_gzh"
    recommendation = {
        "status": "ok",
        "table": {
            "categories": [
                {"key": "wr_gzh", "prior_art_kind": "creative"},
                {"key": "rs_search", "primary": "deepseek-flash", "secondary": ["deepseek-v4-pro"]},
            ]
        },
    }
    monkeypatch.setattr(
        company_model_selection,
        "candidates",
        lambda root=None: [
            {"id": "deepseek-flash", "line": "test-direct"},
            {"id": "deepseek-v4-pro", "line": "test-direct"},
        ],
    )
    event = ceo.complete_missing_prior_art(plan, recommendation)
    assert event["action"] == "insert"
    step = plan["steps"][0]
    assert step["prior_art"] is True and step["task_category"] == "rs_search"
    assert step["model_id"] == "deepseek-flash" and step["provider"] == "test-direct"
    assert step["toolsets"] == ["web"] and step["parallel_group"] == 0
    assert plan["steps"][1]["parallel_group"] >= 1


@pytest.mark.parametrize("existing", ["prior_art", "skip"])
def test_prior_art_autofill_does_not_override_ceo_choice(
    available_planning_models, monkeypatch, existing
):
    plan = valid_plan()
    plan["steps"][1]["task_category"] = "wr_gzh"
    recommendation = {
        "table": {
            "categories": [
                {"key": "wr_gzh", "prior_art_kind": "creative"},
                {"key": "rs_search", "primary": "deepseek-flash", "secondary": []},
            ]
        }
    }
    if existing == "prior_art":
        plan["steps"][0].update(prior_art=True, task_category="rs_search", pure_text=False)
    else:
        plan["prior_art_skip_reason"] = "CEO理由：单句改写"
    assert ceo.complete_missing_prior_art(plan, recommendation) is None
    assert len(plan["steps"]) == 2


def test_missing_prior_art_is_filled_before_plan_repair(available_planning_models, monkeypatch):
    draft = valid_plan()
    draft["steps"][1]["task_category"] = "wr_gzh"
    monkeypatch.setattr(
        company_model_selection,
        "candidates",
        lambda root=None: [
            {
                "id": name,
                "line": line,
                "capabilities": ["chat", "reasoning"],
                "benchmark": None,
                "price": None,
                "task_types": ["chat", "reasoning"],
                "benchmarks": [],
            }
            for name, line in [
                ("deepseek-flash", "test-direct"),
                ("deepseek-v4-pro", "test-direct"),
                ("gpt-6.1-sol", "77api-gpt"),
            ]
        ],
    )
    calls = []

    def complete(messages):
        calls.append(messages)
        return ceo.RelayedText(json.dumps(draft), ceo.RELAY_LINE_DIRECT)

    result = ceo.plan("写一篇咖啡店公众号开业推文", completer=complete, policy=policy())
    assert len(calls) == 1
    assert result["steps"][0]["prior_art"] is True
    assert result["_prior_art_adjustment"]["action"] == "insert"


def test_prior_art_step_narrows_read_only_tools_to_web_only():
    assert tw.step_toolsets({"read_only": True, "toolsets": ["web"]}, None) == ["web"]


def test_revision_secondary_preserves_gemini_preference_without_cross_vendor_fallback():
    table = json.loads(
        (__import__("pathlib").Path(__file__).with_name("model_recommendations.json")).read_text()
    )
    by_key = {row["key"]: row for row in table["categories"]}
    for key in ("wr_gzh", "wr_fiction", "wr_polish"):
        row = by_key[key]
        assert row["secondary"][-1] == "gemini-3.1-pro-preview"
        assert "gpt-6.1-sol" not in row["secondary"]
        assert row["secondary"][0].startswith("gemini-")
        assert "Gemini 同厂修订升档" in row["reason"]


def test_revision_fallback_does_not_change_primary_or_use_opus():
    table = json.loads(
        (__import__("pathlib").Path(__file__).with_name("model_recommendations.json")).read_text()
    )
    by_key = {row["key"]: row for row in table["categories"]}
    for key in ("wr_gzh", "wr_fiction", "wr_polish"):
        assert by_key[key]["primary"] == "gemini-3.8-flash"
        assert "claude-opus-5-5" not in by_key[key]["secondary"]


@pytest.mark.parametrize(
    "goal", ["检索5-8个真实开业样本", "至少5个咖啡开业案例", "搜集 8 篇真实推文"]
)
def test_prior_art_quantity_language_cannot_create_hard_gate(available_planning_models, goal):
    draft = valid_plan()
    draft["steps"][0].update(prior_art=True, goal=goal, parallel_group=0, pure_text=False)
    draft["steps"][1].update(task_category="wr_gzh", parallel_group=1)
    assert not [e for e in ceo.validate_plan(draft, policy()) if e.startswith("prior_art")]


def test_prior_art_no_minimum_and_empty_result_permitted(available_planning_models):
    draft = valid_plan()
    draft["steps"][0].update(
        prior_art=True,
        goal="搜索现有写法，搜到多少交多少；零结果也记录参考范围，不阻塞后续写作",
        parallel_group=0,
        pure_text=False,
    )
    draft["steps"][1].update(task_category="wr_gzh", parallel_group=1)
    assert not ceo.validate_plan(draft, policy())


def test_host_receipts_uses_eight_urls_and_final_citations_first(monkeypatch):
    seen = []

    def extract(urls):
        seen.extend(urls)
        return {
            "success": True,
            "results": [
                {"url": u, "success": True, "status_code": 200, "content": "body"} for u in urls
            ],
        }

    monkeypatch.setattr(tw, "_host_web_extract", extract)
    text = (
        "候选资料\n"
        + "\n".join("https://example.com/c" + str(i) for i in range(10))
        + "\n最终成品引用\nhttps://example.com/final"
    )
    rows = tw.host_independent_web_receipts(text)
    assert len(rows) == 8 and seen[0] == "https://example.com/c0"


def test_background_receipt_does_not_wait_for_host_inventory(tmp_path, monkeypatch):
    import time, threading, http.client
    import chat_launcher, web_server, hosted_systems
    from test_chat_launcher import config

    root = chat_launcher.prepare_root(tmp_path / "web")
    monkeypatch.setenv("JARVIS_TASK_WORKERS", "1")
    monkeypatch.setenv("JARVIS_TURN_JUDGE", "on")
    monkeypatch.setenv("JARVIS_TASK_REPLY", "on")
    monkeypatch.setenv("JARVIS_TASK_LEDGER_DB", str(root / "task-ledger.db"))
    monkeypatch.setattr(tw, "classify", lambda *_: {"kind": "new_task"})
    calls = []

    def slow_refresh(*a, **k):
        calls.append(True)
        time.sleep(1.2)
        return {}

    monkeypatch.setattr(hosted_systems, "refresh", slow_refresh)
    server = web_server.DevServer(0, config(12345), "FAKE", root, 12345)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
    try:
        start = time.monotonic()
        conn.request(
            "POST",
            "/api/chat",
            json.dumps({"prompt": "写说明", "attempt_id": "e1371101-5613-4b6a-8d7c-859660e73274"}),
            {
                "Content-Type": "application/json",
                "Origin": f"http://127.0.0.1:{server.server_port}",
            },
        )
        response = conn.getresponse()
        result = json.loads(response.read())
        assert response.status == 200 and "task_id" in result and time.monotonic() - start < 1
        assert not calls
    finally:
        conn.close()
        server.stop(timeout=3)
        thread.join(3)


def test_host_batch_transport_mixed_outcome_and_eight_cap(monkeypatch):
    monkeypatch.setattr(tw, "worker_web_key_env", lambda: {"DEEPSEEK_SEARCH_KEY": "test"})
    calls = []

    def fetch(url, key, timeout):
        calls.append((url, timeout))
        if url.endswith("/1"):
            raise TimeoutError("probe")
        return {"http_status": 200, "body": {"title": "Public", "content": "body"}}

    monkeypatch.setattr(tw, "_host_fetch_one", fetch)
    result = tw._host_web_extract(["https://example.com/" + str(i) for i in range(10)])
    # 单页上限已放宽到 12s（2026-11-18：3s 抓不到官方文档站 = 没有回执）
    assert len(calls) == 8 and all(0 < t <= 12 for _, t in calls)
    assert [r["success"] for r in result["results"]] == [True, False] + [True] * 6


@pytest.mark.parametrize(
    "goal",
    [
        "搜到3个真实案例就交3个，零结果也允许",
        "参考3篇文章即可，没有也完成记录，不阻塞写作",
        "检索5-8个真实开业样本，搜到多少交多少，零结果可完成",
    ],
)
def test_advisory_prior_art_can_describe_quantity(available_planning_models, goal):
    draft = valid_plan()
    draft["steps"][0].update(prior_art=True, goal=goal, parallel_group=0, pure_text=False)
    draft["steps"][1].update(task_category="wr_gzh", parallel_group=1)
    assert not ceo.validate_plan(draft, policy())


def test_final_citation_heading_not_incidental_prose(monkeypatch):
    seen = []
    monkeypatch.setattr(tw, "_host_web_extract", lambda urls: seen.extend(urls) or {"results": []})
    text = (
        "最终成品引用应放在文末。\n候选资料：\n"
        + "\n".join("https://example.com/c" + str(i) for i in range(10))
        + "\n## 最终成品引用\nhttps://example.com/final\n## 其他候选\nhttps://example.com/spare"
    )
    tw.host_independent_web_receipts(text)
    assert len(seen) == 8 and seen[0] == "https://example.com/c0"


def test_per_url_error_never_inherits_other_url_batch_error(monkeypatch):
    monkeypatch.setattr(
        tw,
        "_host_web_extract",
        lambda urls: {
            "success": False,
            "error": "batch had a timeout",
            "results": [
                {"url": urls[0], "success": True, "status_code": 200, "content": "ok"},
                {
                    "url": urls[1],
                    "success": False,
                    "status_code": None,
                    "error": "TimeoutError",
                    "content": "",
                },
            ],
        },
    )
    rows = tw.host_independent_web_receipts("https://example.com/ok https://example.com/timeout")
    assert rows[0]["success"] is True and rows[0]["error"] == ""
    assert rows[1]["error"] == "TimeoutError"


def test_prior_art_brief_and_review_keep_truth_gate():
    import company_runner as cr
    import redteam_gate as rg

    brief = cr.build_step_brief(
        {"prior_art": True, "goal": "搜索写法", "role": "情报部"},
        {"request": "咖啡推文", "index": 0},
    )
    assert "不设数量硬门槛" in brief and "不阻塞后续" in brief
    assert "引用不得超过摘录范围" in brief
    assert "逐URL" in rg.SYSTEM_PROMPT and "参考范围" in rg.SYSTEM_PROMPT


def test_mixed_batch_preserves_individual_url_success(monkeypatch):
    monkeypatch.setattr(
        tw,
        "_host_web_extract",
        lambda urls: {
            "success": False,
            "results": [
                {"url": urls[0], "success": True, "status_code": 200, "content": "ok"},
                {
                    "url": urls[1],
                    "success": False,
                    "status_code": None,
                    "error": "TimeoutError",
                    "content": "",
                },
            ],
        },
    )
    rows = tw.host_independent_web_receipts("https://example.com/ok https://example.com/timeout")
    assert [r["success"] for r in rows] == [True, False]
