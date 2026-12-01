"""Device actions reachable from resident thinking, over a real fake MCP server.

These are end-to-end tests: a real :class:`tool_router.ToolRouter` runs the
real ``MCPBridge`` which spawns ``fake_device_mcp_server.py`` as a subprocess.
Nothing is stubbed, so each assertion is about an actual MCP round-trip
(``tools/list`` + ``tools/call``) and about the K0 ``tool_call`` row that the
router wrote to the mind ledger.

Four required paths are covered, plus the refusals that must never be faked:

* successful state query  -> real device state, one ledger row
* successful property write -> the *device* holds the value afterwards
* speaker guard refusal   -> no MCP call at all, ``device_speaker_guard_required``
* device offline          -> ``device_unreachable``, no fabricated success

Production stays unwired: with ``JARVIS_DEVICE_ACTIONS`` unset every call
returns ``device_actions_disabled`` and no subprocess is ever started.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import tool_policy
import tool_router
from inner_loop import MindStore

_PACKAGE_DIR = Path(__file__).resolve().parent
_SERVER_SCRIPT = str(_PACKAGE_DIR / "fake_device_mcp_server.py")
_SERVER_NAME = "fake-device"
_DEAD_SERVER_NAME = "dead-device"

_PHONE = "phone-1"
_SPEAKER = "speaker-guarded"
_SPEAKER_OPT_IN = "speaker-opt-in"
_OFFLINE = "phone-offline"
_UNLISTED = "phone-unlisted"


def _allow_all_policy(test: unittest.TestCase) -> tool_policy.ToolPolicy:
    state = tempfile.TemporaryDirectory(prefix="devact-policy-")
    test.addCleanup(state.cleanup)
    return tool_policy.ToolPolicy(
        Path(state.name).resolve() / "approvals",
        config=tool_policy.PolicyConfig.from_mapping(
            {"rules": [{"tool": "*", "action": "allow", "code": "devact_allow_all"}]}
        ),
    )


class DeviceActionRoutingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="devact-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.data = self.root / "data"
        self.data.mkdir(mode=0o700)
        self.record = self.root / "calls.jsonl"

        self.store = MindStore(self.data)
        self.router = tool_router.ToolRouter(
            allowed_roots=[self.root],
            repo_root=self.root,
            data_root=self.data,
            policy=_allow_all_policy(self),
            mind_store=self.store,
        )

        bridge = self.router._adapter("mcp")
        bridge.add_server(
            _SERVER_NAME,
            sys.executable,
            [_SERVER_SCRIPT],
            env={"RECORD_PATH": str(self.record)},
        )
        # A server that can never start: the device is "offline" for real,
        # because connect() spawns this exact path.
        bridge.add_server(_DEAD_SERVER_NAME, "/nonexistent/fake-device-binary", [])

        registry = self.router._device_registry()
        for device_id, server in (
            (_PHONE, _SERVER_NAME),
            (_SPEAKER, _SERVER_NAME),
            (_SPEAKER_OPT_IN, _SERVER_NAME),
            (_OFFLINE, _DEAD_SERVER_NAME),
            (_UNLISTED, _SERVER_NAME),
        ):
            registry.add(
                device_id=device_id,
                name=device_id,
                platform="linux",
                mcp_server=server,
                default_tool="run_task",
                instruction_field="instruction",
            )

        self._write_config(
            {
                _PHONE: {"device_type": "phone"},
                _SPEAKER: {"device_type": "speaker"},
                _SPEAKER_OPT_IN: {"device_type": "speaker", "speaker_guard_opt_in": True},
                _OFFLINE: {"device_type": "phone"},
            }
        )

        patcher = mock.patch.dict(os.environ, {"JARVIS_DEVICE_ACTIONS": "on"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        try:
            bridge = self.router._instances.get("mcp")
            if bridge is not None:
                bridge.disconnect_all()
        except Exception:
            pass

    # ---------------------------------------------------------------- helpers

    def _write_config(self, devices: dict[str, dict]) -> None:
        (self.data / "device_actions.json").write_text(
            json.dumps({"enabled": True, "devices": devices}, ensure_ascii=False),
            encoding="utf-8",
        )

    def _records(self) -> list[dict]:
        if not self.record.exists():
            return []
        return [
            json.loads(line)
            for line in self.record.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def _ledger(self) -> list[dict]:
        rows = self.store.entries("tool_call")
        out = []
        for row in rows:
            payload = row.get("payload")
            if isinstance(payload, str):
                payload = json.loads(payload)
            out.append(payload)
        return sorted(out, key=lambda p: p.get("created_at", ""))

    # ------------------------------------------------------- success queries

    def test_query_state_returns_real_device_state(self) -> None:
        answer = self.router.route("device_query_state", {"device_id": _PHONE})

        self.assertEqual(answer["status"], "completed", answer)
        body = answer["result"]
        self.assertEqual(body["status"], "device_call_completed", body)
        self.assertTrue(body["executed"], body)
        self.assertEqual(body["kind"], "state")
        # The value comes from the fake process, not from the request.
        text = body["result"]["content"][0]["text"]
        state = json.loads(text)["state"]
        self.assertEqual(state["battery"], 88, state)
        self.assertEqual(state["power"], "on", state)

        self.assertEqual([r["tool"] for r in self._records()], ["get_state"])
        registry = self.router._device_registry()
        self.assertEqual(registry.get(_PHONE)["status"], "configured")
        # The persisted marker lives on the answer's audit block; the stored
        # ledger payload is snapshotted before the write, so it has no such key.
        self.assertTrue(answer["audit"]["persisted"])

        rows = self._ledger()
        self.assertEqual(len(rows), 1, rows)
        audit = rows[0]
        self.assertEqual(audit["tool_name"], "device_query_state")
        self.assertEqual(audit["status"], "completed")
        device = audit["device_action"]
        self.assertEqual(device["device_id"], _PHONE)
        self.assertEqual(device["kind"], "state")
        self.assertEqual(device["result_status"], "device_call_completed")
        self.assertIsNone(device["reason"])
        self.assertIsNone(device["failure"])
        self.assertIsInstance(device["duration_ms"], float)

    def test_read_property_returns_server_value(self) -> None:
        answer = self.router.route(
            "device_read_property", {"device_id": _PHONE, "property": "battery"}
        )
        body = answer["result"]
        self.assertEqual(body["status"], "device_call_completed", body)
        text = body["result"]["content"][0]["text"]
        self.assertEqual(json.loads(text), {"property": "battery", "value": 88})
        self.assertEqual(self._records()[0]["property"], "battery")

    # --------------------------------------------------------- successful write

    def test_write_property_persists_on_device(self) -> None:
        written = self.router.route(
            "device_set_property",
            {"device_id": _PHONE, "property": "volume", "value": 55},
        )
        wbody = written["result"]
        self.assertEqual(wbody["status"], "device_call_completed", wbody)
        self.assertTrue(wbody["executed"])
        # The write reply is the device's own echo of the applied value.
        self.assertEqual(
            json.loads(wbody["result"]["content"][0]["text"]),
            {"property": "volume", "value": 55, "applied": True},
        )

        # Read it back through the router: same fake process, so this proves the
        # value landed on the device rather than being echoed from the request.
        read_back = self.router.route(
            "device_read_property", {"device_id": _PHONE, "property": "volume"}
        )
        self.assertEqual(
            json.loads(read_back["result"]["result"]["content"][0]["text"])["value"], 55
        )

        self.assertEqual(
            [r["tool"] for r in self._records()], ["set_property", "get_property"]
        )
        self.assertEqual(self._records()[0]["value"], 55)

        rows = self._ledger()
        self.assertEqual(len(rows), 2, rows)
        self.assertEqual(rows[0]["device_action"]["kind"], "write")
        # The ledger keeps a shape, not the value: type, canonical size, digest.
        blob = json.dumps(55, ensure_ascii=False, sort_keys=True).encode("utf-8")
        self.assertEqual(
            rows[0]["device_action"]["parameters"],
            "write:volume<int,%dB,sha256:%s>"
            % (len(blob), hashlib.sha256(blob).hexdigest()[:8]),
        )
        self.assertEqual(rows[1]["device_action"]["kind"], "read")

    def test_run_action_reaches_server(self) -> None:
        answer = self.router.route(
            "device_run_action",
            {"device_id": _PHONE, "action": "vibrate", "args": ["short"]},
        )
        body = answer["result"]
        self.assertEqual(body["status"], "device_call_completed", body)
        self.assertEqual(
            json.loads(body["result"]["content"][0]["text"]),
            {"action": "vibrate", "ok": True},
        )
        record = self._records()[0]
        self.assertEqual(record["tool"], "run_action")
        self.assertEqual(record["args"], ["short"])

    # ------------------------------------------------------- guard refusals

    def test_speaker_write_refused_by_guard(self) -> None:
        answer = self.router.route(
            "device_set_property",
            {"device_id": _SPEAKER, "property": "volume", "value": 100},
        )
        body = answer["result"]
        self.assertEqual(body["status"], "device_speaker_guard_required", body)
        self.assertFalse(body["executed"], body)
        self.assertEqual(body["reason_stage"], "guard", body)
        self.assertEqual(self._records(), [], "guard refusal must not reach the device")

        rows = self._ledger()
        self.assertEqual(len(rows), 1, rows)
        device = rows[0]["device_action"]
        self.assertEqual(device["reason"], "device_speaker_guard_required")
        self.assertEqual(device["reason_stage"], "guard")
        self.assertEqual(device["result_status"], "device_speaker_guard_required")
        self.assertFalse(device["outcome"] == "completed")

    def test_speaker_opt_in_alone_still_needs_presence(self) -> None:
        """Opt-in is not a bypass: without presence evidence the guard still holds."""
        answer = self.router.route(
            "device_set_property",
            {"device_id": _SPEAKER_OPT_IN, "property": "volume", "value": 10},
        )
        body = answer["result"]
        self.assertEqual(body["status"], "device_speaker_guard_required", body)
        self.assertFalse(body["executed"], body)
        self.assertEqual(self._records(), [])

    def test_speaker_read_is_allowed(self) -> None:
        """Reads are not gated, so the guard narrows writes only."""
        answer = self.router.route(
            "device_read_property", {"device_id": _SPEAKER, "property": "volume"}
        )
        self.assertEqual(answer["result"]["status"], "device_call_completed", answer)

    def test_dangerous_action_refused_without_contacting_device(self) -> None:
        answer = self.router.route(
            "device_run_action", {"device_id": _PHONE, "action": "unlock"}
        )
        body = answer["result"]
        self.assertEqual(body["status"], "device_action_dangerous_unavailable", body)
        self.assertFalse(body["executed"], body)
        self.assertEqual(body["reason_stage"], "danger", body)
        self.assertEqual(self._records(), [])

    def test_power_action_hard_denied_by_k0_policy(self) -> None:
        """A second, independent layer: K0 policy denies power verbs outright.

        ``shutdown`` never even reaches this surface, so the answer is a policy
        ``denied`` (not our own danger refusal) and no server is contacted.
        """
        answer = self.router.route(
            "device_run_action", {"device_id": _PHONE, "action": "shutdown"}
        )
        self.assertEqual(answer["status"], "denied", answer)
        self.assertEqual(answer["error"], "security_denied", answer)
        self.assertIn("deny_pattern:system_power", answer["policy"]["reasons"])
        self.assertEqual(self._records(), [])

    # ------------------------------------------- dangerous writes (round 5 #1)

    def test_power_off_write_is_refused_like_the_power_off_action(self) -> None:
        """``set_property power=off`` is the same door as the ``power_off`` action.

        Before the guard the write went through (fake server answered
        ``applied: true``) while the identical effect asked as an action was
        refused -- two locks on one door.
        """
        for property_name, value in (("power", "off"), ("lock", "unlocked")):
            with self.subTest(property=property_name, value=value):
                answer = self.router.route(
                    "device_set_property",
                    {"device_id": _PHONE, "property": property_name, "value": value},
                )
                body = answer["result"]
                self.assertEqual(
                    body["status"], "device_action_dangerous_unavailable", body
                )
                self.assertFalse(body["executed"], body)
                self.assertEqual(body["reason_stage"], "danger", body)
                self.assertEqual(body["property"], property_name, body)
                self.assertEqual(
                    self._records(), [], "a refused write must not reach the device"
                )

    def test_install_and_delete_writes_are_refused_before_contact(self) -> None:
        """``installed_apps=…`` / ``files=…`` install and delete just like actions."""
        for property_name, value in (
            ("installed_apps", ["com.example.app"]),
            ("files", []),
            ("storageFiles", ["/tmp/report.txt"]),
        ):
            with self.subTest(property=property_name):
                answer = self.router.route(
                    "device_set_property",
                    {"device_id": _PHONE, "property": property_name, "value": value},
                )
                body = answer["result"]
                self.assertEqual(
                    body["status"], "device_action_dangerous_unavailable", body
                )
                self.assertFalse(body["executed"], body)
                self.assertEqual(self._records(), [])

    def test_volume_write_still_succeeds_after_the_guard(self) -> None:
        """The control case: an ordinary write is not caught by the new guard."""
        answer = self.router.route(
            "device_set_property",
            {"device_id": _PHONE, "property": "volume", "value": 55},
        )
        body = answer["result"]
        self.assertEqual(body["status"], "device_call_completed", body)
        self.assertTrue(body["executed"], body)
        self.assertEqual(len(self._records()), 1)

    # ---------------------------------------- ledger value shape (round 5 #2)

    def test_ledger_never_records_the_written_value(self) -> None:
        """A credential-shaped value must not land in the mind ledger."""
        marker = "S3cret!pass-marker-8f21"
        answer = self.router.route(
            "device_set_property",
            {"device_id": _PHONE, "property": "note", "value": marker},
        )
        body = answer["result"]
        self.assertEqual(body["status"], "device_call_completed", body)
        self.assertTrue(body["executed"], body)
        # The device itself did receive the value; only the ledger must not.
        self.assertEqual(self._records()[0]["value"], marker)

        persisted = json.dumps(
            [row.get("payload") for row in self.store.entries("tool_call")],  # type: ignore[arg-type]
            ensure_ascii=False,
        )
        self.assertNotIn(marker, persisted, "the K0 ledger stores the written value")
        self.assertNotIn("S3cret", persisted, "the K0 ledger stores the written value")

        blob = json.dumps(marker, ensure_ascii=False, sort_keys=True).encode("utf-8")
        expected = "write:note<str,%dB,sha256:%s>" % (
            len(blob),
            hashlib.sha256(blob).hexdigest()[:8],
        )
        self.assertEqual(self._ledger()[0]["device_action"]["parameters"], expected)
        # Readable enough to debug: the property name and the shape are there.
        self.assertIn("write:note<str,", self._ledger()[0]["device_action"]["parameters"])

    # ---------------------------- executed/status invariant (round 5 #3)

    def test_non_object_call_result_is_unknown_and_not_executed(self) -> None:
        """A mock adapter returning a non-object must not read as success."""
        bridge = self.router._adapter("mcp")
        with mock.patch.object(bridge, "call_tool", return_value=[1, 2, 3]):
            answer = self.router.route("device_query_state", {"device_id": _PHONE})
        body = answer["result"]
        self.assertEqual(body["status"], "device_outcome_unknown", body)
        self.assertFalse(body["executed"], body)
        self.assertIn("non-object", body["detail"], body)
        self.assertEqual(self._records(), [], "the mocked call never reached the server")

    def test_non_dict_device_result_falls_back_to_not_executed(self) -> None:
        """The ``_device_action`` fallback keeps the invariant: not completed -> False."""
        with mock.patch.object(self.router, "_run_on_device", return_value="not-a-dict"):
            answer = self.router.route(
                "device_set_property",
                {"device_id": _PHONE, "property": "volume", "value": 55},
            )
        body = answer["result"]
        self.assertEqual(body["status"], "device_outcome_unknown", body)
        self.assertFalse(body["executed"], body)
        self.assertEqual(body["kind"], "write", body)

    # ------------------------------------------------------------- offline

    def test_offline_device_reports_unreachable(self) -> None:
        answer = self.router.route("device_query_state", {"device_id": _OFFLINE})
        body = answer["result"]
        self.assertEqual(body["status"], "device_unreachable", body)
        self.assertFalse(body["executed"], body)
        self.assertEqual(body["reason_stage"], "bridge", body)
        self.assertTrue(body["error"], "an unreachable device must say why")
        self.assertEqual(self._records(), [])
        self.assertEqual(self.router._device_registry().get(_OFFLINE)["status"], "unreachable")

        rows = self._ledger()
        device = rows[0]["device_action"]
        self.assertEqual(device["reason"], "device_unreachable")
        self.assertEqual(device["reason_stage"], "bridge")

    # ------------------------------------------------ unwired / not configured

    def test_disabled_flag_contacts_nothing(self) -> None:
        with mock.patch.dict(os.environ, {"JARVIS_DEVICE_ACTIONS": "off"}):
            answer = self.router.route("device_query_state", {"device_id": _PHONE})
        body = answer["result"]
        self.assertEqual(body["status"], "device_actions_disabled", body)
        self.assertFalse(body["executed"], body)
        self.assertEqual(body["reason_stage"], "config", body)
        self.assertIn("flag_off", body["detail"])
        self.assertEqual(self._records(), [], "disabled surface must not spawn a server")

    def test_device_registered_but_not_configured(self) -> None:
        answer = self.router.route("device_query_state", {"device_id": _UNLISTED})
        body = answer["result"]
        self.assertEqual(body["status"], "device_action_not_configured", body)
        self.assertFalse(body["executed"], body)
        self.assertEqual(self._records(), [])

    def test_unknown_device_is_refused_by_name(self) -> None:
        answer = self.router.route("device_query_state", {"device_id": "no-such-device"})
        body = answer["result"]
        self.assertEqual(body["status"], "device_action_not_configured", body)
        self.assertFalse(body["executed"], body)

    def test_missing_config_never_fakes_success(self) -> None:
        (self.data / "device_actions.json").unlink()
        answer = self.router.route("device_query_state", {"device_id": _PHONE})
        body = answer["result"]
        self.assertEqual(body["status"], "device_actions_disabled", body)
        self.assertIn("config_missing", body["detail"])
        self.assertFalse(body["executed"], body)

    # ------------------------------------------------ ledger shape / no forks

    def test_ledger_uses_the_k0_tool_call_row_only(self) -> None:
        self.router.route("device_query_state", {"device_id": _PHONE})
        categories = {
            row["category"] for row in self.store.entries(None)  # type: ignore[arg-type]
        }
        self.assertEqual(categories, {"tool_call"}, categories)
        audit = self._ledger()[0]
        for field in (
            "tool_name",
            "args",
            "status",
            "duration_ms",
            "device_action",
        ):
            self.assertIn(field, audit)
        for field in (
            "initiator",
            "device_id",
            "kind",
            "parameters",
            "result_status",
            "reason",
            "reason_stage",
            "outcome",
            "failure",
            "detail",
        ):
            self.assertIn(field, audit["device_action"])
        self.assertEqual(audit["device_action"]["kind"], "state")
        self.assertEqual(audit["device_action"]["device_id"], _PHONE)
        # Report evidence: the exact row persisted on the one K0 ledger.
        print(
            "LEDGER_ROW "
            + json.dumps(
                self.store.entries("tool_call")[0]["payload"], ensure_ascii=False
            )
        )


if __name__ == "__main__":
    unittest.main()
