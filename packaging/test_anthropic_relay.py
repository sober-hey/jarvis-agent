"""Anthropic Messages 线路：协议选择、头部白名单、回包转换、失败转 0.95、红队禁用。

全部离线：``transport``/``opener`` 注入假传输，不打网络。
"""

from __future__ import annotations

import io
import json
import urllib.error
from pathlib import Path

import anthropic_relay
import ceo
import company_ledger
import model_roster
import pytest
import redteam_gate
import secretary


class FakeResponse:
    def __init__(self, payload: dict, status: int = 200):
        self._body = (
            json.dumps(payload).encode("utf-8") if not isinstance(payload, bytes) else payload
        )
        self.status = status
        self.closed = False

    def read(self) -> bytes:
        return self._body

    def close(self) -> None:
        self.closed = True


class Recorder:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls: list[dict] = []

    def __call__(self, request, timeout=None):
        headers = {str(k).lower(): v for k, v in request.header_items()}
        self.calls.append(
            {
                "url": request.full_url,
                "headers": headers,
                "body": json.loads(request.data.decode("utf-8")),
                "timeout": timeout,
            }
        )
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _anthropic_payload(text: str = "嗯", model: str = "claude-opus-5-5") -> dict:
    return {
        "id": "msg_test",
        "type": "message",
        "model": model,
        "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 12, "output_tokens": 3},
    }


def test_header_whitelist_allows_client_identity_and_anthropic_beta() -> None:
    got = anthropic_relay.validate_headers(
        {
            "User-Agent": "claude-cli/2.1.0 (external, cli)",
            "x-app": "cli",
            "anthropic-beta": "prompt-caching-2024-07-31",
        }
    )
    assert got == {
        "user-agent": "claude-cli/2.1.0 (external, cli)",
        "x-app": "cli",
        "anthropic-beta": "prompt-caching-2024-07-31",
    }


@pytest.mark.parametrize("name", ["authorization", "x-api-key", "cookie", "content-type", "host"])
def test_header_whitelist_rejects_credential_or_transport_headers(name: str) -> None:
    with pytest.raises(anthropic_relay.HeaderNotAllowed):
        anthropic_relay.validate_headers({name: "v"})


def test_header_value_type_length_and_control_chars() -> None:
    with pytest.raises(anthropic_relay.HeaderNotAllowed):
        anthropic_relay.validate_headers({"x-app": 1})  # type: ignore[dict-item]
    with pytest.raises(anthropic_relay.HeaderNotAllowed):
        anthropic_relay.validate_headers({"x-app": "x" * 257})
    with pytest.raises(anthropic_relay.HeaderNotAllowed):
        anthropic_relay.validate_headers({"x-app": "a\r\nb"})
    with pytest.raises(anthropic_relay.HeaderNotAllowed):
        anthropic_relay.validate_headers({"x-app": ""})


def test_anthropic_call_converts_messages_and_response() -> None:
    transport = Recorder(FakeResponse(_anthropic_payload()))
    envelope = anthropic_relay.anthropic_messages_call(
        "https://77api.top",
        "secret-key",
        "claude-opus-5-5",
        [
            {"role": "system", "content": "你是 CEO"},
            {"role": "user", "content": "只说一个字"},
        ],
        max_tokens=32,
        headers=anthropic_relay.CLAUDE_CODE_HEADERS,
        transport=transport,
    )
    call = transport.calls[0]
    assert call["url"] == "https://77api.top/v1/messages"
    assert call["headers"]["x-api-key"] == "secret-key"
    assert call["headers"]["anthropic-version"] == "2023-06-01"
    assert call["headers"]["user-agent"] == "claude-cli/2.1.0 (external, cli)"
    assert call["headers"]["x-app"] == "cli"
    assert call["body"]["system"] == "你是 CEO"
    assert call["body"]["messages"] == [{"role": "user", "content": "只说一个字"}]
    assert call["body"]["max_tokens"] == 32
    assert envelope["choices"][0]["message"]["content"] == "嗯"
    assert envelope["model"] == "claude-opus-5-5"
    assert envelope["usage"] == {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15}


def test_anthropic_call_strips_v1_suffix_and_handles_empty_content() -> None:
    transport = Recorder(FakeResponse(_anthropic_payload("ok")))
    anthropic_relay.anthropic_messages_call(
        "https://77api.top/v1", "k", "m", [{"role": "user", "content": "hi"}], transport=transport
    )
    assert transport.calls[0]["url"] == "https://77api.top/v1/messages"

    with pytest.raises(anthropic_relay.RelayError):
        anthropic_relay.anthropic_messages_call(
            "https://77api.top",
            "k",
            "m",
            [{"role": "user", "content": "hi"}],
            transport=Recorder(FakeResponse({"content": []})),
        )


def test_anthropic_http_error_maps_to_status_only() -> None:
    error = urllib.error.HTTPError(
        "https://77api.top/v1/messages", 502, "upstream access forbidden", {}, None
    )
    with pytest.raises(anthropic_relay.RelayError) as caught:
        anthropic_relay.anthropic_messages_call(
            "https://77api.top",
            "k",
            "m",
            [{"role": "user", "content": "hi"}],
            transport=Recorder(error),
        )
    assert str(caught.value) == "http_502"
    assert "k" not in str(caught.value)


def test_call_model_selects_protocol_by_api_mode() -> None:
    anthro = Recorder(FakeResponse(_anthropic_payload("a")))
    out = anthropic_relay.call_model(
        api_mode="anthropic_messages",
        base_url="https://77api.top",
        api_key="k",
        model="claude-opus-5-5",
        messages=[{"role": "user", "content": "hi"}],
        transport=anthro,
    )
    assert out["choices"][0]["message"]["content"] == "a"
    assert anthro.calls[0]["url"].endswith("/v1/messages")

    chat = Recorder(
        FakeResponse(
            {
                "id": "x",
                "model": "deepseek-flash",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "b"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 2},
            }
        )
    )
    out = anthropic_relay.call_model(
        api_mode="chat_completions",
        base_url="https://77api.top/v1",
        api_key="k",
        model="deepseek-flash",
        messages=[{"role": "user", "content": "hi"}],
        transport=chat,
    )
    assert out["choices"][0]["message"]["content"] == "b"
    assert chat.calls[0]["url"].endswith("/v1/chat/completions")
    assert chat.calls[0]["headers"]["authorization"] == "Bearer k"

    with pytest.raises(anthropic_relay.RelayError):
        anthropic_relay.call_model(
            api_mode="bogus",
            base_url="https://77api.top",
            api_key="k",
            model="m",
            messages=[{"role": "user", "content": "hi"}],
        )


def test_secretary_http_completer_uses_anthropic_wire() -> None:
    transport = Recorder(FakeResponse(_anthropic_payload("好")))
    complete = secretary.http_completer(
        "https://77api.top",
        "k",
        "claude-sonnet-5-5",
        api_mode="anthropic_messages",
        headers=anthropic_relay.CLAUDE_CODE_HEADERS,
        transport=transport,
        max_tokens=8,
    )
    assert complete([{"role": "user", "content": "一个字"}]) == "好"
    assert transport.calls[0]["body"]["max_tokens"] == 8
    assert "response_format" not in transport.calls[0]["body"]


def test_default_roster_registers_claude_relays_with_headers() -> None:
    loaded = model_roster.default_roster()
    relay = loaded.relays["77api-claude"]
    assert relay.api_mode == "anthropic_messages"
    assert relay.fallback_relay == "77api-claude-095"
    assert relay.headers == anthropic_relay.CLAUDE_CODE_HEADERS
    spare = loaded.relays["77api-claude-095"]
    assert spare.injection_tokens == 570
    assert loaded.models["claude-opus-5-5"].api_mode == "anthropic_messages"
    assert loaded.models["claude-opus-5-5"].headers == anthropic_relay.CLAUDE_CODE_HEADERS
    assert loaded.models["claude-opus-5-5-095"].model == "claude-opus-5-5"


def test_roster_rejects_non_whitelisted_header(tmp_path: Path) -> None:
    """红队 rc2 low：绑定校验先过，才测得到花名册层的头部白名单。

    旧用例用 ``/etc/jarvis/x.key`` + ``example.invalid``，在 key_file 绑定处就
    失败了，``authorization`` 头根本没进到校验。改用合法绑定（77api top）。
    """
    with pytest.raises(model_roster.RosterError) as caught:
        model_roster.add_relay(
            tmp_path / "data",
            "bad",
            "https://77api.top",
            "/etc/jarvis/77api-claude.key",
            headers={"authorization": "Bearer secret"},
        )
    assert "authorization" in str(caught.value)


def _roster_with_claude(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path, Path]:
    """两条 Claude 线路；key 用生产文件名，密钥目录指到临时目录。

    文件名必须命中 ``model_roster.KEY_FILE_HOSTS``（代码常量），所以测试只能
    换 ``KEY_DIR``，不能改绑定表 —— 那正是红队 high #2 要防的自助扩展。
    """
    root = tmp_path / "data"
    keys = tmp_path / "keys"
    keys.mkdir()
    monkeypatch.setattr(model_roster, "KEY_DIRS", (*model_roster.KEY_DIRS, keys))
    one = keys / "77api-claude.key"
    spare = keys / "77api-claude-095.key"
    for path, text in ((one, "key-one-rate"), (spare, "key-095-rate")):
        path.write_text(text, encoding="utf-8")
        path.chmod(0o600)
    model_roster.add_relay(
        root,
        "77api-claude",
        "https://77api.top",
        str(one),
        api_mode="anthropic_messages",
        headers=anthropic_relay.CLAUDE_CODE_HEADERS,
        fallback_relay="77api-claude-095",
        models=[
            {
                "id": "claude-fable-5-2",
                "capabilities": ("chat", "reasoning"),
                "context_length": 200000,
            },
            {
                "id": "claude-opus-5-5",
                "capabilities": ("chat", "reasoning"),
                "context_length": 200000,
            }
        ],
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
                "id": "claude-fable-5-2-095",
                "model": "claude-fable-5-2",
                "capabilities": ("chat", "reasoning"),
                "context_length": 200000,
            },
            {
                "id": "claude-opus-5-5-095",
                "model": "claude-opus-5-5",
                "capabilities": ("chat", "reasoning"),
                "context_length": 200000,
            }
        ],
    )
    return root, one, spare


def test_model_routes_returns_primary_then_095(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, one, spare = _roster_with_claude(tmp_path, monkeypatch)
    routes = model_roster.model_routes(root, "claude-opus-5-5")
    assert [Path(r["key_file"]) for r in routes] == [one, spare]
    assert routes[0]["api_mode"] == "anthropic_messages"
    assert routes[1]["injection_tokens"] == 570
    assert routes[0]["headers"]["x-app"] == "cli"


def test_ceo_completer_falls_back_to_095_and_tags_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, one, spare = _roster_with_claude(tmp_path, monkeypatch)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
    monkeypatch.delenv("JARVIS_COMPANY_BASE_URL", raising=False)
    monkeypatch.delenv("JARVIS_COMPANY_API_KEY", raising=False)
    monkeypatch.delenv("JARVIS_COMPANY_KEY_FILE", raising=False)
    monkeypatch.delenv("JARVIS_COMPANY_CEO_MODEL", raising=False)
    seen: list[dict] = []

    def fake_call(**kwargs):
        seen.append(kwargs)
        if len(seen) == 1:
            raise anthropic_relay.RelayError("http_502")
        return {"choices": [{"message": {"content": "过"}}]}

    monkeypatch.setattr(anthropic_relay, "call_model", fake_call)
    completer = ceo.completer_for(None, company_ledger.default_policy(), key_available=True)
    assert completer is not None
    assert completer([{"role": "user", "content": "验收"}]) == "过"
    assert [item["api_key"] for item in seen] == ["key-one-rate", "key-095-rate"]
    assert all(item["api_mode"] == "anthropic_messages" for item in seen)
    assert all(item["headers"]["x-app"] == "cli" for item in seen)
    assert ceo.completer_model(completer) == "claude-fable-5-2"  # CEO 所有者钉


def test_redteam_refuses_injected_relay_and_speaks_anthropic(tmp_path: Path) -> None:
    environ = {
        "JARVIS_77API_CLAUDE_KEY": "k1",
        "JARVIS_77API_CLAUDE_095_KEY": "k095",
    }
    spare = redteam_gate.HttpReviewer(environ=environ, opener=Recorder())
    assert spare.available("77api-claude-095") is False
    with pytest.raises(redteam_gate.ReviewUnavailable) as caught:
        spare(
            model="claude-opus-5-5",
            provider="77api-claude-095",
            messages=[{"role": "user", "content": "审"}],
        )
    assert "injected_relay" in str(caught.value)

    transport = Recorder(FakeResponse(_anthropic_payload("通过")))
    reviewer = redteam_gate.HttpReviewer(environ=environ, opener=transport)
    assert reviewer.available("jarvis-77api-claude") is True
    assert (
        reviewer(
            model="claude-opus-5-5",
            provider="jarvis-77api-claude",
            messages=[{"role": "user", "content": "审"}],
        )
        == "通过"
    )
    assert transport.calls[0]["url"] == "https://77api.top/v1/messages"
    assert transport.calls[0]["headers"]["x-app"] == "cli"


# --------------------------------------------------------------------------- #
# 红队 medium：上游错误回显、非法头值异常、截断回包、协议头覆盖
# --------------------------------------------------------------------------- #
def _http_error_with_body(
    message: str, *, kind: str = "invalid_request_error", status: int = 401
) -> urllib.error.HTTPError:
    body = json.dumps({"error": {"type": kind, "message": message}}).encode("utf-8")
    return urllib.error.HTTPError(
        "https://77api.top/v1/messages",
        status,
        "unauthorized",
        {"content-type": "application/json"},
        io.BytesIO(body),
    )


def test_upstream_error_message_never_echoes_the_key() -> None:
    """medium #1：上游 error.message 回显令牌时，异常文本里不得出现密钥或片段。"""
    secret = "sk-live-" + "b" * 30
    error = _http_error_with_body(
        f"Incorrect API key provided: {secret} (prefix {secret[:12]})"
    )
    with pytest.raises(anthropic_relay.RelayError) as caught:
        anthropic_relay.anthropic_messages_call(
            "https://77api.top",
            secret,
            "claude-opus-5-5",
            [{"role": "user", "content": "hi"}],
            transport=Recorder(error),
        )
    text = str(caught.value)
    assert text.startswith("http_401")
    assert secret not in text
    assert secret[:12] not in text
    assert secret[-8:] not in text
    # 上游 message 整段丢弃，只留 error.type（红队 rc2 low）。
    assert "invalid_request_error" in text
    assert "Incorrect API key" not in text


def test_transport_value_error_reports_only_the_exception_type() -> None:
    """medium #2 负控：http.client 的 ValueError 消息带整份头值时也不外泄。"""
    secret = "sk-live-" + "c" * 24

    class Exploding:
        def __call__(self, request, timeout=None):
            raise ValueError(f"Invalid header value {request.header_items()!r}")

    with pytest.raises(anthropic_relay.RelayError) as caught:
        anthropic_relay.chat_completions_call(
            "https://77api.top",
            secret,
            "deepseek-flash",
            [{"role": "user", "content": "hi"}],
            transport=Exploding(),
        )
    assert str(caught.value) == "bad_request_ValueError"
    assert secret not in str(caught.value)


def test_key_with_internal_newline_is_refused_before_any_request() -> None:
    """medium #2：key 文件里混进换行 → 固定错误码，且一次请求都不发。"""
    secret = "sk-live-" + "d" * 24
    transport = Recorder()
    with pytest.raises(anthropic_relay.RelayError) as caught:
        anthropic_relay.anthropic_messages_call(
            "https://77api.top",
            "line-one\n" + secret,
            "claude-opus-5-5",
            [{"role": "user", "content": "hi"}],
            transport=transport,
        )
    assert str(caught.value) == "bad_api_key"
    assert secret not in str(caught.value)
    assert transport.calls == []


def test_truncated_or_refused_replies_are_not_success() -> None:
    """medium #5：max_tokens/refusal 是半截回包，不能当成功交给 CEO。"""
    for reason in ("max_tokens", "refusal"):
        payload = _anthropic_payload("半截")
        payload["stop_reason"] = reason
        with pytest.raises(anthropic_relay.RelayError) as caught:
            anthropic_relay.anthropic_messages_call(
                "https://77api.top",
                "k",
                "claude-opus-5-5",
                [{"role": "user", "content": "hi"}],
                transport=Recorder(FakeResponse(payload)),
            )
        assert str(caught.value) == f"truncated:{reason}"
    # 负控：正常 end_turn 仍然成功，并保留原始 finish_reason。
    ok = anthropic_relay.anthropic_messages_call(
        "https://77api.top",
        "k",
        "claude-opus-5-5",
        [{"role": "user", "content": "hi"}],
        transport=Recorder(FakeResponse(_anthropic_payload("好"))),
    )
    assert ok["choices"][0]["finish_reason"] == "end_turn"


def test_openai_length_finish_reason_is_truncated() -> None:
    payload = {
        "id": "x",
        "model": "deepseek-flash",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "半截"},
                "finish_reason": "length",
            }
        ],
    }
    with pytest.raises(anthropic_relay.RelayError) as caught:
        anthropic_relay.chat_completions_call(
            "https://api.deepseek.com",
            "k",
            "deepseek-flash",
            [{"role": "user", "content": "hi"}],
            transport=Recorder(FakeResponse(payload)),
        )
    assert str(caught.value) == "truncated:length"


def test_anthropic_version_cannot_be_overridden() -> None:
    """low #8：协议头由本模块写；花名册/配置写 anthropic-version 直接拒。"""
    with pytest.raises(anthropic_relay.HeaderNotAllowed):
        anthropic_relay.validate_headers({"anthropic-version": "1999-01-01"})
    transport = Recorder(FakeResponse(_anthropic_payload("好")))
    anthropic_relay.anthropic_messages_call(
        "https://77api.top",
        "k",
        "claude-opus-5-5",
        [{"role": "user", "content": "hi"}],
        headers={"anthropic-beta": "prompt-caching-2024-07-31"},
        transport=transport,
    )
    assert transport.calls[0]["headers"]["anthropic-version"] == anthropic_relay.ANTHROPIC_VERSION
