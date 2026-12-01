"""豆比特中转站（token01.net）图片生成。

Sir 2026-11-22 定：图片生成走豆比特，模型 ``Doubao-Seedream-5.5``。接口是
OpenAI 兼容的图片接口（**不是** chat/completions —— 用对话接口调它会被明确拒绝）：

    POST {base}/images/generations
    {"model": "...", "prompt": "...", "size": "1024x1024", "response_format": "url"}
    → 200 {"data": [{"url": "https://...png"}]}

钥匙只从环境变量读（``image_gen.token01.key_env``，默认 ``JARVIS_TOKEN01_KEY``），
由运行时从 key 文件注入；代码与配置里不存在钥匙本体。
"""

from __future__ import annotations

import base64
import json
import logging
import os
import urllib.error
import urllib.request
from typing import Any, Optional

from agent.image_gen_provider import (
    DEFAULT_ASPECT_RATIO,
    ImageGenProvider,
    error_response,
    resolve_aspect_ratio,
    save_b64_image,
    save_url_image,
    success_response,
)

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://token01.net/v1"
DEFAULT_MODEL = "Doubao-Seedream-5.5"
DEFAULT_KEY_ENV = "JARVIS_TOKEN01_KEY"

#: 比例 → 像素尺寸（豆包 Seedream 支持 1K/2K 正方形与横竖版；用 2K 一档）。
SIZE_BY_ASPECT = {
    "landscape": "1664x928",
    "square": "1328x1328",
    "portrait": "928x1664",
}

_IMAGE_MODELS = [
    {"id": DEFAULT_MODEL, "display": "Doubao Seedream 5.5"},
    {"id": "Doubao-Seedream-5.0-pro", "display": "Doubao Seedream 5.0 Pro"},
]


def _section() -> dict[str, Any]:
    try:
        from hermes_constants import load_config  # type: ignore

        cfg = load_config() or {}
    except Exception:  # noqa: BLE001 - 配置缺失时用默认值
        return {}
    image_cfg = cfg.get("image_gen") if isinstance(cfg, dict) else None
    block = image_cfg.get("token01") if isinstance(image_cfg, dict) else None
    return block if isinstance(block, dict) else {}


def _settings() -> dict[str, str]:
    block = _section()
    return {
        "base_url": str(block.get("base_url") or DEFAULT_BASE_URL).rstrip("/"),
        "model": str(block.get("model") or DEFAULT_MODEL),
        "key_env": str(block.get("key_env") or DEFAULT_KEY_ENV),
    }


def _api_key(key_env: str) -> str:
    return str(os.environ.get(key_env, "") or "").strip()


def _http_post_json(url: str, payload: dict[str, Any], api_key: str, timeout: float) -> dict[str, Any]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + api_key},
        method="POST",
    )
    # 中转站不在 NO_PROXY 里时，本机代理会把请求打到一个不存在的端口上。
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _first_url(doc: dict[str, Any]) -> Optional[str]:
    data = doc.get("data")
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                for field in ("url", "image_url", "b64_json"):
                    value = item.get(field)
                    if isinstance(value, str) and value.startswith("http"):
                        return value
    for field in ("url", "image_url", "output_url"):
        value = doc.get(field)
        if isinstance(value, str) and value.startswith("http"):
            return value
    return None


def _extract_error(exc: urllib.error.HTTPError) -> tuple[str, str]:
    try:
        doc = json.loads(exc.read().decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return "provider_error", f"HTTP {exc.code}"
    error = doc.get("error") if isinstance(doc, dict) else None
    if isinstance(error, dict):
        return str(error.get("type") or "provider_error"), str(error.get("message") or "")[:300]
    return "provider_error", f"HTTP {exc.code}"


def _download(url: str, model: str) -> Optional[str]:
    """落盘兜底：直连下载（绕开可能不存在本机代理）。

    save_url_image 走的是引擎自己的 opener，会读 http_proxy；这台机器上代理
    并不总是活着（豆包的 TOS 域名也不在 NO_PROXY 里），所以失败时直连再试一次，
    既保住本地缓存，也不把失败变成整次生成失败。
    """
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "jarvis-token01/1.0"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=60.0) as response:
            raw = response.read()
        if not raw:
            return None
        return str(save_b64_image(base64.b64encode(raw).decode("ascii"), prefix=f"token01_{model}"))
    except Exception as exc:  # noqa: BLE001 - 缓存失败不影响交付
        logger.warning("token01 image direct download failed: %s", type(exc).__name__)
        return None


class Token01ImageGenProvider(ImageGenProvider):
    @property
    def name(self) -> str:
        return "token01"

    def list_models(self) -> list[dict[str, Any]]:
        return list(_IMAGE_MODELS)

    def is_available(self) -> bool:
        cfg = _settings()
        return bool(cfg["model"] and _api_key(cfg["key_env"]))

    def capabilities(self) -> dict[str, Any]:
        return {"modalities": ["text"], "max_reference_images": 0}

    def generate(
        self,
        prompt: str,
        aspect_ratio: str = DEFAULT_ASPECT_RATIO,
        *,
        image_url: Optional[str] = None,
        reference_image_urls: Optional[list[str]] = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        cfg = _settings()
        model = str(kwargs.get("model") or cfg["model"])
        ratio = resolve_aspect_ratio(aspect_ratio)
        text = (prompt or "").strip()
        if not text:
            return error_response(
                error="prompt is required", error_type="invalid_request",
                provider=self.name, model=model, aspect_ratio=ratio,
            )
        api_key = _api_key(cfg["key_env"])
        if not api_key:
            return error_response(
                error=f"{cfg['key_env']} is not set; cannot call token01",
                error_type="missing_api_key", provider=self.name, model=model,
                prompt=text, aspect_ratio=ratio,
            )
        payload: dict[str, Any] = {
            "model": model,
            "prompt": text,
            "size": SIZE_BY_ASPECT[ratio],
            "n": 1,
            "response_format": "url",
        }
        try:
            doc = _http_post_json(cfg["base_url"] + "/images/generations", payload, api_key, 180.0)
        except urllib.error.HTTPError as exc:
            kind, message = _extract_error(exc)
            return error_response(
                error=message, error_type=kind, provider=self.name, model=model,
                prompt=text, aspect_ratio=ratio,
            )
        except Exception as exc:  # noqa: BLE001 - 网络/超时统一按 provider 错误回
            return error_response(
                error=f"{type(exc).__name__}: {exc}"[:300], error_type="provider_error",
                provider=self.name, model=model, prompt=text, aspect_ratio=ratio,
            )
        remote = _first_url(doc)
        if not remote:
            return error_response(
                error="provider returned no image url", error_type="empty_response",
                provider=self.name, model=model, prompt=text, aspect_ratio=ratio,
            )
        local_path: Optional[str] = None
        try:
            local_path = str(save_url_image(remote, prefix=f"token01_{model}"))
        except Exception as exc:  # noqa: BLE001 - 下载失败也要把远端地址交出来
            logger.warning("token01 image download failed: %s", type(exc).__name__)
            local_path = _download(remote, model)
        return success_response(
            image=local_path or remote, model=model, prompt=text, aspect_ratio=ratio,
            provider=self.name, modality="text",
            extra={"remote_url": remote, "cached": bool(local_path)},
        )


def register(ctx: Any) -> None:
    ctx.register_image_gen_provider(Token01ImageGenProvider())
