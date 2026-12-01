"""Tests for spend_executor: the rules, not the transfer.

The transfer itself cannot be exercised without money in the account, so the
tests pin what can go wrong *before* money moves: disabled config, unknown payee,
over-cap amount, dry-run honesty, and the mapping of failures to
charge_failed / charge_unknown.
"""

import json
import tempfile
import unittest
from pathlib import Path

import spend_executor as ex


class Driver:
    def __init__(self, *, reference="REF-1", error=None, session_error=None):
        self.calls = []
        self.reference = reference
        self.error = error
        self.session_error = session_error

    def ensure_session(self, allow_login=True):
        if self.session_error:
            raise self.session_error
        return True

    def transfer(self, payee, amount_cents, note):
        if self.error:
            raise self.error
        self.calls.append((payee, amount_cents, note))
        return self.reference


def instruction(**over):
    base = {"amount_cents": 2850, "payee_name": "小王便利店", "note_code": "JV-0007"}
    base.update(over)
    return base


class ConfigCase(unittest.TestCase):
    def test_missing_file_means_disabled(self):
        config = ex.load_config(Path("/nonexistent/executor.json"))
        self.assertFalse(config.enabled)
        self.assertEqual(config.payees, tuple())

    def test_reads_payees_and_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "executor.json"
            path.write_text(json.dumps({"enabled": True,
                                        "allowed_payees": ["小王便利店"],
                                        "max_single_cents": 5000,
                                        "dry_run": False}))
            config = ex.load_config(path)
            self.assertTrue(config.enabled)
            self.assertEqual(config.payees, ("小王便利店",))
            self.assertEqual(config.max_single_cents, 5000)
            self.assertFalse(config.dry_run)

    def test_cap_cannot_be_raised_above_the_hard_ceiling(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "executor.json"
            path.write_text(json.dumps({"enabled": True, "allowed_payees": ["a"],
                                        "max_single_cents": 10_000_000}))
            self.assertEqual(ex.load_config(path).max_single_cents, ex.MAX_SINGLE_CENTS)

    def test_bad_shapes_are_refused(self):
        for body in ('{"allowed_payees": "x"}', "[]", "not json"):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "executor.json"
                path.write_text(body)
                with self.assertRaises(ex.ExecutorError):
                    ex.load_config(path)

    def test_allows_matrix(self):
        config = ex.ExecutorConfig(enabled=True, payees=("小王便利店",),
                                   max_single_cents=5000)
        self.assertEqual(config.allows("小王便利店", 2850), (True, ""))
        self.assertEqual(config.allows("别人", 2850), (False, "payee_not_allowed"))
        self.assertEqual(config.allows("小王便利店", 0), (False, "amount_invalid"))
        self.assertEqual(config.allows("小王便利店", 5001),
                         (False, "amount_over_single_cap"))
        self.assertEqual(ex.ExecutorConfig().allows("小王便利店", 1)[1],
                         "executor_disabled")


class ChargeCase(unittest.TestCase):
    def executor(self, driver, **config):
        base = dict(enabled=True, payees=("小王便利店",), max_single_cents=5000,
                    dry_run=False)
        base.update(config)
        return ex.AlipayExecutor(ex.ExecutorConfig(**base), lambda: driver)

    def test_happy_path_returns_charged_with_reference(self):
        driver = Driver()
        outcome = self.executor(driver).charge("spend-1", instruction())
        self.assertEqual(outcome, "charged")
        self.assertEqual(driver.calls, [("小王便利店", 2850, "JV-0007")])

    def test_disabled_executor_refuses_and_does_not_touch_the_browser(self):
        driver = Driver()
        outcome = ex.AlipayExecutor(ex.ExecutorConfig(), lambda: driver).charge(
            "spend-1", instruction())
        self.assertEqual(outcome, "charge_failed")
        self.assertEqual(driver.calls, [])

    def test_payee_not_allowed_refuses(self):
        driver = Driver()
        outcome = ex.AlipayExecutor(
            ex.ExecutorConfig(enabled=True, payees=("别人",), dry_run=False),
            lambda: driver).charge("spend-1", instruction())
        self.assertEqual(outcome, "charge_failed")
        self.assertEqual(driver.calls, [])

    def test_over_cap_refuses(self):
        driver = Driver()
        executor = ex.AlipayExecutor(
            ex.ExecutorConfig(enabled=True, payees=("小王便利店",),
                              max_single_cents=1000, dry_run=False),
            lambda: driver)
        self.assertEqual(executor.charge("spend-1", instruction()), "charge_failed")
        self.assertEqual(driver.calls, [])

    def test_dry_run_never_claims_a_charge(self):
        driver = Driver()
        outcome = self.executor(driver, dry_run=True).charge("spend-1", instruction())
        self.assertEqual(outcome, "charge_failed")
        self.assertEqual(driver.calls, [], "dry run must not transfer")

    def test_transfer_exception_is_unknown_not_failed(self):
        driver = Driver(error=RuntimeError("network"))
        self.assertEqual(self.executor(driver).charge("spend-1", instruction()),
                         "charge_unknown")

    def test_missing_reference_is_unknown(self):
        driver = Driver(reference="")
        self.assertEqual(self.executor(driver).charge("spend-1", instruction()),
                         "charge_unknown")

    def test_session_problem_is_unknown(self):
        driver = Driver(session_error=RuntimeError("not logged in"))
        self.assertEqual(self.executor(driver).charge("spend-1", instruction()),
                         "charge_unknown")

    def test_execute_matches_the_ledger_protocol(self):
        """The ledger calls execute(execution_key, order).

        A missing execute() would raise AttributeError inside the ledger and be
        recorded as charge_unknown - money never moves and every request looks
        crashed - so this shape is pinned explicitly.
        """
        driver = Driver()
        order = {"spend_id": "spend-1", "execution_key": "ek-1",
                 "amount_cents": 2850, "currency": "CNY",
                 "payee": {"name": "小王便利店", "platform": "alipay",
                           "account_hint": "8888"},
                 "quote_cap_cents": 5000}
        self.assertEqual(self.executor(driver).execute("ek-1", order), "charged")
        self.assertEqual(driver.calls, [("小王便利店", 2850, "")])

    def test_execute_refuses_payee_outside_the_whitelist(self):
        driver = Driver()
        order = {"spend_id": "spend-1", "amount_cents": 2850,
                 "payee": {"name": "别人"}, "quote_cap_cents": 5000}
        self.assertEqual(self.executor(driver).execute("ek-1", order), "charge_failed")
        self.assertEqual(driver.calls, [])

    def test_dry_run_alerts_instead_of_pretending(self):
        alerts = []
        driver = Driver()
        executor = ex.AlipayExecutor(
            ex.ExecutorConfig(enabled=True, payees=("小王便利店",), dry_run=True),
            lambda: driver, alert=lambda t, b: alerts.append(t))
        self.assertEqual(executor.charge("spend-1", instruction()), "charge_failed")
        self.assertEqual(len(alerts), 1)

    def test_call_shape_matches_the_ledger(self):
        driver = Driver()
        self.assertEqual(self.executor(driver)("spend-1", instruction()), "charged")


class BuildCase(unittest.TestCase):
    def test_no_file_builds_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(ex.build_from_env(Path(tmp)))

    def test_disabled_file_builds_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "spend").mkdir()
            (Path(tmp) / "spend" / "executor.json").write_text(
                json.dumps({"enabled": False, "allowed_payees": []}))
            self.assertIsNone(ex.build_from_env(Path(tmp)))

    def test_enabled_file_builds_an_executor(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "spend").mkdir()
            (Path(tmp) / "spend" / "executor.json").write_text(
                json.dumps({"enabled": True, "allowed_payees": ["小王便利店"]}))
            self.assertIsNotNone(ex.build_from_env(Path(tmp)))


if __name__ == "__main__":
    unittest.main()
