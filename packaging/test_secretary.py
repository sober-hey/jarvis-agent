"""秘书分流：模型分类、严格输出限制、失败保守转 CEO，以及 HTTP 假模型。"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import company_ledger
import secretary


class FakeModel:
    def __init__(self, reply: str):
        self.reply = reply
        self.calls = 0
        self.messages = None

    def __call__(self, messages):
        self.calls += 1
        self.messages = messages
        return self.reply


def triage(text, reply=None, context=None, policy=None):
    completer = FakeModel(reply) if reply is not None else None
    return secretary.triage(text, context, completer=completer, policy=policy)


def test_common_question_goes_through_the_model():
    completer = FakeModel('{"kind":"query","difficulty":0,"confidence":0.9}')
    result = secretary.triage("现在几点", completer=completer)
    assert result["route"] == "direct"
    assert result["kind"] == "query"
    assert result["source"] == "model"
    assert completer.calls == 1


def test_model_routes_direct_and_ceo():
    direct = triage("帮我把上周的合同整理成一份对照表",
                    '{"kind":"chat","difficulty":1,"confidence":0.9}')
    assert direct["route"] == "direct" and direct["source"] == "model"

    ceo = triage("帮我把上周的合同整理成一份对照表",
                 '{"kind":"new_task","difficulty":4,"confidence":0.9}')
    assert ceo["route"] == "ceo" and ceo["difficulty"] == 4


def test_amend_route_depends_on_active_task():
    reply = '{"kind":"amend","difficulty":2,"confidence":0.9}'
    passive = triage("帮我查一下这周的公告", reply, context={"active_task": False})
    assert passive["route"] == "ceo"
    context = {"active_task": True, "last_reply": "正在整理中"}
    active = triage("帮我查一下这周的公告", reply, context=context)
    assert active["route"] == "steer"
    assert "当前有一件正在办的任务" in secretary.build_messages("x", context)[1]["content"]


@pytest.mark.parametrize("reply", [
    "{not json",
    '{"kind":"whatever","difficulty":2,"confidence":0.5}',
    '{"kind":"chat","difficulty":9,"confidence":0.5}',
    '{"kind":"chat","difficulty":2.5,"confidence":0.5}',
    '{"kind":"chat","difficulty":2}',
    '{"kind":"chat","difficulty":2,"confidence":1.5}',
])
def test_invalid_model_output_falls_back_to_ceo(reply):
    result = triage("帮我把上周的合同整理成一份对照表", reply)
    assert result["route"] == "ceo"
    assert result["kind"] == "new_task"
    assert result["source"] == "fallback"


def test_model_exception_falls_back_to_ceo():
    def boom(_messages):
        raise TimeoutError("slow")

    result = secretary.triage("帮我整理这些材料", completer=boom)
    assert result["route"] == "ceo"
    assert result["kind"] == "new_task"
    assert "失败" in result["reason"]


def test_empty_text_is_direct_chat_without_a_model():
    completer = FakeModel('{"kind":"new_task","difficulty":3,"confidence":0.9}')
    result = secretary.triage("   ", completer=completer)
    assert result["route"] == "direct" and result["kind"] == "chat"
    assert result["source"] == "empty"
    assert completer.calls == 0


def test_policy_secretary_model_is_used_for_default_completer(tmp_path, monkeypatch):
    key = tmp_path / "secretary.key"
    key.write_text("k", encoding="utf-8")
    monkeypatch.setenv("JARVIS_SECRETARY_KEY_FILE", str(key))
    monkeypatch.delenv("JARVIS_SECRETARY_BASE_URL", raising=False)
    policy = company_ledger.default_policy()
    policy["roles"]["secretary"]["model_id"] = "cheap-secretary"
    seen = {}

    def fake_http(base_url, api_key, model, **kwargs):
        seen["model"] = model
        seen["base_url"] = base_url
        seen.update(kwargs)
        return lambda messages: '{"kind":"chat","difficulty":0,"confidence":0.9}'

    monkeypatch.setattr(secretary, "http_completer", fake_http)
    completer = secretary.completer_for(
        {"base_url": "https://caller.invalid/v1", "api_key": "caller"}, policy)
    assert seen["model"] == "cheap-secretary"
    assert seen["base_url"] == "https://api.deepseek.com"
    assert seen["max_tokens"] == secretary.MAX_TOKENS
    assert seen["timeout"] == secretary.TIMEOUT_SECONDS
    assert seen["thinking"] is False  # 2026-11-22：换成 gpt-6.1-sol 后默认关思考（更快且判定质量一致）
    assert completer([{"role": "user", "content": "x"}])

    # 需要时可以用环境变量把思考档调回来，不用改代码。
    monkeypatch.setenv("JARVIS_SECRETARY_EFFORT", "medium")
    completer = secretary.completer_for(
        {"base_url": "https://caller.invalid/v1", "api_key": "caller"}, policy)
    assert seen["thinking"] == "medium"


def test_http_completer_hits_openai_compatible_endpoint():
    seen = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - http.server API
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen["body"] = body
            seen["auth"] = self.headers.get("Authorization")
            answer = {"choices": [{"message": {
                "content": '{"kind":"new_task","difficulty":3,"confidence":0.9}'}}]}
            blob = json.dumps(answer).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(blob)))
            self.end_headers()
            self.wfile.write(blob)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}/v1"
        completer = secretary.http_completer(base, "secret-key", "deepseek-flash", timeout=5)
        result = secretary.triage("帮我把合同整理成表", completer=completer)
        assert result["route"] == "ceo"
        assert seen["body"]["model"] == "deepseek-flash"
        assert seen["body"]["messages"][0]["role"] == "system"
        assert seen["auth"] == "Bearer secret-key"
    finally:
        server.shutdown()
        server.server_close()


def test_self_evaluate():
    assert secretary.self_evaluate()["ok"] is True
