"""Tests for app_savings: the cheapest option must actually win, and never by luck."""

from __future__ import annotations

import unittest

import app_savings as s


class FakeDevice:
    def __init__(self, hierarchy: str) -> None:
        self.hierarchy = hierarchy
        self.clicks: list[tuple[int, int]] = []

    def dump_hierarchy(self) -> str:
        return self.hierarchy

    def click(self, x: int, y: int) -> None:
        self.clicks.append((x, y))
        # Each claim removes one button, so the loop has to stop on its own.
        self.hierarchy = self.hierarchy.replace(
            'text="领取"', 'text="已领取"', 1)


class ClaimCoupons(unittest.TestCase):
    def node(self, label: str, x1: int, y1: int, x2: int, y2: int) -> str:
        return (f'<node index="1" text="{label}" class="android.widget.TextView"'
                f' bounds="[{x1},{y1}][{x2},{y2}]" />')

    def test_claims_every_coupon_on_the_page(self):
        device = FakeDevice(
            self.node("领取", 200, 900, 400, 1000)
            + self.node("领取", 700, 900, 900, 1000))
        driver = type("D", (), {"device": device})()
        claimed = s.claim_coupons(driver)
        self.assertEqual(len(claimed), 2)
        self.assertEqual(device.clicks, [(300, 950), (800, 950)])

    def test_stops_when_nothing_is_left(self):
        device = FakeDevice(self.node("已领取", 200, 900, 400, 1000))
        driver = type("D", (), {"device": device})()
        self.assertEqual(s.claim_coupons(driver), [])
        self.assertEqual(device.clicks, [])

    def test_ignores_a_zero_size_node(self):
        device = FakeDevice(self.node("领取", 10, 10, 10, 10))
        driver = type("D", (), {"device": device})()
        self.assertEqual(s.claim_coupons(driver), [])


class PickCheapest(unittest.TestCase):
    def test_takes_the_cheap_product_not_the_default(self):
        # Sir's actual screen: 快车 ¥15.5 was booked while 惊喜特价 ¥8.36 sat above it.
        texts = ["惊喜特价", "一口价¥8.36", "特惠快车", "一口价¥10.03", "-¥1.06",
                 "滴滴快车", "一口价¥15.5"]
        best = s.pick_cheapest(texts)
        self.assertIsNotNone(best)
        self.assertEqual(best.name, "惊喜特价")
        self.assertEqual(best.cents, 836)

    def test_a_range_is_judged_by_its_top(self):
        texts = ["出租车", "预估价¥11.56~13.52", "滴滴快车", "一口价¥11.85"]
        best = s.pick_cheapest(texts)
        self.assertEqual(best.name, "滴滴快车")
        self.assertEqual(best.cents, 1185)

    def test_keeps_the_product_discount_for_display(self):
        texts = ["特惠快车", "一口价¥10.03", "-¥1.06"]
        best = s.pick_cheapest(texts)
        self.assertEqual(best.discount_cents, 106)

    def test_skips_services_that_are_not_a_ride(self):
        texts = ["快送", "预估¥12.0", "滴滴快车", "一口价¥15.5"]
        best = s.pick_cheapest(texts)
        self.assertEqual(best.name, "滴滴快车")

    def test_returns_none_when_no_price_is_recognised(self):
        self.assertIsNone(s.pick_cheapest(["请稍候", "正在加载"]))


class ReadDiscount(unittest.TestCase):
    def test_reads_paid_and_saved(self):
        out = s.read_discount(["实付¥13.90", "已优惠¥1.60"])
        self.assertEqual(out["paid_cents"], 1390)
        self.assertEqual(out["saved_cents"], 160)
        self.assertTrue(out["coupon_used"])

    def test_flags_a_coupon_that_deducted_nothing(self):
        # The exact failure Sir reported: coupon claimed, order charged in full.
        out = s.read_discount(["实付¥15.50", "优惠¥0.00"])
        self.assertEqual(out["paid_cents"], 1550)
        self.assertEqual(out["saved_cents"], 0)
        self.assertFalse(out["coupon_used"])

    def test_reports_unknown_rather_than_guessing(self):
        out = s.read_discount(["订单已提交"])
        self.assertIsNone(out["paid_cents"])
        self.assertIsNone(out["coupon_used"])


if __name__ == "__main__":
    unittest.main()
