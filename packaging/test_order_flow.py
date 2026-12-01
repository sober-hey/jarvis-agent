"""Tests for order_flow: the rule Sir gave, encoded so no caller can skip it."""

from __future__ import annotations

import unittest

import coupon_runner as cr
import order_flow as of


PRICES = ["惊喜特价", "一口价¥8.36", "特惠快车", "一口价¥10.03", "-¥1.06",
          "滴滴快车", "一口价¥15.5"]


class PlanFor(unittest.TestCase):
    def test_an_order_claims_first(self):
        self.assertTrue(of.plan("order").claim_first)
        self.assertTrue(of.plan("买这个").claim_first)
        self.assertTrue(of.plan("").claim_first)

    def test_an_immediate_ride_does_not(self):
        for intent in ("ride_immediate", "立刻订车", "马上叫车"):
            self.assertFalse(of.plan(intent).claim_first, intent)


class Run(unittest.TestCase):
    class Driver:
        def __init__(self, texts):
            self._texts = texts

        def texts(self):
            return list(self._texts)

    def test_an_order_claims_and_then_takes_the_cheapest(self):
        calls = []

        def claim(driver, apps, navigators):
            calls.append(apps)
            return [cr.ClaimReport(app="didi", claimed=2)]

        out = of.run(self.Driver(PRICES), intent="order",
                     navigators={"didi": lambda d: True}, claim=claim,
                     read_page=lambda d: PRICES)
        self.assertTrue(out["claimed_first"])
        self.assertEqual(calls, [("didi",)])
        self.assertEqual(out["claimed"][0]["claimed"], 2)
        self.assertEqual(out["cheapest"]["name"], "惊喜特价")
        self.assertEqual(out["cheapest"]["cents"], 836)

    def test_an_immediate_ride_skips_claiming_but_still_compares(self):
        calls = []

        def claim(driver, apps, navigators):
            calls.append(apps)
            return []

        out = of.run(self.Driver(PRICES), intent="立刻订车",
                     navigators={"didi": lambda d: True}, claim=claim,
                     read_page=lambda d: PRICES)
        self.assertFalse(out["claimed_first"])
        self.assertEqual(calls, [], "立刻订车时不应该去领券")
        self.assertEqual(out["cheapest"]["name"], "惊喜特价")

    def test_an_unreadable_page_says_so(self):
        out = of.run(self.Driver(["请稍候"]), intent="order",
                     navigators={}, claim=lambda *a: [],
                     read_page=lambda d: ["请稍候"])
        self.assertIsNone(out["cheapest"])
        self.assertIn("没读到", out["note"])


if __name__ == "__main__":
    unittest.main()


class PolicyHasOneSourceOfTruth(unittest.TestCase):
    def test_order_flow_asks_the_shared_policy(self):
        import coupon_runner
        for intent in ("order", "ride_immediate", "立刻订车", ""):
            self.assertEqual(of.plan(intent).claim_first,
                             coupon_runner.should_claim_first(intent))

    def test_order_flow_carries_no_private_intent_list(self):
        self.assertFalse(hasattr(of, "IMMEDIATE"),
                         "政策只能有一处定义,别再复制一份")
