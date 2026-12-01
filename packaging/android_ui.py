"""Structured Android control through uiautomator2.

Reading the screen as pixels means a vision model and a lot of tokens; reading it
as an accessibility tree means selectors, waits and assertions. That is the whole
reason this module exists - it is the "don't look at the screen" path.

`uiautomator2` is a thin client for the on-device UiAutomator service: it pushes a
small instrumentation APK, then speaks JSON with it over adb. Practical
consequences:

  * `click_exists(timeout=...)` waits for the element instead of sleeping, which
    is what makes app flows survive a slow first launch.
  * XPath and text matching run on the device, so a 5000-node hierarchy never
    crosses the wire.
  * The dependency is optional: `android_agent` falls back to raw adb when the
    package is absent, so a broken install never blocks the rest.

No screenshots, no coordinates, no vision.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

__all__ = ["UiAutomatorError", "StructuredDriver", "connect"]


class UiAutomatorError(Exception):
    """The device could not be driven through UiAutomator."""


def connect(serial: str = "emulator-5554", timeout: float = 20.0):
    """Connect to the device, or raise a driver-level error."""
    try:
        import uiautomator2 as u2  # imported late: optional dependency
    except Exception:  # noqa: BLE001 - any import problem means "not available"
        raise UiAutomatorError("uiautomator2 is not installed") from None
    try:
        device = u2.connect(serial)
        device.settings["wait_timeout"] = timeout
        # Stop the watcher: it can dismiss dialogs we are about to assert on.
        device.watcher.stop()
    except Exception:  # noqa: BLE001
        raise UiAutomatorError("device is not reachable") from None
    return device


@dataclass
class StructuredDriver:
    """A small, opinionated surface over uiautomator2."""

    device: Any
    wait: float = 20.0

    @classmethod
    def attach(cls, serial: str = "emulator-5554", wait: float = 20.0):
        return cls(device=connect(serial, timeout=wait), wait=wait)

    # -- reading -------------------------------------------------------

    def texts(self) -> list[str]:
        """Every visible text on screen, in tree order."""
        try:
            info = self.device.dump_hierarchy()
        except Exception:  # noqa: BLE001
            raise UiAutomatorError("cannot dump the hierarchy") from None
        import re
        return [t for t in re.findall(r'text="([^"]*)"', info) if t.strip()]

    def descs(self) -> list[str]:
        """content-desc values: many app buttons are icon-only and carry their
        label here rather than in `text` (拼多多的「直接拼成」就是这类)."""
        try:
            raw = self.device.dump_hierarchy()
        except Exception:  # noqa: BLE001
            raise UiAutomatorError("cannot dump the hierarchy") from None
        import re
        return [d for d in re.findall(r'content-desc="([^"]*)"', raw) if d.strip()]

    def has_desc(self, needle: str) -> bool:
        return any(needle in d for d in self.descs())

    def tap_desc(self, text: str, *, timeout: float | None = None) -> bool:
        """Tap an icon-only button by its content-desc."""
        try:
            element = self.device(descriptionContains=text)
            return bool(element.click_exists(timeout=timeout or self.wait))
        except Exception:  # noqa: BLE001
            raise UiAutomatorError(f"cannot tap desc {text!r}") from None

    def require_tap_desc(self, text: str, *, timeout: float | None = None) -> None:
        if not self.tap_desc(text, timeout=timeout):
            raise UiAutomatorError(f"no element with content-desc {text!r}")

    def has(self, text: str) -> bool:
        return text in self.texts()

    def current_package(self) -> str:
        try:
            return str(self.device.app_current().get("package", ""))
        except Exception:  # noqa: BLE001
            return ""

    # -- acting --------------------------------------------------------

    def tap(self, text: str, *, contains: bool = True, timeout: float | None = None) -> bool:
        """Tap the element whose text matches, waiting for it to appear."""
        selector = {"textContains": text} if contains else {"text": text}
        try:
            element = self.device(**selector)
            return bool(element.click_exists(timeout=timeout or self.wait))
        except Exception:  # noqa: BLE001
            raise UiAutomatorError(f"cannot tap {text!r}") from None

    def require_tap(self, text: str, *, contains: bool = True,
                    timeout: float | None = None) -> None:
        if not self.tap(text, contains=contains, timeout=timeout):
            raise UiAutomatorError(f"no element matching {text!r}")

    def type_text(self, text: str) -> None:
        try:
            self.device.send_keys(text, clear=False)
        except Exception:  # noqa: BLE001
            raise UiAutomatorError("cannot type") from None

    def set_text(self, field_text: str, value: str,
                 *, contains: bool = True) -> None:
        """Replace the content of the field identified by its placeholder/label."""
        selector = {"textContains": field_text} if contains else {"text": field_text}
        try:
            element = self.device(**selector)
            if not element.exists(timeout=self.wait):
                raise UiAutomatorError(f"no field {field_text!r}")
            element.set_text(value)
        except UiAutomatorError:
            raise
        except Exception:  # noqa: BLE001
            raise UiAutomatorError("cannot set text") from None

    def back(self) -> None:
        try:
            self.device.press("back")
        except Exception:  # noqa: BLE001
            raise UiAutomatorError("cannot press back") from None

    def wait_for(self, text: str, *, timeout: float | None = None) -> bool:
        deadline = time.monotonic() + (timeout or self.wait)
        while time.monotonic() < deadline:
            if self.has(text):
                return True
            time.sleep(1)
        return False

    # -- apps ----------------------------------------------------------

    def launch(self, package: str) -> None:
        try:
            self.device.app_start(package, wait=True)
        except Exception:  # noqa: BLE001
            raise UiAutomatorError(f"cannot launch {package}") from None

    def stop(self, package: str) -> None:
        try:
            self.device.app_stop(package)
        except Exception:  # noqa: BLE001
            raise UiAutomatorError(f"cannot stop {package}") from None

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "android_ui",
        "domain": "external_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
