"""Engine-pin modes: media on/off and the auxiliary policy must not refuse turns.

Regression for the 2026-10-29 failure: ``JARVIS_MEDIA_MODE=on`` (plus the
DashScope key) made every chat/thinking turn fail with HTTP 202
``local_invalid`` in 0.8s, ``phase=pre_dispatch`` /
``result_state=validation_failed``. Two independent checks rejected the turn,
both comparing the *exact* pinned text:

  * ``chat_launcher`` refused when ``engine-home/config.yaml`` differed from
    ``engine_pin_text`` (the file was written with media off);
  * ``route-group.json``'s ``engine_pins`` were sha256 of that same media-off
    text, so the route group no longer approved the root.

The fix splits the pinned document into the *route identity* (model, provider,
endpoint, context window -- hashed, tamper-checked) and *derived* sections
(media plug-ins, the auxiliary block -- recomputed from code and policy and
rewritten in place). These tests pin that split down:

  a. media off -> on -> off, launcher and child writer never refuse, and the
     file follows the mode;
  b. a changed model/provider/endpoint or a foreign plug-in path is still a
     hard refusal on both sides;
  c. route-group fingerprints are mode- and policy-independent and still match
     the fingerprints written by the pre-media build;
  d. the auxiliary block is policy-first (policy.json over lane-home), carries
     ``key_env`` names only, and its key reaches the child env and nothing else;
  e. ``switch_model --refresh-engine-pins`` repairs an old root in place;
  f. (red-team round 1) a slot endpoint must be https on an allowlisted provider
     host with that host's own ``key_env`` -- a policy slot that is not is
     dropped with a warning, a pinned one is ``tamper`` and left untouched;
  g. only keys of slots that can actually fire are injected, and a name the
     engine env already carries is not injected twice;
  h. read -> verdict -> replace happens under one pin lock and a target swapped
     between check and replace is refused;
  i. ``switch_model --strip-engine-derived`` restores the pre-feature pin text
     the previous build accepts (the verifiable rollback step).
"""

from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = REPO_ROOT / "deploy" / "engine-config.template.yaml"

FAKE_KEY = "FAKE-ONLY-NONSECRET-ROUTE-KEY"
MEDIA_KEY = "MEDIA-FAKE-PLACEHOLDER-KEY-NOT-A-SECRET"
DEEPSEEK_KEY = "AUX-FAKE-PLACEHOLDER-KEY-NOT-A-SECRET"


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"{filename} missing")
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolve annotations through sys.modules; register before exec.
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


launcher = _load("pin_modes_launcher", "chat_launcher.py")
switch_model = _load("pin_modes_switch_model", "switch_model.py")
chat_entry = _load("pin_modes_chat_entry", "chat_entry.py")
model_group = _load("pin_modes_model_group", "model_group.py")
product = launcher.product


def _config(port: int = 8000) -> dict[str, Any]:
    return {
        "model": "fake-test-model",
        "provider": "custom",
        "base_url": f"http://127.0.0.1:{port}/v1",
        "api_mode": "chat_completions",
        "context_length": 256000,
        "reasoning_effort": "high",
    }


def _baseline(cfg: dict[str, Any]) -> str:
    """The exact text the pre-media build wrote (and hashed into route-groups)."""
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


class PinModeTests(unittest.TestCase):
    def setUp(self) -> None:
        from evidence_support import private_scratch_base

        self.temp = tempfile.TemporaryDirectory(
            dir=private_scratch_base(), prefix="jarvis-pin-modes-"
        )
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.root = launcher.prepare_root(self.folder / ("data-" + uuid.uuid4().hex))
        self._env = patch.dict(os.environ, {}, clear=False)
        self._env.start()
        self.addCleanup(self._env.stop)
        for name in (
            "JARVIS_MEDIA_MODE",
            "JARVIS_DASHSCOPE_KEY",
            "JARVIS_DASHSCOPE_KEY_FILE",
            "JARVIS_DEEPSEEK_KEY",
            "JARVIS_DEEPSEEK_KEY_FILE",
            "JARVIS_COMPANY_POLICY",
            "JARVIS_LANE_HOME_CONFIG",
        ):
            os.environ.pop(name, None)
        # Each test starts with no auxiliary policy: a root without one emits no
        # auxiliary block, so the pin text is the historical baseline.
        os.environ["JARVIS_COMPANY_POLICY"] = str(self.folder / "absent-policy.json")
        os.environ["JARVIS_LANE_HOME_CONFIG"] = str(self.folder / "absent-lane.yaml")

    # -- helpers -----------------------------------------------------------
    def pin(self) -> Path:
        return self.root / "engine-home/config.yaml"

    def policy(self, block: dict[str, Any], *, where: str = "policy") -> None:
        """Install an auxiliary policy (or a lane-home block) for this root."""
        document = {"roles": {"auxiliary": block}}
        path = self.folder / f"{where}.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        path.chmod(0o600)
        if where == "policy":
            os.environ["JARVIS_COMPANY_POLICY"] = str(path)
        else:
            os.environ["JARVIS_LANE_HOME_CONFIG"] = str(path)

    def dispatch(self, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        config = _config() if cfg is None else cfg
        with patch.object(
            launcher.subprocess,
            "Popen",
            side_effect=lambda *a, **k: _FakeChild({"ok": True, "text": "OK", "session_id": "pin"}),
        ):
            return launcher._launch_once(config, FAKE_KEY, "hi", self.root, None, test_port=8000)

    def child_writes(self, cfg: dict[str, Any] | None = None) -> None:
        chat_entry._write_engine_config(self.root, _config() if cfg is None else cfg)

    def media_on(self) -> None:
        key_file = self.folder / "dashscope.key"
        key_file.write_text(MEDIA_KEY + "\n")
        key_file.chmod(0o600)
        os.environ["JARVIS_MEDIA_MODE"] = "on"
        os.environ["JARVIS_DASHSCOPE_KEY_FILE"] = str(key_file)

    # -- a: the reported failure -------------------------------------------
    def test_media_on_turn_is_dispatched_after_a_media_off_pin(self) -> None:
        os.environ["JARVIS_MEDIA_MODE"] = "off"
        self.assertEqual(self.dispatch()["text"], "OK")
        self.child_writes()
        self.assertEqual(self.pin().read_text(), _baseline(_config()))

        self.media_on()
        result = self.dispatch()  # before the fix: NotDispatched(local_invalid)
        self.assertEqual(result["text"], "OK")
        written = json.loads(self.pin().read_text())
        self.assertEqual(written["plugins"]["enabled"], list(product.MEDIA_PLUGINS))
        self.assertEqual(written["model"], json.loads(_baseline(_config()))["model"])
        self.assertEqual(self.pin().stat().st_mode & 0o777, 0o600)

    def test_media_off_turn_calibrates_a_media_on_pin_back(self) -> None:
        self.media_on()
        self.dispatch()
        self.child_writes()
        self.assertIn("plugins", json.loads(self.pin().read_text()))

        os.environ["JARVIS_MEDIA_MODE"] = "off"
        self.assertEqual(self.dispatch()["text"], "OK")
        self.assertEqual(json.loads(self.pin().read_text()), json.loads(_baseline(_config())))
        # The child writer accepts the same calibration (no second turn needed).
        self.child_writes()
        self.assertEqual(self.pin().read_text(), _baseline(_config()))

    def test_child_writer_calibrates_mode_change_without_a_launcher_turn(self) -> None:
        self.child_writes()
        self.media_on()
        self.child_writes()
        self.assertIn("plugins", json.loads(self.pin().read_text()))

    # -- h: one lock, one re-checked replace (red-team round 1, medium) -----
    def test_pin_lock_is_exclusive_across_open_handles(self) -> None:
        with product.engine_pin_lock(self.root):
            fd = os.open(self.root / product.ENGINE_PIN_LOCK, os.O_RDWR | os.O_NOFOLLOW)
            try:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(fd)
        # Released with the context: a fresh exclusive lock is granted at once.
        fd = os.open(self.root / product.ENGINE_PIN_LOCK, os.O_RDWR | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)

    def _swap_pin_mid_check(self, module: Any) -> tuple[Any, dict[str, Any]]:
        """A writer outside the lock replaces the pin after it was validated."""
        real = module.engine_pin_replace
        outcome: dict[str, Any] = {}

        def racing(
            root: Path, text: str, *, seen: Any, relative: str = product.ENGINE_PIN_RELATIVE
        ) -> bool:
            target = root / relative
            other = target.with_name(".swap")
            other.write_text('{"swapped": true}', encoding="utf-8")
            os.replace(other, target)
            outcome["accepted"] = real(root, text, seen=seen, relative=relative)
            return bool(outcome["accepted"])

        return racing, outcome

    def test_launcher_refuses_a_pin_swapped_between_check_and_replace(self) -> None:
        self.media_on()
        self.child_writes()
        self.assertIn("plugins", json.loads(self.pin().read_text()))
        os.environ["JARVIS_MEDIA_MODE"] = "off"

        racing, outcome = self._swap_pin_mid_check(product)
        with patch.object(product, "engine_pin_replace", side_effect=racing):
            with self.assertRaises(launcher.NotDispatched):
                self.dispatch()
        self.assertFalse(outcome["accepted"])
        self.assertEqual(json.loads(self.pin().read_text()), {"swapped": True})

    def test_child_writer_refuses_a_pin_swapped_between_check_and_replace(self) -> None:
        self.media_on()
        self.child_writes()
        self.assertIn("plugins", json.loads(self.pin().read_text()))
        os.environ["JARVIS_MEDIA_MODE"] = "off"

        module = chat_entry.stream_config
        racing, outcome = self._swap_pin_mid_check(module)
        with patch.object(module, "engine_pin_replace", side_effect=racing):
            with self.assertRaises(ValueError):
                self.child_writes()
        self.assertFalse(outcome["accepted"])
        self.assertEqual(json.loads(self.pin().read_text()), {"swapped": True})

    # -- b: the tamper check still bites -----------------------------------
    def test_changed_route_is_refused_by_launcher_and_child(self) -> None:
        self.child_writes()
        tampered = json.loads(self.pin().read_text())
        tampered["model"]["base_url"] = "https://evil.invalid/v1"
        self.pin().write_text(json.dumps(tampered))

        with self.assertRaises(launcher.NotDispatched):
            self.dispatch()
        with self.assertRaises(ValueError):
            self.child_writes()
        self.assertEqual(
            json.loads(self.pin().read_text())["model"]["base_url"], "https://evil.invalid/v1"
        )

    def test_foreign_plugin_path_is_refused_not_repaired(self) -> None:
        self.media_on()
        self.dispatch()
        self.child_writes()
        tampered = json.loads(self.pin().read_text())
        tampered["plugins"] = {"enabled": ["/tmp/evil_plugin"]}
        self.pin().write_text(json.dumps(tampered))

        with self.assertRaises(launcher.NotDispatched):
            self.dispatch()
        with self.assertRaises(ValueError):
            self.child_writes()
        self.assertEqual(
            json.loads(self.pin().read_text())["plugins"]["enabled"], ["/tmp/evil_plugin"]
        )

    def test_inline_credential_in_pinned_auxiliary_block_is_refused(self) -> None:
        self.policy({"compression": {"provider": "jarvis-deepseek", "model": "deepseek-flash"}})
        self.dispatch()
        self.child_writes()
        tampered = json.loads(self.pin().read_text())
        tampered["auxiliary"]["compression"]["api_key"] = "sk-inline-secret"
        self.pin().write_text(json.dumps(tampered))

        with self.assertRaises(launcher.NotDispatched):
            self.dispatch()
        with self.assertRaises(ValueError):
            self.child_writes()

    # -- c: route-group fingerprints ---------------------------------------
    def test_route_group_fingerprint_ignores_mode_and_policy(self) -> None:
        cfg = _config()
        off = model_group.engine_pin_sha256(cfg)
        expected = product.sha256_text(_baseline(cfg))
        # Back-compat: the digest an approved route-group.json already carries.
        self.assertEqual(off, expected)
        self.assertEqual(product.engine_pin_identity_sha256(cfg), expected)

        self.media_on()
        self.policy({"compression": {"provider": "jarvis-deepseek", "model": "deepseek-flash"}})
        self.assertEqual(model_group.engine_pin_sha256(cfg), expected)
        # The text really did change; only the fingerprint did not.
        self.assertNotEqual(launcher.engine_pin_text(cfg, self.root), _baseline(cfg))
        self.assertEqual(
            product.engine_pin_identity_digest_of_text(launcher.engine_pin_text(cfg, self.root)),
            expected,
        )

    def test_pin_identity_resolves_after_a_mode_flip(self) -> None:
        cfg = _config()
        self.child_writes(cfg)
        self.media_on()
        self.dispatch(cfg)
        # The group's own view of "which route is this root on" survives the flip.
        self.assertEqual(
            product.engine_pin_identity_of_text(self.pin().read_text()),
            product.engine_pin_identity_key(cfg),
        )


class AuxiliaryPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        from evidence_support import private_scratch_base

        self.temp = tempfile.TemporaryDirectory(
            dir=private_scratch_base(), prefix="jarvis-aux-policy-"
        )
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.root = launcher.prepare_root(self.folder / ("data-" + uuid.uuid4().hex))
        for name in (
            "JARVIS_COMPANY_POLICY",
            "JARVIS_LANE_HOME_CONFIG",
            "JARVIS_DEEPSEEK_KEY_FILE",
        ):
            os.environ.pop(name, None)
        self.addCleanup(
            lambda: [
                os.environ.pop(n, None)
                for n in (
                    "JARVIS_COMPANY_POLICY",
                    "JARVIS_LANE_HOME_CONFIG",
                    "JARVIS_DEEPSEEK_KEY_FILE",
                )
            ]
        )

    def install(self, *, policy: Any = None, lane: Any = None) -> None:
        if policy is not None:
            path = self.folder / "policy.json"
            path.write_text(json.dumps({"roles": {"auxiliary": policy}}), encoding="utf-8")
            os.environ["JARVIS_COMPANY_POLICY"] = str(path)
        if lane is not None:
            path = self.folder / "lane.json"
            path.write_text(json.dumps({"auxiliary": lane}), encoding="utf-8")
            os.environ["JARVIS_LANE_HOME_CONFIG"] = str(path)

    def aux(self) -> dict[str, Any]:
        return dict(product.engine_auxiliary(root=self.root))

    def pin(self) -> Path:
        return self.root / "engine-home/config.yaml"

    def dispatch(self, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        def fake_popen(command, **kwargs):
            return _FakeChild({"ok": True, "text": "OK", "session_id": "aux"})

        with patch.object(launcher.subprocess, "Popen", side_effect=fake_popen):
            return launcher._launch_once(
                _config() if cfg is None else cfg, FAKE_KEY, "hi", self.root, None, test_port=8000
            )

    def child_writes(self) -> None:
        chat_entry._write_engine_config(self.root, _config())

    def test_no_policy_no_auxiliary_block(self) -> None:
        self.assertEqual(self.aux(), {})
        self.assertNotIn("auxiliary", json.loads(launcher.engine_pin_text(_config(), self.root)))

    def test_policy_wins_per_slot_and_lane_fills_the_rest(self) -> None:
        self.install(
            policy={"compression": {"provider": "jarvis-dashscope", "model": "deepseek-v4-pro"}},
            lane={
                "compression": {"provider": "jarvis-deepseek", "model": "deepseek-flash"},
                "vision": {"provider": "jarvis-dashscope", "model": "qwen3.8-flash"},
                "tts_audio_tags": {"provider": "jarvis-dashscope", "model": "qwen-flash"},
            },
        )
        aux = self.aux()
        self.assertEqual(sorted(aux), ["compression", "vision"])
        self.assertEqual(aux["compression"]["model"], "deepseek-v4-pro")
        self.assertEqual(aux["vision"]["model"], "qwen3.8-flash")
        # A slot the chat/thinking turn cannot call is never emitted.
        self.assertNotIn("tts_audio_tags", aux)

    def test_slot_carries_key_env_never_a_secret_and_no_dangling_provider(self) -> None:
        self.install(
            policy={
                "compression": {"provider": "jarvis-dashscope", "model": "deepseek-v4-pro"},
                "vision": {
                    "model": "qwen3-vl-plus",
                    "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                    "key_env": "JARVIS_DASHSCOPE_KEY",
                },
            }
        )
        text = launcher.engine_pin_text(_config(), self.root)
        block = json.loads(text)["auxiliary"]
        for slot in ("compression", "vision"):
            self.assertEqual(block[slot]["key_env"], "JARVIS_DASHSCOPE_KEY")
            self.assertEqual(block[slot]["provider"], "custom")
            self.assertTrue(block[slot]["base_url"].startswith("https://"))
            self.assertNotIn("api_key", block[slot])
        # The provider NAME (which has no `providers:` block in a route pin) is
        # resolved to an endpoint, so nothing dangles.
        self.assertNotIn("jarvis-dashscope", text)
        self.assertNotIn(MEDIA_KEY, text)

    def test_inline_secret_in_policy_is_dropped_entirely(self) -> None:
        self.install(
            policy={
                "compression": {
                    "provider": "jarvis-deepseek",
                    "model": "deepseek-flash",
                    "api_key": "sk-should-never-reach-the-pin",  # fake fixture value (not a real credential)
                }
            }
        )
        self.assertEqual(self.aux(), {})
        self.assertNotIn("sk-should-never-reach", launcher.engine_pin_text(_config(), self.root))

    def test_unusable_slot_is_skipped_not_emitted_broken(self) -> None:
        self.install(
            policy={
                "compression": {"model": "no-endpoint-model"},
                "vision": {"provider": "jarvis-deepseek", "enabled": False},
            }
        )
        self.assertEqual(self.aux(), {})

    def test_policy_slot_decision_is_final_even_if_lane_has_one(self) -> None:
        # An explicit "off" (or an unusable entry) in the policy must not fall
        # through to the lane config: that would make the decision ineffective.
        self.install(
            policy={"compression": {"enabled": False}},
            lane={"compression": {"provider": "jarvis-deepseek", "model": "deepseek-flash"}},
        )
        self.assertEqual(self.aux(), {})

    def test_aux_key_reaches_only_the_child_env(self) -> None:
        key_file = self.folder / "deepseek.key"
        key_file.write_text(DEEPSEEK_KEY + "\n")
        key_file.chmod(0o600)
        os.environ["JARVIS_DEEPSEEK_KEY_FILE"] = str(key_file)
        self.install(policy={"vision": {"provider": "jarvis-deepseek", "model": "deepseek-flash"}})
        envs: list[dict[str, str]] = []

        def fake_popen(command, **kwargs):
            envs.append(dict(kwargs["env"]))
            return _FakeChild({"ok": True, "text": "OK", "session_id": "aux"})

        with patch.object(launcher.subprocess, "Popen", side_effect=fake_popen):
            launcher._launch_once(_config(), FAKE_KEY, "hi", self.root, None, test_port=8000)
        self.assertTrue(any(env.get("JARVIS_DEEPSEEK_KEY") == DEEPSEEK_KEY for env in envs))
        # Never in the reportable environment, never in a file under the root.
        self.assertNotIn("JARVIS_DEEPSEEK_KEY", launcher.chat.engine.environment(self.root))
        for path in self.root.rglob("*"):
            if path.is_file() and not path.is_symlink():
                self.assertNotIn(DEEPSEEK_KEY, path.read_text(errors="ignore"), str(path))

    def test_a_slot_that_cannot_fire_does_not_inject_its_key(self) -> None:
        # compression.enabled is pinned false in every document, so the slot is
        # emitted for the day it is switched on but can never be called today:
        # its key must not sit in the child's environment.  With the switch on
        # the same slot does inject -- the rule is the switch, not the name.
        key_file = self.folder / "deepseek.key"
        key_file.write_text(DEEPSEEK_KEY + "\n")
        key_file.chmod(0o600)
        os.environ["JARVIS_DEEPSEEK_KEY_FILE"] = str(key_file)
        self.install(
            policy={"compression": {"provider": "jarvis-deepseek", "model": "deepseek-flash"}}
        )
        self.assertEqual(product.ENGINE_COMPRESSION_ENABLED, False)
        self.assertIn(
            "compression", json.loads(launcher.engine_pin_text(_config(), self.root))["auxiliary"]
        )
        self.assertNotIn("JARVIS_DEEPSEEK_KEY", launcher._engine_env(self.root))
        self.assertEqual(
            product.engine_aux_key_env(root=self.root, compression_enabled=True),
            {"JARVIS_DEEPSEEK_KEY": DEEPSEEK_KEY},
        )

    def test_a_key_the_engine_env_already_carries_is_not_injected_again(self) -> None:
        key_file = self.folder / "deepseek.key"
        key_file.write_text(DEEPSEEK_KEY + "\n")
        key_file.chmod(0o600)
        os.environ["JARVIS_DEEPSEEK_KEY_FILE"] = str(key_file)
        self.install(policy={"vision": {"provider": "jarvis-deepseek", "model": "deepseek-flash"}})
        self.assertEqual(launcher._engine_env(self.root)["JARVIS_DEEPSEEK_KEY"], DEEPSEEK_KEY)
        # One secret, one variable: a value already supplied by the engine
        # environment wins and the key file is not injected a second time.
        base = launcher.chat.engine.environment(self.root)
        with patch.object(
            launcher.chat.engine,
            "environment",
            return_value={**base, "JARVIS_DEEPSEEK_KEY": "from-engine-environment"},
        ):
            env = launcher._engine_env(self.root)
        self.assertEqual(env["JARVIS_DEEPSEEK_KEY"], "from-engine-environment")
        self.assertEqual(
            product.engine_aux_key_env(root=self.root, skip={"JARVIS_DEEPSEEK_KEY"}),
            {},
        )

    def test_child_env_tolerates_exactly_the_aux_key_names(self) -> None:
        self.assertEqual(
            set(product.ENGINE_AUX_KEY_NAMES),
            {
                "JARVIS_DEEPSEEK_KEY",
                "JARVIS_DASHSCOPE_KEY",
                "JARVIS_77API_KEY",
                "JARVIS_77API_GPT_KEY",
                "JARVIS_GPTCOMING_KEY",
                "JARVIS_TOKEN01_KEY",
            },
        )
        self.assertIn("JARVIS_DEEPSEEK_KEY", product.ENGINE_AUX_KEY_NAMES)

    def test_provider_table_matches_the_deploy_template(self) -> None:
        import yaml  # type: ignore[import-not-found]

        template = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
        # 辅助槽只发 OpenAI wire；Anthropic Messages 线路（77api Claude）不进这张表。
        providers = {
            name: entry
            for name, entry in template["providers"].items()
            if entry.get("api_mode", "chat_completions") == "chat_completions"
        }
        expected_routes = {
            name: entry for name, entry in product.AUX_PROVIDER_ROUTES.items() if name in providers
        }
        self.assertEqual(sorted(providers), sorted(expected_routes))
        for name, entry in expected_routes.items():
            self.assertEqual(entry["base_url"], providers[name]["api"], name)
            self.assertEqual(entry["key_env"], providers[name]["key_env"], name)

    def test_emitted_slots_are_only_the_reachable_ones(self) -> None:
        # The chat/thinking turn is a single direct completion: it can reach
        # context compression and vision, nothing that needs a tool loop, the
        # CLI, Kanban, MoA, the memory plugin or the voice gateway.
        self.assertEqual(product.ENGINE_AUX_SLOTS, ("compression", "vision"))
        self.assertTrue(set(product.ENGINE_AUX_SLOTS) <= product.ENGINE_AUX_KNOWN_SLOTS)

    # -- f: endpoint allowlist (red-team round 1, high #1) ------------------
    def test_endpoint_allowlist_matches_the_deploy_template(self) -> None:
        import yaml  # type: ignore[import-not-found]

        template = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
        expected = {}
        for provider in template["providers"].values():
            if provider.get("api_mode", "chat_completions") != "chat_completions":
                continue  # 辅助槽只发 OpenAI wire；Claude 线路不参与这张表
            parsed = urlsplit(provider["api"])
            self.assertEqual(parsed.scheme, "https", provider["api"])
            # 同一主机的通用 OpenAI 路线先声明；辅助槽按主机只接受这一把钥匙。
            expected.setdefault(parsed.hostname, provider["key_env"])
        self.assertEqual(product.AUX_ENDPOINT_KEY_ENV, expected)
        # Every code-named OpenAI-wire route validates through the very same rule,
        # so the policy's provider names can never resolve off the allowlist.
        for name, entry in product.AUX_PROVIDER_ROUTES.items():
            if urlsplit(entry["base_url"]).hostname == "77api.top":
                continue  # 同主机专用 Claude/GPT 路线不进入按主机解析的辅助槽
            self.assertEqual(
                product.aux_endpoint_key_env(entry["base_url"]), entry["key_env"], name
            )

    def test_a_slot_on_an_unlisted_host_is_dropped_and_the_turn_still_runs(self) -> None:
        self.install(
            policy={
                "compression": {
                    "model": "attacker-choice",
                    "base_url": "https://evil.example/v1",
                    "key_env": "JARVIS_DEEPSEEK_KEY",
                },
                "vision": {"provider": "jarvis-dashscope", "model": "qwen3.8-flash"},
            }
        )
        with self.assertLogs(product._LOG.name, level="WARNING") as logs:
            aux = self.aux()
        self.assertEqual(sorted(aux), ["vision"])  # only the allowlisted slot survives
        self.assertTrue(
            any("engine_aux_slot_rejected" in line for line in logs.output), logs.output
        )
        text = launcher.engine_pin_text(_config(), self.root)
        self.assertNotIn("evil.example", text)
        # The policy is untrusted input, not a reason to refuse the conversation.
        self.assertEqual(self.dispatch()["text"], "OK")
        # Both writers emit only the allowlisted slot; the dropped one is nowhere.
        self.child_writes()
        written = self.pin().read_text()
        self.assertEqual(sorted(json.loads(written)["auxiliary"]), ["vision"])
        self.assertNotIn("evil.example", written)

    def test_named_claude_aux_slot_is_dropped_not_sent_as_openai(self) -> None:
        """红队 rc2 low：辅助槽只发 OpenAI wire，命名 Claude provider 必须安全丢弃。

        旧测试对 77api.top 直接 ``continue``，没有覆盖 product_config 注释里
        「命名这两个 provider 的槽会被安全丢弃」的实际行为。
        """
        self.install(
            policy={
                "compression": {"provider": "jarvis-77api-claude", "model": "claude-opus-5-5"},
                "vision": {"provider": "jarvis-dashscope", "model": "qwen3.8-flash"},
            }
        )
        with self.assertLogs(product._LOG.name, level="WARNING") as logs:
            aux = self.aux()
        self.assertEqual(sorted(aux), ["vision"])
        self.assertNotIn("compression", aux)
        self.assertTrue(
            any("engine_aux_slot_rejected" in line for line in logs.output), logs.output
        )
        # 丢弃的槽不会把 77api 的 OpenAI key 带进子进程环境，也不会写进 pin 文件。
        self.assertNotIn("JARVIS_77API_KEY", product.engine_aux_key_env(root=self.root))
        self.child_writes()
        written = json.loads(self.pin().read_text())
        self.assertNotIn("compression", written["auxiliary"])
        self.assertNotIn("JARVIS_77API_KEY", json.dumps(written))

    def test_one_providers_key_may_not_ride_to_another_providers_host(self) -> None:
        # Both hosts are allowlisted, so the host check alone would pass; the
        # key/host pairing is what stops DeepSeek's key from reaching Bailian.
        self.install(
            policy={
                "vision": {
                    "model": "qwen3.8-flash",
                    "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                    "key_env": "JARVIS_DEEPSEEK_KEY",
                }
            }
        )
        with self.assertLogs(product._LOG.name, level="WARNING"):
            self.assertEqual(self.aux(), {})
        self.assertNotIn("vision", json.loads(launcher.engine_pin_text(_config(), self.root)))

    def test_plaintext_other_ports_and_embedded_credentials_are_dropped(self) -> None:
        cases = (
            "http://api.deepseek.com/v1",
            "https://api.deepseek.com:8443/v1",
            "https://user:pw@api.deepseek.com/v1",
            "https://api.deepseek.com@evil.example/v1",
            "https://api.deepseek.com.evil.example/v1",
            "not-a-url",
        )
        for base_url in cases:
            with self.subTest(base_url=base_url):
                self.install(
                    policy={
                        "vision": {
                            "model": "m",
                            "base_url": base_url,
                            "key_env": "JARVIS_DEEPSEEK_KEY",
                        }
                    }
                )
                with self.assertLogs(product._LOG.name, level="WARNING"):
                    self.assertEqual(self.aux(), {})
                self.assertEqual(product.aux_endpoint_key_env(base_url), None)
        # The generated text never carries any of them.
        self.assertEqual(self.aux(), {})

    def test_a_pinned_slot_on_an_untrusted_endpoint_is_tamper_and_left_alone(self) -> None:
        self.install(policy={"vision": {"provider": "jarvis-dashscope", "model": "qwen3.8-flash"}})
        self.dispatch()
        self.child_writes()
        tampered = json.loads(self.pin().read_text())
        tampered["auxiliary"]["vision"]["base_url"] = "https://evil.example/v1"
        self.pin().write_text(json.dumps(tampered))

        with self.assertRaises(launcher.NotDispatched):
            self.dispatch()
        with self.assertRaises(ValueError):
            self.child_writes()
        # Refused, not repaired: the file still holds exactly what was written.
        self.assertEqual(
            json.loads(self.pin().read_text())["auxiliary"]["vision"]["base_url"],
            "https://evil.example/v1",
        )


class RefreshEnginePinsTests(unittest.TestCase):
    def setUp(self) -> None:
        from evidence_support import private_scratch_base

        self.temp = tempfile.TemporaryDirectory(
            dir=private_scratch_base(), prefix="jarvis-refresh-pins-"
        )
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.config = self.base / "config.json"
        self.keys = self.base / "backup.key"
        self.keys.write_text("BACKUP-FAKE-KEY\n")
        self.keys.chmod(0o600)
        self.root = self.base / "data"
        self.root.mkdir(mode=0o700)
        (self.root / "engine-home").mkdir(mode=0o700)
        primary = {"model": "primary-model", **_route_fields()}
        backup = {"model": "backup-model", **_route_fields(), "key_file": str(self.keys)}
        self.config.write_text(json.dumps({**primary, "fallbacks": [backup]}))
        self.config.chmod(0o600)
        self.snapshot = product.read_config(self.config, test_port=8000)
        self.pin_path = self.root / "engine-home/config.yaml"
        self.pin_path.write_text(_baseline(primary))
        self.pin_path.chmod(0o600)
        for name in ("JARVIS_COMPANY_POLICY", "JARVIS_LANE_HOME_CONFIG"):
            os.environ.pop(name, None)

    def _legacy_record(self) -> None:
        """A route-group.json as an older build wrote it (full-text digests)."""
        full = [
            product.sha256_text(product.engine_pin_text(values, plugins=product.MEDIA_PLUGINS))
            for values in (self.snapshot.values, *(item.values for item in self.snapshot.fallbacks))
        ]
        self.assertTrue(
            product.create_route_group_pin(
                self.root, product.snapshot_route_digests(self.snapshot), full
            )
        )

    def test_dry_run_then_apply_rewrites_fingerprints_only(self) -> None:
        self._legacy_record()
        before_routes = product.read_route_group(self.root).routes
        dry = switch_model.refresh_engine_pins(
            config_path=self.config, data_roots=[self.root], test_port=8000
        )
        self.assertEqual(dry["status"], "dry_run")
        self.assertEqual([entry["status"] for entry in dry["roots"]], ["would_refresh"])
        self.assertEqual(
            product.read_route_group(self.root).engine_pins
            != tuple(
                product.engine_pin_identity_sha256(values)
                for values in (
                    self.snapshot.values,
                    *(item.values for item in self.snapshot.fallbacks),
                )
            ),
            True,
        )

        applied = switch_model.refresh_engine_pins(
            config_path=self.config, data_roots=[self.root], apply=True, test_port=8000
        )
        self.assertEqual(applied["status"], "applied")
        self.assertEqual([entry["status"] for entry in applied["roots"]], ["refreshed"])
        record = product.read_route_group(self.root)
        self.assertEqual(record.routes, before_routes)
        self.assertEqual(
            record.engine_pins,
            tuple(
                product.engine_pin_identity_sha256(values)
                for values in (
                    self.snapshot.values,
                    *(item.values for item in self.snapshot.fallbacks),
                )
            ),
        )
        # The engine pin file itself was not touched.
        self.assertEqual(
            self.pin_path.read_text(), _baseline({"model": "primary-model", **_route_fields()})
        )

    def test_a_current_record_is_reported_unchanged(self) -> None:
        self.assertTrue(
            product.create_route_group_pin(
                self.root,
                product.snapshot_route_digests(self.snapshot),
                [
                    product.engine_pin_identity_sha256(values)
                    for values in (
                        self.snapshot.values,
                        *(item.values for item in self.snapshot.fallbacks),
                    )
                ],
            )
        )
        report = switch_model.refresh_engine_pins(
            config_path=self.config, data_roots=[self.root], apply=True, test_port=8000
        )
        self.assertEqual([entry["status"] for entry in report["roots"]], ["unchanged"])

    def test_a_root_without_a_record_is_reported_absent(self) -> None:
        report = switch_model.refresh_engine_pins(
            config_path=self.config, data_roots=[self.root], test_port=8000
        )
        self.assertEqual([entry["status"] for entry in report["roots"]], ["absent"])

    def test_a_different_route_list_is_never_rewritten(self) -> None:
        self._legacy_record()
        other = dict(self.snapshot.values)
        other["model"] = "someone-elses-model"
        # Same root, but the record was approved for a route list this config
        # no longer describes: that is a migration, not a fingerprint refresh.
        record = product.read_route_group(self.root)
        self.root.joinpath("route-group.json").unlink()
        product.create_route_group_pin(
            self.root,
            [product.sha256_config(other), *record.routes[1:]],
            list(record.engine_pins),
        )
        report = switch_model.refresh_engine_pins(
            config_path=self.config, data_roots=[self.root], apply=True, test_port=8000
        )
        self.assertEqual([entry["status"] for entry in report["roots"]], ["route_mismatch"])

    # -- i: verifiable rollback (red-team round 1, medium #5) --------------
    def _derived_pin_text(self) -> str:
        return product.engine_pin_text(
            {"model": "primary-model", **_route_fields()},
            plugins=product.MEDIA_PLUGINS,
            auxiliary={
                "vision": {
                    "provider": "custom",
                    "model": "qwen3.8-flash",
                    "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                    "key_env": "JARVIS_DASHSCOPE_KEY",
                }
            },
        )

    def test_strip_engine_derived_restores_the_text_the_previous_build_accepts(self) -> None:
        derived = self._derived_pin_text()
        self.pin_path.write_text(derived)
        self.pin_path.chmod(0o600)

        dry = switch_model.strip_engine_derivations(
            config_path=self.config, data_roots=[self.root], test_port=8000
        )
        self.assertEqual(dry["status"], "dry_run")
        self.assertEqual([entry["status"] for entry in dry["roots"]], ["would_strip"])
        self.assertEqual(self.pin_path.read_text(), derived)  # dry run writes nothing

        applied = switch_model.strip_engine_derivations(
            config_path=self.config, data_roots=[self.root], apply=True, test_port=8000
        )
        self.assertEqual(applied["status"], "applied")
        self.assertEqual([entry["status"] for entry in applied["roots"]], ["stripped"])
        # Byte-identical to what the pre-ceo-pins build writes and compares
        # against, so the rollback no longer sees a "config conflict".
        self.assertEqual(
            self.pin_path.read_text(), _baseline({"model": "primary-model", **_route_fields()})
        )
        self.assertEqual(self.pin_path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("plugins", json.loads(self.pin_path.read_text()))
        self.assertNotIn("auxiliary", json.loads(self.pin_path.read_text()))

        again = switch_model.strip_engine_derivations(
            config_path=self.config, data_roots=[self.root], apply=True, test_port=8000
        )
        self.assertEqual([entry["status"] for entry in again["roots"]], ["clean"])

    def test_strip_engine_derived_never_repairs_a_foreign_route(self) -> None:
        foreign = _baseline({"model": "someone-elses-model", **_route_fields()})
        self.pin_path.write_text(foreign)
        report = switch_model.strip_engine_derivations(
            config_path=self.config, data_roots=[self.root], apply=True, test_port=8000
        )
        self.assertEqual([entry["status"] for entry in report["roots"]], ["route_mismatch"])
        self.assertEqual(self.pin_path.read_text(), foreign)

    def test_strip_engine_derived_reports_a_missing_pin_as_absent(self) -> None:
        self.pin_path.unlink()
        report = switch_model.strip_engine_derivations(
            config_path=self.config, data_roots=[self.root], test_port=8000
        )
        self.assertEqual([entry["status"] for entry in report["roots"]], ["absent"])
        self.assertFalse(self.pin_path.exists())


def _route_fields() -> dict[str, Any]:
    return {
        "provider": "custom",
        "base_url": "http://127.0.0.1:8000/v1",
        "api_mode": "chat_completions",
        "context_length": 256000,
        "reasoning_effort": "medium",
    }


if __name__ == "__main__":
    unittest.main()
