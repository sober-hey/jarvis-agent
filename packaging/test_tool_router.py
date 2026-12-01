"""Offline evaluation and real local adapter behavior for ToolRouter."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import tool_policy
import tool_router


def allow_all_policy(test: unittest.TestCase) -> tool_policy.ToolPolicy:
    """Gate state outside the allowed root, explicitly allowing every call.

    These tests exercise adapter/result classification; the default gate itself
    is covered in test_tool_policy.py.
    """
    state = tempfile.TemporaryDirectory(prefix="wave2-policy-")
    test.addCleanup(state.cleanup)
    return tool_policy.ToolPolicy(
        Path(state.name).resolve() / "approvals",
        config=tool_policy.PolicyConfig.from_mapping(
            {"rules": [{"tool": "*", "action": "allow", "code": "test_allow_all"}]}
        ),
    )


class SelfEvaluationTests(unittest.TestCase):
    def test_evaluation_has_own_scope_and_requires_no_adapters(self):
        hook = getattr(tool_router, "self_evaluate", None)
        self.assertTrue(callable(hook), "module-level self_evaluate is required")
        with (
            patch.object(Path, "open", side_effect=AssertionError("unexpected file IO")),
            patch.object(Path, "mkdir", side_effect=AssertionError("unexpected mkdir")),
            patch("subprocess.Popen", side_effect=AssertionError("unexpected process")),
            patch.object(tool_router.ToolRouter, "_adapter", side_effect=AssertionError("adapter")),
        ):
            report = hook()
        self.assertEqual(report["module"], "tool_router")
        for key in ("domain", "current_version"):
            self.assertTrue(report[key].strip())
        for key in ("known_limitations", "improvement_directions"):
            self.assertIsInstance(report[key], list)
            self.assertTrue(report[key])
            self.assertTrue(all(isinstance(value, str) and value.strip() for value in report[key]))
        self.assertIn("audit", " ".join(report["known_limitations"]).lower())
        self.assertIsNotNone(datetime.fromisoformat(report["last_evaluated_at"]).utcoffset())
        report["known_limitations"].clear()
        self.assertTrue(hook()["known_limitations"])
        json.dumps(report)


class RouterBehaviorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="wave2-router-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.router = tool_router.ToolRouter(
            allowed_roots=[self.root], repo_root=self.root, policy=allow_all_policy(self)
        )

    def test_routes_real_file_and_omits_content_from_audit(self):
        written = self.router.route("write_file", {"path": "note.txt", "content": "private-body"})
        self.assertEqual(written["status"], "completed", written)
        self.assertEqual((self.root / "note.txt").read_text(), "private-body")
        result = self.router.route("read_file", {"path": "note.txt"})
        self.assertEqual(result["result"]["content"], "private-body")
        self.assertNotIn("private-body", json.dumps(written["audit"]))

    def test_malformed_and_escape_arguments_have_no_file_effect(self):
        result = self.router.route("write_file", {"path": "bad", "content": 42})
        self.assertEqual(result["error"], "invalid_arguments")
        result = self.router.route("write_file", {"path": "../escape", "content": "x"})
        self.assertEqual(result["status"], "denied")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_audit_failure_does_not_retry_completed_effect(self):
        class FailingStore:
            def append(self, *args, **kwargs):
                raise RuntimeError("storage unavailable")

        self.router.mind_store = FailingStore()
        import file_ops

        with patch.object(
            file_ops.FileOps, "write_file", autospec=True, side_effect=file_ops.FileOps.write_file
        ) as writer:
            result = self.router.route("write_file", {"path": "once", "content": "x"})
        self.assertEqual(writer.call_count, 1)
        self.assertEqual(result["status"], "completed")
        self.assertFalse(result["audit"]["persisted"])
        self.assertEqual((self.root / "once").read_text(), "x")

    def test_default_gate_holds_writes_and_commands_without_executing(self):
        state = tempfile.TemporaryDirectory(prefix="wave2-gate-")
        self.addCleanup(state.cleanup)
        data = Path(state.name).resolve() / "data"
        router = tool_router.ToolRouter(
            allowed_roots=[self.root], repo_root=self.root, data_root=data
        )
        calls: list[dict[str, object]] = []
        router.registry["execute"]["callable"] = lambda **kw: calls.append(kw) or {
            "stdout": "",
            "stderr": "",
            "exit_code": 0,
            "duration_ms": 0.0,
            "launched": True,
        }
        written = router.route("write_file", {"path": "held.txt", "content": "x"})
        self.assertEqual(written["status"], "awaiting_approval", written)
        self.assertFalse(written["ok"])
        self.assertFalse((self.root / "held.txt").exists())
        ran = router.route("execute", {"command": "echo hi", "cwd": str(self.root)})
        self.assertEqual(ran["status"], "awaiting_approval", ran)
        self.assertEqual(calls, [])
        self.assertEqual(ran["approval"]["tool"], "execute")
        self.assertEqual(ran["approval"]["target"], "echo")
        # read-only stays allowed by the conservative default
        self.assertEqual(router.route("list_dir", {"path": "."})["status"], "completed")
        self.assertEqual(
            (data / "tool_policy.json").stat().st_mode & 0o777, 0o600, "policy file must be 0600"
        )

    def test_exported_schema_is_detached_and_construction_is_lazy(self):
        self.assertEqual(self.router._instances, {})
        schema = self.router.to_openai_tools()
        schema[0]["function"]["parameters"]["properties"].clear()
        self.assertTrue(self.router.registry["read_file"]["parameters"]["properties"])
        self.assertEqual(self.router._instances, {})
        self.assertEqual(list(self.root.iterdir()), [])


class ResultClassificationTests(unittest.TestCase):
    """rejected (denied) / failed / unknown must stay distinct (TASK-007)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="wave2-classify-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.router = tool_router.ToolRouter(
            allowed_roots=[self.root], repo_root=self.root, policy=allow_all_policy(self)
        )

    def test_pre_launch_rejection_is_denied_without_side_effect(self):
        self.router.registry["execute"]["callable"] = lambda **kwargs: {
            "stdout": "",
            "stderr": "unsafe command",
            "exit_code": -1,
            "duration_ms": 0.0,
            "launched": False,
            "rejected_by": "check_safety",
        }
        result = self.router.route("execute", {"command": "echo ok", "cwd": str(self.root)})
        self.assertEqual(result["status"], "denied", result)
        self.assertEqual(result["result"], {"rejected_by": "check_safety"})

    def test_launched_false_without_rejected_by_marker_is_failed_not_denied(self):
        # TASK-007: a command that never launched (missing binary, exec
        # denied by the OS, bad cwd, ...) is a known failure, not a security
        # denial -- only check_safety's own rejection (carrying the
        # rejected_by marker) may be classified "denied".
        self.router.registry["execute"]["callable"] = lambda **kwargs: {
            "stdout": "",
            "stderr": "[Errno 2] No such file or directory: 'missing-xyz'",
            "exit_code": 127,
            "duration_ms": 0.0,
            "launched": False,
        }
        result = self.router.route("execute", {"command": "echo ok", "cwd": str(self.root)})
        self.assertEqual(result["status"], "failed", result)
        self.assertIsNotNone(result["result"])
        self.assertEqual(result["result"]["exit_code"], 127)
        self.assertIn("No such file", result["result"]["stderr"])

    def test_real_nonexistent_command_through_the_real_adapter_is_failed_not_denied(self):
        # End-to-end (no stub): check_safety has nothing to object to in this
        # command, so it passes _precheck; the real ShellExecutor then hits
        # FileNotFoundError when exec'ing it. That must not be reported as a
        # security denial.
        result = self.router.route(
            "execute",
            {"command": "definitely-missing-shell-executor-test-command-xyz", "cwd": str(self.root)},
        )
        self.assertEqual(result["status"], "failed", result)
        self.assertIsNotNone(result["result"])
        self.assertEqual(result["result"]["exit_code"], 127)

    def test_real_safety_rejection_through_router_precheck_is_denied(self):
        # sudo is rejected by _precheck's own check_safety call before the
        # real ShellExecutor.execute is ever invoked; this must stay denied.
        result = self.router.route("execute", {"command": "sudo echo no", "cwd": str(self.root)})
        self.assertEqual(result["status"], "denied", result)
        self.assertIsNone(result["result"])

    def test_pip_install_timeout_shaped_result_is_unknown_not_failed(self):
        # TASK-006: pip_install killed/timed out mid-install must be
        # "unknown" (installed-to-partial-state, side effect unproven), not
        # "failed" (which would wrongly claim the outcome is fully known).
        # pip_install always operates in the real process cwd (it takes no
        # cwd argument), so _precheck requires it to be inside allowed_roots.
        self.router.registry["pip_install"]["callable"] = lambda **kwargs: {
            "success": False,
            "output": "timeout",
            "launched": True,
            "exit_code": -1,
        }
        fake_python = str(self.root / "fake-python")
        previous_cwd = os.getcwd()
        self.addCleanup(os.chdir, previous_cwd)
        os.chdir(self.root)
        result = self.router.route(
            "pip_install", {"package": "whatever-pkg", "venv_python": fake_python}
        )
        self.assertEqual(result["status"], "unknown", result)

    def test_pip_install_never_launched_is_failed_not_unknown(self):
        self.router.registry["pip_install"]["callable"] = lambda **kwargs: {
            "success": False,
            "output": "interpreter is not a venv",
            "launched": False,
            "exit_code": 127,
        }
        fake_python = str(self.root / "fake-python")
        previous_cwd = os.getcwd()
        self.addCleanup(os.chdir, previous_cwd)
        os.chdir(self.root)
        result = self.router.route(
            "pip_install", {"package": "whatever-pkg", "venv_python": fake_python}
        )
        self.assertEqual(result["status"], "failed", result)

    def test_timeout_is_unknown_even_with_partial_output(self):
        self.router.registry["execute"]["callable"] = lambda **kwargs: {
            "stdout": "partial",
            "stderr": "timeout",
            "exit_code": -1,
            "duration_ms": 0.0,
            "launched": True,
        }
        result = self.router.route("execute", {"command": "echo ok", "cwd": str(self.root)})
        self.assertEqual(result["status"], "unknown", result)
        self.assertEqual(result["result"]["stdout"], "partial")

    def test_nonzero_exit_is_failed_and_output_is_redacted(self):
        secret = "fake-secret-value-123456"
        self.router.registry["execute"]["callable"] = lambda **kwargs: {
            "stdout": f"before {secret} after",
            "stderr": "boom",
            "exit_code": 7,
            "duration_ms": 0.0,
            "launched": True,
        }
        with patch.dict(os.environ, {"FAKE_CLASSIFY_API_KEY": secret}):
            result = self.router.route("execute", {"command": "echo ok", "cwd": str(self.root)})
        self.assertEqual(result["status"], "failed", result)
        self.assertEqual(result["result"]["exit_code"], 7)
        self.assertIn("before", result["result"]["stdout"])
        self.assertIn("[REDACTED]", result["result"]["stdout"])
        self.assertNotIn(secret, json.dumps(result))

    def test_git_partial_failure_is_failed_not_unknown(self):
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        self.router.registry["git_add"]["callable"] = lambda **kwargs: {
            "added": [],
            "errors": [{"path": "x", "error": "boom"}],
        }
        stray_git_env = {
            key: os.environ[key]
            for key in list(os.environ)
            if key.startswith("GIT_") and key not in {"GIT_TERMINAL_PROMPT", "GIT_PAGER"}
        }
        with patch.dict(os.environ, {}, clear=False):
            for key in stray_git_env:
                del os.environ[key]
            result = self.router.route("git_add", {"files": ["x"]})
        self.assertEqual(result["status"], "failed", result)
        self.assertEqual(result["result"]["errors"][0]["error"], "boom")

    def test_adapter_reported_unknown_status_is_preserved_and_result_dropped(self):
        self.router.registry["mcp_disconnect_all"]["callable"] = lambda **kwargs: {
            "result": None,
            "error": "connection reset; not retried",
            "status": "unknown",
        }
        result = self.router.route("mcp_disconnect_all", {})
        self.assertEqual(result["status"], "unknown", result)
        self.assertIsNone(result["result"])

    def test_non_mcp_adapter_status_unknown_field_does_not_force_unknown(self):
        # TASK-007 NIT: the "status"=="unknown" shortcut is an MCP-specific
        # structured signal; a non-mcp adapter returning an unrelated
        # "status" field of "unknown" must not be misread as that signal.
        self.router.registry["execute"]["callable"] = lambda **kwargs: {
            "stdout": "",
            "stderr": "",
            "exit_code": 0,
            "duration_ms": 0.0,
            "launched": True,
            "status": "unknown",
        }
        result = self.router.route("execute", {"command": "echo ok", "cwd": str(self.root)})
        self.assertEqual(result["status"], "completed", result)

    def test_redaction_happens_before_truncation_not_after(self):
        # MINOR: truncating first would leave the first N characters of a
        # credential that straddles the truncation boundary un-redacted.
        secret = "fake-boundary-secret-0123456789"
        padding = "x" * (tool_router._MAX_PRESERVED_OUTPUT - 10)
        self.router.registry["execute"]["callable"] = lambda **kwargs: {
            "stdout": padding + secret,
            "stderr": "",
            "exit_code": 3,
            "duration_ms": 0.0,
            "launched": True,
        }
        with patch.dict(os.environ, {"FAKE_BOUNDARY_API_KEY": secret}):
            result = self.router.route("execute", {"command": "echo ok", "cwd": str(self.root)})
        self.assertEqual(result["status"], "failed", result)
        self.assertNotIn(secret, result["result"]["stdout"])
        self.assertNotIn(secret, json.dumps(result))

    def test_route_return_value_is_bounded_even_for_direct_callers(self):
        # P0-2: only the *stored* result was truncated. A caller invoking
        # route() directly (not through task_api's 64 KiB receipt check)
        # received the full 9 MB stdout. Whatever the caller, the reply is
        # bounded, keeps head and tail, and says what was dropped.
        huge = "A" * (9 * 1024 * 1024)
        self.router.registry["execute"]["callable"] = lambda **kwargs: {
            "stdout": huge + "\nTAIL-MARKER\n",
            "stderr": "",
            "exit_code": 0,
            "duration_ms": 0.0,
            "launched": True,
        }
        result = self.router.route("execute", {"command": "echo ok", "cwd": str(self.root)})
        self.assertEqual(result["status"], "completed", result)
        stdout = result["result"]["stdout"]
        self.assertLessEqual(len(stdout), tool_router._MAX_ROUTED_STRING + 200)
        self.assertLessEqual(len(json.dumps(result["result"])), 65536)
        self.assertIn("[truncated:", stdout)
        self.assertIn("bytes in all", stdout)
        self.assertTrue(stdout.startswith("A" * 100), stdout[:80])
        self.assertIn("TAIL-MARKER", stdout)  # the end is the useful part
        self.assertTrue(result["audit"]["result_truncated"])
        # The original size is reported, not just "something was cut".
        self.assertGreaterEqual(result["audit"]["result_original_bytes"], len(huge))

    def test_route_bounds_many_small_strings_without_discarding_the_shape(self):
        # A result that is oversized without any single long string (thousands
        # of short hits) must still come back bounded, not dropped wholesale.
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        self.router.registry["git_add"]["callable"] = lambda **kwargs: {
            "added": [f"file-{index}.txt" for index in range(20000)]
        }
        # The sandbox exports GIT_* variables; the router refuses git then.
        stray_git_env = {
            key: os.environ[key]
            for key in list(os.environ)
            if key.startswith("GIT_") and key not in {"GIT_TERMINAL_PROMPT", "GIT_PAGER"}
        }
        for key in stray_git_env:
            del os.environ[key]
        self.addCleanup(os.environ.update, stray_git_env)
        result = self.router.route("git_add", {"files": []})
        self.assertEqual(result["status"], "completed", result)
        self.assertLessEqual(len(json.dumps(result["result"])), 65536)
        self.assertTrue(result["audit"]["result_truncated"])
        added = result["result"]["added"]
        self.assertIn("file-0.txt", added)
        self.assertIn("file-19999.txt", added)
        self.assertTrue(
            any(isinstance(item, str) and "items omitted" in item for item in added), added[:5]
        )

    def test_route_leaves_a_normal_result_exactly_as_the_adapter_returned_it(self):
        # The bound must not touch ordinary results: no marker, no re-encoding.
        written = self.router.route("write_file", {"path": "small.txt", "content": "hi"})
        self.assertEqual(written["result"]["bytes"], 2)
        self.assertFalse(written["audit"].get("result_truncated", False))
        read = self.router.route("read_file", {"path": "small.txt"})
        self.assertEqual(read["result"]["content"], "hi")

    def test_structured_failure_branch_output_is_also_truncated(self):
        # MINOR: the errors/error/success-False branch (git partial add,
        # mcp isError, pip_install failure) previously returned its result
        # unbounded; an oversized value there must be truncated too, or
        # task_api's 64KB cap can turn a known failure into "unknown".
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        oversized = "e" * (tool_router._MAX_PRESERVED_OUTPUT * 4)
        self.router.registry["git_add"]["callable"] = lambda **kwargs: {
            "added": [],
            "errors": [{"path": "x", "error": oversized}],
        }
        stray_git_env = {
            key: os.environ[key]
            for key in list(os.environ)
            if key.startswith("GIT_") and key not in {"GIT_TERMINAL_PROMPT", "GIT_PAGER"}
        }
        with patch.dict(os.environ, {}, clear=False):
            for key in stray_git_env:
                del os.environ[key]
            result = self.router.route("git_add", {"files": ["x"]})
        self.assertEqual(result["status"], "failed", result)
        self.assertLess(
            len(result["result"]["errors"][0]["error"]), len(oversized), result["result"]
        )
        self.assertIn("truncated", result["result"]["errors"][0]["error"])


if __name__ == "__main__":
    unittest.main()


class DeviceRoutingTests(unittest.TestCase):
    """device_* tools: work happens on a device agent through MCP, never locally.

    No Codex/Claude Code/Hermes server exists here, so every case drives a fake
    bridge and asserts that nothing was launched for the refusals.
    """

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="wave2-device-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.data = self.root / "data"
        self.data.mkdir(mode=0o700)
        self.router = tool_router.ToolRouter(
            allowed_roots=[self.root], repo_root=self.root, data_root=self.data,
            policy=allow_all_policy(self),
        )

    def _register(self, *, server: str | None = "codex", platform: str = "macos") -> None:
        registry = self.router._device_registry()
        registry.add(
            device_id="mac",
            name="Sir 的 Mac",
            platform=platform,
            mcp_server=server,
            default_tool="run_task",
            instruction_field="task",
        )

    def _fake_bridge(self, *, servers=("codex",), connected=True, outcome=None):
        calls: list[tuple[str, str, dict]] = []
        launched: list[str] = []

        class FakeBridge:
            def list_servers(self):
                return [{"name": name} for name in servers]

            def connect(self, name):
                launched.append(name)
                return {"connected": connected, "error": None if connected else "boom"}

            def call_tool(self, server, tool, arguments):
                calls.append((server, tool, arguments))
                return outcome or {"status": "ok", "result": {"ok": True}}

        bridge = FakeBridge()
        self.router._instances["mcp"] = bridge
        return bridge, calls, launched

    def test_device_list_reports_configuration_facts_not_liveness(self):
        self._register()
        result = self.router.route("device_list", {})
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["result"]["count"], 1)
        self.assertFalse(result["result"]["status_proves_reachable"])

    def test_device_without_mcp_server_is_refused_without_contacting_anything(self):
        self._register(server=None)
        bridge, calls, launched = self._fake_bridge()
        result = self.router.route("device_run", {"device_id": "mac", "instruction": "hi"})
        self.assertEqual(result["result"]["status"], "device_not_configured", result)
        self.assertFalse(result["result"]["executed"])
        self.assertEqual(calls, [])
        self.assertEqual(launched, [])
        self.assertEqual(result["result"]["notify"]["urgency"], "normal")

    def test_device_run_calls_the_configured_server_once(self):
        self._register()
        bridge, calls, launched = self._fake_bridge()
        result = self.router.route("device_run", {"device_id": "mac", "instruction": "整理桌面"})
        self.assertEqual(result["result"]["status"], "device_call_completed", result)
        self.assertEqual(launched, ["codex"])
        self.assertEqual(calls, [("codex", "run_task", {"task": "整理桌面"})])
        self.assertEqual(result["result"]["executor"], "device:mac")

    def test_unknown_device_and_bad_id_never_reach_the_bridge(self):
        self._register()
        bridge, calls, launched = self._fake_bridge()
        # "nope" is a well-formed but unknown id; the rest are rejected earlier
        # by argument validation, which is also a refusal with no side effect.
        result = self.router.route("device_run", {"device_id": "nope", "instruction": "x"})
        self.assertEqual(result["result"]["status"], "device_not_found", result)
        for bad in ("../etc", 42):
            rejected = self.router.route("device_run", {"device_id": bad, "instruction": "x"})
            self.assertFalse(rejected.get("ok"), rejected)
        self.assertEqual(calls, [])
        self.assertEqual(launched, [])

    def test_unreachable_device_is_recorded_not_retried(self):
        self._register()
        bridge, calls, launched = self._fake_bridge(connected=False)
        result = self.router.route("device_run", {"device_id": "mac", "instruction": "x"})
        self.assertEqual(result["result"]["status"], "device_unreachable", result)
        self.assertEqual(calls, [], "a failed connect must never send the tool call")
        self.assertEqual(self.router._device_registry().get("mac")["status"], "unreachable")

    def test_catalog_item_outside_l25_waits_for_owner_and_installs_nothing(self):
        self._register()
        bridge, calls, launched = self._fake_bridge()
        catalog = self.router._capability_catalog()
        # locate-anything is research-licensed: never autonomous.
        entry = catalog.get("locate-anything")
        self.assertNotEqual(entry["authorization"], "L2.5")
        result = self.router.route(
            "capability_install", {"device_id": "mac", "catalog_id": "locate-anything"}
        )
        body = result["result"]
        self.assertFalse(body["install_performed"])
        self.assertEqual(body["next_step"], "owner_approves_then_calls_again")
        self.assertTrue(body["approval_reasons"])
        self.assertEqual(calls, [])
        self.assertEqual(launched, [])

    def test_catalog_item_inside_l25_installs_through_the_device_and_stays_unverified(self):
        self._register()
        bridge, calls, launched = self._fake_bridge()
        catalog = self.router._capability_catalog()
        allowed = [e for e in catalog.list() if e["authorization"] == "L2.5"]
        self.assertTrue(allowed, "the built-in catalog must contain at least one L2.5 item")
        entry = next(e for e in allowed if "macos" in e["platforms"])
        result = self.router.route(
            "capability_install", {"device_id": "mac", "catalog_id": entry["id"]}
        )
        body = result["result"]
        self.assertEqual(launched, ["codex"])
        self.assertEqual(len(calls), 1)
        self.assertTrue(body["install_performed"])
        self.assertFalse(body["ledger"]["verified"], "a device report is not a verification")
        recorded = self.router._device_registry().get("mac")["installed"]
        self.assertEqual(recorded[0]["catalog_id"], entry["id"])
        self.assertIsNone(recorded[0]["verified_at"])

    def test_platform_mismatch_is_refused_before_contacting_the_device(self):
        """An L2.5 item for macOS must not be pushed to a Linux device."""
        self._register(platform="linux")

        class MacOnlyCatalog:
            overrides = {}

            def classify(self, catalog_id):
                return "L2.5"

            def install_plan(self, catalog_id, device_id):
                return {
                    "catalog_id": catalog_id,
                    "device_id": device_id,
                    "authorization": "L2.5",
                    "platforms": ["macos"],
                    "instruction": "install it",
                    "verify": {"commands": [], "expect": "n/a"},
                }

        self.router._instances["capability_catalog"] = MacOnlyCatalog()
        bridge, calls, launched = self._fake_bridge()
        result = self.router.route(
            "capability_install", {"device_id": "mac", "catalog_id": "mac-only-thing"}
        )
        self.assertEqual(result["result"]["status"], "device_platform_mismatch", result)
        self.assertEqual(result["result"]["device_platform"], "linux")
        self.assertEqual(calls, [])
        self.assertEqual(launched, [])

    def test_unknown_catalog_id_is_never_installed(self):
        self._register()
        bridge, calls, launched = self._fake_bridge()
        result = self.router.route(
            "capability_install", {"device_id": "mac", "catalog_id": "no-such-thing"}
        )
        self.assertFalse(result["result"]["install_performed"])
        self.assertEqual(calls, [])
        self.assertEqual(launched, [])


class SkillToolTests(unittest.TestCase):
    """Tests for skill_list and skill_read tools in ToolRouter."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="wave2-skill-tools-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.data = self.root / "data"
        self.data.mkdir(mode=0o700)
        self.router = tool_router.ToolRouter(
            allowed_roots=[self.root], repo_root=self.root, data_root=self.data,
            policy=allow_all_policy(self),
        )
        # Import and approve a test skill via MarkdownSkillRegistry
        from skill_markdown import MarkdownSkillRegistry
        self.md_registry = MarkdownSkillRegistry(self.data / "skills_md")
        source = Path(self.temp.name) / "source-skill"
        source.mkdir()
        (source / "SKILL.md").write_text(
            "---\nname: test-skill\ndescription: a test skill\n---\n\n# Body\nThis is the skill body.\n",
            encoding="utf-8",
        )
        (source / "references").mkdir()
        (source / "references" / "notes.md").write_text("reference content", encoding="utf-8")
        (source / "scripts").mkdir()
        (source / "scripts" / "run.py").write_text("print('hello')", encoding="utf-8")
        self.md_registry.import_skill(source)
        self.md_registry.approve("test-skill")

    def test_skill_list_returns_approved_skills_with_metadata(self):
        result = self.router.route("skill_list", {})
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["result"]["count"], 1)
        skill = result["result"]["skills"][0]
        self.assertEqual(skill["name"], "test-skill")
        self.assertEqual(skill["description"], "a test skill")
        self.assertTrue(skill["has_references"])
        self.assertTrue(skill["has_scripts"])
        self.assertFalse(skill["has_assets"])

    def test_skill_read_body_returns_content_with_note(self):
        result = self.router.route("skill_read", {"name": "test-skill"})
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["result"]["name"], "test-skill")
        self.assertEqual(result["result"]["path"], "SKILL.md")
        self.assertIn("This is the skill body", result["result"]["content"])
        self.assertIn("Skill content is a working method", result["result"]["content"])

    def test_skill_read_reference_returns_content_with_note(self):
        result = self.router.route("skill_read", {"name": "test-skill", "path": "references/notes.md"})
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["result"]["path"], "references/notes.md")
        self.assertIn("reference content", result["result"]["content"])
        self.assertIn("Skill content is a working method", result["result"]["content"])

    def test_skill_read_script_returns_text_not_executed(self):
        result = self.router.route("skill_read", {"name": "test-skill", "path": "scripts/run.py"})
        self.assertEqual(result["status"], "completed", result)
        self.assertIn("print('hello')", result["result"]["content"])
        self.assertIn("Skill content is a working method", result["result"]["content"])

    def test_skill_read_unapproved_returns_skill_not_approved(self):
        # Import a skill but don't approve - use same registry path as router
        from skill_markdown import MarkdownSkillRegistry
        md_registry2 = MarkdownSkillRegistry(self.data / "skills_md")
        source = Path(self.temp.name) / "source-pending"
        source.mkdir()
        (source / "SKILL.md").write_text(
            "---\nname: pending-skill\ndescription: pending\n---\n\nbody\n",
            encoding="utf-8",
        )
        md_registry2.import_skill(source)
        # skill_read via router should return structured error
        result = self.router.route("skill_read", {"name": "pending-skill"})
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["result"]["status"], "skill_not_approved")
        self.assertIn("pending approval", result["result"]["error"])

    def test_skill_read_nonexistent_returns_skill_not_found(self):
        result = self.router.route("skill_read", {"name": "no-such-skill"})
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["result"]["status"], "skill_not_found")
        self.assertIn("No SKILL.md skill", result["result"]["error"])

    def test_skill_read_path_traversal_rejected(self):
        result = self.router.route("skill_read", {"name": "test-skill", "path": "../outside.txt"})
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["result"]["status"], "skill_not_approved")
        self.assertIn("no '..' segments", result["result"]["error"])

        result = self.router.route("skill_read", {"name": "test-skill", "path": "/etc/passwd"})
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["result"]["status"], "skill_not_approved")

    def test_skill_read_oversized_file_truncated(self):
        # Create a skill with oversized reference - use same registry path as router
        from skill_markdown import MAX_BODY_RETURN_BYTES, MarkdownSkillRegistry
        md_registry3 = MarkdownSkillRegistry(self.data / "skills_md")
        source = Path(self.temp.name) / "source-large"
        source.mkdir()
        (source / "SKILL.md").write_text(
            "---\nname: large-skill\ndescription: large reference\n---\n\nbody\n",
            encoding="utf-8",
        )
        (source / "references").mkdir()
        large_content = "x" * (MAX_BODY_RETURN_BYTES + 10000)
        (source / "references" / "large.md").write_text(large_content, encoding="utf-8")
        md_registry3.import_skill(source)
        md_registry3.approve("large-skill")

        result = self.router.route("skill_read", {"name": "large-skill", "path": "references/large.md"})
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["result"]["status"], "ok")
        # Should be truncated at 64 KiB
        self.assertLessEqual(len(result["result"]["content"].encode("utf-8")), MAX_BODY_RETURN_BYTES)
        self.assertIn("[truncated]", result["result"]["content"])


if __name__ == "__main__":
    unittest.main()
