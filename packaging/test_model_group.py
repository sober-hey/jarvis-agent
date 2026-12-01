"""A2: sticky, at-most-once-safe failover across an approved model-route group.

Everything runs offline: the provider is a scripted fake standing in for
``chat_launcher.launch``. The fake still performs the launcher's real
pre-dispatch checks (route binding, expected hashes, engine pin, FAKE- key in
test mode), so a route switch that bypassed binding or the engine pin would
fail here exactly as it would in the real launcher.
"""

from __future__ import annotations

import dataclasses
import fcntl
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import chat_launcher
import daemon_wiring
import model_group
import product_config
from daemon_wiring import FixtureModel, StableModel, Wiring

PORT = 8000
PRIMARY_KEY = "FAKE-PRIMARY-ROUTE-KEY"
BACKUP_KEY = "FAKE-BACKUP-ROUTE-KEY"
SECOND_KEY = "FAKE-SECOND-BACKUP-KEY"
# The unpatched launcher entry point (the fixture patches the module attribute).
REAL_LAUNCH = chat_launcher.launch
REAL_RESOLVE = model_group.resolve_current_route


def route(model: str) -> dict[str, object]:
    return {
        "model": model,
        "provider": "custom",
        "base_url": f"http://127.0.0.1:{PORT}/v1",
        "api_mode": "chat_completions",
        "context_length": 256000,
        "reasoning_effort": "medium",
    }


def rejected(status: int, code: str) -> dict[str, Any]:
    return {
        "ok": True,
        "generation_degraded": True,
        "model_request_state": "provider_rejected",
        "provider_status": status,
        "provider_error_code": code,
    }


def _scratch_base() -> str:
    return "/private/tmp" if Path("/private/tmp").is_dir() else tempfile.gettempdir()


Outcome = dict[str, Any] | BaseException


class FakeProvider:
    """Scripted per-model outcomes behind the launcher's real local checks."""

    def __init__(self) -> None:
        self.script: dict[str, list[Outcome]] = {}
        self.calls: list[dict[str, Any]] = []

    def queue(self, model: str, *outcomes: Outcome) -> None:
        self.script.setdefault(model, []).extend(outcomes)

    def __call__(
        self,
        config: dict[str, Any],
        key: str,
        prompt: str,
        root: Path,
        session: str | None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        test_port = kwargs.get("test_port")
        # The launcher's own pre-dispatch checks, unchanged.
        binding = chat_launcher.checked_binding(config, root, test_port)
        expected = kwargs.get("expected_sha256")
        expected_binding = kwargs.get("expected_binding_sha256")
        if (expected is not None and expected != binding.config_sha256) or (
            expected_binding is not None and expected_binding != binding.binding_sha256
        ):
            raise chat_launcher.NotDispatched("配置或数据根绑定冲突，未启动引擎。")
        pin = root / "engine-home/config.yaml"
        if pin.exists() and pin.read_text() != chat_launcher.engine_pin_text(config):
            raise chat_launcher.NotDispatched("配置与已有数据根冲突，未启动引擎。")
        if test_port is not None and not key.startswith("FAKE-"):
            raise chat_launcher.NotDispatched("fake mode only")
        model = str(config["model"])
        self.calls.append(
            {
                "model": model,
                "key": key,
                "attempt_id": kwargs.get("attempt_id"),
                "route_id": kwargs.get("route_id"),
                "expected_sha256": expected,
            }
        )
        queued = self.script.get(model)
        outcome: Outcome = queued.pop(0) if queued else {"ok": True, "text": "from " + model}
        if isinstance(outcome, BaseException):
            raise outcome
        if not pin.exists():
            # chat_entry's first-writer engine pin.
            pin.write_text(chat_launcher.engine_pin_text(config))
            pin.chmod(0o600)
        return {**outcome, "attempt_id": kwargs.get("attempt_id")}


class GroupFixture(unittest.TestCase):
    fallbacks: tuple[str, ...] = ("backup-model",)

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="jarvis-model-group-", dir=_scratch_base())
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.config_dir = self.base / "cfg"
        self.config_dir.mkdir(mode=0o700)
        self.root = chat_launcher.prepare_root(self.base / "data")
        self.now = 1792137600.0
        self.keys = [BACKUP_KEY, SECOND_KEY]
        self.config_path = self.config_dir / "config.json"
        self.write_config(self.document())
        self.provider = FakeProvider()
        patcher = patch.object(daemon_wiring.launcher, "launch", side_effect=self.provider)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.wiring = self.make()

    def key_file(self, index: int) -> Path:
        path = self.config_dir / f"backup-{index}.key"
        if not path.exists():
            path.write_text(self.keys[index] + "\n")
            path.chmod(0o600)
        return path

    def document(self) -> dict[str, object]:
        document = route("primary-model")
        if self.fallbacks:
            document["fallbacks"] = [
                {**route(model), "key_file": str(self.key_file(index))}
                for index, model in enumerate(self.fallbacks)
            ]
        return document

    def write_config(self, document: dict[str, object]) -> None:
        self.config_path.write_text(json.dumps(document))
        self.config_path.chmod(0o600)

    def make(self) -> Wiring:
        wiring = Wiring(self.root, FixtureModel(), fixture=True, clock=lambda: self.now)
        values = chat_launcher.read_config(self.config_path, PORT)
        group = model_group.load_group(
            self.config_path, self.root, PRIMARY_KEY, primary_config=values, test_port=PORT
        )
        wiring.raw_model = StableModel(
            self.root,
            values,
            PRIMARY_KEY,
            wiring.timeline_id,
            test_port=PORT,
            group=group,
            clock=lambda: self.now,
        )
        return wiring

    @property
    def stable(self) -> StableModel:
        model = self.wiring.raw_model
        assert isinstance(model, StableModel)
        return model

    @property
    def group(self) -> model_group.ModelGroup:
        group = self.stable.group
        assert group is not None
        return group

    def think(self) -> dict[str, Any]:
        return self.wiring.model("{}", "thought")

    def budget(self) -> list[tuple[Any, ...]]:
        with self.wiring.connect() as db:
            return db.execute(
                "SELECT call_identity,state,error_type,route_id,route_sha256 FROM budget "
                "ORDER BY id"
            ).fetchall()

    def models_called(self) -> list[str]:
        return [call["model"] for call in self.provider.calls]


class NoFallbackBehaviorTests(GroupFixture):
    fallbacks = ()

    def test_config_hashes_and_bytes_are_unchanged(self) -> None:
        snapshot = product_config.read_config(self.config_path, test_port=PORT)
        self.assertEqual(snapshot.fallbacks, ())
        self.assertEqual(snapshot.sha256, product_config.sha256_config(route("primary-model")))
        self.assertEqual(snapshot.document_sha256, snapshot.sha256)
        self.assertEqual(product_config.check(self.config_path, test_port=PORT).keys(),
                         {"ok", "path", "sha256"})
        target = self.config_dir / "written.json"
        written = product_config.write_config(target, route("primary-model"), test_port=PORT)
        self.assertEqual(
            target.read_bytes(),
            json.dumps(route("primary-model"), sort_keys=True, separators=(",", ":")).encode(),
        )
        self.assertEqual(written.sha256, snapshot.sha256)

    def test_no_group_and_launch_arguments_identical_to_single_route(self) -> None:
        self.assertIsNone(self.stable.group)
        self.provider.queue("primary-model", rejected(402, "allowance"))
        with self.assertRaisesRegex(RuntimeError, "allowance"):
            self.think()
        self.assertEqual(self.models_called(), ["primary-model"])
        call = self.provider.calls[0]
        self.assertIsNone(call["route_id"])
        self.assertIsNone(call["expected_sha256"])
        self.assertEqual(self.budget()[0][1:4], ("failed", "allowance", None))
        self.assertNotIn("model_route", self.wiring.cognition_health())
        self.assertFalse((self.root / product_config.ROUTE_GROUP_PIN).exists())


class ConfigValidationTests(GroupFixture):
    def test_fallbacks_reuse_primary_route_validation(self) -> None:
        good = {**route("x"), "key_file": str(self.key_file(0))}
        bad_cases: dict[str, object] = {
            "empty list": [],
            "too many": [{**route(f"m{i}"), "key_file": str(self.key_file(0))} for i in range(5)],
            "not a list": good,
            "missing key_file": [route("x")],
            "extra field": [{**good, "api_key": "FAKE-INLINE"}],
            "relative key_file": [{**good, "key_file": "backup.key"}],
            "bad provider": [{**good, "provider": "hermes"}],
            "https policy": [{**good, "base_url": "http://example.test/v1"}],
            "duplicate of primary": [{**route("primary-model"), "key_file": str(self.key_file(0))}],
            "duplicate fallbacks": [good, good],
        }
        for name, fallbacks in bad_cases.items():
            with self.subTest(name), self.assertRaises(product_config.ConfigError):
                product_config.validate_document(
                    {**route("primary-model"), "fallbacks": fallbacks}, test_port=PORT
                )

    def test_document_hash_covers_fallbacks_and_write_never_drops_them(self) -> None:
        snapshot = product_config.read_config(self.config_path, test_port=PORT)
        self.assertEqual(len(snapshot.fallbacks), 1)
        self.assertEqual(dict(snapshot.values), route("primary-model"))
        self.assertNotEqual(snapshot.document_sha256, snapshot.sha256)
        # A six-field write with the primary hash must not silently drop fallbacks.
        with self.assertRaises(product_config.ConfigConflictError):
            product_config.write_config(
                self.config_path,
                route("primary-model"),
                expected_sha256=snapshot.sha256,
                test_port=PORT,
            )
        rewritten = product_config.write_config(
            self.config_path,
            product_config.document_values(snapshot),
            expected_sha256=snapshot.document_sha256,
            test_port=PORT,
        )
        self.assertEqual(rewritten.document_sha256, snapshot.document_sha256)

    def test_unreadable_backup_key_marks_route_unavailable_without_details(self) -> None:
        self.key_file(0).chmod(0o644)
        wiring = self.make()
        group = cast_group(wiring)
        self.assertEqual([r.route_id for r in group.usable()], ["primary"])
        status = group.status(self.now)
        self.assertEqual(status["routes"][1]["credential"], "unavailable")  # type: ignore[index]


def cast_group(wiring: Wiring) -> model_group.ModelGroup:
    model = wiring.raw_model
    assert isinstance(model, StableModel) and model.group is not None
    return model.group


class FailoverTests(GroupFixture):
    def test_fresh_root_pins_group_and_persistent_rejections_fail_over(self) -> None:
        self.assertTrue(self.group.approved)
        self.assertEqual(
            product_config.read_route_group_pin(self.root), self.group.group_sha256
        )
        record = product_config.read_route_group(self.root)
        assert record is not None
        self.assertEqual(
            record.engine_pins,
            tuple(model_group.engine_pin_sha256(item.values) for item in self.group.routes),
        )
        for status, code in ((402, "allowance"), (401, "key"), (404, "model")):
            with self.subTest(code=code):
                self.provider.calls.clear()
                self.group.status(self.now)  # route tables are created lazily
                with self.wiring.connect() as db:
                    db.execute("DELETE FROM model_route_state")
                    db.execute("DELETE FROM model_route_active")
                    db.execute("DELETE FROM model_failure_backoff")
                self.now += 600
                self.provider.queue("primary-model", rejected(status, code))
                result = self.think()
                self.assertEqual(result["text"], "from backup-model")
                self.assertEqual(self.models_called(), ["primary-model", "backup-model"])
                first, second = self.provider.calls
                # Two different identities, two different credentials, each
                # carrying its own route binding hash.
                self.assertNotEqual(first["attempt_id"], second["attempt_id"])
                self.assertEqual((first["key"], second["key"]), (PRIMARY_KEY, BACKUP_KEY))
                self.assertEqual((first["route_id"], second["route_id"]),
                                 ("primary", "fallback-1"))
                rows = self.budget()[-2:]
                self.assertEqual(rows[0][1:4], ("failed", code, "primary"))
                self.assertEqual(rows[1][1:4], ("completed", None, "fallback-1"))
                self.assertEqual([r[0] for r in rows],
                                 [first["attempt_id"], second["attempt_id"]])
                # Failing over is not a global pause.
                self.assertEqual(self.wiring.budget_status()["failure_wait_seconds"], 0)
                status_now = self.group.status(self.now)
                self.assertEqual(status_now["active_route"], "fallback-1")

    def test_uncertain_and_local_failures_never_fail_over(self) -> None:
        cases: dict[str, Outcome] = {
            "launcher unknown": chat_launcher.LauncherError("synthetic ambiguous dispatch"),
            "provider unknown": rejected(400, "unknown"),
            "provider timeout": rejected(408, "timeout"),
            "provider network": rejected(0, "network"),
            "local invalid": chat_launcher.NotDispatched("synthetic local failure"),
            "too long": rejected(413, "too_long"),
            # 5xx other than 503/529 may already have generated upstream.
            "server error 500": rejected(500, "server_error"),
            "gateway timeout 504": rejected(504, "server_error"),
            "cloudflare 522": rejected(522, "server_error"),
            "degraded reply": {"ok": True, "generation_degraded": True,
                               "model_request_state": "response_received"},
        }
        for name, outcome in cases.items():
            with self.subTest(name):
                self.provider.calls.clear()
                self.provider.script.clear()
                with self.wiring.connect() as db:
                    db.execute("DELETE FROM model_failure_backoff")
                self.now += 3600
                self.provider.queue("primary-model", outcome)
                with self.assertRaises(RuntimeError):
                    self.think()
                self.assertEqual(self.models_called(), ["primary-model"])
                with self.wiring.connect() as db:
                    self.assertIsNone(db.execute(
                        "SELECT 1 FROM model_route_state").fetchone())
                self.assertEqual(self.group.active().route_id, "primary")
        with self.wiring.connect() as db:
            states = [row[0] for row in db.execute("SELECT state FROM budget ORDER BY id")]
        # The ambiguous launcher failure stays unknown (never re-sent anywhere).
        self.assertEqual(states[0], "dispatched_unknown")
        self.assertEqual(len(states), len(cases))

    def test_sticky_then_half_open_recovery_and_probe_failure(self) -> None:
        self.provider.queue("primary-model", rejected(402, "allowance"))
        self.think()
        self.assertEqual(self.group.status(self.now)["switches"], 1)
        # Inside the primary's 30s backoff: straight to the sticky backup.
        self.now += 20
        self.provider.calls.clear()
        self.think()
        self.assertEqual(self.models_called(), ["backup-model"])
        # Backoff elapsed: half-open probe; a failed probe still serves the
        # call from the backup and escalates the primary's own backoff.
        self.now += 15
        self.provider.calls.clear()
        self.provider.queue("primary-model", rejected(402, "allowance"))
        self.think()
        self.assertEqual(self.models_called(), ["primary-model", "backup-model"])
        primary = self.group.status(self.now)["routes"][0]  # type: ignore[index]
        self.assertEqual(primary["failures"], 2)
        self.assertEqual(primary["retry_in_seconds"], 60.0)
        # Probe succeeds after the 60s step: switch back (sticky to primary).
        self.now += 61
        self.provider.calls.clear()
        self.provider.script.clear()
        self.assertEqual(self.think()["text"], "from primary-model")
        self.assertEqual(self.models_called(), ["primary-model"])
        status = self.group.status(self.now)
        self.assertEqual((status["active_route"], status["switches"]), ("primary", 2))
        self.now += 20
        self.provider.calls.clear()
        self.think()
        self.assertEqual(self.models_called(), ["primary-model"])
        with self.wiring.connect() as db:
            events = [
                row[0]
                for row in db.execute(
                    "SELECT event FROM log WHERE event LIKE 'model_route_%' ORDER BY seq"
                )
            ]
        self.assertEqual(events.count("model_route_switched"), 2)
        self.assertIn("model_route_failover", events)

    def test_all_routes_rejected_backs_off_by_code_without_spinning(self) -> None:
        self.provider.queue("primary-model", rejected(402, "allowance"))
        self.provider.queue("backup-model", rejected(402, "allowance"))
        with self.assertRaisesRegex(RuntimeError, "allowance"):
            self.think()
        self.assertEqual(self.models_called(), ["primary-model", "backup-model"])
        wait = self.wiring.budget_status()["failure_wait_seconds"]
        self.assertGreaterEqual(wait, 30.0)
        # Early wake-up: no reservation, no dispatch.
        rows = len(self.budget())
        self.now += 10
        with self.assertRaisesRegex(RuntimeError, "ModelBudgetDeferred"):
            self.think()
        self.assertEqual(len(self.budget()), rows)
        self.assertEqual(len(self.provider.calls), 2)
        # Escalation is per route and per code: second round doubles.
        self.now += 21
        self.provider.queue("primary-model", rejected(402, "allowance"))
        self.provider.queue("backup-model", rejected(402, "allowance"))
        with self.assertRaisesRegex(RuntimeError, "allowance"):
            self.think()
        routes = self.group.status(self.now)["routes"]  # type: ignore[assignment]
        self.assertEqual([r["failures"] for r in routes], [2, 2])  # type: ignore[index]
        self.assertGreaterEqual(self.wiring.budget_status()["failure_wait_seconds"], 60.0)

    def test_route_state_survives_restart(self) -> None:
        self.provider.queue("primary-model", rejected(402, "allowance"))
        self.think()
        self.wiring = self.make()
        self.assertEqual(self.group.active().route_id, "fallback-1")
        self.assertEqual(self.group.status(self.now)["switches"], 1)
        self.now += 10
        self.provider.calls.clear()
        self.think()
        self.assertEqual(self.models_called(), ["backup-model"])

    def test_wraps_around_one_round_from_active_route(self) -> None:
        self.fallbacks = ("backup-model", "second-model")
        self.write_config(self.document())
        (self.root / product_config.ROUTE_GROUP_PIN).unlink()
        self.wiring = self.make()
        self.provider.queue("primary-model", rejected(402, "allowance"))
        self.provider.queue("backup-model", rejected(429, "rate_limited"))
        self.assertEqual(self.think()["text"], "from second-model")
        self.assertEqual(self.models_called(), ["primary-model", "backup-model", "second-model"])
        self.assertEqual(self.group.active().route_id, "fallback-2")
        self.assertEqual(self.provider.calls[2]["key"], SECOND_KEY)

    def test_health_status_is_visible_and_secret_free(self) -> None:
        self.provider.queue("primary-model", rejected(402, "allowance"))
        self.think()
        health = self.wiring.cognition_health()
        route_status = health["model_route"]
        self.assertEqual(route_status["active_route"], "fallback-1")
        self.assertEqual(route_status["switches"], 1)
        text = json.dumps(health)
        for secret in (PRIMARY_KEY, BACKUP_KEY, str(self.key_file(0))):
            self.assertNotIn(secret, text)
        for route_item in self.group.routes:
            self.assertNotIn(route_item.key or "-", repr(route_item))


class BindingAndPinTests(GroupFixture):
    def test_tampered_backup_route_is_refused_before_dispatch(self) -> None:
        backup = self.group.routes[1]
        tampered = dataclasses.replace(
            backup, values={**dict(backup.values), "model": "swapped-model"}
        )
        self.group.routes = (self.group.routes[0], tampered)
        self.provider.queue("primary-model", rejected(402, "allowance"))
        # The tampered backup is skipped before any reservation; the call ends
        # with the primary's own (confirmed) rejection.
        with self.assertRaisesRegex(RuntimeError, "allowance"):
            self.think()
        self.assertEqual(len(self.budget()), 1)
        self.assertEqual(self.models_called(), ["primary-model"])
        pin = self.root / "engine-home/config.yaml"
        self.assertEqual(pin.read_text(), chat_launcher.engine_pin_text(route("primary-model")))
        # Even with the pin already matching, the launcher's own binding check
        # refuses the tampered values before dispatch.
        pin.write_text(chat_launcher.engine_pin_text(dict(tampered.values)))
        with self.assertRaisesRegex(RuntimeError, "local_invalid"):
            self.stable("{}", route=tampered)
        self.assertEqual(self.models_called(), ["primary-model"])

    def test_real_launcher_refuses_mismatched_route_binding(self) -> None:
        backup = self.group.routes[1]
        with patch.object(chat_launcher.subprocess, "Popen") as child:
            with self.assertRaises(chat_launcher.NotDispatched):
                REAL_LAUNCH(
                    {**dict(backup.values), "model": "swapped-model"},
                    BACKUP_KEY,
                    "{}",
                    self.root,
                    None,
                    test_port=PORT,
                    expected_sha256=backup.config_sha256,
                    expected_binding_sha256=backup.binding_sha256,
                    route_id=backup.route_id,
                    persona_mode="inner",
                )
            child.assert_not_called()

    def test_changed_config_on_existing_root_is_not_approved(self) -> None:
        self.provider.queue("primary-model", rejected(402, "allowance"))
        self.think()  # pins engine + group on the fresh root
        evil = self.document()
        evil["fallbacks"] = [{**route("other-model"), "key_file": str(self.key_file(0))}]
        self.write_config(evil)
        self.wiring = self.make()
        self.assertFalse(self.group.approved)
        self.provider.calls.clear()
        self.provider.queue("primary-model", rejected(402, "allowance"))
        self.now += 3600
        with self.assertRaises(RuntimeError):
            self.think()
        self.assertNotIn("other-model", self.models_called())
        self.assertFalse(self.wiring.cognition_health()["model_route"]["fallbacks_approved"])

    def test_existing_root_without_group_pin_needs_explicit_approval(self) -> None:
        (self.root / product_config.ROUTE_GROUP_PIN).unlink()
        pin = self.root / "engine-home/config.yaml"
        pin.write_text(chat_launcher.engine_pin_text(route("primary-model")))
        pin.chmod(0o600)
        self.wiring = self.make()
        self.assertFalse(self.group.approved)
        self.assertFalse((self.root / product_config.ROUTE_GROUP_PIN).exists())
        import switch_model

        report = switch_model.migrate(
            self.config_path, config_path=self.config_path, data_roots=[self.root],
            apply=True, test_port=PORT,
        )
        self.assertEqual(report["status"], "applied")
        self.wiring = self.make()
        self.assertTrue(self.group.approved)
        self.assertEqual(len(product_config.read_config(self.config_path, test_port=PORT)
                             .fallbacks), 1)

    def test_engine_pin_follows_route_and_returns_on_recovery(self) -> None:
        pin = self.root / "engine-home/config.yaml"
        self.think()
        self.assertEqual(pin.read_text(), chat_launcher.engine_pin_text(route("primary-model")))
        self.now += 60
        self.provider.queue("primary-model", rejected(402, "allowance"))
        self.think()
        self.assertEqual(pin.read_text(), chat_launcher.engine_pin_text(route("backup-model")))
        # A primary-only caller sharing the root (e.g. voice) is refused before
        # dispatch rather than talking to the timeline under another pin.
        with self.assertRaises(chat_launcher.NotDispatched):
            self.provider(dict(route("primary-model")), PRIMARY_KEY, "{}", self.root, None,
                          test_port=PORT)
        # switch_model accepts a root left on a backup route of the current config.
        import switch_model

        dry = switch_model.migrate(self.config_path, config_path=self.config_path,
                                   data_roots=[self.root], test_port=PORT)
        self.assertEqual(dry["status"], "dry_run")
        self.now += 31
        self.provider.script.clear()
        self.think()
        self.assertEqual(pin.read_text(), chat_launcher.engine_pin_text(route("primary-model")))
        self.assertEqual(oct(pin.stat().st_mode & 0o777), "0o600")

    def test_foreign_engine_pin_is_never_rewritten(self) -> None:
        pin = self.root / "engine-home/config.yaml"
        foreign = chat_launcher.engine_pin_text(route("someone-else"))
        pin.write_text(foreign)
        pin.chmod(0o600)
        self.wiring = self.make()
        self.assertTrue(self.group.approved)
        with self.assertRaisesRegex(RuntimeError, "local_invalid"):
            self.think()
        self.assertEqual(self.provider.calls, [])
        self.assertEqual(pin.read_text(), foreign)

    def test_route_switch_waits_for_in_flight_launch_lock(self) -> None:
        pin = self.root / "engine-home/config.yaml"
        self.think()
        lock = os.open(self.root / "launcher-session.lock", os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_SH)  # another process mid-launch
        with patch.object(model_group, "PIN_LOCK_WAIT_SECONDS", 0.1):
            with self.assertRaises(model_group.RouteUnavailable):
                self.group.prepare(self.group.routes[1])
        self.assertEqual(pin.read_text(), chat_launcher.engine_pin_text(route("primary-model")))
        fcntl.flock(lock, fcntl.LOCK_UN)
        self.assertTrue(self.group.prepare(self.group.routes[1]))


class TransientAndExecutedTests(GroupFixture):
    """Only persistent failures move the pin; possibly executed ones never do."""

    def pin(self) -> Path:
        return self.root / "engine-home/config.yaml"

    def test_transient_rejections_back_off_and_move_pin_only_after_three(self) -> None:
        self.think()
        primary_text = chat_launcher.engine_pin_text(route("primary-model"))
        self.provider.calls.clear()
        for status, code in ((429, "rate_limited"), (503, "busy")):
            self.provider.queue("primary-model", rejected(status, code))
            with self.assertRaisesRegex(RuntimeError, code):
                self.think()
            self.assertEqual(self.models_called()[-1], "primary-model")
            self.assertEqual(self.pin().read_text(), primary_text)
            self.assertEqual(self.group.active().route_id, "primary")
            # Inside the sticky route's backoff: defer, never go elsewhere.
            self.now += 1
            calls = len(self.provider.calls)
            with self.assertRaisesRegex(RuntimeError, "ModelBudgetDeferred"):
                self.think()
            self.assertEqual(len(self.provider.calls), calls)
            self.now += 900
        self.assertNotIn("backup-model", self.models_called())
        # Third consecutive transient rejection: the primary may now be left.
        self.provider.queue("primary-model", rejected(429, "rate_limited"))
        self.assertEqual(self.think()["text"], "from backup-model")
        self.assertEqual(self.pin().read_text(),
                         chat_launcher.engine_pin_text(route("backup-model")))

    def test_success_resets_the_transient_streak(self) -> None:
        for _ in range(2):
            self.provider.queue("primary-model", rejected(429, "rate_limited"))
            with self.assertRaises(RuntimeError):
                self.think()
            self.now += 900
        self.think()  # primary recovers: streak cleared
        self.now += 60
        self.provider.queue("primary-model", rejected(429, "rate_limited"))
        with self.assertRaisesRegex(RuntimeError, "rate_limited"):
            self.think()
        self.assertNotIn("backup-model", self.models_called())

    def test_504_and_other_possibly_executed_5xx_never_fail_over(self) -> None:
        self.think()
        primary_text = chat_launcher.engine_pin_text(route("primary-model"))
        for status in (504, 500, 502, 520, 524):
            with self.subTest(status=status):
                self.provider.calls.clear()
                with self.wiring.connect() as db:
                    db.execute("DELETE FROM model_failure_backoff")
                self.now += 3600
                # No stable code on the wire: StableModel classifies the status.
                outcome = rejected(status, "x")
                del outcome["provider_error_code"]
                self.provider.queue("primary-model", outcome)
                with self.assertRaisesRegex(RuntimeError, "server_error"):
                    self.think()
                self.assertEqual(self.models_called(), ["primary-model"])
                self.assertEqual(self.pin().read_text(), primary_text)
                self.assertEqual(self.budget()[-1][1:3], ("failed", "server_error"))
                # Paced like an ambiguous outcome, never a route failure.
                self.assertGreaterEqual(self.wiring.budget_status()["failure_wait_seconds"], 30)
                with self.wiring.connect() as db:
                    self.assertIsNone(db.execute("SELECT 1 FROM model_route_state").fetchone())

    def test_rejection_after_executed_empty_body_replay_is_never_sent_elsewhere(self) -> None:
        # chat_entry already replayed an executed inner request in this launch;
        # a second route would be the THIRD execution of the same prompt.
        self.provider.queue(
            "primary-model", {**rejected(402, "allowance"), "model_attempt_count": 2}
        )
        with self.assertRaisesRegex(RuntimeError, "allowance"):
            self.think()
        self.assertEqual(self.models_called(), ["primary-model"])
        self.assertEqual(len(self.budget()), 1)
        # The route itself is still backed off by the confirmed rejection.
        primary = self.group.status(self.now)["routes"][0]  # type: ignore[index]
        self.assertEqual(primary["last_code"], "allowance")


class BudgetAccountingTests(GroupFixture):
    def test_failover_with_last_token_takes_no_extra_token_or_daily_call(self) -> None:
        with self.wiring.connect() as db:
            db.execute("INSERT OR REPLACE INTO call_bucket VALUES(1,?,?)", (1.0, self.now))
        self.provider.queue("primary-model", rejected(402, "allowance"))
        self.assertEqual(self.think()["text"], "from backup-model")
        status = self.wiring.budget_status()
        self.assertGreaterEqual(status["tokens"], 0.0)
        self.assertLess(status["tokens"], 1.0)
        self.assertEqual(status["used"], 1)
        self.assertEqual(self.wiring.used(), 1)
        self.assertEqual(self.wiring.used("thought"), 1)
        with self.wiring.connect() as db:
            rows = db.execute(
                "SELECT call_identity,logical_call_identity FROM budget ORDER BY id"
            ).fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][0], rows[0][1])
        self.assertEqual(rows[1][1], rows[0][0])
        self.assertNotEqual(rows[1][0], rows[0][0])

    def test_unknown_failover_attempt_reconciles_from_logical_mind_response(self) -> None:
        self.provider.queue("primary-model", rejected(402, "allowance"))
        self.provider.queue("backup-model", chat_launcher.LauncherError("synthetic ambiguous"))
        with self.assertRaises(RuntimeError):
            self.wiring.model('{"_daemon_call_identity": "logical-call-1"}', "thought")
        with self.wiring.connect() as db:
            state, logical = db.execute(
                "SELECT state,logical_call_identity FROM budget ORDER BY id DESC LIMIT 1"
            ).fetchone()
        self.assertEqual((state, logical), ("dispatched_unknown", "logical-call-1"))
        call = self.wiring.mind.store.append(
            "model_call", {"context": {"_daemon_call_identity": "logical-call-1"}}, source="test"
        )
        self.wiring.mind.store.append(
            "model_response", {"call_id": call["id"], "text": "local"}, source="test"
        )
        self.wiring.reconcile_model_calls()
        with self.wiring.connect() as db:
            state, reason = db.execute(
                "SELECT state,reconciliation FROM budget ORDER BY id DESC LIMIT 1"
            ).fetchone()
        self.assertEqual((state, reason), ("completed", "mind_response"))


class PinFollowingTests(GroupFixture):
    def pin(self) -> Path:
        return self.root / "engine-home/config.yaml"

    def hold_shared_lock(self) -> int:
        lock = os.open(self.root / "launcher-session.lock", os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_SH)  # another process mid-launch
        return lock

    def to_backup(self) -> None:
        self.provider.queue("primary-model", rejected(402, "allowance"))
        self.assertEqual(self.think()["text"], "from backup-model")
        self.provider.calls.clear()

    def test_busy_root_follows_current_pin_without_global_backoff(self) -> None:
        self.to_backup()
        self.now += 31  # primary probe is due, but voice holds the root
        lock = self.hold_shared_lock()
        with patch.object(model_group, "PIN_LOCK_WAIT_SECONDS", 0.05):
            self.assertEqual(self.think()["text"], "from backup-model")
        self.assertEqual(self.models_called(), ["backup-model"])
        self.assertEqual(self.pin().read_text(),
                         chat_launcher.engine_pin_text(route("backup-model")))
        self.assertEqual(self.wiring.budget_status()["failure_wait_seconds"], 0)
        fcntl.flock(lock, fcntl.LOCK_UN)
        self.now += 1
        self.provider.calls.clear()
        self.assertEqual(self.think()["text"], "from primary-model")

    def test_failed_probe_returns_pin_to_the_sticky_route(self) -> None:
        self.to_backup()  # primary backs off 30 s (allowance)
        self.now += 1
        self.provider.queue("backup-model", rejected(429, "rate_limited"))
        with self.assertRaisesRegex(RuntimeError, "rate_limited"):
            self.think()  # sticky backup paused 30 s, pin not moved
        self.assertEqual(self.group.active().route_id, "fallback-1")
        with self.wiring.connect() as db:
            db.execute("DELETE FROM model_failure_backoff")
        self.now += 29.5  # primary probe due, backup still paused
        self.provider.calls.clear()
        self.provider.queue("primary-model", rejected(402, "allowance"))
        with self.assertRaisesRegex(RuntimeError, "allowance"):
            self.think()
        self.assertEqual(self.models_called(), ["primary-model"])
        self.assertEqual(self.pin().read_text(),
                         chat_launcher.engine_pin_text(route("backup-model")))

    def backup_text(self) -> str:
        return chat_launcher.engine_pin_text(route("backup-model"))

    def primary_text(self) -> str:
        return chat_launcher.engine_pin_text(route("primary-model"))

    def test_uncertain_probe_outcomes_return_pin_to_the_sticky_route(self) -> None:
        self.to_backup()  # primary backs off 30 s (allowance), backup sticky
        degraded = rejected(504, "x")
        del degraded["provider_error_code"]
        cases: list[tuple[str, Outcome]] = [
            ("server_error", degraded),
            (
                "RejectedModelResponse",
                {"ok": True, "generation_degraded": True,
                 "model_request_state": "response_received"},
            ),
            ("ModelOutcomeUnknown", chat_launcher.LauncherError("synthetic ambiguous")),
        ]
        for expected, outcome in cases:
            with self.subTest(outcome=expected):
                with self.wiring.connect() as db:
                    db.execute("DELETE FROM model_failure_backoff")
                self.now += 3600  # primary half-open probe due
                self.provider.calls.clear()
                self.provider.queue("primary-model", outcome)
                with self.assertRaisesRegex(RuntimeError, expected):
                    self.think()
                # Probed (pin moved to the primary), never re-sent elsewhere ...
                self.assertEqual(self.models_called(), ["primary-model"])
                # ... and voice/web are back on the sticky backup at once.
                self.assertEqual(self.pin().read_text(), self.backup_text())
                self.assertEqual(self.group.active().route_id, "fallback-1")
                self.assertFalse(self.group.pin_restore_pending)

    def test_busy_restore_is_marked_pending_and_finished_by_the_tick(self) -> None:
        self.to_backup()
        self.now += 31  # primary probe due
        locks: list[int] = []

        def voice_starts_meanwhile() -> dict[str, Any]:
            # Voice begins a launch (shared lock) while the probe is in flight.
            locks.append(self.hold_shared_lock())
            return rejected(402, "allowance")

        original = self.provider.__call__

        def provider(*args: Any, **kwargs: Any) -> dict[str, Any]:
            if args[0]["model"] == "primary-model" and not locks:
                original(*args, **kwargs)
                return {**voice_starts_meanwhile(), "attempt_id": kwargs.get("attempt_id")}
            return original(*args, **kwargs)

        with (
            patch.object(daemon_wiring.launcher, "launch", side_effect=provider),
            patch.object(model_group, "PIN_LOCK_WAIT_SECONDS", 0.05),
        ):
            with self.assertRaisesRegex(RuntimeError, "allowance"):
                self.think()
        # The probe left the pin on the primary that just answered 402 and the
        # restore could not take the root: marked pending, nothing re-sent.
        self.assertEqual(self.models_called(), ["primary-model"])
        self.assertEqual(self.pin().read_text(), self.primary_text())
        self.assertTrue(self.group.pin_restore_pending)
        # Tick while voice still holds the root: one non-blocking try, no wait.
        self.wiring.background()
        self.assertEqual(self.pin().read_text(), self.primary_text())
        fcntl.flock(locks[0], fcntl.LOCK_UN)
        calls = len(self.provider.calls)
        self.wiring.background()  # next tick: root free -> back on the sticky route
        self.assertEqual(self.pin().read_text(), self.backup_text())
        self.assertFalse(self.group.pin_restore_pending)
        self.assertEqual(len(self.provider.calls), calls)  # no model call
        with self.wiring.connect() as db:
            events = [row[0] for row in db.execute(
                "SELECT event FROM log WHERE event LIKE 'model_route_pin_%' ORDER BY seq")]
        self.assertEqual(
            events, ["model_route_pin_restore_pending", "model_route_pin_repaired"]
        )

    def test_tick_moves_pin_off_a_backing_off_route_after_restart(self) -> None:
        self.to_backup()  # primary: allowance backoff; backup sticky
        # Crash between a probe and its restore: pin left on the primary.
        self.pin().write_text(self.primary_text())
        self.wiring = self.make()
        self.assertFalse(self.group.pin_restore_pending)
        self.wiring.repair_route_pin()
        self.assertEqual(self.pin().read_text(), self.backup_text())
        # Primary out of its backoff and nothing pending: the tick leaves the
        # pin alone (the next model call decides by probing).
        self.pin().write_text(self.primary_text())
        self.now += 31
        self.wiring.repair_route_pin()
        self.assertEqual(self.pin().read_text(), self.primary_text())
        self.assertEqual(self.provider.calls, [])

    def test_pin_move_between_resolve_and_launch_retries_once_on_web_chat(self) -> None:
        import hashlib
        import threading
        import uuid

        import web_server as web

        self.think()  # pins the primary
        server = web.DevServer(
            0, route("primary-model"), PRIMARY_KEY, self.root, PORT, config_file=self.config_path
        )
        self.addCleanup(server.server_close)
        backup = self.group.routes[1]
        launched: list[dict[str, Any]] = []
        held: list[bool] = []

        def resolve(*args: Any, **kwargs: Any) -> model_group.CurrentRoute:
            # current_route() must not run under the request condition.
            probe: list[bool] = []

            def try_lock() -> None:
                got = server.condition.acquire(timeout=0.5)
                probe.append(got)
                if got:
                    server.condition.release()

            thread = threading.Thread(target=try_lock)
            thread.start()
            thread.join()
            held.append(not probe[0])
            return REAL_RESOLVE(*args, **kwargs)

        def launch(config: dict[str, Any], key: str, prompt: str, root: Path,
                   session: str, **kwargs: Any) -> dict[str, Any]:
            attempt = kwargs["attempt_id"]
            launched.append({"model": config["model"], "key": key, **kwargs})
            record: dict[str, Any] = {
                "attempt_id": attempt,
                "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
                "session_sha256": hashlib.sha256(session.encode()).hexdigest(),
                "source_channel": "web",
                **server.binding_summary,
            }
            if "route_id" in kwargs:
                record["config_sha256"] = kwargs["expected_sha256"]
                record["binding_sha256"] = kwargs["expected_binding_sha256"]
            target = web.launcher.attempt_path(root, attempt)
            target.parent.mkdir(mode=0o700, exist_ok=True)
            if len(launched) == 1:
                # The daemon switched the shared pin while this request waited.
                self.pin().write_text(self.backup_text())
                web.launcher.atomic_json(target, {**record, "state": "local_invalid"})
                raise web.launcher.NotDispatched("pin moved")
            result = {"text": "from " + config["model"], "session_id": session,
                      "attempt_id": attempt}
            web.launcher.atomic_json(target, {**record, "state": "completed", "result": result})
            return result

        identity = str(uuid.uuid4())
        with (
            patch.object(web._model_group, "resolve_current_route", side_effect=resolve),
            patch.object(web.launcher, "launch", side_effect=launch),
        ):
            status, body = server.chat_request({"attempt_id": identity, "prompt": "hello"})
            self.assertEqual(held, [False, False])
            self.assertEqual((status, body["text"]), (200, "from backup-model"))
            self.assertEqual(body["attempt_id"], identity)
            first, second = launched
            self.assertEqual((first["model"], first["attempt_id"]), ("primary-model", identity))
            self.assertEqual((second["model"], second["key"]), ("backup-model", BACKUP_KEY))
            self.assertEqual(second["expected_sha256"], backup.config_sha256)
            self.assertNotEqual(second["attempt_id"], identity)
            # Polling and replaying the client's own id follow the retry.
            view = server.view(identity)
            self.assertEqual((view["state"], view["result"]["attempt_id"]),
                             ("completed", identity))
            self.assertEqual(
                server.chat_request({"attempt_id": identity, "prompt": "hello"})[0], 200
            )
            self.assertEqual(len(launched), 2)
            # A refusal with the route unchanged is never retried.
            launched.clear()
            self.pin().write_text(self.primary_text())
            other = str(uuid.uuid4())

            def refuse(*args: Any, **kwargs: Any) -> dict[str, Any]:
                launched.append(kwargs)
                raise web.launcher.NotDispatched("busy")

            with patch.object(web.launcher, "launch", side_effect=refuse):
                status, body = server.chat_request({"attempt_id": other, "prompt": "hi"})
            self.assertEqual(len(launched), 1)
            self.assertEqual(status, 202)

    def test_refused_admission_never_moves_the_pin(self) -> None:
        self.to_backup()
        self.now += 31
        with self.wiring.connect() as db:
            db.execute("INSERT OR REPLACE INTO model_failure_backoff VALUES(1,1,?)",
                       (self.now + 100,))
        with self.assertRaisesRegex(RuntimeError, "ModelBudgetDeferred"):
            self.think()
        self.assertEqual(self.provider.calls, [])
        self.assertEqual(self.pin().read_text(),
                         chat_launcher.engine_pin_text(route("backup-model")))

    def test_busy_root_after_rejection_defers_instead_of_local_invalid(self) -> None:
        self.think()
        self.provider.calls.clear()
        self.hold_shared_lock()
        self.provider.queue("primary-model", rejected(402, "allowance"))
        with patch.object(model_group, "PIN_LOCK_WAIT_SECONDS", 0.05):
            with self.assertRaisesRegex(RuntimeError, "allowance"):
                self.think()
        self.assertEqual(self.models_called(), ["primary-model"])
        self.assertEqual(self.wiring.budget_status()["failure_wait_seconds"], 0)
        with self.wiring.connect() as db:
            self.assertIsNone(
                db.execute("SELECT 1 FROM budget WHERE error_type='local_invalid'").fetchone()
            )

    def test_resolver_follows_approved_backup_pin_and_never_writes(self) -> None:
        primary = model_group.resolve_current_route(
            self.config_path, self.root, primary_config=route("primary-model"),
            primary_key=PRIMARY_KEY, test_port=PORT,
        )
        self.assertTrue(primary.is_primary)
        self.assertEqual(primary.launch_kwargs(), {})
        self.to_backup()
        before = self.pin().stat().st_mtime_ns
        current = model_group.resolve_current_route(
            self.config_path, self.root, primary_config=route("primary-model"),
            primary_key=PRIMARY_KEY, test_port=PORT,
        )
        backup = self.group.routes[1]
        self.assertEqual((current.route_id, current.key), ("fallback-1", BACKUP_KEY))
        self.assertEqual(current.launch_kwargs(), {
            "expected_sha256": backup.config_sha256,
            "expected_binding_sha256": backup.binding_sha256,
            "route_id": "fallback-1",
        })
        self.assertNotIn(BACKUP_KEY, repr(current))
        self.assertEqual(self.pin().stat().st_mtime_ns, before)
        # The resolved route passes the launcher's own pre-dispatch checks.
        self.provider(current.config(), current.key, "{}", self.root, None, test_port=PORT,
                      **current.launch_kwargs())

    def test_web_chat_and_tasks_follow_the_pin(self) -> None:
        import uuid

        import web_server as web

        self.to_backup()
        server = web.DevServer(
            0, route("primary-model"), PRIMARY_KEY, self.root, PORT, config_file=self.config_path
        )
        self.addCleanup(server.server_close)
        backup = self.group.routes[1]
        with patch.object(web.launcher, "launch", return_value={"ok": True}) as launch:
            with self.assertRaises(ValueError):
                server.generate_task("prompt", "semantic-task-1")
            identity = str(uuid.uuid4())
            server.chat_request({"attempt_id": identity, "prompt": "hello"})
        self.assertEqual(launch.call_count, 2)
        for call in launch.call_args_list:
            self.assertEqual(call.args[0]["model"], "backup-model")
            self.assertEqual(call.args[1], BACKUP_KEY)
            self.assertEqual(call.kwargs["route_id"], "fallback-1")
            self.assertEqual(call.kwargs["expected_sha256"], backup.config_sha256)
            self.assertEqual(call.kwargs["expected_binding_sha256"], backup.binding_sha256)
        record = json.loads((server.bindings / (identity + ".json")).read_text())
        self.assertEqual(record["route_binding"]["config_sha256"], backup.config_sha256)
        self.assertNotIn(BACKUP_KEY, json.dumps(record))
        # Back on the primary: the startup route and binding, exactly as before.
        self.now += 31
        self.think()
        config, key, kwargs = server.current_route()
        self.assertEqual((config["model"], key), ("primary-model", PRIMARY_KEY))
        self.assertEqual(kwargs, {
            "expected_sha256": server.route_binding.config_sha256,
            "expected_binding_sha256": server.route_binding.binding_sha256,
        })

    def test_socket_dialogue_follows_pin_with_bounded_lock_wait(self) -> None:
        self.to_backup()
        self.provider.queue("backup-model", {"ok": True, "text": "typed reply"})

        def offline(*args: Any, **kwargs: Any) -> dict[str, Any]:
            # socket_chat is production-only (no test port); add it offline.
            return self.provider(*args, **{"test_port": PORT, **kwargs})

        with patch.object(daemon_wiring.launcher, "launch", side_effect=offline) as launch:
            self.assertEqual(self.wiring.socket_chat("hello", "req:1"), "typed reply")
        call = self.provider.calls[-1]
        self.assertEqual((call["model"], call["key"], call["route_id"]),
                         ("backup-model", BACKUP_KEY, "fallback-1"))
        self.assertEqual(
            launch.call_args.kwargs["lock_wait_timeout"],
            daemon_wiring.SOCKET_CHAT_LOCK_WAIT_SECONDS,
        )
        # Nothing moved the pin: dialogue only follows it.
        self.assertEqual(self.group.current_pin_route(), self.group.routes[1])


class PinRecoveryTests(GroupFixture):
    def pin(self) -> Path:
        return self.root / "engine-home/config.yaml"

    def leave_on_backup(self) -> None:
        self.provider.queue("primary-model", rejected(402, "allowance"))
        self.assertEqual(self.think()["text"], "from backup-model")
        self.assertEqual(self.pin().read_text(),
                         chat_launcher.engine_pin_text(route("backup-model")))

    def test_root_left_on_backup_recovers_after_fallbacks_removed(self) -> None:
        self.leave_on_backup()
        self.fallbacks = ()
        self.write_config(self.document())
        # switch_model still recognises the approved backup pin.
        import switch_model

        dry = switch_model.migrate(self.config_path, config_path=self.config_path,
                                   data_roots=[self.root], test_port=PORT)
        self.assertEqual(dry["status"], "dry_run")
        self.wiring = self.make()
        self.assertIsNone(self.stable.group)
        self.provider.calls.clear()
        self.now += 31  # after the primary's own allowance backoff
        self.assertEqual(self.think()["text"], "from primary-model")
        self.assertEqual(self.pin().read_text(),
                         chat_launcher.engine_pin_text(route("primary-model")))
        self.assertEqual(oct(self.pin().stat().st_mode & 0o777), "0o600")

    def test_root_left_on_backup_recovers_after_group_changed(self) -> None:
        self.leave_on_backup()
        changed = self.document()
        changed["fallbacks"] = [{**route("other-model"), "key_file": str(self.key_file(0))}]
        self.write_config(changed)
        self.wiring = self.make()
        self.assertFalse(self.group.approved)
        self.provider.calls.clear()
        self.now += 31  # after the primary's own allowance backoff
        self.assertEqual(self.think()["text"], "from primary-model")
        self.assertNotIn("other-model", self.models_called())

    def test_unapproved_group_keeps_approved_pin_while_primary_backs_off(self) -> None:
        self.leave_on_backup()  # primary answered 402: 30 s allowance backoff
        backup_text = chat_launcher.engine_pin_text(route("backup-model"))
        # Hand-edited config (a second backup added, no migration), restart.
        self.fallbacks = ("backup-model", "second-model")
        self.write_config(self.document())
        self.wiring = self.make()
        self.assertFalse(self.group.approved)
        self.now += 5
        self.assertFalse(
            model_group.restore_primary_pin(self.root, route("primary-model"), now=self.now)
        )
        self.assertEqual(self.pin().read_text(), backup_text)
        # Voice/web keep following the approved backup pin meanwhile.
        current = model_group.resolve_current_route(
            self.config_path, self.root, primary_config=route("primary-model"),
            primary_key=PRIMARY_KEY, test_port=PORT,
        )
        self.assertEqual(current.route_id, "fallback-1")
        # The primary-only daemon call neither moves the pin nor reaches the
        # primary that just refused (a proven non-dispatch).
        self.provider.calls.clear()
        with self.assertRaisesRegex(RuntimeError, "local_invalid"):
            self.think()
        self.assertEqual(self.provider.calls, [])
        self.assertEqual(self.pin().read_text(), backup_text)
        # Backoff over: the primary is restored as before.
        self.now += 300
        self.assertEqual(self.think()["text"], "from primary-model")
        self.assertEqual(self.pin().read_text(),
                         chat_launcher.engine_pin_text(route("primary-model")))

    def test_switch_model_migrates_root_left_on_removed_backup(self) -> None:
        self.leave_on_backup()
        self.fallbacks = ()
        self.write_config(self.document())
        import switch_model

        candidate = self.config_dir / "candidate.json"
        candidate.write_text(json.dumps(route("new-model")))
        candidate.chmod(0o600)
        report = switch_model.migrate(candidate, config_path=self.config_path,
                                      data_roots=[self.root], apply=True, test_port=PORT)
        self.assertEqual(report["status"], "applied")
        self.assertEqual(self.pin().read_text(), chat_launcher.engine_pin_text(route("new-model")))
        self.assertFalse((self.root / product_config.ROUTE_GROUP_PIN).exists())

    def test_foreign_or_unapproved_pins_are_never_restored(self) -> None:
        foreign = chat_launcher.engine_pin_text(route("someone-else"))
        self.pin().write_text(foreign)
        self.pin().chmod(0o600)
        self.assertFalse(model_group.restore_primary_pin(self.root, route("primary-model")))
        self.assertEqual(self.pin().read_text(), foreign)
        # A changed primary is a model switch: switch_model's job, not ours.
        self.pin().write_text(chat_launcher.engine_pin_text(route("backup-model")))
        self.assertFalse(model_group.restore_primary_pin(self.root, route("changed-primary")))
        self.assertTrue(model_group.restore_primary_pin(self.root, route("primary-model")))


class LenientFallbackTests(GroupFixture):
    def test_one_broken_backup_route_does_not_take_runtime_reads_down(self) -> None:
        document = self.document()
        fallbacks = cast(list[object], document["fallbacks"])
        fallbacks.append({**route("broken-model"), "key_file": "relative.key"})
        self.write_config(document)
        # Strict: config check / writers still report the error.
        with self.assertRaises(product_config.ConfigError):
            product_config.read_config(self.config_path, test_port=PORT)
        self.assertFalse(product_config.check(self.config_path, test_port=PORT)["ok"])
        # Runtime (voice/web/daemon): primary only must validate.
        self.assertEqual(chat_launcher.read_config(self.config_path, PORT), route("primary-model"))
        snapshot = product_config.read_config(
            self.config_path, test_port=PORT, strict_fallbacks=False
        )
        self.assertEqual((len(snapshot.fallbacks), snapshot.fallbacks_dropped), (1, 1))
        # Never auto-approved on a fresh root while an entry is broken.
        (self.root / product_config.ROUTE_GROUP_PIN).unlink()
        self.wiring = self.make()
        self.assertFalse(self.group.approved)
        self.assertFalse((self.root / product_config.ROUTE_GROUP_PIN).exists())
        self.assertEqual(self.think()["text"], "from primary-model")


class SelfEvaluateTests(unittest.TestCase):
    def test_policy_table_is_safe(self) -> None:
        report = model_group.self_evaluate()
        self.assertTrue(report["ok"], report["checks"])
        self.assertFalse(model_group.FAILOVER_CODES & {"timeout", "network", "unknown",
                                                       "local_invalid", "too_long"})


if __name__ == "__main__":
    unittest.main()
