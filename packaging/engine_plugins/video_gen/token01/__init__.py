"""豆比特中转站（token01.net）视频生成。

Sir 2026-11-22 定：视频生成走豆比特，模型 ``Doubao-Seedance-2.0``。它是**异步任务**
接口（同样不能用 chat/completions）：

    POST {base}/video/generations   {"model": "...", "prompt": "...", "duration": 5}
    → 200 {"task_id": "task_...", "status": "queued"}
    GET  {base}/videos/{task_id}    → {"status": "in_progress", "progress": 50}
                                    → {"status": "completed", "video_url"|"url"|"data":[{"url"}]}

拿到地址后与其它 provider 一样落盘到 cache/generated/videos 再回给工具层。
"""

from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.request
from typing import Any, Optional

from agent.video_gen_provider import (
    DEFAULT_ASPECT_RATIO,
    DEFAULT_RESOLUTION,
    VideoGenProvider,
    error_response,
    save_bytes_video,
    save_url_video,
    success_response,
)

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://token01.net/v1"
DEFAULT_MODEL = "Doubao-Seedance-2.0"
DEFAULT_KEY_ENV = "JARVIS_TOKEN01_KEY"

#: 轮询节奏：豆包 Seedance 正常 1–4 分钟出一条，短片段也要 1 分钟上下。
POLL_INTERVAL_SECONDS = 6.0
POLL_DEADLINE_SECONDS = 900.0

_VIDEO_MODELS = [
    {"id": DEFAULT_MODEL, "display": "Doubao Seedance 2.0"},
    {"id": "Doubao-Seedance-2.0-mini", "display": "Doubao Seedance 2.0 mini"},
]

_STATUS_DONE = {"completed", "succeeded", "success", "finished"}
_STATUS_FAILED = {"failed", "error", "cancelled", "canceled"}


def _section() -> dict[str, Any]:
    try:
        from hermes_constants import load_config  # type: ignore

        cfg = load_config() or {}
    except Exception:  # noqa: BLE001 - 配置缺失时用默认值
        return {}
    video_cfg = cfg.get("video_gen") if isinstance(cfg, dict) else None
    block = video_cfg.get("token01") if isinstance(video_cfg, dict) else None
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


def _opener() -> urllib.request.OpenerDirector:
    # 中转站不在 NO_PROXY 里时，本机代理会把请求打到一个不存在的端口上。
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _request(method: str, url: str, api_key: str, payload: Optional[dict[str, Any]] = None,
             timeout: float = 120.0) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        url, data=body, method=method,
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + api_key},
    )
    with _opener().open(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _extract_error(exc: urllib.error.HTTPError) -> tuple[str, str]:
    try:
        doc = json.loads(exc.read().decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return "provider_error", f"HTTP {exc.code}"
    error = doc.get("error") if isinstance(doc, dict) else None
    if isinstance(error, dict):
        return str(error.get("type") or "provider_error"), str(error.get("message") or "")[:300]
    return "provider_error", f"HTTP {exc.code}"


def _video_url(doc: dict[str, Any]) -> Optional[str]:
    """任务完成后的地址可能落在四种形状里，逐一看。"""
    for field in ("video_url", "url", "output_url", "download_url"):
        value = doc.get(field)
        if isinstance(value, str) and value.startswith("http"):
            return value
    data = doc.get("data")
    if isinstance(data, dict):
        for field in ("video_url", "url", "output_url"):
            value = data.get(field)
            if isinstance(value, str) and value.startswith("http"):
                return value
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                for field in ("url", "video_url", "output_url"):
                    value = item.get(field)
                    if isinstance(value, str) and value.startswith("http"):
                        return value
    for parent in ("output", "result", "content"):
        nested = doc.get(parent)
        if isinstance(nested, dict):
            found = _video_url(nested)
            if found:
                return found
    return None


def _download(url: str, model: str) -> Optional[str]:
    """落盘兜底：直连下载（绕开可能并不存在的本机代理），失败不升级为任务失败。"""
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "jarvis-token01/1.0"})
        with _opener().open(request, timeout=180.0) as response:
            raw = response.read()
        if not raw:
            return None
        return str(save_bytes_video(raw, prefix=f"token01_{model}"))
    except Exception as exc:  # noqa: BLE001 - 缓存失败不影响交付
        logger.warning("token01 video direct download failed: %s", type(exc).__name__)
        return None


class Token01VideoGenProvider(VideoGenProvider):
    @property
    def name(self) -> str:
        return "token01"

    def list_models(self) -> list[dict[str, Any]]:
        return list(_VIDEO_MODELS)

    def is_available(self) -> bool:
        cfg = _settings()
        return bool(cfg["model"] and _api_key(cfg["key_env"]))

    def capabilities(self) -> dict[str, Any]:
        return {
            "modalities": ["text"],
            "aspect_ratios": ["16:9", "9:16", "1:1"],
            "resolutions": ["480p", "720p", "1080p"],
            "min_duration": 4,
            "max_duration": 12,
            "supports_audio": False,
            "supports_negative_prompt": False,
            "supports_seed": True,
            "supports_upscale": False,
            "max_reference_images": 0,
        }

    def generate(
        self, prompt: str, *, model: Optional[str] = None, image_url: Optional[str] = None,
        reference_image_urls: Optional[list[str]] = None, duration: Optional[int] = None,
        aspect_ratio: str = DEFAULT_ASPECT_RATIO, resolution: str = DEFAULT_RESOLUTION,
        negative_prompt: Optional[str] = None, audio: Optional[bool] = None,
        seed: Optional[int] = None, **kwargs: Any,
    ) -> dict[str, Any]:
        cfg = _settings()
        chosen = str(model or cfg["model"])
        text = (prompt or "").strip()
        if not text:
            return error_response(
                error="prompt is required", error_type="invalid_request",
                provider=self.name, model=chosen, aspect_ratio=aspect_ratio,
            )
        api_key = _api_key(cfg["key_env"])
        if not api_key:
            return error_response(
                error=f"{cfg['key_env']} is not set; cannot call token01",
                error_type="missing_api_key", provider=self.name, model=chosen, prompt=text,
            )
        seconds = max(4, min(12, int(duration or 5)))
        payload: dict[str, Any] = {
            "model": chosen, "prompt": text, "duration": seconds,
            "aspect_ratio": aspect_ratio, "resolution": resolution,
        }
        if isinstance(seed, int):
            payload["seed"] = seed
        try:
            created = _request("POST", cfg["base_url"] + "/video/generations", api_key, payload)
        except urllib.error.HTTPError as exc:
            kind, message = _extract_error(exc)
            return error_response(error=message, error_type=kind, provider=self.name,
                                  model=chosen, prompt=text, aspect_ratio=aspect_ratio)
        except Exception as exc:  # noqa: BLE001
            return error_response(error=f"{type(exc).__name__}: {exc}"[:300],
                                  error_type="network_error", provider=self.name,
                                  model=chosen, prompt=text, aspect_ratio=aspect_ratio)

        task_id = str(created.get("task_id") or created.get("id") or "")
        if not task_id:
            return error_response(
                error="provider returned no task id", error_type="empty_response",
                provider=self.name, model=chosen, prompt=text, aspect_ratio=aspect_ratio,
            )

        deadline = time.time() + POLL_DEADLINE_SECONDS
        doc: dict[str, Any] = created
        remote: Optional[str] = None
        while time.time() < deadline:
            status = str(doc.get("status") or "").lower()
            if status in _STATUS_DONE:
                remote = _video_url(doc)
                if remote:
                    break
            if status in _STATUS_FAILED:
                detail = doc.get("error") or doc.get("message") or status
                return error_response(error=f"task {task_id} {status}: {detail}"[:300],
                                      error_type="api_error", provider=self.name,
                                      model=chosen, prompt=text, aspect_ratio=aspect_ratio)
            time.sleep(POLL_INTERVAL_SECONDS)
            try:
                doc = _request("GET", f"{cfg['base_url']}/videos/{task_id}", api_key, None, 60.0)
            except Exception as exc:  # noqa: BLE001 - 单次轮询失败不算任务失败
                logger.debug("token01 video poll error: %s", type(exc).__name__)

        if not remote:
            return error_response(
                error=f"task {task_id} not ready within {int(POLL_DEADLINE_SECONDS)}s",
                error_type="timeout", provider=self.name, model=chosen, prompt=text,
                aspect_ratio=aspect_ratio,
            )

        local_path: Optional[str] = None
        try:
            local_path = str(save_url_video(remote, prefix=f"token01_{chosen}"))
        except Exception as exc:  # noqa: BLE001 - 落盘失败仍交付远端地址
            logger.warning("token01 video download failed: %s", type(exc).__name__)
            local_path = _download(remote, chosen)
        return success_response(
            video=local_path or remote, model=chosen, prompt=text, provider=self.name,
            aspect_ratio=aspect_ratio, duration=seconds, modality="text",
            extra={"remote_url": remote, "task_id": task_id, "cached": bool(local_path)},
        )


def register(ctx: Any) -> None:
    ctx.register_video_gen_provider(Token01VideoGenProvider())
