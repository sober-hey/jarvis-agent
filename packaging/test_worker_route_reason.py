"""The worker-route rejection log must say *which* check failed.

Incident 2026-11-14: the daemon journal carried, eight times and from the very
first line of the log, only

    worker_model_rejected purpose=vision reason=RosterError

which is true of three very different faults (roster missing, route unregistered
or ambiguous, route key unavailable). Nothing in the product could distinguish
them afterwards, so the vision worker could not be repaired from evidence — only
by guessing.

These tests pin the new ``detail=`` field: our own fixed codes are surfaced, free
text from an unexpected exception never is.
"""

from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import patch

import product_config as pc


class TypeNameTests(unittest.TestCase):
    def test_reason_is_chosen_by_identity_never_by_name(self) -> None:
        """r3 finding 1: a class *name* is attacker-controlled text, so it is unused."""

        hostile = type("sk-live0123456789Error", (Exception,), {})
        self.assertEqual(pc._type_text(hostile()), "<error>")
        newline = type("Bad\nNameError", (Exception,), {})
        self.assertEqual(pc._type_text(newline()), "<error>")
        sneaky = type("Ab3dEf6hIj9kLm2nOp5qRs8tError", (Exception,), {})
        self.assertEqual(pc._type_text(sneaky()), "<error>")
        self.assertEqual(pc._type_text(RuntimeError("x")), "RuntimeError")
        self.assertEqual(pc._type_text(ValueError("x")), "ValueError")
        self.assertEqual(pc._type_text(KeyError("x")), "KeyError")

    def test_real_roster_error_is_named(self) -> None:
        import model_roster

        self.assertEqual(pc._type_text(model_roster.RosterError("route_key_unavailable")), "RosterError")

    def test_str_subclass_with_hostile_eq_never_escapes(self) -> None:
        """r2 finding 2: a hostile ``str`` message must not break the wrapper."""

        class Hostile(str):
            __hash__ = None  # type: ignore[assignment]

            def __eq__(self, other: object) -> bool:
                raise RuntimeError("boom")

        self.assertEqual(pc._purpose_text(Hostile("vision")), "<hidden>")
        for payload in ("roster_missing_or_model_empty", "sk-live-0123456789", "free text here"):
            result = pc._route_code(RuntimeError(Hostile(payload)))
            self.assertIn(result, pc._WORKER_ROUTE_CODES | {"<hidden>"}, payload)


class RouteCodeTests(unittest.TestCase):
    def test_only_the_ten_fixed_codes_pass(self) -> None:
        for code in sorted(pc._WORKER_ROUTE_CODES):
            self.assertEqual(pc._route_code(RuntimeError(code)), code)
        for hidden in (
            "Provider said: Bearer sk-secret",
            "sk_live_abcdef0123456789",  # lowercase+underscore: a key, not a code
            "roster_missing",  # prefix of a real code is still not a code
            "",
            "/Users/sober/x",
            "line1\nline2",
        ):
            self.assertEqual(pc._route_code(RuntimeError(hidden)), "<hidden>", hidden)

    def test_exception_whose_str_raises_is_still_hidden(self) -> None:
        class Hostile(RuntimeError):
            def __str__(self) -> str:
                raise ValueError("boom")

        self.assertEqual(pc._route_code(Hostile()), "<hidden>")

    def test_purpose_is_whitelisted(self) -> None:
        self.assertEqual(pc._purpose_text("vision"), "vision")
        for value in ("payload_slot", "VISION", "", None, 7):
            self.assertEqual(pc._purpose_text(value), "<hidden>", value)


class WorkerRouteRejectionTests(unittest.TestCase):
    def _reject(self, entry: object) -> tuple[str, str]:
        policy = {"models": {"vision": entry}}
        with self.assertLogs("product_config", level="WARNING") as logs:
            with self.assertRaises(pc.ConfigError):
                pc.worker_model_route(policy, "vision", "d", "p", root=Path("/nonexistent-root"))
        return " ".join(logs.output), "vision"

    def test_missing_roster_reports_its_own_code(self) -> None:
        text, _ = self._reject({"model": "qwen3.8-flash", "provider": "jarvis-dashscope"})
        self.assertIn("worker_model_rejected", text)
        self.assertIn("purpose=vision", text)
        self.assertIn("detail=", text)
        self.assertIn("roster_missing_or_model_empty", text)

    def test_unexpected_exception_text_is_never_logged(self) -> None:
        policy = {"models": {"vision": {"model": "qwen3.8-flash", "provider": "jarvis-dashscope"}}}
        with patch.object(pc, "_site_path", side_effect=RuntimeError("secret=/etc/jarvis/api.key")):
            with patch.dict("os.environ", {}, clear=True):
                with self.assertLogs("product_config", level="WARNING") as logs:
                    with self.assertRaises(pc.ConfigError):
                        pc.worker_model_route(policy, "vision", "d", "p", root=None)
        text = " ".join(logs.output)
        self.assertIn("detail=<hidden>", text)
        self.assertNotIn("api.key", text)
        self.assertNotIn("secret=", text)


if __name__ == "__main__":
    unittest.main()
