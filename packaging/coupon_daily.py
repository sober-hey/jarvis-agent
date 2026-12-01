"""Daily coupon run: open each app, walk to its claim screen, press 领取.

The navigation is the part that breaks when an app reskins itself, so it lives
here in one place per app and every step is a text match with a timeout - never
a coordinate. If a step cannot be found the app's run fails loudly in the report
instead of tapping somewhere else, because a stray tap in these apps spends
money.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import subprocess
import sys
import time
from pathlib import Path

PACKAGING = Path(__file__).resolve().parent
sys.path.insert(0, str(PACKAGING))

import android_ui  # noqa: E402
import coupon_runner as cr  # noqa: E402

ADB = "/Volumes/扩展硬盘/软件开发/JARVIS/android/sdk/platform-tools/adb"
DIDI = "com.sdu.didi.psnger"
PINDUODUO = "com.xunmeng.pinduoduo"


def adb(serial: str, *args: str) -> str:
    return subprocess.run([ADB, "-s", serial, "shell", *args],
                          capture_output=True, text=True).stdout


def launch(serial: str, package: str, activity: str) -> None:
    """Cold-start the app so the screen we land on is the one we planned for.

    Without the force-stop the app resumes wherever it was left (订单详情, 钱包,
    秒杀页), and the navigator then has to guess its way back - which is how the
    09:00 run failed on 2026-11-13 with navigation_failed.
    """
    adb(serial, "am", "force-stop", package)
    time.sleep(2)
    adb(serial, "am", "start", "-n", f"{package}/{activity}")
    time.sleep(10)


def _find_and_tap(driver, targets: list[str], *, tries: int = 6,
                  back_on_miss: bool = True) -> bool:
    """Walk towards a target by text, backing out of wherever the app resumed.

    These apps reopen on the screen you left them on (钱包, 秒杀, 订单详情), so a
    fixed "tap 我的" is wrong half the time. Look first, tap only what is there.
    """
    for _ in range(tries):
        texts = driver.texts()
        for target in targets:
            if any(target in text for text in texts):
                if driver.tap(target, timeout=6):
                    return True
        if back_on_miss:
            driver.device.press("back")
            time.sleep(3)
        else:
            time.sleep(3)
    return False


def navigate_didi(driver) -> bool:
    """我的 → 月月领券. Those coupons expire in 3 days, so this must run daily."""
    launch(driver.serial, DIDI, "com.didi.sdk.app.MainActivity")
    for _ in range(4):
        texts = driver.texts()
        if any("月月领券" in t for t in texts):
            if driver.tap("月月领券", timeout=8):
                time.sleep(7)
                return True
        if any(t.strip() == "我的" for t in texts):
            driver.tap("我的", timeout=6)
            time.sleep(5)
            continue
        time.sleep(3)
    return False


def navigate_pinduoduo(driver) -> bool:
    """个人中心 → 优惠券, where the 去领取 offers sit."""
    launch(driver.serial, PINDUODUO, ".ui.activity.MainFrameActivity")
    for _ in range(4):
        texts = driver.texts()
        if any("优惠券" == t.strip() for t in texts):
            if driver.tap("优惠券", contains=False, timeout=8):
                time.sleep(7)
                return True
        if any("个人中心" in t for t in texts):
            driver.tap("个人中心", timeout=6)
            time.sleep(6)
            continue
        time.sleep(3)
    return False


NAVIGATORS = {"didi": navigate_didi, "pinduoduo": navigate_pinduoduo}




def _didi_coupon_count(driver) -> str | None:
    """Read 我的 → 优惠卡券 N 张, the only honest count of what is in hand."""
    try:
        adb(driver.serial, "input", "keyevent", "4")
        time.sleep(3)
        texts = driver.texts()
        for index, text in enumerate(texts):
            if text.strip() == "优惠卡券":
                for follower in texts[index:index + 3]:
                    if follower.strip().isdigit():
                        return f"手上{int(follower.strip())}张"
        return None
    except Exception:  # noqa: BLE001 - a missing count must not fail the claim run
        return None


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--serial", default="emulator-5554")
    parser.add_argument("--log-dir", default="/Volumes/扩展硬盘/软件开发/JARVIS/data-watch/coupons")
    parser.add_argument("--apps", default="didi,pinduoduo")
    args = parser.parse_args(argv[1:])

    apps = [a.strip() for a in args.apps.split(",") if a.strip()]
    unknown = [a for a in apps if a not in NAVIGATORS]
    if unknown:
        print(f"unknown app(s): {unknown}", file=sys.stderr)
        return 2

    driver = android_ui.StructuredDriver.attach(args.serial, wait=25)
    # The navigators need to know which device to launch apps on.
    driver.serial = args.serial
    reports = cr.claim_all(driver, apps, NAVIGATORS)
    # `already` only counts the buttons on the page we stopped on, which is why it
    # read 0 while two coupons were in fact sitting in the account. The number
    # Didi prints on 我的 (优惠卡券 N 张) is the honest one, so record it instead.
    for report in reports:
        if report.app == "didi":
            report.note = _didi_coupon_count(driver)

    day = dt.date.today().isoformat()
    path = cr.write_report(reports, args.log_dir, day)
    payload = json.loads(Path(path).read_text())
    for report in payload["apps"]:
        note = f" note={report['note']}" if report.get("note") else ""
        print(f"{report['app']}: claimed={report['claimed']} "
              f"already={report['already']} error={report['error']}{note}")
    print(f"total_claimed={payload['total_claimed']} -> {path}")

    adb(args.serial, "input", "keyevent", "3")  # leave the phone on its home screen
    return 1 if any(r.error for r in reports) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "coupon_daily",
        "domain": "external_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
