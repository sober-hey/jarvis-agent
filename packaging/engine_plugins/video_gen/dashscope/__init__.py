"""DashScope (Alibaba Cloud Bailian) video generation provider.

Async DashScope protocol:

    POST {base}/services/aigc/video-generation/video-synthesis   (X-DashScope-Async: enable)
    GET  {base}/tasks/{task_id}                                  -> PENDING/RUNNING/SUCCEEDED/FAILED

Every submission costs money, so a task id is **persisted before polling** and an
interrupted run (process restart, timeout) resumes the same task instead of
submitting again. ``generate()`` never re-submits automatically.

The API key is read from the environment variable named by
``video_gen.dashscope.key_env`` (default ``JARVIS_DASHSCOPE_KEY``).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import socket
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Optional

from agent.video_gen_provider import (
    DEFAULT_ASPECT_RATIO,
    DEFAULT_RESOLUTION,
    VideoGenProvider,
    error_response,
    save_url_video,
    success_response,
)

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/api/v1"
DEFAULT_MODEL = "wan2.7-t2v"
DEFAULT_KEY_ENV = "JARVIS_DASHSCOPE_KEY"
DEFAULT_POLL_INTERVAL = 5.0
DEFAULT_POLL_TIMEOUT = 900.0

_VIDEO_MODELS = [
    {"id": "wan2.7-t2v", "display": "Wan 2.7 T2V"},
    {"id": "wan2.6-t2v", "display": "Wan 2.6 T2V"},
    {"id": "wan2.5-t2v-preview", "display": "Wan 2.5 T2V (preview)"},
    {"id": "wan2.2-t2v-plus", "display": "Wan 2.2 T2V Plus"},
]

_TERMINAL_FAILED = {"FAILED", "CANCELED", "CANCELLED", "UNKNOWN"}


# --------------------------------------------------------------------------- config
def _section() -> dict[str, Any]:
    try:
        from hermes_cli.config import load_config_readonly

        cfg = load_config_readonly()
        block = cfg.get("video_gen") if isinstance(cfg, dict) else None
        sub = block.get("dashscope") if isinstance(block, dict) else None
        return sub if isinstance(sub, dict) else {}
    except Exception as exc:  # pragma: no cover
        logger.debug("dashscope video: config unavailable: %s", exc)
        return {}


def _settings() -> dict[str, Any]:
    sub = _section()
    return {
        "base_url": str(os.environ.get("DASHSCOPE_BASE_URL") or sub.get("base_url") or DEFAULT_BASE_URL).rstrip("/"),
        "key_env": str(sub.get("key_env") or DEFAULT_KEY_ENV),
        "model": str(os.environ.get("DASHSCOPE_VIDEO_MODEL") or sub.get("model") or DEFAULT_MODEL),
        "poll_interval": float(os.environ.get("DASHSCOPE_POLL_INTERVAL") or sub.get("poll_interval_s") or DEFAULT_POLL_INTERVAL),
        "poll_timeout": float(os.environ.get("DASHSCOPE_POLL_TIMEOUT") or sub.get("poll_timeout_s") or DEFAULT_POLL_TIMEOUT),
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
def _http_json(method: str, url: str, api_key: str, timeout: float, payload: Optional[dict[str, Any]] = None,
               extra_headers: Optional[dict[str, str]] = None) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    headers.update(extra_headers or {})
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8", "replace")
    parsed = json.loads(body) if body else {}
    return parsed if isinstance(parsed, dict) else {}


def _extract_error(exc: urllib.error.HTTPError) -> tuple[str, str]:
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


# --------------------------------------------------------------------------- job state
def _jobs_dir() -> Path:
    home = os.environ.get("HERMES_HOME")
    base = Path(home) if home else Path.home() / ".hermes"
    path = base / "cache" / "generated" / "video_jobs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _job_key(model: str, prompt: str, image_url: Optional[str], aspect_ratio: str,
             resolution: str, duration: int, seed: Optional[int], negative_prompt: Optional[str]) -> str:
    blob = json.dumps(
        {"model": model, "prompt": prompt, "image_url": image_url, "aspect_ratio": aspect_ratio,
         "resolution": resolution, "duration": duration, "seed": seed, "negative_prompt": negative_prompt},
        sort_keys=True, ensure_ascii=False,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def _state_path(key: str) -> Path:
    return _jobs_dir() / f"dashscope_{key}.json"


def _load_state(key: str) -> Optional[dict[str, Any]]:
    path = _state_path(key)
    if not path.exists():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else None
    except Exception:
        return None


def _save_state(key: str, state: dict[str, Any]) -> None:
    path = _state_path(key)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _drop_state(key: str) -> None:
    try:
        _state_path(key).unlink()
    except FileNotFoundError:
        pass


# --------------------------------------------------------------------------- provider
class DashScopeVideoGenProvider(VideoGenProvider):
    @property
    def name(self) -> str:
        return "dashscope"

    def list_models(self) -> list[dict[str, Any]]:
        return list(_VIDEO_MODELS)

    def is_available(self) -> bool:
        cfg = _settings()
        return bool(cfg["model"] and _api_key(cfg["key_env"]))

    def capabilities(self) -> dict[str, Any]:
        return {
            "modalities": ["text", "image"],
            "aspect_ratios": ["16:9", "9:16", "1:1", "4:3", "3:4"],
            "resolutions": ["480p", "720p", "1080p"],
            "max_duration": 15, "min_duration": 1,
            "supports_audio": False, "supports_negative_prompt": True,
            "supports_seed": True, "supports_upscale": False, "max_reference_images": 0,
        }

    # -- helpers ----------------------------------------------------------
    def _poll(self, base_url: str, task_id: str, api_key: str, interval: float, timeout: float) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        last_status = "PENDING"
        while True:
            doc: dict[str, Any] = {}
            try:
                doc = _http_json("GET", f"{base_url}/tasks/{task_id}", api_key, min(30.0, timeout))
            except urllib.error.HTTPError as exc:
                message, code = _extract_error(exc)
                return {"ok": False, "error": f"poll HTTP error: {message}"
                        + (f" (code={code})" if code else ""), "error_type": "api_error", "task_id": task_id}
            except (socket.timeout, TimeoutError):
                doc = {}
            except urllib.error.URLError as exc:
                reason = getattr(exc, "reason", exc)
                if not isinstance(reason, (socket.timeout, TimeoutError)):
                    return {"ok": False, "error": f"poll network error: {reason}",
                            "error_type": "network_error", "task_id": task_id}
                doc = {}
            output_raw = doc.get("output") if isinstance(doc, dict) else None
            output = output_raw if isinstance(output_raw, dict) else {}
            last_status = str(output.get("task_status") or last_status).upper()
            if last_status == "SUCCEEDED":
                url = output.get("video_url") or output.get("videoUrl")
                if isinstance(url, str) and url:
                    return {"ok": True, "video_url": url, "task_id": task_id}
                return {"ok": False, "error": "task SUCCEEDED but no video_url in response",
                        "error_type": "api_error", "task_id": task_id}
            if last_status in _TERMINAL_FAILED:
                msg = output.get("message") or output.get("code") or last_status
                return {"ok": False, "error": f"task {last_status}: {msg}",
                        "error_type": "task_failed", "task_id": task_id, "status": last_status}
            if time.monotonic() + interval > deadline:
                return {
                    "ok": False,
                    "error": f"timed out after {timeout:.0f}s waiting for task {task_id} "
                             f"(last status {last_status}); task may still complete — not resubmitted",
                    "error_type": "timeout", "task_id": task_id, "status": last_status,
                }
            time.sleep(interval)

    def generate(
        self,
        prompt: str,
        *,
        model: Optional[str] = None,
        image_url: Optional[str] = None,
        reference_image_urls: Optional[list[str]] = None,
        duration: Optional[int] = None,
        aspect_ratio: str = DEFAULT_ASPECT_RATIO,
        resolution: str = DEFAULT_RESOLUTION,
        negative_prompt: Optional[str] = None,
        audio: Optional[bool] = None,
        seed: Optional[int] = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        cfg = _settings()
        model_id = str(model or cfg["model"])
        ratio = (aspect_ratio or DEFAULT_ASPECT_RATIO).strip()
        res = (resolution or DEFAULT_RESOLUTION).strip()
        dur = int(duration or 5)
        text = (prompt or "").strip()
        source = (image_url or "").strip() or None
        negative = (negative_prompt or "").strip() or None
        modality = "image" if source else "text"

        def _fail(message: str, error_type: str, extra: Optional[dict[str, Any]] = None) -> dict[str, Any]:
            resp = error_response(error=message, error_type=error_type, provider=self.name,
                                  model=model_id, prompt=text, aspect_ratio=ratio)
            resp.update({"duration": dur, "modality": modality})
            resp.update(extra or {})
            return resp

        if not text and not source:
            return _fail("prompt is required", "invalid_request")

        key = _job_key(model_id, text, source, ratio, res, dur, seed, negative)
        state = _load_state(key)

        if bool(kwargs.get("cancel")):
            task_id = (state or {}).get("task_id")
            return _fail(
                "DashScope does not expose a cancel endpoint; the task keeps running server-side"
                + (f" (task_id={task_id})" if task_id else ""),
                "cancel_unsupported", {"task_id": task_id},
            )

        api_key = _api_key(cfg["key_env"])
        if not api_key:
            return _fail(f"{cfg['key_env']} is not set; cannot call DashScope", "missing_api_key")

        base_url = cfg["base_url"]
        interval = float(cfg["poll_interval"])
        timeout = float(cfg["poll_timeout"])

        if state and state.get("task_id"):
            # Resume an in-flight submission instead of paying for a new one.
            logger.info("dashscope video: resuming task %s (no resubmit)", state["task_id"])
            task_id = str(state["task_id"])
            resumed = True
        else:
            body: dict[str, Any] = {
                "model": model_id,
                "input": {"prompt": text},
                "parameters": {
                    "resolution": res.upper(), "ratio": ratio, "duration": dur,
                    "prompt_extend": True, "watermark": False,
                },
            }
            if negative:
                body["input"]["negative_prompt"] = negative
            if source:
                body["input"]["img_url"] = source
            if isinstance(seed, int):
                body["parameters"]["seed"] = seed

            url = f"{base_url}/services/aigc/video-generation/video-synthesis"
            try:
                doc = _http_json("POST", url, api_key, 60.0, body, {"X-DashScope-Async": "enable"})
            except urllib.error.HTTPError as exc:
                message, code = _extract_error(exc)
                return _fail(f"DashScope video submit error: {message}"
                             + (f" (code={code})" if code else ""), "api_error")
            except (socket.timeout, TimeoutError):
                return _fail("DashScope video submit timed out before a task id was returned; "
                             "outcome unknown — NOT retried automatically", "timeout")
            except urllib.error.URLError as exc:
                reason = getattr(exc, "reason", exc)
                return _fail(f"DashScope video submit network error: {reason}", "network_error")

            output = doc.get("output") if isinstance(doc.get("output"), dict) else {}
            task_id = output.get("task_id") or doc.get("task_id")
            if not task_id:
                msg = doc.get("message") or doc.get("code") or "no task_id in response"
                return _fail(f"DashScope did not return a task_id: {msg}", "api_error")
            task_id = str(task_id)
            resumed = False
            _save_state(key, {
                "task_id": task_id, "model": model_id, "prompt": text, "image_url": source,
                "aspect_ratio": ratio, "resolution": res, "duration": dur, "seed": seed,
                "negative_prompt": negative, "created_at": time.time(), "status": "submitted",
            })

        result = self._poll(base_url, task_id, api_key, interval, timeout)
        if not result["ok"]:
            if result["error_type"] == "task_failed":
                _drop_state(key)   # terminal; a fresh call may submit again deliberately
            else:
                current = _load_state(key) or {}
                current.update({"status": result.get("status") or "unknown", "task_id": task_id})
                _save_state(key, current)   # keep task id for a later resume
            return _fail(result["error"], result["error_type"], {"task_id": task_id, "resumed": resumed})

        video_url = result["video_url"]
        local_path: Optional[str] = None
        try:
            local_path = str(save_url_video(video_url, prefix=f"dashscope_{model_id}"))
        except Exception as exc:
            logger.warning("dashscope video: caching %s failed: %s", video_url, exc)

        _drop_state(key)
        return success_response(
            video=local_path or video_url, model=model_id, prompt=text, modality=modality,
            aspect_ratio=ratio, duration=dur, provider=self.name,
            extra={"remote_url": video_url, "cached": bool(local_path), "task_id": task_id, "resumed": resumed},
        )


def register(ctx: Any) -> None:
    ctx.register_video_gen_provider(DashScopeVideoGenProvider())
