"""DashScope (Alibaba Cloud Bailian) image generation provider.

Talks to the native DashScope HTTP API (not the OpenAI-compatible mode):

    POST {base}/services/aigc/multimodal-generation/generation

``qwen-image-*`` models are synchronous and return an image URL in
``output.choices[0].message.content[*].image``; ``wan*-image`` models use the
same endpoint. Verified against the official docs on 2026-10-29.

The API key is never read from code or config: ``image_gen.dashscope.key_env``
names the environment variable (default ``JARVIS_DASHSCOPE_KEY``) that the
runtime populates from the key file.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import urllib.error
import urllib.request
from typing import Any, Optional

from agent.image_gen_provider import (
    DEFAULT_ASPECT_RATIO,
    ImageGenProvider,
    error_response,
    normalize_reference_images,
    resolve_aspect_ratio,
    save_b64_image,
    save_url_image,
    success_response,
)

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/api/v1"
DEFAULT_MODEL = "qwen-image-3.0"
DEFAULT_KEY_ENV = "JARVIS_DASHSCOPE_KEY"

# 2K sizes from the official wan/qwen image docs (aspect -> "W*H").
SIZE_BY_ASPECT = {
    "landscape": "2688*1536",
    "square": "2048*2048",
    "portrait": "1536*2688",
}

_IMAGE_MODELS = [
    {"id": "qwen-image-3.0", "display": "Qwen Image 3.0"},
    {"id": "qwen-image-3.0-pro", "display": "Qwen Image 3.0 Pro"},
    {"id": "wan2.7-image", "display": "Wan 2.7 Image"},
    {"id": "wan2.7-image-pro", "display": "Wan 2.7 Image Pro"},
]


# --------------------------------------------------------------------------- config
def _section() -> dict[str, Any]:
    """Return the ``image_gen.dashscope`` config block (or {})."""
    try:
        from hermes_cli.config import load_config_readonly

        cfg = load_config_readonly()
        block = cfg.get("image_gen") if isinstance(cfg, dict) else None
        sub = block.get("dashscope") if isinstance(block, dict) else None
        return sub if isinstance(sub, dict) else {}
    except Exception as exc:  # pragma: no cover - config always importable in engine
        logger.debug("dashscope image: config unavailable: %s", exc)
        return {}


def _settings() -> dict[str, str]:
    sub = _section()
    return {
        "base_url": str(os.environ.get("DASHSCOPE_BASE_URL") or sub.get("base_url") or DEFAULT_BASE_URL).rstrip("/"),
        "key_env": str(sub.get("key_env") or DEFAULT_KEY_ENV),
        "model": str(os.environ.get("DASHSCOPE_IMAGE_MODEL") or sub.get("model") or DEFAULT_MODEL),
    }


def _api_key(key_env: str) -> str:
    try:
        from agent.secret_scope import get_secret_str

        value = get_secret_str(key_env)
    except Exception:  # pragma: no cover
        value = None
    if not value:
        value = os.environ.get(key_env)
    return (value or "").strip()


# --------------------------------------------------------------------------- http
def _http_post_json(url: str, payload: dict[str, Any], api_key: str, timeout: float) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8", "replace")
    parsed = json.loads(body) if body else {}
    return parsed if isinstance(parsed, dict) else {}


def _extract_error(exc: urllib.error.HTTPError) -> tuple[str, str]:
    """Return (message, dashscope_code) from an HTTPError body when possible."""
    code = ""
    message = f"HTTP {exc.code}"
    try:
        raw = exc.read().decode("utf-8", "replace")
        doc = json.loads(raw) if raw else {}
        if isinstance(doc, dict):
            code = str(doc.get("code") or "")
            message = str(doc.get("message") or doc.get("error") or message)
    except Exception:
        pass
    return message, code


def _image_url_from_response(doc: dict[str, Any]) -> Optional[str]:
    output = doc.get("output") if isinstance(doc, dict) else None
    if isinstance(output, dict):
        choices = output.get("choices")
        if isinstance(choices, list):
            for choice in choices:
                msg = choice.get("message") if isinstance(choice, dict) else None
                content = msg.get("content") if isinstance(msg, dict) else None
                if isinstance(content, list):
                    for item in content:
                        if isinstance(item, dict) and isinstance(item.get("image"), str):
                            return item["image"]
        results = output.get("results")
        if isinstance(results, list):
            for item in results:
                if isinstance(item, dict) and isinstance(item.get("url"), str):
                    return item["url"]
    return None


# --------------------------------------------------------------------------- provider
class DashScopeImageGenProvider(ImageGenProvider):
    @property
    def name(self) -> str:
        return "dashscope"

    def list_models(self) -> list[dict[str, Any]]:
        return list(_IMAGE_MODELS)

    def is_available(self) -> bool:
        cfg = _settings()
        return bool(cfg["model"] and _api_key(cfg["key_env"]))

    def capabilities(self) -> dict[str, Any]:
        return {"modalities": ["text", "image"], "max_reference_images": 3}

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
        refs = normalize_reference_images(reference_image_urls)
        source = (image_url or "").strip() or None
        images: list[dict[str, Any]] = []
        if source:
            images.append({"image": source})
        for ref in refs or []:
            if len(images) >= 3:
                break
            images.append({"image": ref})
        if not text and not images:
            return error_response(
                error="prompt is required", error_type="invalid_request",
                provider=self.name, model=model, aspect_ratio=ratio,
            )

        api_key = _api_key(cfg["key_env"])
        if not api_key:
            return error_response(
                error=f"{cfg['key_env']} is not set; cannot call DashScope",
                error_type="missing_api_key", provider=self.name, model=model,
                prompt=text, aspect_ratio=ratio,
            )

        content: list[dict[str, Any]] = []
        if text:
            content.append({"text": text})
        content.extend(images)

        payload: dict[str, Any] = {
            "model": model,
            "input": {"messages": [{"role": "user", "content": content}]},
            "parameters": {"size": SIZE_BY_ASPECT[ratio], "n": 1, "watermark": False},
        }
        seed = kwargs.get("seed")
        if isinstance(seed, int):
            payload["parameters"]["seed"] = seed
        negative = kwargs.get("negative_prompt")
        if isinstance(negative, str) and negative.strip():
            payload["parameters"]["negative_prompt"] = negative.strip()
        if "prompt_extend" in kwargs:
            payload["parameters"]["prompt_extend"] = bool(kwargs["prompt_extend"])

        url = f"{cfg['base_url']}/services/aigc/multimodal-generation/generation"
        timeout = float(os.environ.get("DASHSCOPE_HTTP_TIMEOUT") or 120.0)
        try:
            doc = _http_post_json(url, payload, api_key, timeout)
        except urllib.error.HTTPError as exc:
            message, code = _extract_error(exc)
            return error_response(
                error=f"DashScope image API error: {message}" + (f" (code={code})" if code else ""),
                error_type="api_error", provider=self.name, model=model, prompt=text, aspect_ratio=ratio,
            )
        except (socket.timeout, TimeoutError) as exc:
            return error_response(
                error=f"DashScope image request timed out after {timeout}s: {exc}",
                error_type="timeout", provider=self.name, model=model, prompt=text, aspect_ratio=ratio,
            )
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, (socket.timeout, TimeoutError)):
                return error_response(
                    error=f"DashScope image request timed out after {timeout}s",
                    error_type="timeout", provider=self.name, model=model, prompt=text, aspect_ratio=ratio,
                )
            return error_response(
                error=f"DashScope image network error: {reason}",
                error_type="network_error", provider=self.name, model=model, prompt=text, aspect_ratio=ratio,
            )

        image_ref = _image_url_from_response(doc)
        if not image_ref:
            code = str(doc.get("code") or "") if isinstance(doc, dict) else ""
            msg = str(doc.get("message") or "") if isinstance(doc, dict) else ""
            return error_response(
                error="DashScope returned no image" + (f": {msg or code}" if (msg or code) else ""),
                error_type="api_error", provider=self.name, model=model, prompt=text, aspect_ratio=ratio,
            )

        local_path: Optional[str] = None
        if image_ref.startswith("data:") and ";base64," in image_ref:
            local_path = str(save_b64_image(image_ref.split(";base64,", 1)[1], prefix=f"dashscope_{model}"))
        else:
            try:
                local_path = str(save_url_image(image_ref, prefix=f"dashscope_{model}"))
            except Exception as exc:
                logger.warning("dashscope image: caching %s failed: %s", image_ref, exc)

        return success_response(
            image=local_path or image_ref,
            model=model,
            prompt=text,
            aspect_ratio=ratio,
            provider=self.name,
            modality="image" if images else "text",
            extra={"remote_url": image_ref, "cached": bool(local_path)},
        )


def register(ctx: Any) -> None:
    ctx.register_image_gen_provider(DashScopeImageGenProvider())
