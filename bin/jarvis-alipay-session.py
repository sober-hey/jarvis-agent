#!/usr/bin/env python3
"""Keep JARVIS's Alipay session alive, and shout only when a human is needed.

Run from launchd every few minutes (`--watch`), or by hand:

    jarvis-alipay-session.py --watch     # ensure browser, log in if possible, alert if not
    jarvis-alipay-session.py --status    # print the session state as JSON
    jarvis-alipay-session.py --start     # start the browser and leave it running

Why a watchdog rather than "log in when needed": the session dies with the
browser process, so the cheapest fix is to keep one browser alive on JARVIS's own
profile and re-authenticate in the background. A human is only involved when the
password path lands on an image-slider or SMS step, and then they get a Bark card
instead of a silent failure.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

PACKAGING = Path(__file__).resolve().parents[1] / "packaging"
STATE = Path("/Volumes/扩展硬盘/软件开发/JARVIS/data-watch/spend")
ALERT_STAMP = STATE / "alipay-alert.stamp"
ALERT_EVERY_S = 6 * 3600  # do not nag more than once every six hours

sys.path.insert(0, str(PACKAGING))


def _alert(title: str, body: str) -> None:
    """Bark, with a timestamp so the watchdog cannot spam."""
    now = time.time()
    try:
        last = float(ALERT_STAMP.read_text().strip())
    except (OSError, ValueError):
        last = 0.0
    if now - last < ALERT_EVERY_S:
        return
    try:
        import spend_notify
        spend_notify.send_text(title, body, group="jarvis-alipay")
    except Exception:  # noqa: BLE001 - a push failure must not break the watchdog
        pass
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        ALERT_STAMP.write_text(str(now))
    except OSError:
        pass


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--watch", action="store_true")
    group.add_argument("--status", action="store_true")
    group.add_argument("--start", action="store_true")
    args = parser.parse_args(argv)

    import alipay_browser
    import alipay_driver

    browser = alipay_browser.Chrome()
    if args.start:
        browser.ensure_running()
        print(json.dumps({"started": True, "running": browser.running()}))
        return 0

    driver = alipay_driver.AlipayDriver(browser=browser)
    if args.status:
        print(json.dumps(driver.state().as_dict(), ensure_ascii=False))
        return 0

    # --watch
    state = driver.state()
    if state.logged_in:
        print(json.dumps({"ok": True, "balance_cents": state.balance_cents},
                         ensure_ascii=False))
        return 0
    try:
        state = driver.ensure_session()
    except alipay_driver.NotLoggedIn as exc:
        _alert("支付宝需要你一下", str(exc))
        print(json.dumps({"ok": False, "needs": state.needs, "detail": str(exc)},
                         ensure_ascii=False))
        return 1
    print(json.dumps({"ok": state.logged_in,
                      "balance_cents": state.balance_cents}, ensure_ascii=False))
    return 0 if state.logged_in else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
