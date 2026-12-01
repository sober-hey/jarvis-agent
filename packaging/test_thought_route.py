"""Offline acceptance tests for the isolated thinking route."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import daemon_wiring
import product_config
from daemon_wiring import StableModel, Wiring

PORT = 18765


def route(model: str, base_url: str = f"http://127.0.0.1:{PORT}/v1") -> dict[str, object]:
    return {
        "model": model,
        "provider": "custom",
        "base_url": base_url,
        "api_mode": "chat_completions",
        "context_length": 65536,
        "reasoning_effort": "none",
    }


class ThoughtConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="jarvis-acceptance-thought-route-", dir="/tmp")
        self.addCleanup(self.tmp.cleanup)
        # Darwin's /tmp alias is a symlink; resolve it so config/data paths stay
        # symlink-free for the product's path security checks.
        self.home = Path(self.tmp.name).resolve()
        self.config_dir = self.home / "config"
        self.config_dir.mkdir(mode=0o700)
        self.config = self.config_dir / "thought.json"
        self.key = self.config_dir / "thought.key"
        self.key.write_text("FAKE-THOUGHT-PRIVATE-KEY")
        self.key.chmod(0o600)
        self.shared_config = self.config_dir / "shared.json"
        self.shared_key = self.config_dir / "shared.key"
        self.shared_key.write_text("FAKE-SHARED-PRIVATE-KEY")
        self.shared_key.chmod(0o600)
        self.shared_config.write_text(json.dumps(route("shared-test", "https://shared.example/v1")))
        self.shared_config.chmod(0o600)
        # acceptance=True 的生产约定：root 必须在 <BASE>/t/acceptance-* 下。
        self._acc_base = self.home / "acc"
        self._acc_t = self._acc_base / "t"
        self._acc_t.mkdir(parents=True, exist_ok=True)
        self._acc_t.chmod(0o700)
        os.environ["JARVIS_ACCEPTANCE_BASE"] = str(self._acc_base)
        self.addCleanup(lambda: os.environ.pop("JARVIS_ACCEPTANCE_BASE", None))
        self.root = self._acc_t / "acceptance-thought-route"
        self.root.mkdir(mode=0o700, exist_ok=True)

    def write_config(
        self,
        *,
        model: str = "thinking-test",
        base_url: str = f"http://127.0.0.1:{PORT}/v1",
        extra: dict[str, object] | None = None,
    ) -> None:
        document = {**route(model, base_url), "key_file": str(self.key)}
        if extra:
            document.update(extra)
        self.config.write_text(json.dumps(document))
        self.config.chmod(0o600)

    def create_wiring(self, **kwargs: Any) -> Wiring:
        with patch("jarvis_socket.JarvisSocketServer.start", side_effect=OSError("socket disabled in test")):
            return Wiring.create(self.root, **kwargs)

    def test_unset_preserves_old_model_route(self) -> None:
        self.write_config()
        # clear=True 会把 JARVIS_ACCEPTANCE_BASE 一起清掉，validate_root 于是回落到
        # canonical BASE 并报 "requires an existing t directory"。这里显式保留这条
        # 夹具环境（它和"未设 JARVIS_THOUGHT_*"的语义无关）。
        with patch.dict(
            os.environ,
            {
                "JARVIS_ACCEPTANCE_BASE": os.environ["JARVIS_ACCEPTANCE_BASE"],
                "HOME": os.environ.get("HOME", ""),
                "PATH": os.environ.get("PATH", ""),
            },
            clear=True,
        ):
            wiring = self.create_wiring(
                fixture=False,
                acceptance=True,
                config=self.shared_config,
                key_file=self.shared_key,
                test_port=PORT,
            )
        self.assertIsNone(wiring.thinking_model)
        self.assertEqual(
            wiring.raw_model.config,
            route("shared-test", "https://shared.example/v1"),
        )

    def test_thought_route_initializes_isolated_model_and_pin(self) -> None:
        self.write_config()
        shared_engine = self.root / "engine-home"
        shared_engine.mkdir(mode=0o700)
        shared_pin = shared_engine / "config.yaml"
        shared_pin.write_bytes(b"shared-pin-sentinel\\n")
        shared_pin.chmod(0o600)
        route_group = self.root / "route-group.json"
        route_group.write_bytes(b"shared-group-sentinel\\n")
        route_group.chmod(0o600)
        before = {
            shared_pin: hashlib.sha256(shared_pin.read_bytes()).hexdigest(),
            route_group: hashlib.sha256(route_group.read_bytes()).hexdigest(),
        }
        with patch.dict(os.environ, {"JARVIS_THOUGHT_CONFIG": str(self.config)}):
            wiring = self.create_wiring(
                fixture=False,
                acceptance=True,
                config=self.shared_config,
                key_file=self.shared_key,
                test_port=PORT,
            )
        self.assertIsNotNone(wiring.thinking_model)
        assert wiring.thinking_model is not None
        self.assertEqual(wiring.thinking_model.config["model"], "thinking-test")
        self.assertIsNone(wiring.thinking_model.group)
        self.assertEqual(
            wiring.thinking_model.pin_path,
            self.root / "engine-home/inner-config.yaml",
        )
        self.assertTrue(wiring.thinking_model.engine_home.is_dir())
        self.assertTrue(wiring.thinking_model.pin_path.is_file())
        self.assertEqual(
            {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in before},
            before,
        )

    def test_thought_heartbeat_route_has_no_key_and_shared_route_is_unchanged(self) -> None:
        self.write_config()
        with patch.dict(os.environ, {"JARVIS_THOUGHT_CONFIG": str(self.config)}):
            wiring = self.create_wiring(
                fixture=False,
                acceptance=True,
                config=self.shared_config,
                key_file=self.shared_key,
                test_port=PORT,
            )
        health = wiring.cognition_health()
        self.assertEqual(
            health["thinking_model_route"],
            {"model": "thinking-test", "base_url": route("thinking-test")["base_url"],
             "consecutive_failures": 0, "failure_wait_seconds": 0.0},
        )
        self.assertNotIn("key", json.dumps(health).lower())
        self.assertEqual(wiring.raw_model.config["base_url"], "https://shared.example/v1")

    def test_invalid_thought_config_fails_startup(self) -> None:
        self.write_config(extra={"unexpected": True})
        with patch.dict(os.environ, {"JARVIS_THOUGHT_CONFIG": str(self.config)}):
            with self.assertRaises(ValueError):
                self.create_wiring(
                    fixture=False,
                    acceptance=True,
                    config=self.shared_config,
                    key_file=self.shared_key,
                    test_port=PORT,
                )
        self.write_config()
        self.config.chmod(0o644)
        with patch.dict(os.environ, {"JARVIS_THOUGHT_CONFIG": str(self.config)}):
            with self.assertRaises(ValueError):
                self.create_wiring(
                    fixture=False,
                    acceptance=True,
                    config=self.shared_config,
                    key_file=self.shared_key,
                    test_port=PORT,
                )
        self.config.chmod(0o600)
        self.key.unlink()
        with patch.dict(os.environ, {"JARVIS_THOUGHT_CONFIG": str(self.config)}):
            with self.assertRaises(ValueError):
                self.create_wiring(
                    fixture=False,
                    acceptance=True,
                    config=self.shared_config,
                    key_file=self.shared_key,
                    test_port=PORT,
                )

        self.key.write_text("FAKE-THOUGHT-PRIVATE-KEY")
        self.key.chmod(0o600)
        self.write_config()
        self.key.chmod(0o644)
        with patch.dict(os.environ, {"JARVIS_THOUGHT_CONFIG": str(self.config)}):
            with self.assertRaises(ValueError):
                Wiring.create(self.root, fixture=False, acceptance=True,
                              config=self.shared_config, key_file=self.shared_key, test_port=PORT)

    def test_thought_route_rejects_fallbacks_with_other_config_valid(self) -> None:
        self.write_config(extra={"fallbacks": []})
        with patch.dict(os.environ, {"JARVIS_THOUGHT_CONFIG": str(self.config)}):
            with self.assertRaisesRegex(product_config.ConfigError, "fallbacks"):
                self.create_wiring(
                    fixture=False,
                    acceptance=True,
                    config=self.shared_config,
                    key_file=self.shared_key,
                    test_port=PORT,
                )

    def test_thought_and_dialogue_launches_use_separate_routes(self) -> None:
        self.write_config()
        with patch.dict(os.environ, {"JARVIS_THOUGHT_CONFIG": str(self.config)}):
            wiring = self.create_wiring(
                fixture=False,
                acceptance=True,
                config=self.shared_config,
                key_file=self.shared_key,
                test_port=PORT,
            )
        assert wiring.thinking_model is not None
        launches: list[dict[str, object]] = []

        def launch(config: dict[str, object], key: str, prompt: str, root: Path, timeline: str, **kwargs: object) -> dict[str, object]:
            launches.append({"config": config, "key": key, "kwargs": kwargs})
            return {"ok": True, "text": "ok", "generation_degraded": False}

        with patch.object(daemon_wiring.launcher, "launch", side_effect=launch):
            with patch("inner_voice.get_system_prompt", return_value="thought"), patch(
                "skill_markdown.MarkdownSkillRegistry.index", return_value={}
            ):
                wiring.model("prompt", "question")
                wiring.model("prompt", "chat")
        self.assertEqual(
            [item["config"]["base_url"] for item in launches],
            [route("thinking-test")["base_url"], "https://shared.example/v1"],
        )
        self.assertEqual(launches[0]["kwargs"]["engine_home"], Path("engine-home/inner-home"))
        self.assertIsNone(launches[1]["kwargs"]["engine_home"])

    def test_thought_route_failure_does_not_use_approved_shared_fallbacks(self) -> None:
        self.write_config()
        fallback_key = self.config_dir / "fallback.key"
        fallback_key.write_text("FAKE-SHARED-FALLBACK-KEY")
        fallback_key.chmod(0o600)
        shared_document = {**route("shared-test", "https://shared.example/v1")}
        shared_document["fallbacks"] = [
            {**route("backup-test", "https://backup.example/v1"), "key_file": str(fallback_key)}
        ]
        self.shared_config.write_text(json.dumps(shared_document))
        self.shared_config.chmod(0o600)
        with patch.object(daemon_wiring.model_group, "restore_primary_pin", wraps=daemon_wiring.model_group.restore_primary_pin) as restore:
            with patch.dict(os.environ, {"JARVIS_THOUGHT_CONFIG": str(self.config)}):
                wiring = self.create_wiring(
                    fixture=False,
                    acceptance=True,
                    config=self.shared_config,
                    key_file=self.shared_key,
                    test_port=PORT,
                )
            assert isinstance(wiring.raw_model, StableModel)
            assert wiring.raw_model.group is not None and wiring.raw_model.group.approved
            restore.reset_mock()
            attempts: list[dict[str, object]] = []

            def reject(config: dict[str, object], key: str, prompt: str, root: Path, timeline: str, **kwargs: object) -> dict[str, object]:
                attempts.append(config)
                raise daemon_wiring.launcher.NotDispatched("expected thought-route rejection")

            with patch.object(daemon_wiring.launcher, "launch", side_effect=reject):
                with patch("inner_voice.get_system_prompt", return_value="thought"), patch(
                    "skill_markdown.MarkdownSkillRegistry.index", return_value={}
                ):
                    with self.assertRaises(Exception):
                        wiring.model("prompt", "question")
            self.assertEqual(attempts, [wiring.thinking_model.config])
            restore.assert_not_called()
            self.assertTrue(wiring.cognition_health()["model_route"]["fallbacks_approved"])

    def test_thinking_budget_and_backoff_are_independent(self) -> None:
        self.write_config()
        with patch.dict(os.environ, {"JARVIS_THOUGHT_CONFIG": str(self.config)}):
            wiring = self.create_wiring(
                fixture=False,
                acceptance=True,
                config=self.shared_config,
                key_file=self.shared_key,
                test_port=PORT,
            )
        assert wiring.thinking_model is not None
        with patch.object(StableModel, "__call__", side_effect=RuntimeError("thinking failure")):
            with patch("inner_voice.get_system_prompt", return_value="thought"), patch(
                "skill_markdown.MarkdownSkillRegistry.index", return_value={}
            ):
                with self.assertRaisesRegex(RuntimeError, "thinking failure"):
                    wiring.model("prompt", "question")
        with wiring.connect() as db:
            self.assertEqual(
                db.execute("SELECT failures FROM thinking_model_failure_backoff WHERE singleton=1").fetchone(),
                (1,),
            )
            self.assertIsNone(db.execute("SELECT 1 FROM model_failure_backoff WHERE singleton=1").fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM call_bucket WHERE singleton=1").fetchone())
        self.assertEqual(wiring.used("question"), 1)
        self.assertEqual(wiring.used(), 0)
        self.assertEqual(wiring.used("question_review"), 0)
        self.assertEqual(wiring.budget_status("question")["used"], 1)
        self.assertEqual(wiring.budget_status("thought")["used"], 1)
        self.assertGreater(wiring.budget_status("thought")["failure_wait_seconds"], 0)
        self.assertTrue(wiring.budget_status("chat")["allowed"])
        self.assertEqual(wiring.cognition_health()["thinking_model_route"]["consecutive_failures"], 1)

    def test_real_inner_launcher_hits_only_thought_route_and_uses_inner_home(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import chat_launcher

        requests: list[dict[str, object]] = []
        class Provider(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
                requests.append({"path": self.path, "host": self.headers.get("Host", ""),
                                 "model": body.get("model")})
                payload = json.dumps({
                    "id": "fake-inner", "object": "chat.completion", "created": 1,
                    "model": "thinking-test", "choices": [{"index": 0, "finish_reason": "stop",
                    "message": {"role": "assistant", "content": "inner reply"}}],
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        worker = __import__("threading").Thread(target=server.serve_forever, daemon=True)
        worker.start()
        root = self.home / "real-inner-launch"
        root.mkdir(mode=0o700)
        shared_pin = root / "engine-home" / "config.yaml"
        shared_pin.parent.mkdir(mode=0o700)
        shared_pin.write_bytes(b"shared-engine-pin-sentinel\\n")
        # engine-home/config.yaml 在 validate_root 的已知产品文件清单里：必须 0600 且单链接。
        shared_pin.chmod(0o600)
        shared_group = root / "route-group.json"
        shared_group.write_bytes(b"shared-route-group-sentinel\\n")
        shared_before = (shared_pin.read_bytes(), shared_group.read_bytes())
        aux_key = self.config_dir / "auxiliary.key"
        media_key = self.config_dir / "media.key"
        aux_key.write_text("FAKE-AUXILIARY-KEY")
        media_key.write_text("FAKE-MEDIA-KEY")
        aux_key.chmod(0o600)
        media_key.chmod(0o600)
        lane_home = root / "lane-home"
        lane_home.mkdir(mode=0o700)
        (lane_home / "config.yaml").write_text(json.dumps({
            "auxiliary": {"vision": {"provider": "jarvis-77api", "model": "fake-vision"}}
        }))
        (lane_home / "config.yaml").chmod(0o600)
        try:
            self.write_config(base_url=f"http://127.0.0.1:{server.server_port}/v1")
            config, key = daemon_wiring.load_thought_config(self.config, test_port=server.server_port)
            process_envs: list[dict[str, str]] = []
            real_popen = chat_launcher.subprocess.Popen

            def capture_popen(*args: object, **kwargs: object) -> object:
                process_envs.append(dict(kwargs["env"]))
                return real_popen(*args, **kwargs)

            bootstrap = chat_launcher.CHILD_BOOTSTRAP.replace(
                "runpy.run_path(str(entry),run_name='__main__')",
                "sys.path.insert(0,str(entry.parent));import chat_entry,json;"
                "_cache={};_original=chat_entry._chat_turn;"
                "chat_entry._report=lambda result,root:"
                "(Path(root/'inner-cache-probe.json').write_text(json.dumps(sorted(_cache))),result)[1];"
                "chat_entry._chat_turn=lambda root,route,request,test_port=None,protected_hosts=(),runtime=None:"
                "chat_entry._report(_original(root,route,request,test_port,protected_hosts,_cache),root);"
                "chat_entry.main()",
            )
            outer_env = {
                "JARVIS_MEDIA_MODE": "on",
                "JARVIS_DASHSCOPE_KEY_FILE": str(media_key),
                "JARVIS_77API_KEY_FILE": str(aux_key),
                "JARVIS_HOME": str(self.home / "outer-home"),
                "HERMES_HOME": str(self.home / "outer-hermes"),
                "JARVIS_DEEPSEEK_KEY": "FAKE-STALE-DEEPSEEK-ENV",
                "JARVIS_77API_KEY": "FAKE-STALE-77API-ENV",
                "JARVIS_DASHSCOPE_KEY": "FAKE-STALE-DASHSCOPE-ENV",
            }
            with patch.dict(os.environ, outer_env, clear=False), patch.object(
                chat_launcher.subprocess, "Popen", side_effect=capture_popen
            ), patch.object(chat_launcher, "_warm_exchange", side_effect=AssertionError("thought entered warm pool")):
                cold_result = chat_launcher._launch_once(
                    config, key, "cold inner prompt", root, "inner-cold-session",
                    test_port=server.server_port, persona_mode="inner",
                    engine_home=Path("engine-home/inner-home"),
                )
                self.assertTrue(cold_result["ok"], cold_result)
                result = chat_launcher._launch_once(
                    config, key, "inner prompt", root, "inner-session",
                    test_port=server.server_port, persona_mode="inner",
                    engine_home=Path("engine-home/inner-home"), bootstrap=bootstrap,
                )
            self.assertTrue(result["ok"], result)
            self.assertEqual(len(requests), 2)
            self.assertEqual({item["path"] for item in requests}, {"/v1/chat/completions"})
            self.assertEqual({item["host"] for item in requests}, {f"127.0.0.1:{server.server_port}"})
            self.assertEqual({item["model"] for item in requests}, {"thinking-test"})
            pin = json.loads((root / "engine-home/inner-config.yaml").read_text())
            self.assertEqual(pin["model"]["base_url"], config["base_url"])
            self.assertNotIn("auxiliary", pin)
            self.assertNotIn("plugins", pin)
            self.assertFalse((root / "engine-home/inner-home/plugins").exists())
            self.assertEqual((shared_pin.read_bytes(), shared_group.read_bytes()), shared_before)
            self.assertEqual(
                json.loads((root / "inner-cache-probe.json").read_text()),
                ["agents:" + str(root / "engine-home/inner-home"),
                 "db:" + str(root / "engine-home/inner-home"),
                 "factories", "policy"],
            )
            child_env = process_envs[0]
            self.assertEqual(child_env["HERMES_HOME"], str(root / "engine-home/inner-home"))
            self.assertEqual(child_env["JARVIS_HOME"], str(root / "engine-home/inner-home"))
            self.assertFalse(any(
                any(marker in name.upper() for marker in ("_KEY", "_TOKEN", "_SECRET", "CREDENTIAL"))
                for name in child_env
            ))
            self.assertNotIn("JARVIS_MEDIA_MODE", child_env)
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=3)

    def test_route_identity_and_k1_helper(self) -> None:
        self.write_config(base_url="https://thinking.example/v1")
        config, key = daemon_wiring.load_thought_config(self.config)
        self.assertEqual(config["model"], "thinking-test")
        self.assertEqual(key, "FAKE-THOUGHT-PRIVATE-KEY")
        # 本仓有两处 `jarvis`：scripts 风格的 packaging/jarvis.py 和真正的包 src/jarvis/。
        # G1 的 PYTHONPATH=packaging:src:. 会让前者先命中，于是 `import jarvis.k0` 报
        # "No module named 'jarvis.k0'; 'jarvis' is not a package"。这里临时把 src/ 提到最前，
        # 用完恢复 sys.path 与 sys.modules，避免影响同文件其它用例。
        import importlib
        import sys as _sys

        _src_dir = str(Path(__file__).resolve().parent.parent / "src")
        _saved_jarvis = _sys.modules.pop("jarvis", None)
        _sys.path.insert(0, _src_dir)
        try:
            _thinking_model_from = importlib.import_module(
                "jarvis.k0.tasks.runner")._thinking_model_from
        finally:
            for _name in [k for k in list(_sys.modules) if k == "jarvis" or k.startswith("jarvis.")]:
                _sys.modules.pop(_name, None)
            if _saved_jarvis is not None:
                _sys.modules["jarvis"] = _saved_jarvis
            if _src_dir in _sys.path:
                _sys.path.remove(_src_dir)
        self.assertEqual(
            _thinking_model_from(
                {
                    "JARVIS_THOUGHT_CONFIG": str(self.config),
                    "JARVIS_THINKING_MODEL": "stale/shared-model",
                }
            ),
            "",
        )
        self.assertEqual(
            _thinking_model_from(
                {
                    "JARVIS_THOUGHT_CONFIG": str(self.config),
                    "JARVIS_THINKING_MODEL": "custom/thinking-test",
                }
            ),
            "custom/thinking-test",
        )

    def test_real_thought_rejection_never_reaches_approved_shared_or_official_fallback(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from threading import Thread
        from inner_model import ProductRequestFailure
        import model_group

        requests: list[str] = []

        class Provider(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                requests.append(self.path)
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                payload = json.dumps({"error": {"message": "fake allowance", "code": "insufficient_quota"}}).encode()
                self.send_response(402)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            port = server.server_port
            base = f"http://127.0.0.1:{port}"
            primary = route("shared-test", base + "/shared/v1")
            official = route("official-test", base + "/official/v1")
            thought = route("thinking-test", base + "/thought/v1")
            document = {**primary, "fallbacks": [{**official, "key_file": str(self.shared_key)}]}
            self.shared_config.write_text(json.dumps(document))
            self.shared_config.chmod(0o600)
            self.root = daemon_wiring.launcher.prepare_root(self.root)
            group = model_group.load_group(self.shared_config, self.root, "FAKE-SHARED-KEY",
                                           primary_config=primary, test_port=port)
            assert group is not None and group.approved
            shared_pin = self.root / product_config.ENGINE_PIN_RELATIVE
            shared_pin.write_text(daemon_wiring.launcher.engine_pin_text(primary, self.root))
            shared_pin.chmod(0o600)
            inner_home = self.root / product_config.INNER_ENGINE_HOME_RELATIVE
            inner_home.mkdir(mode=0o700)
            inner_pin = self.root / product_config.INNER_ENGINE_PIN_RELATIVE
            inner_pin.write_text(daemon_wiring.launcher.engine_pin_text(thought, self.root, inner=True))
            inner_pin.chmod(0o600)
            thinking = StableModel(self.root, thought, "FAKE-THOUGHT-KEY", "inner-route-failure",
                                   test_port=port, engine_home=inner_home, pin_path=inner_pin)
            wiring = Wiring(self.root, daemon_wiring.FixtureModel(), fixture=True,
                            clock=__import__("time").time, thinking_model=thinking)
            wiring.raw_model = StableModel(self.root, primary, "FAKE-SHARED-KEY", "shared-route",
                                           group=group, test_port=port)
            shared_group = self.root / "route-group.json"
            before = (shared_pin.read_bytes(), shared_group.read_bytes(), self.shared_config.read_bytes())
            with patch.object(wiring, "_model_via_group", wraps=wiring._model_via_group) as failover, patch.object(
                model_group, "restore_primary_pin", wraps=model_group.restore_primary_pin
            ) as restore:
                with self.assertRaises(ProductRequestFailure):
                    wiring.model("fake failure prompt", "question")
                failover.assert_not_called()
                restore.assert_not_called()
            self.assertEqual(requests, ["/thought/v1/chat/completions"])
            self.assertEqual(requests.count("/shared/v1/chat/completions"), 0)
            self.assertEqual(requests.count("/official/v1/chat/completions"), 0)
            self.assertEqual((shared_pin.read_bytes(), shared_group.read_bytes(), self.shared_config.read_bytes()), before)
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=3)

    def test_startup_rejects_unsafe_generated_existing_pin_and_plugins(self) -> None:
        self.write_config()
        with patch.dict(os.environ, {"JARVIS_THOUGHT_CONFIG": str(self.config)}):
            unsafe = json.loads(product_config.engine_pin_text(route("thinking-test")))
            unsafe["auxiliary"] = {"vision": {
                "provider": "custom", "model": "foreign-model",
                "base_url": "https://api.deepseek.com", "key_env": "JARVIS_DEEPSEEK_KEY",
            }}
            with patch.object(daemon_wiring.launcher, "engine_pin_text", return_value=json.dumps(unsafe)):
                with self.assertRaisesRegex(ValueError, "unsafe thought engine pin"):
                    self.create_wiring(fixture=False, acceptance=True, config=self.shared_config,
                                       key_file=self.shared_key, test_port=PORT)
            pin = self.root / product_config.INNER_ENGINE_PIN_RELATIVE
            pin.write_text(json.dumps(unsafe))
            pin.chmod(0o600)
            with self.assertRaises(daemon_wiring.launcher.NotDispatched):
                self.create_wiring(fixture=False, acceptance=True, config=self.shared_config,
                                   key_file=self.shared_key, test_port=PORT)
            pin.unlink()
            plugins = self.root / product_config.INNER_ENGINE_HOME_RELATIVE / "plugins"
            plugins.mkdir(mode=0o700)
            with self.assertRaisesRegex(ValueError, "contains plug-ins"):
                self.create_wiring(fixture=False, acceptance=True, config=self.shared_config,
                                   key_file=self.shared_key, test_port=PORT)

    def test_launcher_rejects_engine_home_outside_inner_mode(self) -> None:
        launcher = daemon_wiring.launcher
        with patch.object(launcher, "_launch_once", return_value={"ok": True, "text": "ok"}) as dispatch:
            with self.assertRaisesRegex(launcher.NotDispatched, "engine_home.*inner"):
                launcher.launch(
                    route("thinking-test"),
                    "FAKE-THOUGHT-KEY",
                    "prompt",
                    self.root,
                    "chat-test",
                    test_port=PORT,
                    persona_mode="chat",
                    engine_home=Path("engine-home/inner-home"),
                )
        dispatch.assert_not_called()

    def test_real_launcher_rejects_home_symlinks_and_invalid_relative_before_spawn(self) -> None:
        launcher = daemon_wiring.launcher
        root = launcher.prepare_root(self.home / "home-validation")
        config = route("thinking-test")
        with patch.object(launcher.subprocess, "Popen") as child:
            for home in (Path("../escaped"), Path("engine-home"), root / "engine-home/inner-home"):
                with self.subTest(home=home), self.assertRaises(launcher.LauncherError):
                    launcher._launch_once(config, "FAKE-THOUGHT-KEY", "prompt", root, "inner-test",
                                          test_port=PORT, persona_mode="inner", engine_home=home)
            inner_home = root / product_config.INNER_ENGINE_HOME_RELATIVE
            outside = self.home / "outside-home"
            outside.mkdir(mode=0o700)
            inner_home.symlink_to(outside, target_is_directory=True)
            with self.assertRaises(launcher.LauncherError):
                launcher._launch_once(config, "FAKE-THOUGHT-KEY", "prompt", root, "inner-test",
                                      test_port=PORT, persona_mode="inner",
                                      engine_home=Path(product_config.INNER_ENGINE_HOME_RELATIVE))
            inner_home.unlink()
            inner_home.mkdir(mode=0o700)
            (inner_home / "config.yaml").symlink_to(root / "engine-home/config.yaml")
            with self.assertRaises(launcher.LauncherError):
                launcher._launch_once(config, "FAKE-THOUGHT-KEY", "prompt", root, "inner-test",
                                      test_port=PORT, persona_mode="inner",
                                      engine_home=Path(product_config.INNER_ENGINE_HOME_RELATIVE))
            with self.assertRaises(launcher.product.ConfigError):
                launcher.calibrate_engine_config(config, root, relative="../config.yaml")
            child.assert_not_called()

    def test_thought_daily_and_token_quotas_cannot_spend_shared_allowance(self) -> None:
        self.write_config()
        with patch.dict(os.environ, {"JARVIS_THOUGHT_CONFIG": str(self.config)}):
            wiring = self.create_wiring(fixture=False, acceptance=True, config=self.shared_config,
                                       key_file=self.shared_key, test_port=PORT)
        for index, phase in enumerate(("question", "question_review", "future_phase", "thought")):
            status = wiring.budget_status(phase, reserve=True, call_identity="quota-" + str(index))
            self.assertTrue(status["allowed"], (phase, status))
            with wiring.connect() as db:
                db.execute("UPDATE budget SET state='completed' WHERE id=?", (status["identity"],))
        self.assertFalse(wiring.budget_status("future_phase")["allowed"])
        self.assertEqual(wiring.budget_status("chat")["used"], 0)
        self.assertTrue(wiring.budget_status("chat")["allowed"])
        with wiring.connect() as db:
            lanes = db.execute("SELECT DISTINCT lane FROM budget").fetchall()
            self.assertEqual(lanes, [("thinking",)])
        with patch.object(daemon_wiring, "THINKING_CALLS_PER_DAY", 4):
            self.assertEqual(wiring.budget_status("question")["remaining"], 0)
            self.assertTrue(wiring.budget_status("chat")["allowed"])
        wiring.record_model_failure("allowance")
        shared_before = wiring.budget_status("chat")["failure_wait_seconds"]
        self.assertGreater(shared_before, 0)
        self.assertEqual(wiring.budget_status("thought")["failure_wait_seconds"], 0)
        wiring.record_model_failure("model", thinking=True)
        self.assertGreater(wiring.budget_status("thought")["failure_wait_seconds"], 0)
        with wiring.connect() as db:
            shared_backoff = db.execute("SELECT * FROM model_failure_backoff").fetchall()
            db.execute("DELETE FROM thinking_model_failure_backoff")
            db.execute("UPDATE thinking_call_bucket SET tokens=4")
        with patch.object(StableModel, "__call__", return_value={"ok": True, "text": "thought"}):
            wiring._model_attempt("prompt", "question", "after-thinking-recovery", None,
                                  model_override=wiring.thinking_model)
        with wiring.connect() as db:
            self.assertEqual(db.execute("SELECT * FROM model_failure_backoff").fetchall(), shared_backoff)
            self.assertIsNone(db.execute("SELECT 1 FROM thinking_model_failure_backoff").fetchone())

    def test_thought_phase_allowlist_and_unknown_phase_use_thinking_model(self) -> None:
        from unittest.mock import Mock

        shared = Mock(name="shared_model")
        thinking = object()
        wiring = object.__new__(Wiring)
        wiring.raw_model = cast(Any, shared)
        wiring.thinking_model = cast(StableModel, thinking)
        wiring.skill_loader = None
        with patch("inner_voice.get_system_prompt", return_value="thought"), patch(
            "skill_markdown.MarkdownSkillRegistry.index", return_value={}
        ):
            with patch.object(wiring, "_identified_prompt", side_effect=lambda prompt, _identity: prompt):
                with patch.object(wiring, "_model_attempt", return_value={}) as attempt:
                    for phase in ("thought", "question", "question_review", "reflection", "future_phase"):
                        wiring.model("prompt", phase)
                        self.assertEqual(attempt.call_args.kwargs["model_override"], thinking, phase)
                    for phase in daemon_wiring.SHARED_MODEL_PHASES:
                        wiring.model("prompt", phase)
                        self.assertIsNone(attempt.call_args.kwargs.get("model_override"), phase)
        shared.assert_not_called()

    def test_thought_failure_does_not_fall_back_to_shared_model(self) -> None:
        from unittest.mock import Mock

        shared = Mock(name="shared_model")
        wiring = object.__new__(Wiring)
        wiring.raw_model = shared
        wiring.thinking_model = object()
        with patch.object(wiring, "_identified_prompt", side_effect=lambda prompt, _identity: prompt):
            with patch.object(wiring, "_model_attempt", side_effect=RuntimeError("thought failed")):
                with self.assertRaisesRegex(RuntimeError, "thought failed"):
                    wiring.model("prompt", "question")
        shared.assert_not_called()


if __name__ == "__main__":
    unittest.main()
