"""Tests for ride_tracker: read the trip screen, publish only what is there."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import ride_state
import ride_tracker as rt


class ParseStages(unittest.TestCase):
    def parse(self, *texts, **kwargs):
        return rt.parse_trip_screen(list(texts), ride_id="didi-1", **kwargs)

    def test_matching_while_looking_for_a_car(self):
        snap = self.parse("正全力为您寻找司机", "88%订单15分钟内有车", "取消用车")
        self.assertEqual(snap["status"], "matching")

    def test_cancelled_wins_over_everything_else(self):
        snap = self.parse("预约 2026年11月13日 18:00 快车", "订单已取消", "取消规则")
        self.assertEqual(snap["status"], "cancelled")

    def test_driver_and_plate_and_eta(self):
        snap = self.parse("王师傅 正在赶来", "甘E·8F2K1 白色卡罗拉", "预计4分钟到达")
        self.assertEqual(snap["status"], "arriving")
        self.assertEqual(snap["driver_name"], "王师傅")
        self.assertEqual(snap["car_plate"], "甘E·8F2K1")
        self.assertEqual(snap["eta_seconds"], 240)

    def test_distance_in_kilometres(self):
        snap = self.parse("行程中", "距目的地 3.2 公里")
        self.assertEqual(snap["status"], "riding")
        self.assertEqual(snap["distance_meters"], 3200)

    def test_finished(self):
        snap = self.parse("行程结束", "感谢乘坐")
        self.assertEqual(snap["status"], "completed")

    def test_a_screen_that_is_not_a_trip_returns_none(self):
        self.assertIsNone(self.parse("16:07", "出行", "送货", "旅行"))
        self.assertIsNone(self.parse())

    def test_missing_driver_stays_missing(self):
        snap = self.parse("正在为你找车")
        self.assertNotIn("driver_name", snap)
        self.assertNotIn("car_plate", snap)

    def test_an_order_number_is_not_a_plate(self):
        snap = self.parse("正在为你找车", "订单号 202611132200148812345678")
        self.assertNotIn("car_plate", snap)


class TrackLoop(unittest.TestCase):
    """The loop must publish each stage once and stop at the terminal one."""

    class Screen:
        def __init__(self, frames):
            self.frames = list(frames)
            self.calls = 0

        def texts(self):
            frame = self.frames[min(self.calls, len(self.frames) - 1)]
            self.calls += 1
            return frame

    def test_publishes_each_stage_once_and_stops(self):
        screen = self.Screen([
            ["正在为你找车"],
            ["正在为你找车"],          # unchanged - must not be written twice
            ["王师傅 正在赶来", "预计4分钟到达"],
            ["行程中"],
            ["行程结束"],
            ["行程结束"],
        ])
        store = Path(tempfile.mkdtemp()) / "rides"
        now = {"t": 0.0}

        def clock():
            now["t"] += 1
            return now["t"]

        written = rt.track(screen, store, ride_id="didi-1", interval=0,
                           max_seconds=100, clock=clock, sleeper=lambda _s: None)
        self.assertEqual([w["status"] for w in written],
                         ["matching", "arriving", "riding", "completed"])
        # completed is terminal -> ride_state reports no active ride
        self.assertIsNone(ride_state.read_active(store))

    def test_the_driver_appearing_mid_trip_is_published(self):
        # Same status, new information: the phone must get the plate and the name.
        screen = self.Screen([
            ["司机正在赶来", "预计4分钟到达"],
            ["司机正在赶来", "王师傅", "甘E·8F2K1", "预计4分钟到达"],
            ["行程结束", "感谢乘坐"],
        ])
        store = Path(tempfile.mkdtemp()) / "rides"
        now = {"t": 0.0}

        def clock():
            now["t"] += 1
            return now["t"]

        written = rt.track(screen, store, ride_id="didi-2", interval=0,
                           max_seconds=100, clock=clock, sleeper=lambda _s: None)
        # 三次发布:先 arriving(无司机)、再 arriving(带司机/车牌)、最后 completed。
        self.assertEqual([w["status"] for w in written],
                         ["arriving", "arriving", "completed"])
        self.assertNotIn("driver_name", written[0])
        self.assertEqual(written[1]["driver_name"], "王师傅")
        self.assertEqual(written[1]["car_plate"], "甘E·8F2K1")

    def test_a_broken_dump_does_not_end_the_tracking(self):
        class Flaky:
            def __init__(self):
                self.n = 0

            def texts(self):
                self.n += 1
                if self.n == 1:
                    raise RuntimeError("device busy")
                return ["行程中"]

        store = Path(tempfile.mkdtemp()) / "rides"
        now = {"t": 0.0}

        def clock():
            now["t"] += 0.5   # a real clock advances; a frozen one loops forever
            return now["t"]

        written = rt.track(Flaky(), store, ride_id="didi-1", interval=0,
                           max_seconds=2, clock=clock, sleeper=lambda _s: None)
        self.assertTrue(written or ride_state.read_active(store) is not None)


if __name__ == "__main__":
    unittest.main()
