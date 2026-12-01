"""Drive JARVIS's own Alipay session in a dedicated, long-lived Chromium.

The point of this module is that the session *stays* up. A payment executor that
needs a human to re-authenticate every few hours is not an executor, so:

  * the browser is owned by JARVIS (its own profile dir), started once and left
    running - `ensure_running()` is idempotent;
  * the login is attempted automatically from the keychain before giving up;
  * when a human really is required (image slider, SMS code, face) the caller is
    told exactly which one, and a Bark card is pushed, so the wait becomes a
    notification instead of a silent failure.

Measured behaviour this encodes: Alipay's web session survives hours of idling but
dies with the browser process, so "keep the process" is the fix rather than "log in
more often". Nothing here knows a password: it is read from the keychain at the
moment of typing and never logged, printed or put in argv.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable

import alipay_browser
import alipay_cdp
import alipay_vault

PORTAL = "https://my.alipay.com/portal/i.htm"
LOGIN = "https://auth.alipay.com/login/index.htm"

__all__ = ["AlipayError", "NotLoggedIn", "SessionState", "AlipayDriver"]


class AlipayError(Exception):
    """Anything the driver could not do, phrased for a human."""


class NotLoggedIn(AlipayError):
    """The session is gone and can only be restored with a human present."""


@dataclass(frozen=True)
class SessionState:
    logged_in: bool
    url: str
    greeting: str
    balance_cents: int | None
    needs: str  # "", "qr", "slider", "sms", "login"

    def as_dict(self) -> dict[str, Any]:
        return {"logged_in": self.logged_in, "url": self.url,
                "greeting": self.greeting, "balance_cents": self.balance_cents,
                "needs": self.needs}


_NEEDS_TEXT = {
    "qr": "扫码登录:窗口已打开,请用手机支付宝扫码",
    "slider": "需要拖动图片验证的滑块(窗口已打开)",
    "sms": "需要手机短信验证码",
    "login": "会话已失效,需要重新登录",
}


def _to_cents(text: str) -> int:
    try:
        return int((Decimal(text.replace(",", "")) * 100).to_integral_exact())
    except (InvalidOperation, ValueError):
        raise AlipayError("unparseable amount") from None


# Runs inside the page: reads the portal without trusting any single selector.
_READ = """(() => {
    const lines = document.body.innerText.split('\\n').map(x => x.trim()).filter(Boolean);
    const money = [];
    for (const l of lines) {
        const m = l.match(/^([0-9]+(?:,[0-9]{3})*\\.[0-9]{2})\\s*元$/);
        if (m) money.push(m[1]);
    }
    return {
        url: location.href,
        lines: lines.slice(0, 40),
        money,
        onLogin: location.href.includes('login'),
        slider: lines.some(l => l.includes('拖动滑块') || l.includes('请完成图片验证')),
        sms: lines.some(l => l.includes('获取短信验证码') || l.includes('获取验证码')),
        qr: lines.some(l => l.includes('请使用手机支付宝扫码'))
    };
})()"""

_SHOW_AMOUNT = """(() => {
    const els = Array.from(document.querySelectorAll('a,span,button,em'))
      .filter(e => (e.textContent || '').trim() === '显示金额');
    if (els.length) els[0].click();
})()"""


class AlipayDriver:
    """Session management and page reading for JARVIS's Alipay account."""

    def __init__(self, browser: alipay_browser.Chrome | None = None,
                 vault: alipay_vault.KeychainVault | None = None,
                 account: str = "19289690944",
                 service: str = "alipay",
                 alert: Callable[[str, str], Any] | None = None,
                 shots: Path | None = None,
                 headless: bool = True):
        self._browser = browser or alipay_browser.Chrome()
        self._vault = vault or alipay_vault.KeychainVault()
        self._account = account
        self._service = service
        self._alert = alert
        self._shots = shots or Path(
            "/Volumes/扩展硬盘/软件开发/JARVIS/data-watch/spend/shots")
        self._browser.headless = headless

    # -- plumbing ------------------------------------------------------

    def _page(self) -> alipay_cdp.Page:
        self._browser.ensure_running()
        # A freshly started Chromium briefly has no page target at all; opening
        # one too early yields a websocket that answers nothing.
        target = None
        for _ in range(30):
            target = self._browser.page_target("alipay")
            if target is not None:
                break
            time.sleep(0.5)
        if target is None:
            target = self._browser.open_target(PORTAL)
            time.sleep(1.0)
        return alipay_cdp.Page(target["webSocketDebuggerUrl"])

    def _shot(self, label: str) -> str | None:
        try:
            path = self._shots / f"{label}-{int(time.time())}.png"
            self._page().screenshot(path)
            return str(path)
        except Exception:  # noqa: BLE001 - a screenshot is never worth an error
            return None

    # -- reading -------------------------------------------------------

    def read_current(self, show_amount: bool = False) -> SessionState:
        """Read whatever page is open, without navigating.

        Critical during login: calling `state()` there would navigate away from
        the captcha the human is about to solve.
        """
        return self._read(self._page(), show_amount=show_amount)

    def state(self, show_amount: bool = True) -> SessionState:
        page = self._page()
        page.goto(PORTAL)
        return self._read(page, show_amount=show_amount)

    def _read(self, page, show_amount: bool = True) -> SessionState:
        if show_amount:
            # The amount is masked behind a control; without this the balance
            # reads "**.** 元" and looks like an outage.
            page.eval(_SHOW_AMOUNT)
            time.sleep(2)
        raw = page.eval(_READ) or {}
        lines = [str(x) for x in (raw.get("lines") or [])]
        money = raw.get("money") or []
        balance = _to_cents(str(money[0])) if isinstance(money, list) and money else None
        logged_in = not raw.get("onLogin") and any("我的支付宝" in l for l in lines)
        needs = ""
        if not logged_in:
            needs = ("slider" if raw.get("slider")
                     else "sms" if raw.get("sms")
                     else "qr" if raw.get("qr") else "login")
        greeting = next((l for l in lines if l.startswith("你好")), "")
        return SessionState(logged_in=logged_in, url=str(raw.get("url", "")),
                            greeting=greeting, balance_cents=balance,
                            needs=needs)

    # -- login ---------------------------------------------------------

    def login_with_password(self) -> SessionState:
        """Try the keychain password. Returns the state either way.

        Never attempts a captcha: an image slider or an SMS prompt is reported as
        `needs`, with a screenshot kept for the human.
        """
        page = self._page()
        page.goto(LOGIN)
        # The QR tab is the default; switch to account + password.
        page.eval("""(() => {
            const tabs = Array.from(document.querySelectorAll('a,li,div,span'))
              .filter(e => (e.textContent || '').trim() === '账密登录' && e.offsetParent !== null);
            if (tabs.length) tabs[tabs.length - 1].click();
        })()""")
        time.sleep(1.5)
        # Verify the page is really Alipay's login before a password is typed
        # anywhere: a hijacked target or a redirected tab must not get it. The
        # url comes from the same read the rest of the driver uses, so there is
        # one source of truth for "where are we".
        where = self._read(page, show_amount=False).url
        if not where.startswith("https://auth.alipay.com/"):
            raise AlipayError("refusing to type a password outside auth.alipay.com")
        if not page.eval("!!document.querySelector('#password_rsainput')"):
            raise AlipayError("login form did not appear")
        if not page.type_text("#J-input-user", self._account):
            raise AlipayError("login form did not appear")
        try:
            secret = self._vault.get(self._service, self._account)
        except Exception:  # noqa: BLE001 - any vault failure means "no credential"
            raise AlipayError("keychain item unavailable") from None
        page.type_text("#password_rsainput", secret.reveal())
        del secret
        if page.value_length("#J-input-user") != len(self._account):
            raise AlipayError("account field did not take the text")
        page.click("#J-login-simulate-btn")
        time.sleep(8)
        return self._read(page, show_amount=False)

    def login_interactive(self, wait_s: int = 600) -> SessionState:
        """Log in with a *visible* window, waiting for the human on a captcha.

        Used when the password path lands on the image slider: the window is
        brought up, the credentials are typed, and this method then only watches
        until the page shows the account or the wait runs out. It never tries to
        solve the puzzle itself.
        """
        if self._browser.running():
            self._browser.stop()
        self._browser.port = 0  # a stopped browser needs a fresh port file
        self._browser.headless = False
        # A human is about to type/drag here, so a stuck instance may be replaced.
        self._browser.ensure_running(force=True)
        try:
            state = self.login_with_password()
        except AlipayError:
            state = self.read_current()
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            if state.logged_in:
                return state
            time.sleep(10)
            try:
                state = self.read_current()
            except Exception:  # noqa: BLE001 - the human is mid-captcha
                continue
        return state

    # -- paying --------------------------------------------------------

    TRANSFER = "https://shenghuo.alipay.com/send/payment/fill.htm"

    def transfer(self, payee: str, amount_cents: int, note: str,
                 allow_submit: bool = False) -> str:
        """Walk the transfer page and stop before the irreversible click.

        The submit step has never been exercised against a funded account, and a
        blind click on a page nobody has tested end to end is how an account gets
        limited. So this fills what it can, screenshots what it sees, and refuses
        to be the one that presses the button unless the caller explicitly allows
        it. Returns the reference on success; raises otherwise.
        """
        page = self._page()
        page.goto(self.TRANSFER)
        time.sleep(2)
        shot = self._shot(f"transfer-{amount_cents}")
        form = page.eval("""(() => {
            const inputs = Array.from(document.querySelectorAll('input')).map(i => ({
                id: i.id, name: i.name, type: i.type,
                placeholder: i.placeholder, visible: i.offsetParent !== null
            }));
            return {url: location.href, inputs: inputs.filter(i => i.visible)};
        })()""")
        if not form or not form.get("inputs"):
            raise AlipayError("transfer page layout not recognised"
                              + (f" (screenshot {shot})" if shot else ""))
        if not allow_submit:
            raise AlipayError("transfer form located but submit is not enabled"
                              + (f" (screenshot {shot})" if shot else ""))
        raise AlipayError("submit path not implemented: needs a supervised run"
                          + (f" (screenshot {shot})" if shot else ""))

    def ensure_session(self, allow_login: bool = True) -> SessionState:
        """Return a live session, logging in if needed, or raise NotLoggedIn."""
        state = self.state()
        if state.logged_in:
            return state
        if not allow_login:
            raise NotLoggedIn(_NEEDS_TEXT[state.needs or "login"])
        state = self.login_with_password()
        if state.logged_in:
            return state
        shot = self._shot("login-needed")
        if self._alert is not None:
            try:
                self._alert("支付宝需要你一下",
                            (_NEEDS_TEXT[state.needs or "login"]
                             + ("(截图:%s)" % shot if shot else "")))
            except Exception:  # noqa: BLE001 - an alert failure must not mask state
                pass
        raise NotLoggedIn(_NEEDS_TEXT[state.needs or "login"])

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "alipay_driver",
        "domain": "external_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
