"""A dedicated, long-lived Chromium for JARVIS's own accounts.

Why this exists rather than an agent-space browser: Alipay's web session dies
when the browser (or the ephemeral space holding it) goes away, and a payment
executor that needs a human to re-authenticate every few hours is not an
executor. This module keeps one Chromium alive on its own profile directory, so
the cookie jar is on disk, survives restarts, and is never shared with the
user's own browser.

Design rules:

  * One profile, owned by JARVIS: `<state>/browser`. Never the user's profile.
  * The process is *kept*: callers use `ensure_running()`; nothing here quits the
    browser after a task. A launchd job (`com.sober.jarvis.alipay-browser`) does
    the same at boot.
  * Remote debugging binds to 127.0.0.1 only.
  * Headless by default (no window stealing focus). `headless=False` when a human
    has to clear a captcha, because then the window must be visible.
  * No credentials here: the caller supplies text to type; this module never
    reads the keychain.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
DEFAULT_PROFILE = Path("/Volumes/扩展硬盘/软件开发/JARVIS/data-watch/spend/browser")
DEFAULT_PORT = 0  # 0 = pick a free port per launch, see Chrome.port_file

__all__ = ["BrowserUnavailable", "Chrome", "CHROME", "DEFAULT_PROFILE"]


class BrowserUnavailable(Exception):
    """The browser could not be started or reached."""


@dataclass
class Chrome:
    profile: Path = DEFAULT_PROFILE
    port: int = DEFAULT_PORT
    headless: bool = True
    binary: str = CHROME
    startup_timeout: float = 30.0

    # -- process -------------------------------------------------------

    def port_file(self) -> Path:
        return self.profile / "debug-port"

    def _resolve_port(self) -> int:
        """A random, unforgeable-ish port beats a fixed one.

        Any local process can talk to a debugging port; with a constant port an
        attacker could serve a fake endpoint and harvest whatever is typed into
        "the browser". A fresh port per launch, recorded in a 0600 file inside a
        0700 directory, removes the guesswork.
        """
        if self.port:
            return self.port
        try:
            recorded = int(self.port_file().read_text().strip())
            if recorded:
                return recorded
        except (OSError, ValueError):
            pass
        return 0

    def debug_url(self) -> str:
        return f"http://127.0.0.1:{self._resolve_port()}/json/version"

    def running(self) -> bool:
        try:
            with urllib.request.urlopen(self.debug_url(), timeout=2):
                return True
        except (urllib.error.URLError, OSError):
            return False

    def _stray_processes(self) -> list[int]:
        """PIDs of Chromium instances holding this profile."""
        proc = subprocess.run(["pgrep", "-f", f"user-data-dir={self.profile}"],
                              capture_output=True, text=True, check=False)
        return [int(x) for x in proc.stdout.split() if x.strip().isdigit()]

    def ensure_running(self, force: bool = False) -> None:
        """Start Chromium if it is not already serving the debug port.

        A process can hold the profile while answering on a port we no longer
        know about (a crash, a manual launch, a stale port file). Such a process
        makes a fresh launch fail with "profile in use", so it is stopped first -
        the cookie jar is on disk, so the session survives.
        """
        if self.running():
            return
        stray = self._stray_processes()
        if stray and not force:
            # A process holds the profile but is not answerable on any port we
            # know. Killing it would throw away a live Alipay session for
            # nothing, so refuse and let a human decide.
            raise BrowserUnavailable("profile held by an unresponsive process")
        if stray:
            for pid in stray:
                subprocess.run(["kill", "-TERM", str(pid)], check=False,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and self._stray_processes():
                time.sleep(0.5)
            try:
                self.port_file().unlink()
            except OSError:
                pass
            self.port = 0
        if not self.port:
            # Ask the OS for a free port by binding and closing; the window
            # between close and Chrome's bind is small and a collision only means
            # a retry, not a security hole.
            import socket

            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                self.port = sock.getsockname()[1]
            try:
                self.port_file().write_text(str(self.port))
                os.chmod(self.port_file(), 0o600)
            except OSError:
                pass
        self.profile.mkdir(parents=True, exist_ok=True)
        os.chmod(self.profile, 0o700)
        args = [
            self.binary,
            f"--user-data-dir={self.profile}",
            f"--remote-debugging-port={self.port}",
            "--remote-debugging-address=127.0.0.1",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-features=Translate,MediaRouter",
            "--disable-backgrounding-occluded-windows",
            "--window-size=1280,940",
        ]
        if self.headless:
            args.append("--headless=new")
        args.append("about:blank")
        try:
            subprocess.Popen(args, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError:
            raise BrowserUnavailable("chrome could not be started") from None
        (self.profile / "chrome.pid").write_text(str(self.port))  # kept for tooling
        deadline = time.monotonic() + self.startup_timeout
        while time.monotonic() < deadline:
            if self.running():
                return
            time.sleep(0.5)
        raise BrowserUnavailable("chrome did not open the debug port")

    def stop(self) -> None:
        """Kill the browser holding this profile (only this one)."""
        subprocess.run(["pkill", "-f", f"user-data-dir={self.profile}"],
                       check=False, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if not self.running():
                return
            time.sleep(0.5)
        raise BrowserUnavailable("browser did not stop")

    # -- targets -------------------------------------------------------

    def targets(self) -> list[dict]:
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{self._resolve_port()}/json/list", timeout=5) as response:
                return json.load(response)
        except (urllib.error.URLError, OSError, ValueError):
            raise BrowserUnavailable("cannot list targets") from None

    def page_target(self, match: str = "") -> dict | None:
        """An existing page target, preferring one whose URL contains `match`."""
        pages = [t for t in self.targets() if t.get("type") == "page"]
        if not pages:
            return None
        for page in pages:
            if match and match in (page.get("url") or ""):
                return page
        return pages[0]

    def open_target(self, url: str) -> dict:
        """Create a page target. Used when no suitable tab exists."""
        request = urllib.request.Request(
            "http://127.0.0.1:%d/json/new?%s"
            % (self._resolve_port(), urllib.parse.quote(url, safe="")), method="PUT")
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return json.load(response)
        except (urllib.error.URLError, OSError, ValueError):
            raise BrowserUnavailable("cannot open a page") from None

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "alipay_browser",
        "domain": "external_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
