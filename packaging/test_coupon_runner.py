"""Tests for coupon_runner: claim what is claimable, never re-tap what is taken."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import coupon_runner as cr


def node(label: str, x1: int = 100, y1: int = 100,
         x2: int = 300, y2: int = 160) -> str:
    return (f'<node index="0" text="{label}" class="android.widget.TextView"'
            f' bounds="[{x1},{y1}][{x2},{y2}]" />')


class FakeDevice:
    """A page that hands out coupons one tap at a time."""

    def __init__(self, *labels: str) -> None:
        self.labels = list(labels)
        self.clicks: list[tuple[int, int]] = []

    def dump_hierarchy(self) -> str:
        # Real pages stack the buttons; give each its own row so the de-dupe
        # guard (same coordinates twice = same button) behaves like on device.
        return "".join(node(label, 100, 100 + 80 * i, 300, 160 + 80 * i)
                       for i, label in enumerate(self.labels))

    def click(self, x: int, y: int) -> None:
        self.clicks.append((x, y))
        for index, label in enumerate(self.labels):
            if label in cr.CLAIM_WORDS or label == "领取":
                self.labels[index] = "已领取"
                return


def driver(device: FakeDevice) -> object:
    return type("D", (), {"device": device})()


class ClaimButtons(unittest.TestCase):
    def test_separates_claimable_from_taken(self):
        claimable, already = cr.claim_buttons(
            node("领取") + node("已领取") + node("去领取") + node("去使用"))
        self.assertEqual(len(claimable), 2)
        self.assertEqual(already, 2)

    def test_sentence_mentioning_coupons_is_not_a_button(self):
        claimable, _ = cr.claim_buttons(node("免费领等级专属打车优惠券，领取3天内可用"))
        self.assertEqual(claimable, [])


class ClaimApp(unittest.TestCase):
    def test_claims_until_nothing_is_left(self):
        device = FakeDevice("领取", "领取", "已领取")
        report = cr.claim_app(driver(device), "didi", settle=0)
        self.assertEqual(report.claimed, 2)
        self.assertEqual(len(device.clicks), 2)
        self.assertIsNone(report.error)

    def test_navigation_failure_is_reported_not_raised(self):
        device = FakeDevice("领取")
        report = cr.claim_app(driver(device), "didi", navigate=lambda d: False,
                              settle=0)
        self.assertEqual(report.error, "navigation_failed")
        self.assertEqual(device.clicks, [])

    def test_a_broken_driver_does_not_crash_the_run(self):
        class Broken:
            class device:  # noqa: N801
                @staticmethod
                def dump_hierarchy() -> str:
                    raise RuntimeError("device offline")
        report = cr.claim_app(Broken(), "didi", settle=0)
        self.assertEqual(report.error, "RuntimeError")
        self.assertEqual(report.claimed, 0)


class Policy(unittest.TestCase):
    def test_aimless_or_planned_order_claims_first(self):
        for intent in ("order", "buy", "下单", "", "ride_scheduled"):
            self.assertTrue(cr.should_claim_first(intent), intent)

    def test_ride_right_now_skips_the_coupons(self):
        for intent in ("ride_immediate", "立刻订车", "马上叫车", "RIDE_NOW"):
            self.assertFalse(cr.should_claim_first(intent), intent)


class Report(unittest.TestCase):
    def test_writes_a_daily_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            reports = [cr.ClaimReport(app="didi", claimed=2, already=1,
                                      seen=["领取", "领取"])]
            path = cr.write_report(reports, tmp, "2026-11-13")
            payload = json.loads(Path(path).read_text())
            self.assertEqual(payload["total_claimed"], 2)
            self.assertEqual(payload["apps"][0]["app"], "didi")
            self.assertEqual(oct(Path(path).parent.stat().st_mode)[-3:], "700")


if __name__ == "__main__":
    unittest.main()


class NoDoubleTapping(unittest.TestCase):
    def test_a_button_that_never_changes_is_pressed_once(self):
        class Stubborn:
            class device:  # noqa: N801
                clicks = 0

                @staticmethod
                def dump_hierarchy() -> str:
                    return node("领取")      # never becomes 已领取

                @classmethod
                def click(cls, x: int, y: int) -> None:
                    cls.clicks += 1
        report = cr.claim_app(Stubborn(), "didi", settle=0)
        self.assertEqual(Stubborn.device.clicks, 1)
        self.assertEqual(report.claimed, 1)

    def test_the_page_entry_is_not_a_claim_button(self):
        claimable, _ = cr.claim_buttons(node("月月领券"))
        self.assertEqual(claimable, [])
