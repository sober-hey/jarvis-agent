"""Tests for android_ui with a fake uiautomator2 device.

The behaviour that matters: a tap waits for the element, a missing element is an
error rather than a blind tap, and the hierarchy is read as text (no vision).
"""

import unittest

import android_ui as ui


class FakeElement:
    def __init__(self, exists=True, on_click=None):
        self._exists = exists
        self._on_click = on_click

    def exists(self, timeout=None):
        return self._exists

    def click_exists(self, timeout=None):
        if not self._exists:
            return False
        if self._on_click:
            self._on_click()
        return True

    def set_text(self, value):
        raise AssertionError("set_text_unused")


class FakeDevice:
    def __init__(self, hierarchy="", elements=None, current=None):
        self._hierarchy = hierarchy
        self._elements = elements or {}
        self.clicks = []
        self.typed = []
        self.keys = []
        self.started = []
        self._current = current or {"package": "com.example"}

    # u2 surface used by the driver
    def __call__(self, **selector):
        key = tuple(sorted(selector.items()))
        return self._elements.get(key, FakeElement(exists=False))

    def dump_hierarchy(self):
        return self._hierarchy

    def app_current(self):
        return self._current

    def send_keys(self, text, clear=False):
        self.typed.append(text)

    def press(self, key):
        self.keys.append(key)

    def app_start(self, package, wait=True):
        self.started.append(package)

    def app_stop(self, package):
        self.started.append("-" + package)


HIERARCHY = '<node text="拼单" /><node text="立即购买" /><node text="" />'


class ReadCase(unittest.TestCase):
    def test_texts_reads_the_tree(self):
        driver = ui.StructuredDriver(device=FakeDevice(hierarchy=HIERARCHY))
        self.assertEqual(driver.texts(), ["拼单", "立即购买"])

    def test_has_and_current_package(self):
        driver = ui.StructuredDriver(device=FakeDevice(hierarchy=HIERARCHY))
        self.assertTrue(driver.has("立即购买"))
        self.assertFalse(driver.has("立即支付"))
        self.assertEqual(driver.current_package(), "com.example")

    def test_dump_failure_is_a_driver_error(self):
        class Broken(FakeDevice):
            def dump_hierarchy(self):
                raise RuntimeError("adb gone")

        driver = ui.StructuredDriver(device=Broken())
        with self.assertRaises(ui.UiAutomatorError):
            driver.texts()


class DescCase(unittest.TestCase):
    def test_descs_read_content_description(self):
        device = FakeDevice(hierarchy='<node content-desc="直接拼成" /><node content-desc="客服" />')
        driver = ui.StructuredDriver(device=device)
        self.assertEqual(driver.descs(), ["直接拼成", "客服"])
        self.assertTrue(driver.has_desc("直接拼成"))

    def test_tap_desc_uses_description_selector(self):
        clicked = []
        device = FakeDevice(elements={(("descriptionContains", "直接拼成"),):
                                      FakeElement(on_click=lambda: clicked.append(1))})
        driver = ui.StructuredDriver(device=device, wait=1)
        self.assertTrue(driver.tap_desc("直接拼成"))
        self.assertEqual(clicked, [1])

    def test_tap_desc_missing_returns_false(self):
        driver = ui.StructuredDriver(device=FakeDevice(), wait=1)
        self.assertFalse(driver.tap_desc("不存在"))
        with self.assertRaises(ui.UiAutomatorError):
            driver.require_tap_desc("不存在")


class ActCase(unittest.TestCase):
    def test_tap_clicks_the_matching_element(self):
        clicked = []
        device = FakeDevice(elements={(
            ("textContains", "立即购买"),
        ): FakeElement(on_click=lambda: clicked.append(1))})
        driver = ui.StructuredDriver(device=device, wait=1)
        self.assertTrue(driver.tap("立即购买"))
        self.assertEqual(clicked, [1])

    def test_tap_reports_missing_element(self):
        driver = ui.StructuredDriver(device=FakeDevice(), wait=1)
        self.assertFalse(driver.tap("立即支付"))

    def test_require_tap_raises(self):
        driver = ui.StructuredDriver(device=FakeDevice(), wait=1)
        with self.assertRaises(ui.UiAutomatorError):
            driver.require_tap("立即支付")

    def test_exact_match_selector(self):
        device = FakeDevice(elements={(("text", "拼单"),): FakeElement()})
        driver = ui.StructuredDriver(device=device, wait=1)
        self.assertTrue(driver.tap("拼单", contains=False))

    def test_type_and_back(self):
        device = FakeDevice()
        driver = ui.StructuredDriver(device=device)
        driver.type_text("5号电池")
        driver.back()
        self.assertEqual(device.typed, ["5号电池"])
        self.assertEqual(device.keys, ["back"])

    def test_launch_and_stop(self):
        device = FakeDevice()
        driver = ui.StructuredDriver(device=device)
        driver.launch("com.x.pdd")
        driver.stop("com.x.pdd")
        self.assertEqual(device.started, ["com.x.pdd", "-com.x.pdd"])


class ConnectCase(unittest.TestCase):
    def test_connect_without_package_raises_driver_error(self):
        # uiautomator2 is installed in the gateway venv; if a future environment
        # lacks it, connect() must fail as a driver error, not an ImportError.
        import importlib.util
        has = importlib.util.find_spec("uiautomator2") is not None
        if has:
            self.skipTest("uiautomator2 present; the missing-package path is untested here")
        with self.assertRaises(ui.UiAutomatorError):
            ui.connect()


if __name__ == "__main__":
    unittest.main()
