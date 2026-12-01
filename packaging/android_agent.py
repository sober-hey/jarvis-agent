"""Drive an Android emulator over adb, for the apps that have no web version.

Pinduoduo and the ride-hailing apps only exist as apps, so a browser cannot reach
them. This module is the app-side counterpart of `alipay_driver`: boot one
emulator, then talk to it with adb - dump the UI, find a node by its visible
text, tap it, type, screenshot.

Design notes that matter in practice:

  * **The window stays visible.** Human-only steps (SMS code, face check, a
    slider inside an app) must be doable by the user in the emulator window, so
    the default is a normal window, not `-no-window`. JARVIS still drives it by
    adb; the two do not collide because adb input goes to the same display.
  * **Tap by text, not by coordinates.** Layouts differ by device and font, and
    a hard-coded coordinate is wrong the moment the app updates.
  * **Every action is bounded.** A missing node raises instead of tapping
    blindly: an accidental tap in a shop or a payment screen costs money.
  * **Screenshots on demand**, because "what did it actually see" is the first
    question whenever an app flow fails.
"""

from __future__ import annotations

import re
import subprocess
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

SDK = Path("/Volumes/扩展硬盘/软件开发/JARVIS/android/sdk")
ADB = SDK / "platform-tools/adb"
EMULATOR = SDK / "emulator/emulator"
AVD_NAME = "jarvis"
SHOTS = Path("/Volumes/扩展硬盘/软件开发/JARVIS/data-watch/android/shots")

__all__ = ["AndroidError", "Node", "AndroidDevice"]


class AndroidError(Exception):
    """The device could not be reached, or a UI step could not be found."""


@dataclass(frozen=True)
class Node:
    text: str
    resource_id: str
    class_name: str
    bounds: tuple[int, int, int, int]  # x1, y1, x2, y2
    clickable: bool

    @property
    def center(self) -> tuple[int, int]:
        x1, y1, x2, y2 = self.bounds
        return (x1 + x2) // 2, (y1 + y2) // 2


_BOUNDS = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")


class AndroidDevice:
    """One emulator, addressed through adb."""

    def __init__(self, avd: str = AVD_NAME, serial: str = "emulator-5554",
                 adb: Path = ADB, emulator: Path = EMULATOR,
                 shots: Path = SHOTS, timeout: float = 60.0):
        self.avd = avd
        self.serial = serial
        self._adb = adb
        self._emulator = emulator
        self._shots = shots
        self._timeout = timeout

    # -- process -------------------------------------------------------

    def _run(self, *arguments: str, timeout: float | None = None,
             binary: Path | None = None) -> str:
        target = binary or self._adb
        if not target.exists():
            raise AndroidError(f"missing binary: {target.name}")
        argv = [str(target), *arguments]
        try:
            proc = subprocess.run(argv, capture_output=True, text=True,
                                  timeout=timeout or self._timeout, check=False)
        except subprocess.TimeoutExpired:
            raise AndroidError("adb timed out") from None
        except OSError:
            raise AndroidError("adb could not be started") from None
        if proc.returncode != 0:
            raise AndroidError(f"adb failed: {(proc.stderr or '').strip()[:120]}")
        return proc.stdout

    def shell(self, *arguments: str) -> str:
        return self._run("-s", self.serial, "shell", *arguments)

    def booted(self) -> bool:
        try:
            out = self._run("devices")
        except AndroidError:
            return False
        return any(line.split("\t")[0] == self.serial and "device" in line
                   for line in out.splitlines())

    def start(self, wait_s: int = 240) -> None:
        """Boot the AVD if it is not already up, and wait for the launcher."""
        if self.booted():
            return
        if not self._emulator.exists():
            raise AndroidError("emulator binary missing")
        subprocess.Popen(
            [str(self._emulator), "-avd", self.avd,
             "-gpu", "swiftshader_indirect",  # software GL: no games, no crashes
             "-no-boot-anim", "-no-snapshot-save",
             "-memory", "3072", "-cores", "2",
             "-netdelay", "none", "-netspeed", "full"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            if self.booted() and self._boot_completed():
                return
            time.sleep(5)
        raise AndroidError("emulator did not finish booting")

    def _boot_completed(self) -> bool:
        try:
            return self.shell("getprop", "sys.boot_completed").strip() == "1"
        except AndroidError:
            return False

    # -- UI ------------------------------------------------------------

    def dump(self) -> list[Node]:
        """Every visible node with its text and bounds."""
        self.shell("uiautomator", "dump", "/sdcard/ui.xml")
        raw = self.shell("cat", "/sdcard/ui.xml")
        if "<hierarchy" not in raw:
            raise AndroidError("uiautomator produced no hierarchy")
        try:
            root = ET.fromstring(raw)
        except ET.ParseError:
            raise AndroidError("unparseable hierarchy") from None
        nodes: list[Node] = []
        for element in root.iter("node"):
            bounds = _BOUNDS.match(element.get("bounds", "") or "")
            if not bounds:
                continue
            nodes.append(Node(
                text=(element.get("text") or "").strip(),
                resource_id=(element.get("resource-id") or "").strip(),
                class_name=(element.get("class") or "").strip(),
                bounds=tuple(int(x) for x in bounds.groups()),  # type: ignore[arg-type]
                clickable=(element.get("clickable") == "true"),
            ))
        return nodes

    def find(self, text: str = "", *, resource_id: str = "",
             class_name: str = "", contains: bool = False) -> Node | None:
        """First node matching the given predicate."""
        for node in self.dump():
            if text and ((text in node.text) if contains else (node.text == text)):
                return node
            if resource_id and node.resource_id == resource_id:
                return node
            if class_name and node.class_name == class_name:
                return node
        return None

    def tap(self, x: int, y: int) -> None:
        self.shell("input", "tap", str(x), str(y))

    def tap_text(self, text: str, contains: bool = False) -> None:
        node = self.find(text, contains=contains)
        if node is None:
            raise AndroidError(f"no node with text {text!r}")
        self.tap(*node.center)

    def type_text(self, text: str) -> None:
        # adb's input text cannot carry spaces or shell metacharacters.
        escaped = text.replace(" ", "%s").replace("'", "")
        self.shell("input", "text", escaped)

    def key(self, code: str) -> None:
        self.shell("input", "keyevent", code)

    def back(self) -> None:
        self.key("KEYCODE_BACK")

    def home(self) -> None:
        self.key("KEYCODE_HOME")

    def screenshot(self, label: str) -> Path:
        self._shots.mkdir(parents=True, exist_ok=True)
        path = self._shots / f"{label}-{int(time.time())}.png"
        raw = subprocess.run([str(self._adb), "-s", self.serial, "exec-out",
                              "screencap", "-p"], capture_output=True,
                             timeout=self._timeout, check=False)
        if raw.returncode != 0 or not raw.stdout:
            raise AndroidError("screenshot failed")
        path.write_bytes(raw.stdout)
        return path

    # -- apps ----------------------------------------------------------

    def install(self, apk: Path) -> None:
        if not apk.is_file():
            raise AndroidError("apk not found")
        self._run("-s", self.serial, "install", "-r", str(apk),
                  timeout=max(self._timeout, 300))

    def launch(self, package: str) -> None:
        self.shell("monkey", "-p", package, "-c",
                   "android.intent.category.LAUNCHER", "1")

    def running(self, package: str) -> bool:
        out = self.shell("dumpsys", "window", "windows")
        return package in out

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "android_agent",
        "domain": "external_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
