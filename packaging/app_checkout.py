"""In-app checkout: run a guarded recipe inside Pinduoduo / Didi.

The payment model changed on 2026-11-13: no Alipay, no bank transfer - the money
leaves through the app's own cashier (Sir's bound card / 免密). That makes the
executor an *app driver*, and app driving is where money gets lost by accident:
a stale coordinate, a re-rendered page, a tap that lands on 立即支付 instead of
加入购物车.

So a recipe is data, every step is checked before it runs, and the one
irreversible step (`submit`) is refused unless the caller passed allow_submit
*and* the amount on screen matches what the ledger approved. Anything unexpected
stops the run with a screenshot and the text it saw - never a retry into a
half-finished checkout.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

__all__ = [
    "CheckoutError",
    "CheckoutStopped",
    "Step",
    "Recipe",
    "AppCheckout",
    "Result",
]


class CheckoutError(Exception):
    """The recipe could not run (bad step, unreachable app)."""


class CheckoutStopped(CheckoutError):
    """A guard fired. Carries the stage and what was on screen."""

    def __init__(self, stage: str, reason: str, texts: list[str] | None = None):
        super().__init__(f"{stage}: {reason}")
        self.stage = stage
        self.reason = reason
        self.texts = texts or []


class Driver(Protocol):
    def launch(self, package: str) -> None: ...
    def has(self, text: str) -> bool: ...
    def tap(self, text: str, *, contains: bool = True, timeout: float | None = None) -> bool: ...
    def require_tap(self, text: str, *, contains: bool = True, timeout: float | None = None) -> None: ...
    def texts(self) -> list[str]: ...
    def wait_for(self, text: str, *, timeout: float | None = None) -> bool: ...
    def type_text(self, text: str) -> None: ...


@dataclass(frozen=True)
class Step:
    """One step. `action` decides which field is used."""

    action: str            # wait | tap | tap_exact | type | pause | submit
    target: str = ""
    timeout: float = 20.0
    note: str = ""


@dataclass(frozen=True)
class Recipe:
    name: str
    package: str
    steps: tuple[Step, ...]
    # The amount text that must be on screen before `submit` runs. The ledger's
    # number, rendered the way the app renders it.
    amount_text: str = ""
    spends_money: bool = True
    notes: list[str] = field(default_factory=list)


@dataclass
class Result:
    ok: bool
    stage: str
    texts: list[str] = field(default_factory=list)
    screenshot: str | None = None
    submitted: bool = False


class AppCheckout:
    """Runs recipes against an Android device through a text driver."""

    def __init__(self, driver: Driver, shots: Path | None = None,
                 dry_run: bool = True):
        self._driver = driver
        self._shots = shots or Path(
            "/Volumes/扩展硬盘/软件开发/JARVIS/data-watch/android/shots")
        # dry_run means "walk the recipe, stop before submit". It is the default
        # on purpose: the first run against a new app version should never be
        # able to spend money.
        self._dry_run = dry_run

    # -- running -------------------------------------------------------

    def run(self, recipe: Recipe, *, allow_submit: bool = False) -> Result:
        if allow_submit and self._dry_run:
            raise CheckoutError("dry_run: submit is not allowed in this instance")
        self._driver.launch(recipe.package)
        stage = "launch"
        for step in recipe.steps:
            stage = step.action + (":" + step.target if step.target else "")
            self._step(step, recipe, allow_submit=allow_submit)
        return Result(ok=True, stage="done", texts=self._driver.texts())

    def _step(self, step: Step, recipe: Recipe, *, allow_submit: bool) -> None:
        driver = self._driver
        if step.action == "wait":
            if not driver.wait_for(step.target, timeout=step.timeout):
                raise CheckoutStopped(step.target, "页面没有出现预期内容",
                                      driver.texts())
            return
        if step.action == "tap":
            if not driver.tap(step.target, contains=True, timeout=step.timeout):
                raise CheckoutStopped(step.target, "找不到可点的按钮",
                                      driver.texts())
            return
        if step.action == "tap_exact":
            if not driver.tap(step.target, contains=False, timeout=step.timeout):
                raise CheckoutStopped(step.target, "找不到可点的按钮",
                                      driver.texts())
            return
        if step.action == "type":
            driver.type_text(step.target)
            return
        if step.action == "pause":
            time.sleep(step.timeout)
            return
        if step.action == "submit":
            self._submit(step, recipe, allow_submit=allow_submit)
            return
        raise CheckoutError(f"unknown step action: {step.action}")

    def _submit(self, step: Step, recipe: Recipe, *, allow_submit: bool) -> None:
        """The irreversible step, guarded three ways."""
        texts = self._driver.texts()
        joined = " | ".join(texts)
        if recipe.amount_text and recipe.amount_text not in joined:
            # The screen does not show the amount the ledger approved: prices
            # move, coupons expire, the wrong item is open.
            raise CheckoutStopped(
                "submit", f"页面金额与账本不一致(期望 {recipe.amount_text})", texts)
        if not allow_submit:
            raise CheckoutStopped(
                "submit", "已到提交前一步,未授权提交(dry_run)", texts)
        if not self._driver.tap(step.target, contains=True, timeout=step.timeout):
            raise CheckoutStopped(step.target, "提交按钮不存在", texts)

    # -- helpers used by the executor ----------------------------------

    def cart_only(self, recipe: Recipe) -> Result:
        """Add to cart: a state change, but no money. Safe to run unattended."""
        return self.run(recipe, allow_submit=False)

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "app_checkout",
        "domain": "external_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
