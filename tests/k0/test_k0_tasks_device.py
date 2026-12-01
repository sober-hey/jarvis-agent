"""``device.command`` / ``device.receipt`` positive and negative controls.

Positives: in shadow the envelope is frozen, written inside the job's private
directory and appended to the device ledger, while the relay is never called; a
promoted kind sends exactly once through the injected relay and records
``delivered``; a receipt advances the ledger ``queued -> delivered -> receipted``
and lands next to the envelope; revocation by a server-side actor is accepted.

Negatives: a command outside the allowlist, unknown/missing/oversized params, a
bad device id, an undeclared-network request and a hostile ``ttl_s`` are refused
at submit; a shadow job cannot reach the relay; an active job without a relay
fails without a sent envelope; a relay failure is ``delivery_failed`` with the
effect marked; a repeated id neither re-sends nor accepts a different payload; a
canceled job leaves no envelope; the device ledger tables refuse updates; a
foreign envelope id, an impossible transition, a device-side revocation, a late
``delivered`` and an early ``expired`` are all refused without touching the
ledger.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import pathlib
import sqlite3
import tempfile
import unittest
from unittest import mock

from jarvis.k0.tasks import TaskRunner
from jarvis.k0.tasks import kinds as kinds_mod
from jarvis.k0.tasks.errors import TaskRejected
from jarvis.k0.tasks.handlers import device_command, device_receipt

SUCCEEDED = "SUCCEEDED"
FAILED = "FAILED"
CANCELED = "CANCELED"
REJECTED = "REJECTED"


def job_id(suffix: str) -> str:
    value = f"k0t-dev-{suffix}"
    assert 8 <= len(value) <= 64, value
    return value


def command_payload(
    suffix: str,
    *,
    command: str = "notify",
    params: dict | None = None,
    device_id: str = "sir-mac",
    ttl_s: int | None = None,
    origin: dict | None = None,
) -> dict:
    body: dict = {
        "job_id": job_id(suffix),
        "kind": "device.command",
        "params": {"device_id": device_id, "command": command},
        "origin": origin if origin is not None else {"actor": "hermes", "turn_id": "turn-1"},
    }
    if params is not None:
        body["params"]["params"] = params
    if ttl_s is not None:
        body["params"]["ttl_s"] = ttl_s
    return body


class FakeRelay:
    """Stand-in for the iMessage relay: records envelopes, never sends."""

    def __init__(self, *, ok: bool = True, raise_exc: Exception | None = None):
        self.ok = ok
        self.raise_exc = raise_exc
        self.sent: list[dict] = []

    def send(self, envelope: dict) -> dict:
        self.sent.append(envelope)
        if self.raise_exc is not None:
            raise self.raise_exc
        return {"ok": self.ok, "relay_id": "relay-1", "channel": "imessage"}


class DeviceTestBase(unittest.TestCase):
    relay: FakeRelay

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.relay = FakeRelay()
        # device.command 会读「受保护路径清单」（生产上是
        # /usr/local/etc/jarvis-k0/protected_roots.txt，由部署创建）。
        # 开发机上没有这个文件 → 每条用例都变成 protected_roots_unavailable，
        # 测的根本不是它们声称要测的东西。这里给它一个空的临时清单（= 不额外受限）。
        self._roots_file = self.root / "protected_roots.txt"
        self._roots_file.write_text("", encoding="utf-8")
        self._env = mock.patch.dict(
            os.environ, {"JARVIS_K0_PROTECTED_ROOTS_FILE": str(self._roots_file)}
        )
        self._env.start()
        self.addCleanup(self._env.stop)
        self.runner = TaskRunner(self.root, delivery=self.relay)
        self.shadow = self.root / "workspace" / "shadow"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # -- helpers -------------------------------------------------------
    def submit(self, payload: dict) -> dict:
        return self.runner.submit(payload, actor="hermes")

    def submit_and_run(self, payload: dict) -> dict:
        self.submit(payload)
        return self.runner.run(payload["job_id"], actor="runner")

    def envelope_path(self, jid: str) -> pathlib.Path:
        shadow = self.shadow / jid / "envelope.json"
        return shadow if shadow.exists() else self.root / "workspace" / jid / "envelope.json"

    def ledger(self, envelope_id: str) -> dict | None:
        return self.runner.journal.device_command(envelope_id)

    def ledger_events(self, envelope_id: str) -> list[str]:
        record = self.ledger(envelope_id)
        return [event["event"] for event in record["events"]] if record else []

    def assert_rejected(self, payload: dict, code: str) -> dict:
        with self.assertRaises(TaskRejected) as caught:
            self.submit(payload)
        self.assertEqual(caught.exception.code, code)
        row = self.runner.journal.get(payload["job_id"])
        self.assertIsNotNone(row, "a refused request must still be journalled")
        self.assertEqual(row["state"], REJECTED)
        return row


class DeviceCommandTest(DeviceTestBase):
    def test_shadow_envelope_is_frozen_and_never_sent(self) -> None:
        view = self.submit_and_run(
            command_payload("shadow", params={"title": "hi", "body": "there"})
        )

        self.assertEqual(view["state"], SUCCEEDED)
        self.assertEqual(view["result"]["delivery"], "suppressed_shadow")
        self.assertEqual(view["result"]["release"], "shadow")
        self.assertEqual(self.relay.sent, [], "a shadow envelope must never reach the relay")

        path = self.envelope_path(job_id("shadow"))
        self.assertTrue(path.is_file())
        envelope = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(envelope["protocol"], "k0.device.v1")
        self.assertEqual(envelope["device_id"], "sir-mac")
        self.assertEqual(envelope["command"], "notify")
        self.assertEqual(envelope["params"], {"title": "hi", "body": "there"})
        self.assertEqual(envelope["effects"], ["device.ui.notify"])
        self.assertEqual(envelope["origin"]["actor"], "hermes")
        self.assertEqual(envelope["deadline_ms"] - envelope["issued_ms"], 300 * 1000)
        expected = hashlib.sha256(
            json.dumps(
                {
                    "job_id": envelope["job_id"],
                    "device_id": envelope["device_id"],
                    "command": envelope["command"],
                    "params": envelope["params"],
                    "deadline_ms": envelope["deadline_ms"],
                },
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()
        self.assertEqual(envelope["canonical_sha256"], expected)
        self.assertEqual(
            envelope["envelope_id"],
            device_command.envelope_id_for(
                job_id("shadow"), "sir-mac", "notify", {"title": "hi", "body": "there"}
            ),
        )

        record = self.ledger(envelope["envelope_id"])
        self.assertIsNotNone(record)
        self.assertEqual(record["state"], "queued")
        self.assertEqual(record["job_id"], job_id("shadow"))
        self.assertEqual(record["envelope_sha256"], envelope["canonical_sha256"])
        self.assertEqual(self.ledger_events(envelope["envelope_id"]), ["queued"])

    def test_active_kind_sends_exactly_once(self) -> None:
        promoted = dataclasses.replace(kinds_mod.KINDS["device.command"], release=kinds_mod.ACTIVE)
        with mock.patch.dict(kinds_mod.KINDS, {"device.command": promoted}):
            view = self.submit_and_run(command_payload("active", command="clipboard.read"))

        self.assertEqual(view["state"], SUCCEEDED)
        self.assertEqual(view["result"]["delivery"], "sent")
        self.assertEqual(len(self.relay.sent), 1)
        self.assertEqual(self.relay.sent[0]["command"], "clipboard.read")
        envelope_id = view["result"]["envelope_id"]
        self.assertEqual(self.ledger_events(envelope_id), ["queued", "delivered"])
        record = self.ledger(envelope_id)
        self.assertEqual(record["state"], "delivered")

    def test_active_kind_without_relay_fails_but_keeps_the_envelope(self) -> None:
        promoted = dataclasses.replace(kinds_mod.KINDS["device.command"], release=kinds_mod.ACTIVE)
        self.runner.delivery = None
        payload = command_payload("norelay", command="volume.set", params={"level": 30})
        with mock.patch.dict(kinds_mod.KINDS, {"device.command": promoted}):
            view = self.submit_and_run(payload)

        self.assertEqual(view["state"], FAILED)
        self.assertEqual(view["error_code"], "relay_unavailable")
        self.assertIsNone(view["result"])
        self.assertTrue(self.envelope_path(payload["job_id"]).is_file())
        commands = self.runner.journal.device_commands()
        self.assertEqual(len(commands), 1)
        self.assertEqual(commands[0]["state"], "queued")

    def test_relay_failure_is_a_real_failure_with_effect(self) -> None:
        promoted = dataclasses.replace(kinds_mod.KINDS["device.command"], release=kinds_mod.ACTIVE)
        self.relay.raise_exc = OSError("imessage down")
        with mock.patch.dict(kinds_mod.KINDS, {"device.command": promoted}):
            view = self.submit_and_run(command_payload("relayfail", command="clipboard.read"))

        self.assertEqual(view["state"], FAILED)
        self.assertEqual(view["error_code"], "delivery_failed")
        self.assertEqual(view["effect_applied"], 1)
        commands = self.runner.journal.device_commands()
        self.assertEqual([row["state"] for row in commands], ["queued"])

    def test_unknown_command_is_refused_at_submit(self) -> None:
        for bad in ("shell.exec", "osascript", "app.activateAnything", ""):
            with self.subTest(command=bad):
                payload = command_payload(f"badcmd{abs(hash(bad)) % 10000}", command=bad)
                row = self.assert_rejected(payload, "unknown_command")
                self.assertIn("not allowlisted", row["error_detail"])
        self.assertEqual(self.runner.journal.device_commands(), [])
        self.assertFalse(self.shadow.exists() and any(self.shadow.iterdir()))

    def test_parameter_rules_are_enforced(self) -> None:
        cases = [
            ({"unknown": 1}, "unknown_command_param"),
            ({"title": "only-title"}, "missing_command_param"),
            ({"title": "x" * (device_command.MAX_TITLE + 1), "body": "b"}, "invalid_command_param"),
            ({"title": "nul\x00", "body": "b"}, "invalid_command_param"),
            ({"title": "t", "body": "b", "extra": 1}, "unknown_command_param"),
        ]
        for index, (params, code) in enumerate(cases):
            with self.subTest(params=params):
                self.assert_rejected(command_payload(f"param{index}", params=params), code)

    def test_url_bundle_display_and_level_bounds(self) -> None:
        cases = [
            (
                {"command": "open_url", "params": {"url": "file:///etc/passwd"}},
                "invalid_command_param",
            ),
            ({"command": "open_url", "params": {"url": "https://example.com"}}, None),
            (
                {"command": "app.activate", "params": {"bundle_id": "../evil"}},
                "invalid_command_param",
            ),
            ({"command": "app.activate", "params": {"bundle_id": "com.apple.Safari"}}, None),
            ({"command": "screenshot", "params": {"display": 5}}, "invalid_command_param"),
            ({"command": "screenshot", "params": {"display": True}}, "invalid_command_param"),
            ({"command": "screenshot", "params": {"display": 1}}, None),
            ({"command": "volume.set", "params": {"level": 101}}, "invalid_command_param"),
            ({"command": "volume.set", "params": {"level": 0}}, None),
        ]
        for index, (spec, code) in enumerate(cases):
            with self.subTest(spec=spec):
                payload = command_payload(
                    f"bounds{index}", command=spec["command"], params=spec["params"]
                )
                if code is None:
                    self.submit_and_run(payload)
                    self.assertEqual(self.runner.journal.get(payload["job_id"])["state"], SUCCEEDED)
                else:
                    self.assert_rejected(payload, code)

    def test_envelope_limits_and_declared_network(self) -> None:
        ok_params = {"title": "t", "body": "b"}
        self.assert_rejected(command_payload("bigttl", params=ok_params, ttl_s=0), "invalid_ttl")
        self.assert_rejected(
            command_payload("bigttl2", params=ok_params, ttl_s=device_command.MAX_TTL_S + 1),
            "invalid_ttl",
        )
        self.assert_rejected(
            command_payload("ttlbool", params=ok_params, ttl_s=True), "invalid_ttl"
        )
        self.assert_rejected(command_payload("devid", device_id="Sir Mac"), "invalid_device_id")
        self.assert_rejected(command_payload("devid2", device_id="ab"), "invalid_device_id")
        payload = command_payload("netw")
        payload["network"] = True
        self.assert_rejected(payload, "network_not_supported")
        payload = command_payload("noparams", command="notify")
        payload["params"]["params"] = {"title": "t"}
        self.assert_rejected(payload, "missing_command_param")

    def test_repeated_id_is_idempotent_and_conflict_is_refused(self) -> None:
        payload = command_payload("dupe", command="clipboard.read")
        first = self.submit_and_run(payload)
        replay = self.submit(payload)
        self.assertEqual(replay["state"], first["state"])
        self.assertEqual(replay["job_id"], first["job_id"])
        self.assertEqual(len(self.runner.journal.device_commands()), 1)
        self.assertEqual(len(self.relay.sent) if self.relay.sent else 0, 0)

        conflicting = command_payload("dupe", command="volume.set", params={"level": 10})
        with self.assertRaises(TaskRejected) as caught:
            self.submit(conflicting)
        self.assertEqual(caught.exception.code, "request_conflict")
        self.assertEqual(len(self.runner.journal.device_commands()), 1)

    def test_cancel_before_start_leaves_no_envelope(self) -> None:
        payload = command_payload("cancel", command="clipboard.read")
        self.submit(payload)
        self.runner.cancel(payload["job_id"], reason="sir changed his mind", actor="sir")
        view = self.runner.run(payload["job_id"], actor="runner")
        self.assertEqual(view["state"], CANCELED)
        self.assertFalse(self.envelope_path(payload["job_id"]).exists())
        self.assertEqual(self.runner.journal.device_commands(), [])
        self.assertEqual(self.relay.sent, [])

    def test_device_ledger_is_append_only(self) -> None:
        view = self.submit_and_run(command_payload("append", command="clipboard.read"))
        database = self.root / "journal" / "k0_tasks.sqlite3"
        connection = sqlite3.connect(database)
        try:
            with self.assertRaises(sqlite3.DatabaseError):
                connection.execute("UPDATE k0_device_commands SET command = 'notify'")
            connection.rollback()
            with self.assertRaises(sqlite3.DatabaseError):
                connection.execute("DELETE FROM k0_device_command_events")
            connection.rollback()
        finally:
            connection.close()
        record = self.ledger(view["result"]["envelope_id"])
        self.assertEqual(record["command"], "clipboard.read")


class DeviceReceiptTest(DeviceTestBase):
    def issued(
        self, suffix: str = "cmd", *, command: str = "clipboard.read", ttl_s: int = 300
    ) -> dict:
        payload = command_payload(suffix, command=command, ttl_s=ttl_s)
        view = self.submit_and_run(payload)
        self.assertEqual(view["state"], SUCCEEDED, view)
        return view["result"]

    def receipt_payload(
        self,
        suffix: str,
        envelope_id: str,
        state: str,
        *,
        origin: dict | None = None,
        detail: dict | None = None,
    ) -> dict:
        payload = {
            "job_id": job_id(suffix),
            "kind": "device.receipt",
            "params": {"envelope_id": envelope_id, "state": state},
            "origin": origin if origin is not None else {"actor": "sir-mac", "turn_id": "turn-9"},
        }
        if detail is not None:
            payload["params"]["detail"] = detail
        return payload

    def test_receipt_advances_ledger_and_writes_next_to_envelope(self) -> None:
        result = self.issued()
        envelope_id = result["envelope_id"]
        files_before = {p for p in (self.root / "workspace").rglob("*") if p.is_file()}

        delivered = self.submit_and_run(self.receipt_payload("r1", envelope_id, "delivered"))
        self.assertEqual(delivered["state"], SUCCEEDED)
        self.assertEqual(delivered["result"]["previous_state"], "queued")
        self.assertEqual(delivered["result"]["state"], "delivered")
        receipt_file = self.shadow / job_id("r1") / "receipts" / f"{envelope_id}.delivered.json"
        self.assertTrue(receipt_file.is_file())
        self.assertEqual(self.ledger_events(envelope_id), ["queued", "delivered"])
        record = self.ledger(envelope_id)
        self.assertEqual(record["state"], "delivered")

        receipted = self.submit_and_run(
            self.receipt_payload("r2", envelope_id, "receipted", detail={"bytes": 12})
        )
        self.assertEqual(receipted["state"], SUCCEEDED)
        self.assertEqual(self.ledger(envelope_id)["state"], "receipted")
        self.assertEqual(self.ledger_events(envelope_id), ["queued", "delivered", "receipted"])
        events = self.ledger(envelope_id)["events"]
        self.assertEqual(events[-1]["detail"], {"bytes": 12})
        self.assertEqual(events[-1]["actor"], "device:sir-mac")

        files_after = {p for p in (self.root / "workspace").rglob("*") if p.is_file()}
        new_files = files_after - files_before
        self.assertTrue(new_files)
        for path in new_files:
            self.assertTrue(
                str(path).startswith(str(self.shadow)),
                f"{path} escaped the shadow tree",
            )

    def test_foreign_envelope_is_refused(self) -> None:
        self.issued()
        payload = self.receipt_payload("foreign", "env-" + "0" * 24, "delivered")
        view = self.submit_and_run(payload)
        self.assertEqual(view["state"], FAILED)
        self.assertEqual(view["error_code"], "envelope_unknown")
        self.assertFalse((self.shadow / job_id("foreign")).joinpath("receipts").exists())

    def test_impossible_transition_and_terminal_state(self) -> None:
        result = self.issued()
        envelope_id = result["envelope_id"]
        skipped = self.submit_and_run(self.receipt_payload("skip", envelope_id, "receipted"))
        self.assertEqual(skipped["state"], FAILED)
        self.assertEqual(skipped["error_code"], "invalid_transition")
        self.assertEqual(self.ledger_events(envelope_id), ["queued"])

        self.submit_and_run(self.receipt_payload("done1", envelope_id, "failed"))
        again = self.submit_and_run(
            self.receipt_payload("done2", envelope_id, "revoked", origin={"actor": "hermes"})
        )
        self.assertEqual(again["state"], FAILED)
        self.assertEqual(again["error_code"], "envelope_terminal")
        self.assertEqual(self.ledger_events(envelope_id), ["queued", "failed"])

    def test_receipt_validation_refuses_bad_shapes(self) -> None:
        result = self.issued()
        envelope_id = result["envelope_id"]
        cases = [
            (
                {
                    "job_id": job_id("badstate"),
                    "kind": "device.receipt",
                    "params": {"envelope_id": envelope_id, "state": "run"},
                },
                "invalid_state",
            ),
            (
                {
                    "job_id": job_id("badid"),
                    "kind": "device.receipt",
                    "params": {"envelope_id": "../../etc/passwd", "state": "delivered"},
                },
                "invalid_envelope_id",
            ),
            (
                {
                    "job_id": job_id("baddetail"),
                    "kind": "device.receipt",
                    "params": {
                        "envelope_id": envelope_id,
                        "state": "delivered",
                        "detail": {str(i): i for i in range(device_receipt.MAX_DETAIL + 1)},
                    },
                },
                "invalid_detail",
            ),
            (
                {
                    "job_id": job_id("badparam"),
                    "kind": "device.receipt",
                    "params": {"envelope_id": envelope_id, "state": "delivered", "path": "/tmp/x"},
                },
                "unknown_param",
            ),
        ]
        for payload, code in cases:
            with self.subTest(code=code):
                self.assert_rejected(payload, code)
        self.assertEqual(self.ledger_events(envelope_id), ["queued"])

    def test_device_cannot_revoke(self) -> None:
        result = self.issued()
        envelope_id = result["envelope_id"]
        view = self.submit_and_run(
            self.receipt_payload(
                "devrevoke", envelope_id, "revoked", origin={"actor": "device:sir-mac"}
            )
        )
        self.assertEqual(view["state"], FAILED)
        self.assertEqual(view["error_code"], "revocation_not_authorized")
        self.assertEqual(self.ledger(envelope_id)["state"], "queued")

        server = self.submit_and_run(
            self.receipt_payload("sirrevoke", envelope_id, "revoked", origin={"actor": "sir"})
        )
        self.assertEqual(server["state"], SUCCEEDED)
        events = self.ledger(envelope_id)["events"]
        self.assertEqual(events[-1]["event"], "revoked")
        self.assertEqual(events[-1]["actor"], "sir")

    def test_deadline_rules(self) -> None:
        result = self.issued("dl", ttl_s=60)
        envelope_id = result["envelope_id"]
        record = self.ledger(envelope_id)
        deadline = int(record["deadline_ms"])

        with mock.patch.object(device_receipt, "_now_ms", return_value=deadline - 1):
            early = self.submit_and_run(self.receipt_payload("early", envelope_id, "expired"))
        self.assertEqual(early["state"], FAILED)
        self.assertEqual(early["error_code"], "not_expired")
        self.assertEqual(self.ledger(envelope_id)["state"], "queued")

        with mock.patch.object(device_receipt, "_now_ms", return_value=deadline + 1):
            late = self.submit_and_run(self.receipt_payload("late", envelope_id, "delivered"))
        self.assertEqual(late["state"], FAILED)
        self.assertEqual(late["error_code"], "envelope_expired")
        self.assertEqual(self.ledger(envelope_id)["state"], "queued")

        with mock.patch.object(device_receipt, "_now_ms", return_value=deadline + 1):
            expired = self.submit_and_run(self.receipt_payload("exp", envelope_id, "expired"))
        self.assertEqual(expired["state"], SUCCEEDED)
        self.assertEqual(self.ledger(envelope_id)["state"], "expired")
        self.assertEqual(self.ledger_events(envelope_id), ["queued", "expired"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
