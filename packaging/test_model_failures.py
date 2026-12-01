"""Classification-table coverage for packaging/model_failures.py.

One example per code (BRAIN-001/ENG-004/ENG-003's acceptance criterion):
402/429/401/403/404/413/5xx via HTTP status, timeout/connection failure via
exception type, and the local/never-dispatched bucket via its profile. Also
locks in the safety invariant: only codes confirmed not to have executed get
their own backoff policy; timeout/network/unknown fall back to the original
30s-doubling-to-300s default so existing backoff-timing behavior is unchanged.
"""

from __future__ import annotations

import unittest

import model_failures


class ClassifyHttpStatusTests(unittest.TestCase):
    def test_each_named_status_maps_to_its_code(self) -> None:
        cases = {
            401: "key",
            403: "key",
            402: "allowance",
            429: "rate_limited",
            404: "model",
            413: "too_long",
            503: "busy",
            529: "busy",
            # May already have generated upstream: never "busy" (A2 review).
            500: "server_error",
            502: "server_error",
            504: "server_error",
            520: "server_error",
            521: "server_error",
            522: "server_error",
            523: "server_error",
            524: "server_error",
            599: "server_error",
        }
        for status, expected in cases.items():
            with self.subTest(status=status):
                self.assertEqual(model_failures.classify_http_status(status), expected)

    def test_unmapped_status_is_unknown(self) -> None:
        for status in (100, 200, 301, 400, 422, 451):
            with self.subTest(status=status):
                self.assertEqual(model_failures.classify_http_status(status), "unknown")


class ClassifyExceptionTests(unittest.TestCase):
    """Mirrors chat_entry's duck-typed status_code detection, without its deps."""

    class FakeAPIStatusError(Exception):
        def __init__(self, status_code: int, message: str = "provider body") -> None:
            super().__init__(message)
            self.status_code = status_code

    def test_status_code_duck_typing_delegates_to_http_classification(self) -> None:
        for status, expected in ((402, "allowance"), (429, "rate_limited"), (401, "key")):
            with self.subTest(status=status):
                self.assertEqual(
                    model_failures.classify_exception(self.FakeAPIStatusError(status)), expected
                )

    def test_bool_status_code_is_not_treated_as_int_status(self) -> None:
        # bool is an int subclass in Python; must not be misread as HTTP 1/0.
        self.assertEqual(model_failures.classify_exception(self.FakeAPIStatusError(True)), "unknown")

    def test_400_with_context_length_wording_is_too_long(self) -> None:
        exc = self.FakeAPIStatusError(400, "maximum context length exceeded")
        self.assertEqual(model_failures.classify_exception(exc), "too_long")

    def test_plain_400_without_markers_is_unknown(self) -> None:
        exc = self.FakeAPIStatusError(400, "malformed request")
        self.assertEqual(model_failures.classify_exception(exc), "unknown")

    def test_timeout_error_is_timeout(self) -> None:
        self.assertEqual(model_failures.classify_exception(TimeoutError("deadline")), "timeout")

    def test_connection_error_is_network(self) -> None:
        self.assertEqual(
            model_failures.classify_exception(ConnectionError("refused")), "network"
        )

    def test_generic_exception_is_unknown(self) -> None:
        self.assertEqual(model_failures.classify_exception(RuntimeError("??")), "unknown")

    def test_classification_never_echoes_message_text(self) -> None:
        secret = "sk-should-never-appear-in-a-code"  # fake fixture value (not a real credential)
        exc = self.FakeAPIStatusError(402, secret)
        code = model_failures.classify_exception(exc)
        self.assertNotIn(secret, code)
        self.assertEqual(code, "allowance")


class ProfileSemanticsTests(unittest.TestCase):
    """dispatched/retryable_after for every code, including local_invalid."""

    ALL_CODES = (
        "key",
        "allowance",
        "rate_limited",
        "busy",
        "model",
        "too_long",
        "server_error",
        "timeout",
        "network",
        "local_invalid",
        "unknown",
    )

    def test_every_code_has_a_profile(self) -> None:
        for code in self.ALL_CODES:
            with self.subTest(code=code):
                entry = model_failures.profile(code)
                self.assertEqual(entry.code, code)

    def test_local_invalid_never_left_this_process(self) -> None:
        # ENG-003: the one code that is NOT a provider round trip.
        self.assertFalse(model_failures.PROFILES["local_invalid"].dispatched)

    def test_every_other_code_may_have_reached_the_provider(self) -> None:
        for code in self.ALL_CODES:
            if code == "local_invalid":
                continue
            with self.subTest(code=code):
                self.assertTrue(model_failures.PROFILES[code].dispatched)

    def test_only_confirmed_outcomes_carry_their_own_retry_policy(self) -> None:
        # Safety invariant: ambiguous outcomes (may have reached the provider,
        # true result unknown) must not get an independent backoff here.
        for code in ("timeout", "network", "unknown", "server_error"):
            with self.subTest(code=code):
                self.assertIsNone(model_failures.PROFILES[code].retryable_after)
        for code in ("key", "allowance", "rate_limited", "busy", "model", "too_long", "local_invalid"):
            with self.subTest(code=code):
                self.assertIsNotNone(model_failures.PROFILES[code].retryable_after)

    def test_unknown_code_string_falls_back_to_unknown_profile(self) -> None:
        self.assertIs(model_failures.profile("not-a-real-code"), model_failures.PROFILES["unknown"])
        self.assertIs(model_failures.profile(None), model_failures.PROFILES["unknown"])

    def test_local_invalid_constant_matches_registry_key(self) -> None:
        self.assertEqual(model_failures.LOCAL_INVALID, "local_invalid")
        self.assertIn(model_failures.LOCAL_INVALID, model_failures.PROFILES)


class BackoffSecondsTests(unittest.TestCase):
    def test_default_sequence_is_unchanged_for_uncoded_failures(self) -> None:
        # Must match the pre-existing daemon_wiring sequence exactly: any
        # caller without one of the new codes (None, or an unrecognised
        # string) keeps today's 30/60/120/240/300... timing.
        delays = [model_failures.backoff_seconds(None, failures) for failures in range(1, 8)]
        self.assertEqual(delays, [30.0, 60.0, 120.0, 240.0, 300.0, 300.0, 300.0])

    def test_timeout_network_and_unknown_use_the_default_sequence_too(self) -> None:
        for code in ("timeout", "network", "unknown", "server_error"):
            with self.subTest(code=code):
                delays = [model_failures.backoff_seconds(code, failures) for failures in range(1, 6)]
                self.assertEqual(delays, [30.0, 60.0, 120.0, 240.0, 300.0])

    def test_allowance_escalates_further_than_the_default_before_capping(self) -> None:
        delays = [model_failures.backoff_seconds("allowance", failures) for failures in range(1, 8)]
        self.assertEqual(delays[:5], [30.0, 60.0, 120.0, 240.0, 480.0])
        self.assertEqual(delays[-1], 1800.0)

    def test_key_and_model_and_too_long_share_the_allowance_ceiling(self) -> None:
        for code in ("key", "model", "too_long"):
            with self.subTest(code=code):
                self.assertEqual(model_failures.backoff_seconds(code, 20), 1800.0)

    def test_rate_limited_caps_at_ten_minutes(self) -> None:
        self.assertEqual(model_failures.backoff_seconds("rate_limited", 20), 600.0)

    def test_self_evaluate_table_invariants_hold(self) -> None:
        report = model_failures.self_evaluate()
        self.assertTrue(report["ok"], report["checks"])

    def test_busy_caps_at_the_default_five_minutes(self) -> None:
        self.assertEqual(model_failures.backoff_seconds("busy", 20), 300.0)

    def test_local_invalid_escalates_on_a_short_ladder_then_caps(self) -> None:
        # Confirmed never dispatched -- the first retry stays fast (5s) since
        # a one-shot local hiccup may already be gone; repeated failures are
        # evidence of a resident bug, so pacing backs off hard (15s, 60s)
        # rather than busy-looping at 5s forever (~17k attempts/day). It caps
        # at 300s -- the same ceiling as the ambiguous/default codes, not the
        # 1800s allowance-style ceiling -- since this is never a provider
        # outage.
        delays = [model_failures.backoff_seconds("local_invalid", failures) for failures in range(1, 6)]
        self.assertEqual(delays, [5.0, 15.0, 60.0, 300.0, 300.0])
        for failures in (10, 50):
            with self.subTest(failures=failures):
                self.assertEqual(model_failures.backoff_seconds("local_invalid", failures), 300.0)

    def test_failures_below_one_do_not_crash_or_go_negative(self) -> None:
        self.assertEqual(model_failures.backoff_seconds(None, 0), 30.0)
        self.assertGreaterEqual(model_failures.backoff_seconds("allowance", -5), 0.0)


if __name__ == "__main__":
    unittest.main()
