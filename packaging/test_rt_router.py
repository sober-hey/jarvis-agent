"""rt-router：归属器提速 / 钉住线路 / 向量短路与召回 / 热路径 4 秒硬上限。

模型全部 monkeypatch 掉，绝不联网；向量线路在没有 onnxruntime 的 venv 里自然退化为不可用。
"""

from __future__ import annotations

import json
import sqlite3
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import chat_entry
import light_judge
import mode_flags  # noqa: F401  (确认开关已登记)
import session_lifecycle
import session_registry as reg_mod
import session_router as sr

PINNED = light_judge.PINNED_DS_FLASH


@pytest.fixture()
def root(tmp_path, monkeypatch):
    base = tmp_path / "data"
    base.mkdir(mode=0o700)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(base))
    monkeypatch.setenv("JARVIS_SESSION_MODE", "on")
    monkeypatch.setenv("JARVIS_SESSION_ROUTER_MODE", "on")
    monkeypatch.setenv("JARVIS_ARCHIVE_MODE", "off")
    return base


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    # 向量与嵌入一律不参与（除非用例自己覆盖）；CEO 也不可用。
    monkeypatch.setitem(sys.modules, "semantic_memory", None)
    monkeypatch.setattr(sr, "_VECTOR_LINE", None)
    monkeypatch.setenv("JARVIS_EMBEDDING_DIR", "/nonexistent/embeddings")
    import ceo_judge

    monkeypatch.setattr(ceo_judge, "judge", lambda *a, **k: None)


def _mk_session(root, title, kind="project", **kw):
    return reg_mod.open_registry(root).create(title=title, kind=kind, **kw)


def _state_db(root) -> sqlite3.Connection:
    path = Path(root) / "engine-home" / "state.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT, "
                 "session_id TEXT NOT NULL, role TEXT NOT NULL, content TEXT, timestamp REAL NOT NULL)")
    return conn


def _add_message(root, session_id, role, content, timestamp):
    conn = _state_db(root)
    conn.execute("INSERT INTO messages(session_id, role, content, timestamp) VALUES(?,?,?,?)",
                 (session_id, role, content, timestamp))
    conn.commit()
    conn.close()


def _pending(root, kind="attribution") -> list[dict]:
    path = Path(root) / "state" / "session" / "direction_pending.jsonl"
    if not path.exists():
        return []
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
               if line.strip()]
    done = {rec.get("done") for rec in records if "done" in rec}
    latest: dict[str, dict] = {}
    for rec in records:
        if "done" in rec:
            continue
        if kind is not None and str(rec.get("kind") or "") != kind:
            continue
        latest[str(rec.get("key"))] = rec
    return [value for key, value in latest.items() if key not in done]


# ---------------------------------------------------------------- 钉住线路请求体
def test_pinned_body_has_no_system_role_and_disabled_thinking():
    body = light_judge.pinned_body("指令正文", {"k": "v"})
    assert body["model"] == light_judge.PINNED_MODEL == "deepseek-flash"
    assert body["thinking"] == {"type": "disabled"}
    assert body["temperature"] == 0
    assert not any(message["role"] == "system" for message in body["messages"])
    assert [message["role"] for message in body["messages"]] == ["user"]
    # 指令与待判输入合并在同一条 user 消息里（该中转会忽略 system 指令）
    assert "指令正文" in body["messages"][0]["content"]
    assert '"k": "v"' in body["messages"][0]["content"]


def test_pinned_post_disables_system_proxy():
    import inspect

    source = inspect.getsource(light_judge._pinned_post)
    assert "ProxyHandler({})" in source


def _fake_key(tmp_path, monkeypatch, token="test-key-123") -> Path:
    base = tmp_path / "jarvis-base"
    (base / "etc" / "jarvis").mkdir(parents=True, mode=0o700)
    (base / light_judge.PINNED_KEY_RELATIVE).write_text(token + "\n", encoding="utf-8")
    monkeypatch.setenv("JARVIS_BASE", str(base))
    monkeypatch.setenv(light_judge.PINNED_ALLOW_IN_TESTS_ENV, "1")
    return base


def test_pinned_route_request_shape_end_to_end(tmp_path, monkeypatch):
    _fake_key(tmp_path, monkeypatch)
    captured: dict = {}

    def transport(url, body, headers, timeout):
        captured.update(url=url, body=json.loads(body), headers=headers, timeout=timeout)
        return json.dumps({"choices": [{"message": {
            "content": '{"session_id":"s-abc","confidence":0.93}'}}]}).encode("utf-8")

    monkeypatch.setattr(light_judge, "_PINNED_TRANSPORT", transport)
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    out = light_judge.judge("route", "你是归属器", {"待归属的消息（只判断归属，不要回答它）": "你好"},
                            schema_keys={"session_id": str, "confidence": float},
                            timeout=3.0, root=root, route=PINNED)

    assert out == {"session_id": "s-abc", "confidence": 0.93}
    assert captured["url"] == light_judge.PINNED_BASE_URL + "/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer test-key-123"
    assert captured["timeout"] == 3.0
    assert captured["body"]["thinking"] == {"type": "disabled"}
    assert captured["body"]["temperature"] == 0
    assert [m["role"] for m in captured["body"]["messages"]] == ["user"]
    # 每日调用计数按 task 分项落到 root/state/light_judge/usage-<日期>.json
    usage_files = list((root / "state" / "light_judge").glob("usage-*.json"))
    assert len(usage_files) == 1
    assert json.loads(usage_files[0].read_text(encoding="utf-8"))["tasks"]["route"] == 1


def test_pinned_route_hard_daily_cap_returns_none(tmp_path, monkeypatch):
    _fake_key(tmp_path, monkeypatch)
    calls: list[int] = []

    def transport(url, body, headers, timeout):
        calls.append(1)
        return json.dumps({"choices": [{"message": {
            "content": '{"session_id":"NEW","confidence":0.5}'}}]}).encode("utf-8")

    monkeypatch.setattr(light_judge, "_PINNED_TRANSPORT", transport)
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    schema = {"session_id": str, "confidence": float}
    assert light_judge.judge("route", "s", {"x": 1}, schema_keys=schema, root=root,
                             route=PINNED, daily_cap=2) is not None
    assert light_judge.judge("route", "s", {"x": 2}, schema_keys=schema, root=root,
                             route=PINNED, daily_cap=2) is not None
    assert light_judge.judge("route", "s", {"x": 3}, schema_keys=schema, root=root,
                             route=PINNED, daily_cap=2) is None
    assert len(calls) == 2  # 超限后一次请求都不发
    assert light_judge.usage_today(root)["route"] == 2


def test_pinned_route_never_calls_out_under_pytest_by_default(tmp_path, monkeypatch):
    _fake_key(tmp_path, monkeypatch)
    monkeypatch.delenv(light_judge.PINNED_ALLOW_IN_TESTS_ENV, raising=False)
    calls: list[int] = []
    monkeypatch.setattr(light_judge, "_PINNED_TRANSPORT",
                        lambda *a, **k: calls.append(1) or b"{}")
    assert light_judge.judge("route", "s", {"x": 1}, schema_keys={"session_id": str},
                             root=tmp_path, route=PINNED) is None
    assert calls == []


def test_secretary_line_unchanged_by_default(monkeypatch):
    import company_ledger
    import secretary

    monkeypatch.setattr(company_ledger, "secretary_endpoint",
                        lambda route=None, *, allow_fallback=True: {"base_url": "http://x",
                                                                    "api_key": "k"})
    monkeypatch.setattr(company_ledger, "load_policy", lambda root=None, **kw: {})
    seen: dict = {}

    def completer(base_url, api_key, model, **kwargs):
        def complete(messages):
            seen["messages"] = messages
            return '{"assign": true}'

        return complete

    monkeypatch.setattr(secretary, "http_completer", completer)
    out = light_judge.judge("t", "系统提示", {"sir_text": "x"}, schema_keys={"assign": bool})
    assert out == {"assign": True}
    # 秘书线路保持原样：仍然有 system 角色
    assert [m["role"] for m in seen["messages"]] == ["system", "user"]


# ---------------------------------------------------------------- 本地快速接受
def test_local_fast_accept_returns_without_model(root, monkeypatch):
    top = _mk_session(root, "甲")
    other = _mk_session(root, "乙")
    monkeypatch.setattr(sr, "lexical_candidates",
                        lambda conn, text, **k: {top: 1.0, other: 0.0})
    called: list[int] = []
    monkeypatch.setattr(sr, "judge_session_pick",
                        lambda *a, **k: called.append(1) or (None, 0.0))

    started = time.monotonic()
    result = sr.route(Path(root), message_key="mk-fast", text="甲那件事", channel="web")
    elapsed = time.monotonic() - started

    assert result.decision == "assign" and result.session_id == top
    assert result.method == "local_fast"
    assert result.context_scope == "session"
    assert called == []  # 零模型调用
    assert elapsed < 0.5
    noise = sr.local_candidates(Path(root), reg_mod.open_registry(root), text="甲那件事",
                                known=[])
    assert noise == []


def test_local_candidates_keep_unmatched_sessions(root, monkeypatch):
    """没有词法命中的会话仍留在候选里（否则「现在几点了」会被判新事）。"""
    a = _mk_session(root, "日常闲聊")
    b = _mk_session(root, "运维")
    monkeypatch.setattr(sr, "lexical_candidates", lambda conn, text, **k: {})
    ranked = sr.local_candidates(Path(root), reg_mod.open_registry(root), text="现在几点了",
                                 known=sr._known_sessions(reg_mod.open_registry(root)))
    assert {c.session_id for c in ranked} == {a, b}
    assert all(c.parts["certainty"] == 0.0 for c in ranked)


# ---------------------------------------------------------------- 模型超时/失败回落
def test_route_model_timeout_falls_back_and_enqueues_pending(root, monkeypatch):
    first = _mk_session(root, "甲")
    second = _mk_session(root, "乙")
    monkeypatch.setattr(sr, "lexical_candidates",
                        lambda conn, text, **k: {first: 0.6, second: 0.5})
    captured: dict = {}

    def judge(task, system, payload, **kwargs):
        captured["timeout"] = kwargs.get("timeout")
        captured["route"] = kwargs.get("route")
        raise TimeoutError("pinned line timed out")

    monkeypatch.setattr(light_judge, "judge", judge)
    started = time.monotonic()
    result = sr.route(Path(root), message_key="mk-timeout", text="那句话", channel="web")
    elapsed = time.monotonic() - started

    assert result.decision == "assign" and result.session_id == first
    assert result.method == "gray_spot"
    assert result.context_scope == "full"  # 兜底不许窄化上下文
    assert elapsed < 4.5
    assert captured["timeout"] == sr.ROUTE_MODEL_TIMEOUT == 4.0
    assert captured["route"] == PINNED
    pending = _pending(root, "attribution")
    assert len(pending) == 1
    payload = json.loads(pending[0]["payload"])
    assert payload["message_key"] == "mk-timeout" and payload["spot_session_id"] == first
    # 当场归属的引用已登记（后台 CEO 判不同可改挂）
    reg = reg_mod.open_registry(root)
    assert reg.resolve_ref("timeline_msg", "mk-timeout:0")["session_id"] == first


def test_route_model_pick_low_confidence_keeps_full_context(root, monkeypatch):
    first = _mk_session(root, "甲")
    second = _mk_session(root, "乙")
    monkeypatch.setattr(sr, "lexical_candidates",
                        lambda conn, text, **k: {first: 0.6, second: 0.5})
    monkeypatch.setattr(sr, "judge_session_pick", lambda *a, **k: (second, 0.30))

    result = sr.route(Path(root), message_key="mk-lowconf", text="那句话", channel="web")
    assert result.session_id == second
    assert result.method == "model"
    assert result.context_scope == "full"  # 模型自己也没把握 → 不窄化

    monkeypatch.setattr(sr, "judge_session_pick", lambda *a, **k: (second, 0.95))
    result = sr.route(Path(root), message_key="mk-highconf", text="那句话", channel="web")
    assert result.session_id == second and result.context_scope == "session"


# ---------------------------------------------------------------- 向量短路 / 召回
def test_vector_shortcut_assigns_without_calling_model(root, monkeypatch):
    first = _mk_session(root, "甲")
    second = _mk_session(root, "乙")
    monkeypatch.setattr(sr, "lexical_candidates", lambda conn, text, **k: {})
    monkeypatch.setattr(sr, "vector_top1", lambda root_, text, ids: (second, 0.987))
    monkeypatch.setattr(sr, "judge_session_pick",
                        lambda *a, **k: pytest.fail("短路后不应再调模型"))

    result = sr.route(Path(root), message_key="mk-vec", text="和上次一模一样的话", channel="web")
    assert result.decision == "assign" and result.session_id == second
    assert result.method == "vector_shortcut"
    assert result.context_scope == "session"
    assert first  # 另一路候选仍在候选表里


def test_vector_recall_merges_into_model_candidates(root, monkeypatch):
    first = _mk_session(root, "甲")
    second = _mk_session(root, "乙")
    third = _mk_session(root, "丙")
    monkeypatch.setattr(sr, "lexical_candidates",
                        lambda conn, text, **k: {first: 0.6, second: 0.5})
    monkeypatch.setattr(sr, "vector_top1", lambda root_, text, ids: (second, 0.4))  # 低于短路阈值
    monkeypatch.setattr(sr, "vector_recall", lambda root_, text, ids, k=5: [(third, 0.86)])
    captured: dict = {}

    def pick(text, candidates, **kwargs):
        captured["ids"] = [c.session_id for c in candidates]
        return None, 0.0

    monkeypatch.setattr(sr, "judge_session_pick", pick)
    result = sr.route(Path(root), message_key="mk-recall", text="那句话", channel="web")
    assert result.method == "gray_spot"  # 模型不可用 → 本地兜底
    # 交模型的候选：本地第一名在前，向量召回的也在里面，去重后不超过 K
    assert captured["ids"][0] == first
    assert third in captured["ids"]
    assert len(captured["ids"]) <= sr.ROUTE_MODEL_TOP_K


def test_vector_unavailable_degrades_silently(root, monkeypatch):
    sid = _mk_session(root, "甲")
    monkeypatch.setattr(sr, "lexical_candidates", lambda conn, text, **k: {sid: 0.5})
    assert sr.vector_line() is None            # 模型目录不存在 → 整条线路不可用
    assert sr.vector_top1(Path(root), "x", {sid}) is None
    assert sr.vector_recall(Path(root), "x", {sid}) == []
    result = sr.route(Path(root), message_key="mk-novec", text="随便", channel="web")
    assert result.decision in {"assign", "new"}  # 无向量也照常归属


# ---------------------------------------------------------------- 对话热路径上限
class _SleepyAttribution:
    """模拟一个「模型很慢」的归属：诚实等满给定预算，然后给不出结果。"""

    def __init__(self, seconds: float = 3.0) -> None:
        self.seconds = seconds
        self.started = time.monotonic()

    def wait(self, budget: float = sr.ROUTE_MODEL_TIMEOUT):
        time.sleep(min(self.seconds, float(budget)))
        return None


def test_hotpath_wait_is_bounded_by_budget(root, monkeypatch):
    monkeypatch.setenv("JARVIS_SESSION_ROUTER_MODE", "on")
    monkeypatch.setattr(chat_entry, "ROUTE_HOTPATH_BUDGET_SECONDS", 0.3)
    _add_message(root, "jarvis-timeline-a", "user", "随便一条历史", 1000.0)
    attribution = _SleepyAttribution(seconds=3.0)
    started = time.monotonic()
    chat_entry._timeline_history(Path(root), "jarvis-timeline-a", "你好", False,
                                 attribution=attribution)
    elapsed = time.monotonic() - started
    assert elapsed < 1.0  # 整轮等归属的时间被硬上限截住


def test_hotpath_timeout_keeps_full_timeline(root, monkeypatch):
    """模型超时/低把握时上下文必须包含全量最近时间线（绝不窄化）。"""
    monkeypatch.setenv("JARVIS_SESSION_ROUTER_MODE", "on")
    monkeypatch.setattr(chat_entry, "ROUTE_HOTPATH_BUDGET_SECONDS", 0.2)
    for index in range(3):
        _add_message(root, "jarvis-timeline-a", "user", f"历史消息{index}", 1000.0 + index)
    _add_message(root, "jarvis-timeline-a", "assistant", "历史回复", 2000.0)

    messages = chat_entry._timeline_history(Path(root), "jarvis-timeline-a", "现在呢", False,
                                            attribution=_SleepyAttribution(seconds=3.0))
    contents = [message["content"] for message in messages]
    assert any("历史消息0" in text for text in contents)
    assert any("历史消息2" in text for text in contents)
    assert any("历史回复" in text for text in contents)


def test_hotpath_high_confidence_uses_single_session_context(root, monkeypatch):
    monkeypatch.setenv("JARVIS_SESSION_ROUTER_MODE", "on")
    target = _mk_session(root, "甲")
    other = _mk_session(root, "乙")
    _add_message(root, target, "user", "甲的旧话", 1000.0)
    _add_message(root, other, "user", "乙的旧话", 1001.0)

    attribution = SimpleNamespace(
        wait=lambda budget=4.0: SimpleNamespace(decision="assign", session_id=target,
                                                context_scope="session",
                                                top=[sr.Candidate(target, 1.0, {}),
                                                     sr.Candidate(other, 0.5, {})]))

    messages = chat_entry._timeline_history(Path(root), "jarvis-timeline-a", "接着来", False,
                                            attribution=attribution)
    contents = " ".join(message["content"] for message in messages)
    assert "甲的旧话" in contents
    assert "乙的旧话" not in contents


def test_hotpath_low_confidence_adds_candidate_cards(root, monkeypatch):
    monkeypatch.setenv("JARVIS_SESSION_ROUTER_MODE", "on")
    first = _mk_session(root, "甲项目")
    second = _mk_session(root, "乙项目")
    _add_message(root, "jarvis-timeline-a", "user", "全量历史在", 1000.0)

    attribution = SimpleNamespace(
        wait=lambda budget=4.0: SimpleNamespace(decision="assign", session_id=first,
                                                context_scope="full",
                                                top=[sr.Candidate(first, 1.0, {}),
                                                     sr.Candidate(second, 0.9, {})]))

    messages = chat_entry._timeline_history(Path(root), "jarvis-timeline-a", "随便", False,
                                            attribution=attribution)
    contents = [message["content"] for message in messages]
    assert any("全量历史在" in text for text in contents)          # 全量时间线还在
    assert any("[候选会话" in text and "甲项目" in text for text in contents)
    assert any("[候选会话" in text and "乙项目" in text for text in contents)


def test_attribution_thread_returns_none_when_slow(root, monkeypatch):
    monkeypatch.setattr("session_router.route", lambda *a, **k: time.sleep(3) or None)
    attribution = chat_entry.start_attribution(Path(root), "jarvis-timeline-a", "你好", "web")
    started = time.monotonic()
    assert attribution.wait(0.2) is None
    assert time.monotonic() - started < 1.0


# ---------------------------------------------------------------- company 入站
def test_attribute_inbound_uses_fast_path(root, monkeypatch):
    import company_runner

    target = _mk_session(root, "甲")
    other = _mk_session(root, "乙")
    monkeypatch.setattr(sr, "lexical_candidates",
                        lambda conn, text, **k: {target: 1.0, other: 0.0})
    monkeypatch.setattr(sr, "judge_session_pick",
                        lambda *a, **k: pytest.fail("入站快路径不该调模型"))
    monkeypatch.setattr(company_runner, "_active_company_task_for_session", lambda r, sid: None)

    plan = company_runner.attribute_inbound(Path(root), text="接着甲那件事", channel="web",
                                            identity="web:fast")
    assert plan["session_action"] == "assign" and plan["session_id"] == target
