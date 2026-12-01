"""Tests for android_agent with a fake adb.

The rules worth pinning: a node is found by its visible text rather than by a
coordinate, a missing node raises instead of tapping blindly, and typing escapes
what `adb shell input text` cannot carry.
"""

import unittest
from pathlib import Path

import android_agent as aa

UI = """<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<hierarchy rotation="0">
  <node class="android.widget.FrameLayout" text="" bounds="[0,0][1080,2400]" clickable="false">
    <node class="android.widget.EditText" resource-id="com.x:id/search" text="搜索商品" bounds="[100,200][980,280]" clickable="true" />
    <node class="android.widget.Button" resource-id="com.x:id/buy" text="立即购买" bounds="[600,2100][1000,2200]" clickable="true" />
    <node class="android.widget.TextView" text="拼单" bounds="[50,400][200,460]" clickable="false" />
  </node>
</hierarchy>
"""


class FakeDevice(aa.AndroidDevice):
    def __init__(self, ui=UI, booted=True):
        super().__init__(adb=Path("/tmp/fake-adb"), emulator=Path("/tmp/fake-emu"))
        self._ui = ui
        self._booted = booted
        self.calls = []

    def shell(self, *arguments):
        self.calls.append(arguments)
        joined = " ".join(arguments)
        if joined.startswith("cat /sdcard/ui.xml"):
            return self._ui
        if joined.startswith("getprop"):
            return "1" if self._booted else "0"
        return ""

    def booted(self):
        return self._booted


class ParseCase(unittest.TestCase):
    def test_nodes_have_bounds_and_centre(self):
        device = FakeDevice()
        nodes = device.dump()
        # the root FrameLayout has bounds too, so it is included
        self.assertEqual(len(nodes), 4)
        buy = next(n for n in nodes if n.text == "立即购买")
        self.assertEqual(buy.bounds, (600, 2100, 1000, 2200))
        self.assertEqual(buy.center, (800, 2150))
        self.assertTrue(buy.clickable)

    def test_broken_hierarchy_raises(self):
        device = FakeDevice(ui="<not xml")
        with self.assertRaises(aa.AndroidError):
            device.dump()


class FindCase(unittest.TestCase):
    def test_exact_text_match(self):
        node = FakeDevice().find("拼单")
        self.assertIsNotNone(node)
        self.assertEqual(node.text, "拼单")

    def test_contains_match(self):
        node = FakeDevice().find("购买", contains=True)
        self.assertEqual(node.text, "立即购买")

    def test_missing_text_returns_none(self):
        self.assertIsNone(FakeDevice().find("不存在的按钮"))


class TapCase(unittest.TestCase):
    def test_tap_text_uses_the_node_centre(self):
        device = FakeDevice()
        device.tap_text("立即购买")
        self.assertIn(("input", "tap", "800", "2150"), device.calls)

    def test_tap_missing_text_refuses(self):
        device = FakeDevice()
        with self.assertRaises(aa.AndroidError):
            device.tap_text("立即支付")
        self.assertFalse([c for c in device.calls if c[:2] == ("input", "tap")],
                         "a missing node must not produce a blind tap")

    def test_type_text_escapes_spaces(self):
        device = FakeDevice()
        device.type_text("5 号电池")
        self.assertIn(("input", "text", "5%s号电池"), device.calls)

    def test_type_text_drops_quotes(self):
        device = FakeDevice()
        device.type_text("a'b")
        self.assertIn(("input", "text", "ab"), device.calls)


class BootCase(unittest.TestCase):
    def test_booted_short_circuits_start(self):
        device = FakeDevice(booted=True)
        device.start(wait_s=1)  # must not try to spawn anything
        self.assertEqual(device.calls, [])

    def test_missing_binary_is_reported(self):
        device = aa.AndroidDevice(adb=Path("/nonexistent/adb"),
                                  emulator=Path("/nonexistent/emulator"))
        with self.assertRaises(aa.AndroidError):
            device._run("devices")


if __name__ == "__main__":
    unittest.main()
