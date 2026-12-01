"""Wiring tests: DashScope media plug-ins reach the production chat engine.

These do not re-test the plug-ins' HTTP logic (test_dashscope_media_plugins.py
already has 16 cases). They test the *wiring* added for media-wiring:

  a. JARVIS_MEDIA_MODE=off  -> no plugins dir, config.yaml byte-equal to baseline
  b. JARVIS_MEDIA_MODE=on   -> plugins deployed, upstream registry lists dashscope
  c. key file missing       -> provider unavailable, dispatch still succeeds
  d. key file present       -> child env has JARVIS_DASHSCOPE_KEY, value appears
                               in no log / exception / repr / run file we can reach

Dispatch runs through the real ``chat_launcher._launch_once`` (deploy step, env
construction, pinned-config check, child spawn/parse are all exercised) with only
the child process replaced by a protocol-compatible fake. This dev worktree has
no ``packaging/runtime/engine-venv``, so a real child would refuse to start here;
the plug-in copy itself is the canonical
``render_engine_config.deploy_engine_plugins`` and (b)/(c) ask the *real* upstream
``PluginManager`` + registries, in a subprocess, whether dashscope is present and
available under the turn's ``HERMES_HOME``.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
UPSTREAM = REPO_ROOT / "components" / "agent_engine" / "upstream"
ENTRY = Path(__file__).with_name("chat_launcher.py")


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"{filename} missing")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


launcher = _load("media_wiring_launcher", "chat_launcher.py")
switch_model = _load("media_wiring_switch_model", "switch_model.py")
chat_entry = _load("media_wiring_chat_entry", "chat_entry.py")

FAKE_KEY = "FAKE-ONLY-NONSECRET-ROUTE-KEY"
MEDIA_KEY = "MEDIA-FAKE-PLACEHOLDER-KEY-NOT-A-SECRET"


def _config(port: int) -> dict[str, Any]:
    return {
        "model": "fake-test-model",
        "provider": "custom",
        "base_url": f"http://127.0.0.1:{port}/v1",
        "api_mode": "chat_completions",
        "context_length": 256000,
        "reasoning_effort": "high",
    }


def _baseline_text(cfg: dict[str, Any]) -> str:
    """The exact pre-media config.yaml text (old inline json.dumps)."""
    return json.dumps(
        {
            "model": {
                "default": cfg["model"],
                "provider": cfg["provider"],
                "base_url": cfg["base_url"],
                "context_length": cfg["context_length"],
            },
            "compression": {"enabled": False},
        }
    )


class _FakeChild:
    """Protocol-compatible stand-in for the chat_entry child process."""

    def __init__(self, result: dict[str, Any]) -> None:
        self._result = result
        self.returncode = 0
        self.pid = 424242
        self.stdin = None
        self.stdout = None
        self.stderr = None

    def communicate(self, input: str | None = None, timeout: float | None = None):
        return json.dumps(self._result), ""

    def wait(self, timeout: float | None = None) -> int:
        return 0

    def poll(self) -> int:
        return 0


class MediaWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(dir=Path.home(), prefix=".jarvis-media-wiring-")
        self.folder = Path(self.temp.name)
        self.root = launcher.prepare_root(self.folder / ("data-" + uuid.uuid4().hex))
        self._env = patch.dict(os.environ, {}, clear=False)
        self._env.start()
        for name in ("JARVIS_MEDIA_MODE", "JARVIS_DASHSCOPE_KEY", "JARVIS_DASHSCOPE_KEY_FILE"):
            os.environ.pop(name, None)

    def tearDown(self) -> None:
        self._env.stop()
        self.temp.cleanup()

    # -- helpers ---------------------------------------------------------
    def _dispatch(self) -> tuple[dict[str, Any], list[dict[str, str]]]:
        """Dispatch through ``_launch_once`` with the child replaced by a fake.

        Returns (launcher result, captured child envs). The child also writes
        config.yaml at startup; that write is exercised separately via
        ``chat_entry._write_engine_config`` (same canonical text function).
        """
        envs: list[dict[str, str]] = []

        def fake_popen(command, **kwargs):
            envs.append(dict(kwargs["env"]))
            return _FakeChild({"ok": True, "text": "FAKE_HTTP_OK", "session_id": "media"})

        with patch.object(launcher.subprocess, "Popen", side_effect=fake_popen):
            result = launcher._launch_once(
                _config(8000), FAKE_KEY, "media", self.root, None, test_port=8000
            )
        return result, envs

    def _probe_registry(self, key_present: bool) -> dict[str, Any]:
        """Real upstream PluginManager + registries under the turn's HERMES_HOME."""
        probe = (
            "from hermes_cli.plugins import PluginManager\n"
            "pm = PluginManager(); pm.discover_and_load()\n"
            "from agent.image_gen_registry import list_providers as i\n"
            "from agent.video_gen_registry import list_providers as v\n"
            "import json\n"
            "print('PROBE=' + json.dumps({\n"
            "  'image': {p.name: p.is_available() for p in i()},\n"
            "  'video': {p.name: p.is_available() for p in v()},\n"
            "  'plugins': sorted(pm._plugins),\n"
            "  'errors': {k: str(p.error) for k, p in pm._plugins.items() if 'dashscope' in k and p.error},\n"
            "}))\n"
        )
        env = {
            "HOME": str(self.folder),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HERMES_HOME": str(self.root / "engine-home"),
            "PYTHONPATH": str(UPSTREAM),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        if key_present:
            env["JARVIS_DASHSCOPE_KEY"] = MEDIA_KEY
        proc = subprocess.run(
            [sys.executable, "-c", probe],
            capture_output=True,
            text=True,
            env=env,
            timeout=180,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr[-3000:])
        line = [l for l in proc.stdout.splitlines() if l.startswith("PROBE=")][-1]
        return json.loads(line[len("PROBE="):])

    # -- a -----------------------------------------------------------------
    def test_off_no_plugins_and_config_is_baseline(self) -> None:
        os.environ["JARVIS_MEDIA_MODE"] = "off"
        result, envs = self._dispatch()
        self.assertEqual(result["text"], "FAKE_HTTP_OK")
        chat_entry._write_engine_config(self.root, _config(8000))
        self.assertFalse((self.root / "engine-home" / "plugins").exists())
        written = (self.root / "engine-home" / "config.yaml").read_text()
        self.assertEqual(written, _baseline_text(_config(8000)))
        self.assertEqual(written, launcher.engine_pin_text(_config(8000)))
        self.assertNotIn("plugins", json.loads(written))
        for env in envs:
            self.assertNotIn("JARVIS_DASHSCOPE_KEY", env)
            self.assertNotIn("JARVIS_MEDIA_MODE", env)

    def test_off_deploy_is_noop_and_zero_bytes(self) -> None:
        home = self.root / "engine-home"
        before = sorted(str(p.relative_to(home)) for p in home.rglob("*")) if home.exists() else []
        os.environ["JARVIS_MEDIA_MODE"] = "off"
        self.assertEqual(launcher._deploy_media_plugins(self.root), 0.0)
        after = sorted(str(p.relative_to(home)) for p in home.rglob("*")) if home.exists() else []
        self.assertEqual(before, after)
        self.assertFalse((home / "plugins").exists())

    # -- b + d -------------------------------------------------------------
    def test_on_deploys_plugins_and_registry_lists_dashscope(self) -> None:
        key_file = self.folder / "dashscope.key"
        key_file.write_text(MEDIA_KEY + "\n")
        key_file.chmod(0o600)
        os.environ["JARVIS_MEDIA_MODE"] = "on"
        os.environ["JARVIS_DASHSCOPE_KEY_FILE"] = str(key_file)
        result, envs = self._dispatch()
        self.assertEqual(result["text"], "FAKE_HTTP_OK")
        plugins = self.root / "engine-home" / "plugins"
        self.assertTrue((plugins / "image_gen" / "dashscope" / "__init__.py").is_file())
        self.assertTrue((plugins / "video_gen" / "dashscope" / "plugin.yaml").is_file())
        chat_entry._write_engine_config(self.root, _config(8000))
        written = (self.root / "engine-home" / "config.yaml").read_text()
        self.assertEqual(written, launcher.engine_pin_text(_config(8000)))
        self.assertEqual(
            json.loads(written)["plugins"]["enabled"],
            ["image_gen/dashscope", "video_gen/dashscope",
             "image_gen/token01", "video_gen/token01"],
        )
        # The child got the key; engine.environment (the reportable dict) did not.
        self.assertTrue(any(env.get("JARVIS_DASHSCOPE_KEY") == MEDIA_KEY for env in envs))
        self.assertEqual(envs[0].get("JARVIS_MEDIA_MODE"), "on")
        self.assertNotIn("JARVIS_DASHSCOPE_KEY", launcher.chat.engine.environment(self.root))
        # Registry (not just files) lists the providers, available with the key.
        got = self._probe_registry(key_present=True)
        self.assertEqual(got["errors"], {}, got)
        self.assertTrue(got["image"].get("dashscope"), got)
        self.assertTrue(got["video"].get("dashscope"), got)

    def test_on_key_never_leaks_into_run_tree_or_env_repr(self) -> None:
        key_file = self.folder / "dashscope.key"
        key_file.write_text(MEDIA_KEY + "\n")
        key_file.chmod(0o600)
        os.environ["JARVIS_MEDIA_MODE"] = "on"
        os.environ["JARVIS_DASHSCOPE_KEY_FILE"] = str(key_file)
        _, envs = self._dispatch()
        # No file anywhere under the run root may contain the key value.
        for path in self.root.rglob("*"):
            if not path.is_file() or path.is_symlink():
                continue
            try:
                text = path.read_text(errors="ignore")
            except OSError:
                continue
            self.assertNotIn(MEDIA_KEY, text, f"key leaked into {path}")
        # Nor into any repr of a reportable (key-free) view of the child env.
        public_env = {k: v for k, v in envs[0].items() if k != "JARVIS_DASHSCOPE_KEY"}
        self.assertNotIn(MEDIA_KEY, repr(public_env))
        # The only place it may appear is the one documented child-env entry.
        self.assertEqual([k for k, v in envs[0].items() if v == MEDIA_KEY], ["JARVIS_DASHSCOPE_KEY"])

    # -- c -----------------------------------------------------------------
    def test_on_missing_key_file_degrades_to_unavailable(self) -> None:
        os.environ["JARVIS_MEDIA_MODE"] = "on"
        os.environ["JARVIS_DASHSCOPE_KEY_FILE"] = str(self.folder / "does-not-exist.key")
        result, envs = self._dispatch()
        self.assertEqual(result["text"], "FAKE_HTTP_OK")  # chat unaffected
        self.assertTrue((self.root / "engine-home" / "plugins" / "image_gen" / "dashscope").is_dir())
        for env in envs:
            self.assertNotIn("JARVIS_DASHSCOPE_KEY", env)
        chat_entry._write_engine_config(self.root, _config(8000))
        got = self._probe_registry(key_present=False)
        self.assertEqual(got["errors"], {}, got)
        self.assertFalse(got["image"].get("dashscope", True), got)
        self.assertFalse(got["video"].get("dashscope", True), got)

    def test_empty_key_file_treated_as_missing(self) -> None:
        blank = self.folder / "blank.key"
        blank.write_text("   \n")
        os.environ["JARVIS_MEDIA_MODE"] = "on"
        os.environ["JARVIS_DASHSCOPE_KEY_FILE"] = str(blank)
        self.assertEqual(launcher.product.media_key_env(), {})

    def test_reads_no_etc_path(self) -> None:
        # The key-file path must come from the environment only.
        os.environ["JARVIS_MEDIA_MODE"] = "on"
        os.environ.pop("JARVIS_DASHSCOPE_KEY_FILE", None)
        self.assertEqual(launcher.product.media_key_env(), {})

    # -- pin consistency ---------------------------------------------------
    def test_switch_model_and_launcher_pin_are_identical(self) -> None:
        os.environ["JARVIS_MEDIA_MODE"] = "off"
        off_launcher = launcher.engine_pin_text(_config(8000))
        off_switch = switch_model.expected_engine(_config(8000)).decode()
        self.assertEqual(off_launcher, off_switch)
        self.assertEqual(off_launcher, _baseline_text(_config(8000)))
        os.environ["JARVIS_MEDIA_MODE"] = "on"
        on_launcher = launcher.engine_pin_text(_config(8000))
        on_switch = switch_model.expected_engine(_config(8000)).decode()
        self.assertEqual(on_launcher, on_switch)
        self.assertEqual(on_launcher, chat_entry.stream_config.engine_pin_text(
            _config(8000), plugins=chat_entry.stream_config.media_plugin_dirs()))
        self.assertIn("plugins", on_launcher)


if __name__ == "__main__":
    unittest.main()
