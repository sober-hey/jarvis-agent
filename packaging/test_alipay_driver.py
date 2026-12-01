"""Tests for the Alipay driver, with a fake browser and page.

What matters here is the decision logic: does a page mean "logged in", "slider",
"needs an SMS", "needs a QR scan", and does `ensure_session` try the password
before it bothers a human. The real Chrome is exercised separately by the
acceptance run.
"""

import unittest
from pathlib import Path

import alipay_driver as drv


class FakePage:
    def __init__(self, payload=None, *, values=None, clickable=True):
        self.payload = payload or {}
        self.values = values or {}
        self.clickable = clickable
        self.typed = []
        self.gotos = []
        self.evaluated = []
        self.shots = []

    # -- driver surface ------------------------------------------------

    def goto(self, url, settle=0.0):
        self.gotos.append(url)

    def eval(self, expression):
        self.evaluated.append(expression)
        if "innerText" in expression:
            self._last = self.payload
            return self.payload
        if expression.strip() == "location.href":
            # subclasses answer innerText themselves; mirror whatever they said
            return (getattr(self, "_last", None) or self.payload).get("url", "")
        if "querySelector('#password_rsainput')" in expression:
            return True  # the login page has the field the driver types into
        return None

    def type_text(self, selector, text):
        if not self.clickable:
            return False
        self.typed.append((selector, text))
        self.values[selector] = text
        return True

    def click(self, selector):
        self.clicked = getattr(self, "clicked", [])
        self.clicked.append(selector)
        return True

    def value_length(self, selector):
        return len(self.values.get(selector, ""))

    def screenshot(self, path: Path):
        self.shots.append(str(path))
        return True


class FakeBrowser:
    def __init__(self):
        self.headless = True
        self.started = 0

    def ensure_running(self):
        self.started += 1

    def page_target(self, match=""):
        return {"webSocketDebuggerUrl": "ws://fake"}

    def open_target(self, url):
        return {"webSocketDebuggerUrl": "ws://fake"}


class FakeVault:
    def __init__(self, secret="hunter2", raises=None):
        self.secret = secret
        self.raises = raises
        self.reads = 0

    def get(self, service, account):
        self.reads += 1
        if self.raises:
            raise self.raises
        return _Secret(self.secret)


class _Secret:
    def __init__(self, value):
        self._value = value

    def reveal(self):
        return self._value


def _portal(**over):
    payload = {
        "url": "https://my.alipay.com/portal/i.htm",
        "lines": ["你好,", "测试者", "我的支付宝", "账户余额", "1,234.56 元"],
        "money": ["1,234.56"],
        "onLogin": False, "slider": False, "sms": False, "qr": False,
    }
    payload.update(over)
    return payload


class DriverCase(unittest.TestCase):
    def driver(self, page, *, vault=None, alerts=None):
        d = drv.AlipayDriver(browser=FakeBrowser(),
                             vault=vault or FakeVault(),
                             alert=(lambda t, b: alerts.append((t, b))) if alerts is not None else None,
                             shots=Path("/tmp/shots"))
        d._page = lambda: page  # type: ignore[assignment]
        return d

    # -- reading -------------------------------------------------------

    def test_logged_in_state_reads_balance(self):
        state = self.driver(FakePage(_portal())).state()
        self.assertTrue(state.logged_in)
        self.assertEqual(state.balance_cents, 123456)
        self.assertEqual(state.needs, "")
        self.assertEqual(state.greeting, "你好,")

    def test_zero_balance_is_zero_not_missing(self):
        state = self.driver(FakePage(_portal(money=["0.00"]))).state()
        self.assertEqual(state.balance_cents, 0)

    def test_login_page_maps_to_the_right_human_step(self):
        for flag, needs in (("qr", "qr"), ("slider", "slider"), ("sms", "sms")):
            payload = _portal(url="https://auth.alipay.com/login/index.htm",
                              lines=["账密登录"], money=[], onLogin=True,
                              **{flag: True})
            state = self.driver(FakePage(payload)).state()
            self.assertFalse(state.logged_in)
            self.assertEqual(state.needs, needs)

    def test_unknown_login_page_falls_back_to_login(self):
        payload = _portal(url="https://auth.alipay.com/login/index.htm",
                          lines=["账密登录"], money=[], onLogin=True)
        self.assertEqual(self.driver(FakePage(payload)).state().needs, "login")

    # -- session handling ----------------------------------------------

    def test_ensure_session_returns_without_logging_in_when_already_in(self):
        vault = FakeVault()
        page = FakePage(_portal())
        d = self.driver(page, vault=vault)
        state = d.ensure_session()
        self.assertTrue(state.logged_in)
        self.assertEqual(vault.reads, 0, "must not touch the keychain needlessly")
        self.assertEqual(page.typed, [])

    def test_ensure_session_logs_in_and_reports_success(self):
        calls = {"n": 0}

        class TwoPhase(FakePage):
            def eval(self, expression):
                if "innerText" in expression:
                    calls["n"] += 1
                    # the first two readings happen before the submit lands
                    # (initial state + the pre-typing page check).
                    if calls["n"] <= 2:
                        return _portal(url="https://auth.alipay.com/login/index.htm",
                                       lines=["账密登录"], money=[], onLogin=True, qr=True)
                    return _portal()
                return super().eval(expression)

        page = TwoPhase()
        vault = FakeVault()
        d = self.driver(page, vault=vault)
        state = d.ensure_session()
        self.assertTrue(state.logged_in)
        self.assertEqual(vault.reads, 1)
        self.assertEqual(page.typed[0], ("#J-input-user", "19289690944"))
        self.assertIn("#J-login-simulate-btn", page.clicked)

    def test_slider_blocks_and_alerts_a_human(self):
        alerts = []

        class Stuck(FakePage):
            def eval(self, expression):
                if "innerText" in expression:
                    return _portal(url="https://auth.alipay.com/login/index.htm",
                                   lines=["请拖动滑块完成拼图"], money=[],
                                   onLogin=True, slider=True)
                return super().eval(expression)

        d = self.driver(Stuck(), alerts=alerts)
        with self.assertRaises(drv.NotLoggedIn) as ctx:
            d.ensure_session()
        self.assertIn("滑块", str(ctx.exception))
        self.assertEqual(len(alerts), 1)

    def test_missing_keychain_item_is_an_error_not_a_silent_retry(self):
        class LoginPage(FakePage):
            def eval(self, expression):
                if "innerText" in expression:
                    return _portal(url="https://auth.alipay.com/login/index.htm",
                                   lines=["账密登录"], money=[], onLogin=True)
                return super().eval(expression)

        vault = FakeVault(raises=RuntimeError("vault down"))
        d = self.driver(LoginPage(), vault=vault)
        with self.assertRaises(drv.AlipayError):
            d.ensure_session()

    def test_no_login_when_told_not_to(self):
        class LoginPage(FakePage):
            def eval(self, expression):
                if "innerText" in expression:
                    return _portal(url="https://auth.alipay.com/login/index.htm",
                                   lines=["账密登录"], money=[], onLogin=True, qr=True)
                return super().eval(expression)

        vault = FakeVault()
        d = self.driver(LoginPage(), vault=vault)
        with self.assertRaises(drv.NotLoggedIn):
            d.ensure_session(allow_login=False)
        self.assertEqual(vault.reads, 0)

    # -- amount parsing ------------------------------------------------

    def test_amount_parsing(self):
        self.assertEqual(drv._to_cents("0.00"), 0)
        self.assertEqual(drv._to_cents("28.50"), 2850)
        self.assertEqual(drv._to_cents("1,234.56"), 123456)

    def test_bad_amount_raises(self):
        for bad in ("", "abc", "12.3.4"):
            with self.assertRaises(drv.AlipayError):
                drv._to_cents(bad)


if __name__ == "__main__":
    unittest.main()
