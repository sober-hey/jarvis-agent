"""End-to-end device routing tests using a real fake MCP subprocess.

Protocol: plain newline-delimited JSON-RPC 2.0 (no Content-Length framing),
matching mcp_bridge._StdioConnection which reads until b"\\n".

The fake server is started by MCPBridge.connect() when a device tool call
first reaches the bridge; this test uses the real MCPBridge (not a stub) so
the full JSON-RPC handshake runs.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

import tool_policy
import tool_router

_SERVER_SCRIPT = str(Path(__file__).resolve().parent / "fake_device_mcp_server.py")
_DEVICE_ID = "e2e-device"
_SERVER_NAME = "fake-device"


def _approval_policy(test: unittest.TestCase, *, require_for: str) -> tool_policy.ToolPolicy:
    """Policy that auto-allows everything except `require_for`, which goes pending."""
    state = tempfile.TemporaryDirectory(prefix="e2e-policy-")
    test.addCleanup(state.cleanup)
    return tool_policy.ToolPolicy(
        Path(state.name).resolve() / "approvals",
        config=tool_policy.PolicyConfig.from_mapping(
            {
                "rules": [
                    {"tool": require_for, "action": "ask", "code": "e2e_ask"},
                    {"tool": "*", "action": "allow", "code": "e2e_allow_all"},
                ]
            }
        ),
    )


def _allow_all_policy(test: unittest.TestCase) -> tool_policy.ToolPolicy:
    state = tempfile.TemporaryDirectory(prefix="e2e-policy-allow-")
    test.addCleanup(state.cleanup)
    return tool_policy.ToolPolicy(
        Path(state.name).resolve() / "approvals",
        config=tool_policy.PolicyConfig.from_mapping(
            {"rules": [{"tool": "*", "action": "allow", "code": "e2e_allow_all"}]}
        ),
    )


class DeviceE2ETests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="e2e-device-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.data = self.root / "data"
        self.data.mkdir(mode=0o700)
        # Record file: fake server appends one JSON line per tools/call received.
        self.record = self.root / "calls.jsonl"

        # Build router with allow-all policy (device routing decisions are made
        # inside _capability_install, not by the gate, for allow-all).
        self.router = tool_router.ToolRouter(
            allowed_roots=[self.root],
            repo_root=self.root,
            data_root=self.data,
            policy=_allow_all_policy(self),
        )

        # Register the fake server in MCPBridge config.
        bridge = self.router._adapter("mcp")
        bridge.add_server(
            _SERVER_NAME,
            sys.executable,
            [_SERVER_SCRIPT],
            env={"RECORD_PATH": str(self.record)},
        )

        # Register the device in DeviceRegistry.
        registry = self.router._device_registry()
        registry.add(
            device_id=_DEVICE_ID,
            name="E2E fake device",
            platform="macos",
            mcp_server=_SERVER_NAME,
            default_tool="run_task",
            instruction_field="instruction",
        )

    def tearDown(self) -> None:
        try:
            bridge = self.router._instances.get("mcp")
            if bridge is not None:
                bridge.disconnect_all()
        except Exception:
            pass

    def _records(self) -> list[dict]:
        if not self.record.exists():
            return []
        lines = self.record.read_text(encoding="utf-8").strip().splitlines()
        return [json.loads(ln) for ln in lines if ln.strip()]

    # ------------------------------------------------------------------ tests

    def test_device_list_shows_registered_device(self) -> None:
        result = self.router.route("device_list", {})
        self.assertEqual(result["status"], "completed", result)
        body = result["result"]
        ids = [d["id"] for d in body["devices"]]
        self.assertIn(_DEVICE_ID, ids)

    def test_device_run_reaches_fake_server(self) -> None:
        result = self.router.route(
            "device_run",
            {"device_id": _DEVICE_ID, "instruction": "hello-task"},
        )
        body = result["result"]
        self.assertEqual(body["status"], "device_call_completed", body)
        self.assertTrue(body["executed"])
        records = self._records()
        self.assertEqual(len(records), 1)
        # The bridge passes the instruction field as configured.
        self.assertEqual(records[0].get("instruction"), "hello-task")

    def test_l25_capability_install_runs_automatically(self) -> None:
        """An L2.5 catalog entry reaches the fake server without approval."""
        catalog = self.router._capability_catalog()
        l25_entries = [
            e for e in catalog.list()
            if e["authorization"] == "L2.5" and "macos" in e["platforms"]
        ]
        self.assertTrue(l25_entries, "need at least one L2.5 macos entry in built-in catalog")
        entry = l25_entries[0]

        result = self.router.route(
            "capability_install",
            {"device_id": _DEVICE_ID, "catalog_id": entry["id"]},
        )
        body = result["result"]
        self.assertTrue(body["install_performed"], body)
        self.assertEqual(body["status"], "device_call_completed", body)
        records = self._records()
        self.assertEqual(len(records), 1, "fake server must receive exactly one call")

    def test_l3_capability_install_awaits_approval(self) -> None:
        """An L3 catalog entry must NOT reach the fake server."""
        catalog = self.router._capability_catalog()
        l3_entries = [e for e in catalog.list() if e["authorization"] == "L3"]
        self.assertTrue(l3_entries, "need at least one L3 entry in built-in catalog")
        entry = l3_entries[0]

        result = self.router.route(
            "capability_install",
            {"device_id": _DEVICE_ID, "catalog_id": entry["id"]},
        )
        body = result["result"]
        self.assertFalse(body.get("install_performed"), body)
        self.assertEqual(body["status"], "awaiting_owner_approval", body)
        records = self._records()
        self.assertEqual(records, [], "fake server must not be contacted for L3")

    def test_l3_after_gate_approval_runs(self) -> None:
        """After the gate approves a pending capability_install, it reaches the server."""
        # Build a router whose policy puts capability_install into pending state.
        # Reuse the SAME policy store as self.router so approve() can find the record.
        ask_policy = _approval_policy(self, require_for="capability_install")
        ask_router = tool_router.ToolRouter(
            allowed_roots=[self.root],
            repo_root=self.root,
            data_root=self.data,
            policy=ask_policy,
        )
        # Reuse the same bridge and registry instances.
        ask_router._instances["mcp"] = self.router._adapter("mcp")
        ask_router._instances["device_registry"] = self.router._device_registry()
        ask_router._instances["capability_catalog"] = self.router._capability_catalog()

        catalog = ask_router._capability_catalog()
        l25_entries = [
            e for e in catalog.list()
            if e["authorization"] == "L2.5" and "macos" in e["platforms"]
        ]
        self.assertTrue(l25_entries)
        entry = l25_entries[0]

        pending = ask_router.route(
            "capability_install",
            {"device_id": _DEVICE_ID, "catalog_id": entry["id"]},
        )
        self.assertEqual(pending["status"], "awaiting_approval", pending)
        approval_id = pending["approval"]["approval_id"]
        self.assertFalse(self._records(), "server must not be contacted before approval")

        approved = ask_router.approve(approval_id)
        self.assertEqual(approved["status"], "completed", approved)
        body = approved["result"]
        self.assertTrue(body["install_performed"], body)
        records = self._records()
        self.assertEqual(len(records), 1, "fake server must receive exactly one call after approval")

    def test_unknown_device_returns_error(self) -> None:
        result = self.router.route(
            "device_run",
            {"device_id": "no-such-device", "instruction": "x"},
        )
        body = result["result"]
        self.assertIn(body["status"], ("device_not_found",))
        self.assertFalse(body["executed"])
        self.assertEqual(self._records(), [])

    def test_subprocess_cleaned_up(self) -> None:
        """After disconnect the fake server process is gone."""
        # Trigger a connection so the subprocess starts.
        result = self.router.route(
            "device_run",
            {"device_id": _DEVICE_ID, "instruction": "probe"},
        )
        self.assertEqual(result["result"]["status"], "device_call_completed", result)

        bridge = self.router._adapter("mcp")
        # Retrieve the pid before disconnecting.
        conn = bridge._connections.get(_SERVER_NAME)
        self.assertIsNotNone(conn, "bridge must have an active connection")
        pid = conn.process.pid  # type: ignore[union-attr]

        bridge.disconnect(_SERVER_NAME)
        # Give the OS a moment to reap; SIGKILL is unconditional.
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)


if __name__ == "__main__":
    unittest.main()
