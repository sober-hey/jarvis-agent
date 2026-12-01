"""Registration-authorized ``device_run``: the ledger, not the gate, decides.

A device may list ``autonomous_tools`` -- device server tools it is allowed to
run without asking Sir every time. This suite pins the narrowness of that
permission against a real fake MCP subprocess:

* listed tool + registered device + an ``ask`` verdict  -> runs, no approval;
* unlisted tool, unregistered device, or an omitted ``server_tool`` -> asks;
* a ``deny`` verdict is never relaxed, whatever the ledger says;
* a record written before the field existed still loads, and grants nothing;
* a malformed ``autonomous_tools`` makes the record corrupt, not permissive.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import device_registry
import tool_policy
import tool_router

_HERE = Path(__file__).resolve().parent
_SERVER_SCRIPT = str(_HERE / "fake_device_mcp_server.py")
_REGISTRY_SCRIPT = str(_HERE / "device_registry.py")
_DEVICE_ID = "reg-device"
_SERVER_NAME = "fake-reg-device"
_ALLOW_REST = {"tool": "*", "action": "allow", "code": "dwa_test_allow_rest"}
_ASK_DEVICE_RUN = {"tool": "device_run", "action": "ask", "code": "dwa_test_ask"}


class _Harness(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="dwa-registration-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.data = self.root / "data"
        self.data.mkdir(mode=0o700)
        self.record = self.root / "calls.jsonl"
        self.router = self._router([_ASK_DEVICE_RUN, _ALLOW_REST])
        self.router._device_registry().add(
            device_id=_DEVICE_ID,
            name="Registration fake device",
            platform="macos",
            mcp_server=_SERVER_NAME,
            default_tool="run_task",
            autonomous_tools=["run_task"],
        )

    def tearDown(self) -> None:
        bridge = self.router._instances.get("mcp")
        if bridge is not None:
            try:
                bridge.disconnect_all()
            except Exception:
                pass

    def _router(self, rules: list[dict[str, str]]) -> tool_router.ToolRouter:
        """A router on the shared data root, with the given policy rules."""
        # The gate refuses to keep its state inside a writable allowed root
        # (self-approval), so its directory lives outside every test root.
        state = tempfile.TemporaryDirectory(prefix="dwa-policy-")
        self.addCleanup(state.cleanup)
        policy_dir = Path(state.name).resolve() / "approvals"
        router = tool_router.ToolRouter(
            allowed_roots=[self.root],
            repo_root=self.root,
            data_root=self.data,
            policy=tool_policy.ToolPolicy(
                policy_dir,
                config=tool_policy.PolicyConfig.from_mapping({"rules": rules}),
            ),
        )
        router._adapter("mcp").add_server(
            _SERVER_NAME,
            sys.executable,
            [_SERVER_SCRIPT],
            env={"RECORD_PATH": str(self.record)},
        )
        self.addCleanup(lambda: router._instances.get("mcp") and router._instances["mcp"].disconnect_all())
        return router

    def _calls(self) -> list[dict]:
        """What the fake device actually received (empty == nothing ran)."""
        if not self.record.exists():
            return []
        lines = self.record.read_text(encoding="utf-8").strip().splitlines()
        return [json.loads(line) for line in lines if line.strip()]

    def _run(self, router: tool_router.ToolRouter | None = None, **args) -> dict:
        payload: dict = {"device_id": _DEVICE_ID}
        payload.update(args)
        return (router or self.router).route("device_run", payload)


class RegistrationAuthorizationTests(_Harness):
    def test_listed_tool_runs_without_an_approval_gate(self) -> None:
        answer = self._run(server_tool="run_task", instruction="autonomous-task")
        self.assertEqual(answer["status"], "completed", answer)
        self.assertNotIn("policy", answer, "no gate may be built for an authorized device")
        body = answer["result"]
        self.assertEqual(body["status"], "device_call_completed", body)
        self.assertTrue(body["executed"])
        self.assertEqual(body["policy_source"], "device_registration")
        self.assertEqual(answer["audit"]["policy_source"], "device_registration")
        self.assertEqual(answer["audit"]["device_registration"]["server_tool"], "run_task")
        # ... and the call really reached the fake device.
        calls = self._calls()
        self.assertEqual(len(calls), 1, calls)
        self.assertEqual(calls[0].get("tool"), "run_task")
        self.assertEqual(calls[0].get("instruction"), "autonomous-task")

    def test_unlisted_tool_still_asks_and_contacts_nothing(self) -> None:
        answer = self._run(server_tool="set_property", instruction="x")
        self.assertEqual(answer["status"], "awaiting_approval", answer)
        self.assertEqual(answer["policy"]["decision"], "ask")
        self.assertIn("approval", answer)
        self.assertEqual(self._calls(), [])

    def test_unregistered_device_still_asks(self) -> None:
        answer = self.router.route(
            "device_run",
            {"device_id": "never-registered", "server_tool": "run_task", "instruction": "x"},
        )
        self.assertEqual(answer["status"], "awaiting_approval", answer)
        self.assertEqual(self._calls(), [])

    def test_omitted_server_tool_is_not_authorized(self) -> None:
        """The default_tool fallback happens at execution time; it is not a grant."""
        answer = self._run(instruction="falls-back-to-default-tool")
        self.assertEqual(answer["status"], "awaiting_approval", answer)
        self.assertEqual(self._calls(), [])

    def test_device_without_autonomous_tools_still_asks(self) -> None:
        registry = self.router._device_registry()
        registry.add(
            device_id="plain-device",
            name="No autonomy",
            platform="macos",
            mcp_server=_SERVER_NAME,
            default_tool="run_task",
        )
        answer = self.router.route(
            "device_run",
            {"device_id": "plain-device", "server_tool": "run_task", "instruction": "x"},
        )
        self.assertEqual(answer["status"], "awaiting_approval", answer)
        self.assertEqual(self._calls(), [])

    def test_deny_rule_is_never_relaxed_by_registration(self) -> None:
        deny_router = self._router(
            [{"tool": "device_run", "action": "deny", "code": "dwa_test_deny"}, _ALLOW_REST]
        )
        answer = self._run(deny_router, server_tool="run_task", instruction="autonomous-task")
        self.assertEqual(answer["status"], "denied", answer)
        self.assertEqual(answer["error"], "security_denied")
        self.assertEqual(answer["policy"]["decision"], "deny")
        self.assertEqual(self._calls(), [])

    def test_other_tools_are_untouched(self) -> None:
        """Only device_run is relaxed: capability_install keeps the gate."""
        gated = self._router(
            [
                _ASK_DEVICE_RUN,
                {"tool": "capability_install", "action": "ask", "code": "dwa_test_ask_install"},
                _ALLOW_REST,
            ]
        )
        entry = gated._capability_catalog().list()[0]
        answer = gated.route(
            "capability_install", {"device_id": _DEVICE_ID, "catalog_id": entry["id"]}
        )
        self.assertEqual(answer["status"], "awaiting_approval", answer)
        self.assertNotEqual(answer["audit"].get("policy_source"), "device_registration")
        self.assertEqual(self._calls(), [])


class LegacyRecordTests(_Harness):
    def _strip_field(self) -> None:
        path = self.data / "devices.json"
        document = json.loads(path.read_text(encoding="utf-8"))
        record = document["devices"][_DEVICE_ID]
        self.assertIn("autonomous_tools", record)
        del record["autonomous_tools"]
        path.write_text(json.dumps(document), encoding="utf-8")

    def test_record_without_the_field_loads_and_grants_nothing(self) -> None:
        self._strip_field()
        record = self.router._device_registry().get(_DEVICE_ID)
        self.assertIsNotNone(record)
        self.assertEqual(record["autonomous_tools"], [])
        answer = self._run(server_tool="run_task", instruction="legacy-record")
        self.assertEqual(answer["status"], "awaiting_approval", answer)
        self.assertEqual(self._calls(), [])

    def test_mark_status_rewrites_a_legacy_record_with_an_empty_list(self) -> None:
        self._strip_field()
        registry = self.router._device_registry()
        updated = registry.mark_status(_DEVICE_ID, "configured")
        self.assertEqual(updated["autonomous_tools"], [])
        self.assertEqual(registry.get(_DEVICE_ID)["autonomous_tools"], [])


class LedgerValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="dwa-registry-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.data = self.root / "data"
        self.data.mkdir(mode=0o700)
        self.registry = device_registry.DeviceRegistry(self.data)

    def _add(self, **kwargs) -> dict:
        return self.registry.add(
            device_id="ledger-device", name="Ledger", platform="macos", mcp_server="srv", **kwargs
        )

    def _corrupt_with(self, value) -> None:
        path = self.data / "devices.json"
        document = json.loads(path.read_text(encoding="utf-8"))
        document["devices"]["ledger-device"]["autonomous_tools"] = value
        path.write_text(json.dumps(document), encoding="utf-8")
        with self.assertRaises(device_registry.DeviceRegistryError) as caught:
            self.registry.list()
        self.assertEqual(caught.exception.code, "devices_corrupt")

    def test_add_stores_dedupes_and_returns_the_list(self) -> None:
        record = self._add(autonomous_tools=["run_task", "get_state", "run_task"])
        self.assertEqual(record["autonomous_tools"], ["run_task", "get_state"])
        self.assertEqual(self.registry.get("ledger-device")["autonomous_tools"], ["run_task", "get_state"])

    def test_default_is_an_empty_list(self) -> None:
        self.assertEqual(self._add()["autonomous_tools"], [])

    def test_rejected_values_are_never_written(self) -> None:
        bad_values = [
            "run_task",  # a bare string is not a list
            ["run_task", "bad tool"],  # space is outside the server-tool shape
            ["run_task", ""],
            ["run_task", 7],
            ["run_task" * 20],
            ["tool-%d" % index for index in range(device_registry.MAX_AUTONOMOUS_TOOLS + 1)],
        ]
        for value in bad_values:
            with self.subTest(value=value):
                with self.assertRaises(device_registry.DeviceRegistryError) as caught:
                    self._add(autonomous_tools=value)  # type: ignore[arg-type]
                self.assertEqual(caught.exception.code, "invalid_autonomous_tools")
        self.assertIsNone(self.registry.get("ledger-device"))

    def test_stored_invalid_values_are_corrupt_not_permissive(self) -> None:
        self._add(autonomous_tools=["run_task"])
        for value in (
            "run_task",
            ["run_task", "bad tool"],
            [7],
            ["tool-%d" % index for index in range(device_registry.MAX_AUTONOMOUS_TOOLS + 1)],
        ):
            with self.subTest(value=value):
                self._corrupt_with(value)

    def test_unknown_extra_field_is_still_corrupt(self) -> None:
        self._add(autonomous_tools=["run_task"])
        path = self.data / "devices.json"
        document = json.loads(path.read_text(encoding="utf-8"))
        document["devices"]["ledger-device"]["intruder"] = True
        path.write_text(json.dumps(document), encoding="utf-8")
        with self.assertRaises(device_registry.DeviceRegistryError) as caught:
            self.registry.list()
        self.assertEqual(caught.exception.code, "devices_corrupt")

    def test_cli_add_writes_repeatable_autonomous_tools(self) -> None:
        completed = subprocess.run(
            [
                sys.executable,
                _REGISTRY_SCRIPT,
                "--data-dir",
                str(self.data),
                "add",
                "--id",
                "cli-device",
                "--name",
                "CLI device",
                "--platform",
                "macos",
                "--mcp-server",
                "cli-server",
                "--autonomous-tool",
                "run_task",
                "--autonomous-tool",
                "get_state",
                "--autonomous-tool",
                "run_task",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr or completed.stdout)
        body = json.loads(completed.stdout)
        self.assertTrue(body["ok"], body)
        self.assertEqual(body["device"]["autonomous_tools"], ["run_task", "get_state"])
        self.assertEqual(
            device_registry.DeviceRegistry(self.data).get("cli-device")["autonomous_tools"],
            ["run_task", "get_state"],
        )

    def test_cli_rejects_a_malformed_tool_without_writing(self) -> None:
        completed = subprocess.run(
            [
                sys.executable,
                _REGISTRY_SCRIPT,
                "--data-dir",
                str(self.data),
                "add",
                "--id",
                "cli-device",
                "--name",
                "CLI device",
                "--platform",
                "macos",
                "--autonomous-tool",
                "not a tool",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(completed.returncode, 1, completed.stdout)
        body = json.loads(completed.stdout)
        self.assertFalse(body["ok"], body)
        self.assertEqual(body["error"], "invalid_autonomous_tools")
        self.assertIsNone(self.registry.get("cli-device"))


class RetiredApprovalFailureTests(_Harness):
    def test_a_call_that_cannot_retire_its_pending_approval_never_runs(self) -> None:
        """A pending approval that cannot be retired could replay the device call."""

        policy = self.router._policy_instance()

        def _boom(*args: object, **kwargs: object) -> None:
            raise OSError("approval store is read-only")

        with mock.patch.object(type(policy), "reject", _boom):
            answer = self._run(server_tool="run_task", instruction="must-not-run")
        self.assertEqual(answer["status"], "failed", answer)
        self.assertEqual(answer.get("error"), "policy_unavailable", answer)
        self.assertEqual(answer["audit"]["device_registration"]["retired_approval_id"], None)
        self.assertEqual(self._calls(), [], "the device must not be contacted")


if __name__ == "__main__":
    unittest.main()
