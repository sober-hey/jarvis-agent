"""Anthropic Messages（``POST /v1/messages``）直连与协议选择。

背景（2026-10-30 实测，见 ``docs/reports/CLAUDE_RELAY.md``）：77api 的 Claude
分组只接受 Anthropic Messages 协议，并且必须同时带 Claude Code 客户端标识头
``user-agent: claude-cli/2.1.0 (external, cli)`` 与 ``x-app: cli``；用 OpenAI
``/chat/completions`` 打同一个模型会得到误导性的 403/502。花名册把这类线路登记
成 ``api_mode=anthropic_messages``，本模块负责：

* 头部白名单（只允许 ``user-agent`` / ``x-app`` / ``anthropic-*``）与类型、长度校验；
* OpenAI 形态 ``messages`` → Anthropic ``system`` + ``messages`` 的转换；
* 发出请求并把 Anthropic 回包转换成现有调用方熟悉的 OpenAI 形态
  （``choices[0].message.content`` / ``usage`` / 实际 ``model``）；
* :func:`call_model` 按 ``api_mode`` 选择协议，非 Anthropic 协议走
  ``chat/completions``。

安全：密钥只进请求头；本模块不打印、不记录请求头值。``transport`` 只为测试注入，
生产默认 :func:`urllib.request.urlopen`。
"""

from __future__ import annotations
import redact_util  # noqa: E402 - 同目录模块（脱敏单一来源）

import json
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from typing import Any

ANTHROPIC_VERSION = "2023-06-01"
#: 77api Claude 分组要求的客户端标识（2026-10-30 2×2×2 矩阵实测）。
CLAUDE_CODE_HEADERS: dict[str, str] = {
    "user-agent": "claude-cli/2.1.0 (external, cli)",
    "x-app": "cli",
}

MAX_HEADER_VALUE_CHARS = 256
_HEADER_NAME = re.compile(r"^(?:user-agent|x-app|anthropic-[a-z0-9-]{1,64})$")
#: 协议头由本模块自己写，名字再像也不许调用方覆盖。
_RESERVED_HEADERS = frozenset({"anthropic-version", "x-api-key", "authorization", "content-type"})
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
#: 正常结束的 ``stop_reason`` / ``finish_reason``；其余（max_tokens/length/refusal…）
#: 都是半截回包，不能当成成功交给 CEO 规划或红队结论。
_ANTHROPIC_STOP_OK = frozenset({"end_turn", "stop_sequence", "stop"})
_OPENAI_FINISH_OK = frozenset({"stop", "end_turn"})
_REDACTED = "[redacted]"
#: 上游错误里常见的令牌形态（用于脱敏；宁可多抹，不可漏密钥）。
_TOKEN_SHAPES = re.compile(
    r"(?i)(sk-[A-Za-z0-9_\-]{4,}|bearer\s+[A-Za-z0-9._\-]{4,}|[A-Za-z0-9_\-]{32,})"
)


class RelayError(RuntimeError):
    """协议调用失败；消息里只有状态码/异常类型，绝不含请求头或密钥。"""


class HeaderNotAllowed(RelayError):
    """自定义请求头不在白名单，或值类型/长度不合法。"""


def validate_headers(headers: Mapping[str, Any] | None) -> dict[str, str]:
    """返回小写名、去重后的白名单请求头；任何越界都抛 :class:`HeaderNotAllowed`。

    只允许 ``user-agent``、``x-app`` 和 ``anthropic-*``：这足够表达「模拟 Claude
    Code 客户端」，同时挡住把 ``authorization`` / ``x-api-key`` / cookie 之类凭据
    头写进花名册或引擎配置（凭据只从 key 文件按 provider 读取）。
    """

    if headers is None:
        return {}
    if not isinstance(headers, Mapping):
        raise HeaderNotAllowed("headers must be a mapping")
    out: dict[str, str] = {}
    for raw_name, raw_value in headers.items():
        if not isinstance(raw_name, str):
            raise HeaderNotAllowed("header name must be a string")
        name = raw_name.strip().lower()
        if not _HEADER_NAME.fullmatch(name) or name in _RESERVED_HEADERS:
            raise HeaderNotAllowed(f"header {name or raw_name!r} is not allowed")
        if not isinstance(raw_value, str):
            raise HeaderNotAllowed(f"header {name} value must be a string")
        value = raw_value.strip()
        if not value:
            raise HeaderNotAllowed(f"header {name} value must not be empty")
        if len(value) > MAX_HEADER_VALUE_CHARS:
            raise HeaderNotAllowed(f"header {name} value is too long")
        if _CONTROL.search(value):
            raise HeaderNotAllowed(f"header {name} value contains control characters")
        out[name] = value
    return out


def _messages_url(base_url: str) -> str:
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        raise RelayError("base_url is required")
    if base.endswith("/v1/messages"):
        return base
    if base.endswith("/v1"):
        return base + "/messages"
    return base + "/v1/messages"


def _chat_url(base_url: str) -> str:
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        raise RelayError("base_url is required")
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def split_system(messages: Sequence[Mapping[str, Any]]) -> tuple[str, list[dict[str, str]]]:
    """OpenAI 形态 messages → ``(system_text, anthropic_messages)``。

    只支持文本对话（CEO/秘书/红队评审都是文本）。``content`` 为分段列表时拼接其中
    的 text 段；遇到工具消息或非文本段直接拒绝，避免把不支持的结构静默发出去。
    """

    if not isinstance(messages, Sequence) or isinstance(messages, (str, bytes)):
        raise RelayError("messages must be a sequence")
    system_parts: list[str] = []
    converted: list[dict[str, str]] = []
    for index, item in enumerate(messages):
        if not isinstance(item, Mapping):
            raise RelayError(f"message {index} must be a mapping")
        role = str(item.get("role") or "").strip().lower()
        content = item.get("content")
        if isinstance(content, list):
            parts: list[str] = []
            for block in content:
                if isinstance(block, Mapping) and str(block.get("type") or "text") == "text":
                    parts.append(str(block.get("text") or ""))
                else:
                    raise RelayError(f"message {index} has a non-text content block")
            text = "".join(parts)
        elif isinstance(content, str):
            text = content
        elif content is None:
            text = ""
        else:
            raise RelayError(f"message {index} content must be text")
        if role == "system":
            if text:
                system_parts.append(text)
            continue
        if role not in {"user", "assistant"}:
            raise RelayError(f"message {index} role {role!r} is not supported")
        converted.append({"role": role, "content": text})
    if not converted:
        raise RelayError("messages must contain at least one user/assistant turn")
    return "\n\n".join(system_parts), converted


def _read_json(response: Any) -> dict[str, Any]:
    try:
        raw = response.read()
    finally:
        close = getattr(response, "close", None)
        if close is not None:
            close()
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        raise RelayError("bad_envelope") from None
    if not isinstance(parsed, dict):
        raise RelayError("bad_envelope")
    return parsed


def _redact(text: str, secret: str = "") -> str:
    """脱敏一段可能含凭据的文本（交给 packaging/redact_util.scrub 统一处理）。

    ``secret`` 只作为 **extra_values 交给值层**，并且把值层门槛放宽到 6 个字符；
    **绝不在这里自己先做文本替换**——先替会把 ``password`` 这类键名或 ``Bearer`` 这类认证前缀
    打掉，后面的形态规则就认不出赋值/认证头，反而制造漏脱敏路径（红队 redact r20 high）。
    """
    try:
        token = str(secret or "").strip()
        # secret 可能只有 6~7 个字符：放宽值层门槛到 6，但**仍由 scrub 在最后一步做替换**，
        # 绝不在进 scrub 之前自己先替（那会把 `password`/`Bearer` 等词打掉，破坏形态识别，r20 high）
        extra = (token, token[:12], token[-8:]) if token else ()
        return redact_util.scrub(text, extra_values=extra, min_value_len=6)
    except Exception:  # noqa: BLE001 - 连 str(secret) 抛错也不能把原文放出去
        return redact_util.REDACTION_UNAVAILABLE


def _check_api_key(api_key: object) -> str:
    """密钥只允许单个 token：空、超长、内嵌空白或控制字符一律拒绝。

    红队 medium #2：以前只 ``strip()`` 就写进 ``x-api-key``；key 文件内含换行时
    ``http.client`` 抛 ``ValueError('Invalid header value %r')``，消息里带着完整
    密钥。这里提前拒绝，错误码固定为 ``bad_api_key``（不含任何片段）。
    """
    key = str(api_key or "").strip()
    if not key:
        raise RelayError("no_api_key")
    if len(key) > 4096:
        raise RelayError("bad_api_key")
    if any(ch.isspace() for ch in key) or _CONTROL.search(key):
        raise RelayError("bad_api_key")
    return key


def _finish_reason(value: object, *, allowed: frozenset[str], allow_empty: bool = True) -> str:
    """规范化 ``stop_reason``/``finish_reason``；半截/拒答一律抛 ``truncated:``。

    红队 medium #5：``max_tokens`` 截断或 ``refusal`` 拒答以前被当成成功返回，
    CEO 计划 JSON 或红队结论可能是半截的。
    """
    reason = _CONTROL.sub("", str(value or "").strip().lower())[:40]
    if not reason:
        return "stop" if allow_empty else ""
    if reason not in allowed:
        safe = re.sub(r"[^a-z0-9_]", "", reason)[:40] or "unknown"
        raise RelayError("truncated:" + safe)
    return reason


def _http_error_detail(exc: urllib.error.HTTPError, *, api_key: str = "") -> str:
    """只提取上游 ``error.type``（白名单字符）；**丢弃** ``error.message``。

    红队 rc2 low：``error.message`` 是上游可控文本，脱敏只覆盖整串/前 12/后 8
    和通用令牌形态，中段片段或短 key 的变形仍可能漏出；注册表也只承诺
    「状态码 + 脱敏后的 error.type」。这里只留类型，字符集限制为字母数字和
    ``_.:-``，其余一律剔除；类型为空就只回状态码。
    """
    try:
        raw = exc.read()
    except Exception:  # noqa: BLE001 - 诊断信息拿不到就不能盖住状态码
        return ""
    if not raw:
        return ""
    try:
        payload = json.loads(raw.decode("utf-8", errors="replace"))
    except (TypeError, ValueError):
        return ""
    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return ""
    kind = re.sub(r"[^A-Za-z0-9_.:-]", "", str(error.get("type") or "").strip())[:80]
    return kind


def _send(
    request: urllib.request.Request,
    *,
    timeout: float,
    transport: Callable[..., Any] | None,
    api_key: str = "",
) -> dict[str, Any]:
    opener = transport or urllib.request.urlopen
    try:
        response = opener(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        detail = _http_error_detail(exc, api_key=api_key)
        raise RelayError(f"http_{exc.code}" + (f": {detail}" if detail else "")) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RelayError(type(exc).__name__) from None
    except (ValueError, UnicodeError) as exc:
        # http.client 对非法头值抛 ValueError（消息里带整份头值）→ 只回报类型名。
        raise RelayError("bad_request_" + type(exc).__name__) from None
    status = int(getattr(response, "status", 200) or 200)
    if status < 200 or status >= 300:
        close = getattr(response, "close", None)
        if close is not None:
            close()
        raise RelayError(f"http_{status}")
    return _read_json(response)


def _openai_envelope(
    *,
    model: str,
    content: str,
    usage: Mapping[str, Any] | None = None,
    finish_reason: str = "stop",
    response_id: str = "",
) -> dict[str, Any]:
    usage_in = usage or {}
    prompt = int(usage_in.get("prompt_tokens") or usage_in.get("input_tokens") or 0)
    completion = int(usage_in.get("completion_tokens") or usage_in.get("output_tokens") or 0)
    return {
        "id": response_id or f"msg_{int(time.time() * 1000)}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": finish_reason or "stop",
            }
        ],
        "usage": {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": int(usage_in.get("total_tokens") or (prompt + completion)),
        },
    }


def anthropic_messages_call(
    base_url: str,
    api_key: str,
    model: str,
    messages: Sequence[Mapping[str, Any]],
    *,
    max_tokens: int = 1024,
    temperature: float | None = None,
    headers: Mapping[str, Any] | None = None,
    timeout: float = 60.0,
    transport: Callable[..., Any] | None = None,
    system: str | None = None,
) -> dict[str, Any]:
    """调 Anthropic Messages，返回 OpenAI 兼容回包。

    ``headers`` 只接受 :func:`validate_headers` 的白名单；两个凭据头
    （``x-api-key`` / ``anthropic-version``）由本函数自己写，调用方覆盖不了
    ``x-api-key``（白名单里没有它）。返回结构：
    ``choices[0].message.content``、``usage.prompt_tokens/completion_tokens``、
    ``model`` = 上游实际返回的模型名（缺失才退回请求的 *model*）。
    """

    key = _check_api_key(api_key)
    model_name = str(model or "").strip()
    if not model_name:
        raise RelayError("model is required")
    if type(max_tokens) is not int or not 1 <= max_tokens <= 200_000:
        raise RelayError("max_tokens out of range")
    system_text, turns = split_system(messages)
    if system is not None:
        merged = "\n\n".join(part for part in (str(system).strip(), system_text) if part)
        system_text = merged
    body: dict[str, Any] = {
        "model": model_name,
        "max_tokens": max_tokens,
        "messages": turns,
    }
    # Claude Sonnet 5.5 拒绝非默认 temperature（400）；不传就是上游默认值。
    if temperature is not None:
        body["temperature"] = float(temperature)
    if system_text:
        body["system"] = system_text
    request_headers = {
        "content-type": "application/json",
        **validate_headers(headers),
        # 凭据/协议头放在合并之后写：调用方就算改白名单也覆盖不了。
        "x-api-key": key,
        "anthropic-version": ANTHROPIC_VERSION,
    }
    request = urllib.request.Request(
        _messages_url(base_url),
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=request_headers,
        method="POST",
    )
    payload = _send(request, timeout=float(timeout), transport=transport, api_key=key)
    blocks = payload.get("content")
    if not isinstance(blocks, list):
        raise RelayError("bad_envelope")
    text = "".join(
        str(block.get("text") or "")
        for block in blocks
        if isinstance(block, Mapping) and str(block.get("type") or "") == "text"
    )
    if not text.strip():
        raise RelayError("empty_content")
    return _openai_envelope(
        model=str(payload.get("model") or model_name),
        content=text,
        usage=payload.get("usage") if isinstance(payload.get("usage"), Mapping) else None,
        finish_reason=_finish_reason(payload.get("stop_reason"), allowed=_ANTHROPIC_STOP_OK),
        response_id=str(payload.get("id") or ""),
    )


def chat_completions_call(
    base_url: str,
    api_key: str,
    model: str,
    messages: Sequence[Mapping[str, Any]],
    *,
    max_tokens: int = 1024,
    temperature: float = 0.0,
    timeout: float = 60.0,
    transport: Callable[..., Any] | None = None,
    response_format: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """OpenAI 兼容 ``chat/completions`` 的最小实现（供 :func:`call_model` 分流）。"""

    key = _check_api_key(api_key)
    body: dict[str, Any] = {
        "model": str(model or ""),
        "messages": [dict(item) for item in messages],
        "temperature": float(temperature),
        "max_tokens": max_tokens,
    }
    if response_format is not None:
        body["response_format"] = dict(response_format)
    request = urllib.request.Request(
        _chat_url(base_url),
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + key},
        method="POST",
    )
    payload = _send(request, timeout=float(timeout), transport=transport, api_key=key)
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], Mapping):
        raise RelayError("bad_envelope")
    message = choices[0].get("message")
    content = message.get("content") if isinstance(message, Mapping) else None
    if not isinstance(content, str) or not content.strip():
        raise RelayError("empty_content")
    return _openai_envelope(
        model=str(payload.get("model") or model),
        content=content,
        usage=payload.get("usage") if isinstance(payload.get("usage"), Mapping) else None,
        finish_reason=_finish_reason(
            choices[0].get("finish_reason"), allowed=_OPENAI_FINISH_OK
        ),
        response_id=str(payload.get("id") or ""),
    )


def call_model(
    *,
    api_mode: str,
    base_url: str,
    api_key: str,
    model: str,
    messages: Sequence[Mapping[str, Any]],
    max_tokens: int = 1024,
    temperature: float | None = None,
    headers: Mapping[str, Any] | None = None,
    timeout: float = 60.0,
    transport: Callable[..., Any] | None = None,
    response_format: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """按花名册条目的 ``api_mode`` 选择协议，统一返回 OpenAI 兼容回包。"""

    mode = str(api_mode or "chat_completions").strip().lower()
    if mode in {"anthropic_messages", "anthropic", "messages"}:
        return anthropic_messages_call(
            base_url,
            api_key,
            model,
            messages,
            max_tokens=max_tokens,
            temperature=temperature,
            headers=headers,
            timeout=timeout,
            transport=transport,
        )
    if mode == "chat_completions":
        return chat_completions_call(
            base_url,
            api_key,
            model,
            messages,
            max_tokens=max_tokens,
            temperature=0.0 if temperature is None else temperature,
            timeout=timeout,
            transport=transport,
            response_format=response_format,
        )
    raise RelayError(f"unsupported_api_mode:{mode}")


def self_evaluate() -> dict[str, Any]:
    """离线自检：只核对头部白名单/URL 规则/消息转换，不发网络请求。"""
    checks: dict[str, bool] = {}
    try:
        validate_headers(CLAUDE_CODE_HEADERS)
        checks["client_headers_allowed"] = True
    except HeaderNotAllowed:
        checks["client_headers_allowed"] = False
    try:
        validate_headers({"authorization": "Bearer x"})
        checks["credential_header_rejected"] = False
    except HeaderNotAllowed:
        checks["credential_header_rejected"] = True
    checks["messages_url_v1"] = _messages_url("https://77api.top/v1") == (
        "https://77api.top/v1/messages"
    )
    checks["messages_url_bare"] = _messages_url("https://77api.top") == (
        "https://77api.top/v1/messages"
    )
    try:
        validate_headers({"anthropic-version": "1999-01-01"})
        checks["reserved_header_rejected"] = False
    except HeaderNotAllowed:
        checks["reserved_header_rejected"] = True
    secret = "sk-live-" + "a" * 24
    detail = _redact("bad key " + secret + " prefix " + secret[:12], secret)
    checks["error_detail_redacted"] = secret not in detail and secret[:12] not in detail
    try:
        _check_api_key("line-one\n" + secret)
        checks["control_key_rejected"] = False
    except RelayError as exc:
        checks["control_key_rejected"] = str(exc) == "bad_api_key" and secret not in str(exc)
    try:
        system, turns = split_system(
            [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
        )
        checks["system_lifted"] = system == "s" and turns == [{"role": "user", "content": "u"}]
    except RelayError:
        checks["system_lifted"] = False
    return {
        "ok": all(checks.values()),
        "checks": checks,
        "mode": "offline_protocol_only",
        "known_limitations": [
            "self_evaluate 不联网：真实 77api 可用性由实机验证报告负责",
            "只覆盖文本对话；工具调用/图片消息按不支持拒绝",
        ],
    }


__all__ = [
    "ANTHROPIC_VERSION",
    "CLAUDE_CODE_HEADERS",
    "HeaderNotAllowed",
    "MAX_HEADER_VALUE_CHARS",
    "RelayError",
    "anthropic_messages_call",
    "call_model",
    "chat_completions_call",
    "self_evaluate",
    "split_system",
    "validate_headers",
]
