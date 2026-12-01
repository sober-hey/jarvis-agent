"""Offline tests for the bundled DashScope image/video engine plug-ins.

No real network and no real API key: a loopback fake DashScope server stands in
for the API, and the key is a dummy value in an env var.  The engine's own
``agent.*`` provider abstractions are imported from ``components/.../upstream``
(read-only, never modified).
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
UPSTREAM = REPO_ROOT / "components" / "agent_engine" / "upstream"
PLUGINS = REPO_ROOT / "packaging" / "engine_plugins"
for _p in (str(UPSTREAM), str(REPO_ROOT / "packaging")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# Dummy key value only exists inside the test process env; never a real secret.
DUMMY_KEY = "dummy-not-a-real-key"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader, path
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


IMG = _load("dashscope_image_plugin", PLUGINS / "image_gen" / "dashscope" / "__init__.py")
VID = _load("dashscope_video_plugin", PLUGINS / "video_gen" / "dashscope" / "__init__.py")


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # silence
        pass

    def _reply(self, code: int, body, ctype: str = "application/json") -> None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self) -> None:  # noqa: N802
        st = self.server.state  # type: ignore[attr-defined]
        st["posts"].append({"path": self.path, "async": self.headers.get("X-DashScope-Async"),
                            "auth": self.headers.get("Authorization")})
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            st["last_body"] = json.loads(raw or b"{}")
        except ValueError:
            st["last_body"] = None
        if st.get("post_delay"):
            time.sleep(st["post_delay"])
        if st.get("post_status", 200) != 200:
            return self._reply(st["post_status"], {"code": "InvalidParameter", "message": "boom"})
        if self.path.endswith("/multimodal-generation/generation"):
            return self._reply(200, {"output": {"choices": [
                {"message": {"content": [{"image": st["image_url"]}]}}]}})
        if self.path.endswith("/video-generation/video-synthesis"):
            return self._reply(200, {"output": {"task_id": st.get("task_id", "task-123"),
                                               "task_status": "PENDING"}})
        return self._reply(404, {"message": "unknown path"})

    def do_GET(self) -> None:  # noqa: N802
        st = self.server.state  # type: ignore[attr-defined]
        st["gets"] = st.get("gets", 0) + 1
        if st.get("get_delay"):
            time.sleep(st["get_delay"])
        if self.path.endswith(".png"):
            return self._reply(200, b"\x89PNG\r\n\x1a\nfake", "image/png")
        if st.get("get_status", 200) != 200:
            return self._reply(st["get_status"], {"code": "InternalError", "message": "poll boom"})
        return self._reply(200, {"output": st["task_payload"]})


class _FakeDashScope:
    def __init__(self, **state):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.state = {  # type: ignore[attr-defined]
            "posts": [], "gets": 0, "image_url": "", "task_payload": {"task_status": "PENDING"},
        }  # type: ignore[assignment]
        self.httpd.state.update(state)  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def state(self):
        return self.httpd.state  # type: ignore[attr-defined]

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}/api/v1"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.env = mock.patch.dict(os.environ, {
            "HERMES_HOME": str(self.tmp / "home"),
            "DASHSCOPE_BASE_URL": "",
            "DASHSCOPE_HTTP_TIMEOUT": "5",
            "DASHSCOPE_POLL_INTERVAL": "0.05",
            "DASHSCOPE_POLL_TIMEOUT": "5",
            "JARVIS_DASHSCOPE_KEY": DUMMY_KEY,
        }, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        os.environ.pop("DASHSCOPE_BASE_URL", None)

    def _point_at(self, fake: _FakeDashScope) -> None:
        os.environ["DASHSCOPE_BASE_URL"] = fake.base_url


# --------------------------------------------------------------------------- image
class ImageProviderTests(_Base):
    def test_is_available_reflects_key(self) -> None:
        self.assertTrue(IMG.DashScopeImageGenProvider().is_available())
        with mock.patch.dict(os.environ, {"JARVIS_DASHSCOPE_KEY": ""}):
            os.environ.pop("JARVIS_DASHSCOPE_KEY", None)
            self.assertFalse(IMG.DashScopeImageGenProvider().is_available())

    def test_missing_key_returns_missing_api_key_without_http(self) -> None:
        with _FakeDashScope(image_url="http://127.0.0.1/never.png") as fake:
            self._point_at(fake)
            os.environ.pop("JARVIS_DASHSCOPE_KEY", None)
            resp = IMG.DashScopeImageGenProvider().generate("a cat")
            self.assertEqual(fake.state["posts"], [])
        self.assertFalse(resp["success"])
        self.assertEqual(resp["error_type"], "missing_api_key")

    def test_empty_prompt_is_invalid_request(self) -> None:
        resp = IMG.DashScopeImageGenProvider().generate("   ")
        self.assertFalse(resp["success"])
        self.assertEqual(resp["error_type"], "invalid_request")

    def test_success_sends_expected_payload_and_returns_url(self) -> None:
        with _FakeDashScope() as fake:
            fake.state["image_url"] = fake.base_url.replace("/api/v1", "") + "/img.png"
            self._point_at(fake)
            resp = IMG.DashScopeImageGenProvider().generate("a cat", aspect_ratio="portrait", seed=7)
            body = fake.state["last_body"]
            post = fake.state["posts"][0]
        self.assertTrue(resp["success"], resp)
        self.assertEqual(resp["model"], "qwen-image-3.0")
        self.assertEqual(resp["aspect_ratio"], "portrait")
        self.assertEqual(resp["remote_url"], fake.state["image_url"])
        self.assertEqual(body["parameters"]["size"], "1536*2688")
        self.assertEqual(body["parameters"]["seed"], 7)
        self.assertEqual(body["model"], "qwen-image-3.0")
        self.assertEqual(post["auth"], f"Bearer {DUMMY_KEY}")

    def test_success_caches_downloaded_file(self) -> None:
        with _FakeDashScope() as fake:
            fake.state["image_url"] = fake.base_url + "/img.png"
            self._point_at(fake)

            def _fake_save(url, *, prefix="image", **kw):
                path = self.tmp / "cached.png"
                path.write_bytes(b"\x89PNG")
                return path

            with mock.patch.object(IMG, "save_url_image", side_effect=_fake_save):
                resp = IMG.DashScopeImageGenProvider().generate("a cat")
        self.assertTrue(resp["success"], resp)
        self.assertEqual(resp["image"], str(self.tmp / "cached.png"))
        self.assertTrue(resp["cached"])

    def test_download_failure_falls_back_to_remote_url(self) -> None:
        # The SSRF guard blocks loopback downloads, so caching fails by design;
        # the tool must still return the (ephemeral) provider URL, not crash.
        with _FakeDashScope() as fake:
            fake.state["image_url"] = fake.base_url + "/img.png"
            self._point_at(fake)
            resp = IMG.DashScopeImageGenProvider().generate("a cat")
        self.assertTrue(resp["success"], resp)
        self.assertEqual(resp["image"], fake.state["image_url"])
        self.assertFalse(resp["cached"])

    def test_http_4xx_is_api_error(self) -> None:
        with _FakeDashScope(post_status=400) as fake:
            self._point_at(fake)
            resp = IMG.DashScopeImageGenProvider().generate("a cat")
        self.assertFalse(resp["success"])
        self.assertEqual(resp["error_type"], "api_error")
        self.assertIn("InvalidParameter", resp["error"])

    def test_http_5xx_is_api_error(self) -> None:
        with _FakeDashScope(post_status=503) as fake:
            self._point_at(fake)
            resp = IMG.DashScopeImageGenProvider().generate("a cat")
        self.assertFalse(resp["success"])
        self.assertEqual(resp["error_type"], "api_error")

    def test_timeout_maps_to_timeout(self) -> None:
        os.environ["DASHSCOPE_HTTP_TIMEOUT"] = "0.25"
        with _FakeDashScope(post_delay=1.2) as fake:
            self._point_at(fake)
            resp = IMG.DashScopeImageGenProvider().generate("a cat")
        self.assertFalse(resp["success"])
        self.assertEqual(resp["error_type"], "timeout")


# --------------------------------------------------------------------------- video
class VideoProviderTests(_Base):
    def test_missing_key_does_not_submit(self) -> None:
        with _FakeDashScope() as fake:
            self._point_at(fake)
            os.environ.pop("JARVIS_DASHSCOPE_KEY", None)
            resp = VID.DashScopeVideoGenProvider().generate("a dog")
            self.assertEqual(fake.state["posts"], [])
        self.assertFalse(resp["success"])
        self.assertEqual(resp["error_type"], "missing_api_key")

    def test_cancel_is_explicit_and_never_submits(self) -> None:
        with _FakeDashScope() as fake:
            self._point_at(fake)
            resp = VID.DashScopeVideoGenProvider().generate("a dog", cancel=True)
            self.assertEqual(fake.state["posts"], [])
        self.assertFalse(resp["success"])
        self.assertEqual(resp["error_type"], "cancel_unsupported")

    def test_submit_5xx_is_api_error_without_state(self) -> None:
        with _FakeDashScope(post_status=500) as fake:
            self._point_at(fake)
            resp = VID.DashScopeVideoGenProvider().generate("a dog")
        self.assertFalse(resp["success"])
        self.assertEqual(resp["error_type"], "api_error")
        jobs = self.tmp / "home" / "cache" / "generated" / "video_jobs"
        self.assertEqual(list(jobs.glob("*.json")) if jobs.exists() else [], [])

    def test_task_failed_is_terminal_and_drops_state(self) -> None:
        with _FakeDashScope(task_payload={"task_status": "FAILED", "message": "bad prompt"}) as fake:
            self._point_at(fake)
            resp = VID.DashScopeVideoGenProvider().generate("a dog")
        self.assertFalse(resp["success"])
        self.assertEqual(resp["error_type"], "task_failed")
        jobs = self.tmp / "home" / "cache" / "generated" / "video_jobs"
        self.assertEqual(list(jobs.glob("*.json")) if jobs.exists() else [], [])

    def test_success_flow_submits_polls_and_caches(self) -> None:
        with _FakeDashScope() as fake:
            fake.state["image_url"] = ""
            self._point_at(fake)
            fake.state["task_payload"] = {"task_status": "SUCCEEDED",
                                          "video_url": fake.base_url + "/out.mp4"}

            def _fake_save(url, *, prefix="video", **kw):
                path = self.tmp / "out.mp4"
                path.write_bytes(b"mp4-bytes")
                return path

            with mock.patch.object(VID, "save_url_video", side_effect=_fake_save):
                resp = VID.DashScopeVideoGenProvider().generate("a dog", duration=5)
        self.assertTrue(resp["success"], resp)
        self.assertEqual(resp["video"], str(self.tmp / "out.mp4"))
        self.assertEqual(resp["task_id"], "task-123")
        self.assertFalse(resp["resumed"])
        self.assertEqual(len(fake.state["posts"]), 1)
        self.assertEqual(fake.state["posts"][0]["async"], "enable")
        self.assertEqual(fake.state["last_body"]["input"]["prompt"], "a dog")

    def test_timeout_then_resume_does_not_resubmit(self) -> None:
        with _FakeDashScope() as fake:
            self._point_at(fake)
            os.environ["DASHSCOPE_POLL_TIMEOUT"] = "0.3"
            os.environ["DASHSCOPE_POLL_INTERVAL"] = "0.05"
            first = VID.DashScopeVideoGenProvider().generate("a dog")
            self.assertFalse(first["success"])
            self.assertEqual(first["error_type"], "timeout")
            self.assertEqual(len(fake.state["posts"]), 1)
            jobs = self.tmp / "home" / "cache" / "generated" / "video_jobs"
            state_files = list(jobs.glob("*.json"))
            self.assertEqual(len(state_files), 1)
            saved = json.loads(state_files[0].read_text(encoding="utf-8"))
            self.assertEqual(saved["task_id"], "task-123")

            # "process restart": a brand-new provider instance resumes the task.
            fake.state["task_payload"] = {"task_status": "SUCCEEDED",
                                          "video_url": fake.base_url + "/out.mp4"}
            os.environ["DASHSCOPE_POLL_TIMEOUT"] = "5"
            with mock.patch.object(VID, "save_url_video",
                                   side_effect=lambda url, *, prefix="video", **kw: self.tmp / "out.mp4"):
                second = VID.DashScopeVideoGenProvider().generate("a dog")
            self.assertEqual(len(fake.state["posts"]), 1, "must not submit a second paid task")
        self.assertTrue(second["success"], second)
        self.assertTrue(second["resumed"])
        self.assertEqual(second["task_id"], "task-123")


# --------------------------------------------------------------------------- discovery
class EngineDiscoveryTests(unittest.TestCase):
    def test_plugins_are_discovered_by_upstream_registry(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name) / "home"
        for kind in ("image_gen", "video_gen"):
            shutil.copytree(PLUGINS / kind / "dashscope", home / "plugins" / kind / "dashscope")
        (home / "config.yaml").write_text(
            "plugins:\n  enabled:\n    - image_gen/dashscope\n    - video_gen/dashscope\n",
            encoding="utf-8",
        )
        engine_py = os.environ.get("JARVIS_ENGINE_PYTHON") or \
            str(REPO_ROOT / "packaging/runtime/engine-venv/bin/python3")
        probe = (
            "from hermes_cli.plugins import PluginManager\n"
            "pm = PluginManager(); pm.discover_and_load()\n"
            "from agent.image_gen_registry import list_providers as i\n"
            "from agent.video_gen_registry import list_providers as v\n"
            "import json\n"
            "print('PROBE=' + json.dumps({'image': [p.name for p in i()],"
            " 'video': [p.name for p in v()],"
            " 'errors': {k: p.error for k, p in pm._plugins.items() if 'dashscope' in k and p.error}}))\n"
        )
        env = dict(os.environ)
        env.update({"PYTHONPATH": str(UPSTREAM), "HERMES_HOME": str(home)})
        env.pop("HERMES_IGNORE_USER_CONFIG", None)
        proc = subprocess.run([engine_py, "-c", probe], capture_output=True, text=True,
                              env=env, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr[-3000:])
        line = [l for l in proc.stdout.splitlines() if l.startswith("PROBE=")][-1]
        got = json.loads(line[len("PROBE="):])
        self.assertIn("dashscope", got["image"], got)
        self.assertIn("dashscope", got["video"], got)
        self.assertEqual(got["errors"], {}, got)


if __name__ == "__main__":
    unittest.main()
