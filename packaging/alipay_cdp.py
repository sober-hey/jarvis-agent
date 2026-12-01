"""Minimal Chrome DevTools Protocol client over a websocket.

Only what the Alipay driver needs: attach to a page target, evaluate JS, click
at a point, type text, navigate, screenshot. Deliberately small - every method
here is one the driver actually uses, so there is nothing to rot.

Requires `websockets` (installed in the gateway venv).
"""

from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from websockets.sync.client import connect

__all__ = ["CDPError", "Page"]


class CDPError(Exception):
    """A protocol call failed or the socket went away."""


@dataclass
class Page:
    websocket_url: str
    timeout: float = 30.0

    def __post_init__(self) -> None:
        # Chrome can stall for a while when a modal captcha is up; a short
        # keepalive ping would tear the socket down mid-wait.
        self._ws = connect(self.websocket_url, max_size=None,
                           open_timeout=self.timeout,
                           ping_interval=20, ping_timeout=120)
        self._id = 0
        self.send("Page.enable")
        self.send("Runtime.enable")

    def _reconnect(self) -> None:
        try:
            self._ws.close()
        except Exception:
            pass
        self._ws = connect(self.websocket_url, max_size=None,
                           open_timeout=self.timeout,
                           ping_interval=20, ping_timeout=120)
        self.send("Page.enable")
        self.send("Runtime.enable")

    # -- plumbing ------------------------------------------------------

    # Retrying a command that has already taken effect is how you click a payment
    # button twice. Only reads and page-level setup are safe to repeat.
    _IDEMPOTENT = {"Runtime.evaluate", "Page.enable", "Runtime.enable",
                   "Page.captureScreenshot", "Page.navigate", "DOM.getDocument"}

    def send(self, method: str, **params: Any) -> dict:
        try:
            return self._send_once(method, **params)
        except CDPError as first:
            if method not in self._IDEMPOTENT:
                raise
            # One transparent reconnect: a dropped socket is common while a
            # human takes minutes to solve a captcha, and it is not a failure.
            try:
                self._reconnect()
                return self._send_once(method, **params)
            except Exception:
                raise first

    def _send_once(self, method: str, **params: Any) -> dict:
        self._id += 1
        mid = self._id
        try:
            self._ws.send(json.dumps({"id": mid, "method": method,
                                      "params": params}))
            while True:
                message = json.loads(self._ws.recv())
                if message.get("id") != mid:
                    continue
                if "error" in message:
                    raise CDPError(f"{method}: {message['error'].get('message')}")
                return message.get("result", {})
        except CDPError:
            raise
        except Exception:
            raise CDPError(f"{method} failed") from None

    def close(self) -> None:
        try:
            self._ws.close()
        except Exception:
            pass

    # -- pages ---------------------------------------------------------

    def goto(self, url: str, settle: float = 1.5) -> None:
        self.send("Page.navigate", url=url)
        self.wait_ready()
        time.sleep(settle)

    def wait_ready(self, timeout: float | None = None) -> None:
        deadline = time.monotonic() + (timeout or self.timeout)
        while time.monotonic() < deadline:
            try:
                if self.eval("document.readyState") == "complete":
                    return
            except CDPError:
                pass
            time.sleep(0.4)

    def eval(self, expression: str) -> Any:
        result = self.send("Runtime.evaluate", expression=expression,
                           returnByValue=True, awaitPromise=True)
        return result.get("result", {}).get("value")

    def text(self) -> str:
        return self.eval("document.body ? document.body.innerText : ''") or ""

    def click(self, selector: str) -> bool:
        """Click by element centre - real mouse events, not a synthetic click."""
        box = self.eval(f"""(() => {{
            const el = document.querySelector({json.dumps(selector)});
            if (!el) return null;
            const r = el.getBoundingClientRect();
            if (!r.width || !r.height) return null;
            return [Math.round(r.x + r.width/2), Math.round(r.y + r.height/2)];
        }})()""")
        if not box:
            return False
        for kind in ("mousePressed", "mouseReleased"):
            self.send("Input.dispatchMouseEvent", type=kind, x=box[0], y=box[1],
                      button="left", clickCount=1)
            time.sleep(0.05)
        time.sleep(0.3)
        return True

    def type_text(self, selector: str, text: str) -> bool:
        """Focus a field with a real click, then insert text as a keyboard would."""
        if not self.click(selector):
            return False
        self.send("Input.insertText", text=text)
        time.sleep(0.25)
        return True

    def value_length(self, selector: str) -> int:
        return int(self.eval(
            f"(document.querySelector({json.dumps(selector)})||{{}}).value?.length || 0") or 0)

    def screenshot(self, path: Path) -> bool:
        data = self.send("Page.captureScreenshot", format="png").get("data")
        if not data:
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(base64.b64decode(data))
        return True

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "alipay_cdp",
        "domain": "external_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
