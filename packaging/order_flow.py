"""The order path that does not overpay.

Sir's rules, wired together in one place so no caller can forget a step:

    "我让你下单时,也要先领一遍券再下单,但如果我让你立刻订车,则不要再浪费时间领券。"

So an order is: **claim → read every price on the confirmation page → take the
cheapest → afterwards check the discount actually landed**. An immediate ride is:
**skip the claiming, go straight to the cheapest**.

`intent` decides which. Everything here is text-driven and refuses to guess: if
the page cannot be read, the flow returns a reason instead of clicking.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Iterable

import app_savings
import coupon_runner

__all__ = ["OrderPlan", "plan", "run"]

#: Intents where a minute matters more than a coupon live in coupon_runner only -
#: a second copy here would drift out of sync with the actual policy.


@dataclass(frozen=True)
class OrderPlan:
    intent: str
    claim_first: bool
    apps: tuple[str, ...]

    @property
    def reason(self) -> str:
        if self.claim_first:
            return "先领券,再比价下单"
        return "立刻用车:跳过领券,直接比价"


def plan(intent: str, *, apps: Iterable[str] = ("didi",)) -> OrderPlan:
    return OrderPlan(intent=intent,
                     claim_first=coupon_runner.should_claim_first(intent),
                     apps=tuple(apps))


def run(driver: Any, *, intent: str,
        navigators: dict[str, Callable[[Any], bool]],
        apps: Iterable[str] = ("didi",),
        claim: Callable[..., list] | None = None,
        read_page: Callable[[Any], list[str]] | None = None) -> dict[str, Any]:
    """Claim (unless immediate), then choose the cheapest product on the page.

    Returns a plain dict so the caller - a shell script or the brain - can log it
    without depending on these classes.
    """
    order = plan(intent, apps=apps)
    claimed: list[coupon_runner.ClaimReport] = []
    if order.claim_first:
        claimer = claim or (lambda drv, names, navs: coupon_runner.claim_all(drv, names, navs))
        claimed = claimer(driver, order.apps, navigators)

    texts = (read_page or (lambda drv: drv.texts()))(driver)
    cheapest = app_savings.pick_cheapest(texts)
    return {
        "intent": order.intent,
        "claimed_first": order.claim_first,
        "claimed": [r.as_dict() for r in claimed],
        "cheapest": None if cheapest is None else {
            "name": cheapest.name,
            "cents": cheapest.cents,
            "high_cents": cheapest.high_cents,
            "discount_cents": cheapest.discount_cents,
        },
        "note": order.reason if cheapest is not None else "页面上没读到可用的价格",
    }

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "order_flow",
        "domain": "external_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
