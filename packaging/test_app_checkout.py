"""Tests for app_checkout: the guards, not the apps.

Every test here is about not spending money by accident: a missing button stops
the run, a wrong amount stops before submit, and submit needs an explicit flag
on top of matching the ledger's number.
"""

import unittest
from pathlib import Path

import app_checkout as ac


class FakeDriver:
    def __init__(self, texts=None, missing=(), on_tap=None):
        self._texts = list(texts or [])
        self._missing = set(missing)
        self._on_tap = on_tap
        self.launched = []
        self.tapped = []
        self.typed = []

    def launch(self, package):
        self.launched.append(package)

    def texts(self):
        return list(self._texts)

    def has(self, text):
        return any(text in t for t in self._texts)

    def wait_for(self, text, timeout=None):
        return self.has(text)

    def tap(self, text, contains=True, timeout=None):
        if text in self._missing:
            return False
        self.tapped.append(text)
        if self._on_tap:
            self._on_tap(text, self)
        return True

    def require_tap(self, text, contains=True, timeout=None):
        if not self.tap(text, contains=contains, timeout=timeout):
            raise ac.CheckoutStopped(text, "missing")

    def type_text(self, text):
        self.typed.append(text)


RECIPE = ac.Recipe(
    name="pdd-buy",
    package="com.xunmeng.pinduoduo",
    steps=(ac.Step("wait", "立即购买"), ac.Step("tap", "立即购买"),
           ac.Step("wait", "确认订单"), ac.Step("submit", "提交订单")),
    amount_text="¥12.80",
)


class RunCase(unittest.TestCase):
    def test_happy_path_with_submit_allowed(self):
        driver = FakeDriver(texts=["立即购买", "确认订单", "¥12.80", "提交订单"])
        checkout = ac.AppCheckout(driver, shots=Path("/tmp"), dry_run=False)
        result = checkout.run(RECIPE, allow_submit=True)
        self.assertTrue(result.ok)
        self.assertEqual(driver.launched, ["com.xunmeng.pinduoduo"])
        self.assertIn("提交订单", driver.tapped)

    def test_missing_button_stops_before_anything_else(self):
        driver = FakeDriver(missing={"立即购买"})
        checkout = ac.AppCheckout(driver, shots=Path("/tmp"), dry_run=False)
        with self.assertRaises(ac.CheckoutStopped) as ctx:
            checkout.run(RECIPE, allow_submit=True)
        self.assertEqual(ctx.exception.stage, "立即购买")
        self.assertNotIn("提交订单", driver.tapped)

    def test_missing_page_content_stops(self):
        driver = FakeDriver(texts=["别的东西"])
        checkout = ac.AppCheckout(driver, shots=Path("/tmp"), dry_run=False)
        with self.assertRaises(ac.CheckoutStopped) as ctx:
            checkout.run(RECIPE, allow_submit=True)
        self.assertEqual(ctx.exception.stage, "立即购买")

    def test_amount_mismatch_blocks_submit(self):
        driver = FakeDriver(texts=["立即购买", "确认订单", "¥99.00", "提交订单"])
        checkout = ac.AppCheckout(driver, shots=Path("/tmp"), dry_run=False)
        with self.assertRaises(ac.CheckoutStopped) as ctx:
            checkout.run(RECIPE, allow_submit=True)
        self.assertEqual(ctx.exception.stage, "submit")
        self.assertIn("金额", str(ctx.exception))
        self.assertNotIn("提交订单", driver.tapped,
                         "a wrong amount must never reach the submit button")

    def test_submit_without_permission_stops(self):
        driver = FakeDriver(texts=["立即购买", "确认订单", "¥12.80", "提交订单"])
        checkout = ac.AppCheckout(driver, shots=Path("/tmp"), dry_run=False)
        with self.assertRaises(ac.CheckoutStopped) as ctx:
            checkout.run(RECIPE, allow_submit=False)
        self.assertIn("未授权提交", str(ctx.exception))
        self.assertNotIn("提交订单", driver.tapped)

    def test_dry_run_instance_refuses_permission(self):
        driver = FakeDriver(texts=["立即购买", "确认订单", "¥12.80", "提交订单"])
        checkout = ac.AppCheckout(driver, shots=Path("/tmp"), dry_run=True)
        with self.assertRaises(ac.CheckoutError):
            checkout.run(RECIPE, allow_submit=True)

    def test_cart_only_never_submits(self):
        cart = ac.Recipe(
            name="pdd-cart", package="com.xunmeng.pinduoduo",
            steps=(ac.Step("tap", "加入购物车"),),
            amount_text="¥12.80", spends_money=False)
        driver = FakeDriver(texts=["加入购物车"])
        result = ac.AppCheckout(driver, shots=Path("/tmp")).cart_only(cart)
        self.assertTrue(result.ok)
        self.assertEqual(driver.tapped, ["加入购物车"])

    def test_unknown_step_is_a_bug_not_a_stop(self):
        bad = ac.Recipe(name="x", package="p", steps=(ac.Step("teleport", "a"),))
        with self.assertRaises(ac.CheckoutError) as ctx:
            ac.AppCheckout(FakeDriver(), shots=Path("/tmp")).run(bad)
        self.assertNotIsInstance(ctx.exception, ac.CheckoutStopped)

    def test_type_step_passes_text_through(self):
        recipe = ac.Recipe(name="t", package="p",
                           steps=(ac.Step("type", "5号电池"),),
                           spends_money=False)
        driver = FakeDriver()
        ac.AppCheckout(driver, shots=Path("/tmp")).run(recipe)
        self.assertEqual(driver.typed, ["5号电池"])


if __name__ == "__main__":
    unittest.main()
