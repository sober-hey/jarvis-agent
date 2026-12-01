"""Cheap by default: claim the coupons, then pick the cheapest way to pay.

Sir's complaint after the Didi test was precise - the ride was booked at the
list price of 快车 (¥15.5) while the same trip on the same screen offered
惊喜特价 at ¥8.36, and two unclaimed coupons sat in 我的 → 月月领券. So the
ordering flow has to do what a careful person does, in this order:

1. claim whatever coupons the app will hand over today (claim_coupons);
2. read every product line on the confirmation page and take the cheapest one
   that still matches the requirement (pick_cheapest);
3. after the order exists, read back 已优惠 / 实付 and complain loudly if a
   coupon was available but nothing was deducted (read_discount).

The parsing is deliberately text-based and tolerant: product cards on these
screens are custom views whose accessibility text drifts between releases, so
everything that cannot be recognised is skipped rather than guessed - a wrong
click here spends money.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable

__all__ = [
    "CouponClaim",
    "ProductPrice",
    "claim_coupons",
    "pick_cheapest",
    "read_discount",
    "SavingsError",
]

# "一口价¥8.36", "预估¥15.5", "未拼成¥10.4", "预估¥11.56~13.52", "¥ 8-11 "
_PRICE_RE = re.compile(
    r"(?:一口价|预估|未拼成|拼成|固定价|打表计价)?\s*[¥￥]\s*"
    r"(\d+(?:\.\d{1,2})?)(?:\s*[~\-]\s*(\d+(?:\.\d{1,2})?))?"
)

# Cards that are a different product, not a different price of the same trip.
_NOT_A_CAR = {"快送", "送货", "代驾", "顺风车", "公交地铁", "青桔骑行", "包车",
              "接送机", "车主", "加油", "跑腿"}


class SavingsError(RuntimeError):
    """The screen did not look like the one we expected."""


@dataclass(frozen=True)
class CouponClaim:
    label: str
    claimed: bool


@dataclass(frozen=True)
class ProductPrice:
    name: str
    cents: int            # lowest price seen on that card, in cents
    high_cents: int | None  # upper bound when the card shows a range
    discount_cents: int   # "已优惠¥1.06" - a product discount, kept for display

    @property
    def sort_key(self) -> tuple[int, int]:
        # A range is judged by its top, so a "¥11.56~13.52" never outranks a
        # flat "¥11.85" just because its floor is lower.
        return (self.high_cents or self.cents, self.cents)


def _cents(text: str) -> tuple[int, int | None] | None:
    match = _PRICE_RE.search(text or "")
    if not match:
        return None
    low = round(float(match.group(1)) * 100)
    high = round(float(match.group(2)) * 100) if match.group(2) else None
    return low, high


def claim_coupons(driver: Any, *, max_claims: int = 12) -> list[CouponClaim]:
    """Press every 领取 on the page we are already on; stop when none is left.

    The caller navigates (我的 → 月月领券 / 领券中心); this only does the pressing,
    because that path differs per app and per release.
    """
    results: list[CouponClaim] = []
    for _ in range(max_claims):
        button = _first_claim_button(driver)
        if button is None:
            break
        label, x, y = button
        driver.device.click(x, y)
        results.append(CouponClaim(label=label, claimed=True))
        _settle(driver)
    return results


def _first_claim_button(driver: Any) -> tuple[str, int, int] | None:
    raw = driver.device.dump_hierarchy()
    for node in re.finditer(r"<node[^>]*>", raw):
        segment = node.group(0)
        text = re.search(r' text="(领取|立即领取)"', segment)
        bounds = re.search(r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', segment)
        if text and bounds:
            x1, y1, x2, y2 = map(int, bounds.groups())
            if x2 > x1 and y2 > y1:
                return text.group(1), (x1 + x2) // 2, (y1 + y2) // 2
    return None


def _settle(driver: Any, seconds: float = 4.0) -> None:
    import time
    time.sleep(seconds)


def pick_cheapest(texts: Iterable[str]) -> ProductPrice | None:
    """Cheapest product line among the cards a confirmation page exposes.

    `texts` is the accessibility text of the page, already flattened by the
    caller. Cards look like:

        惊喜特价 / 一口价¥8.36
        特惠快车 / 一口价¥10.03 / -¥1.06
        出租车 / 预估价¥11.56~13.52
    """
    items = [t.strip() for t in texts if t and t.strip()]
    best: ProductPrice | None = None
    for index, text in enumerate(items):
        if text in _NOT_A_CAR or _is_discount_marker(text):
            continue
        price = _cents(text)
        if price is None:
            continue
        name = _product_name(items, index)
        if name is None:
            continue
        low, high = price
        discount = _discount_near(items, index)
        candidate = ProductPrice(name=name, cents=low, high_cents=high,
                                 discount_cents=discount)
        if best is None or candidate.sort_key < best.sort_key:
            best = candidate
    return best


def _is_discount_marker(text: str) -> bool:
    """`-¥1.06`, `省¥3`, `已优惠¥1.89` are savings, not prices to choose between."""
    return bool(re.match(r"^\s*[-+]\s*[¥￥]", text)) or any(
        word in text for word in ("省", "优惠", "立减", "抵扣"))


def _product_name(items: list[str], index: int) -> str | None:
    # The card's title sits immediately before its price line.
    for back in range(1, 3):
        if index - back < 0:
            return None
        candidate = items[index - back]
        if candidate in _NOT_A_CAR or _is_discount_marker(candidate):
            return None
        if not _PRICE_RE.search(candidate) and not candidate.startswith(("-", "+")):
            return candidate
    return None


def _discount_near(items: list[str], index: int) -> int:
    for forward in range(1, 3):
        if index + forward >= len(items):
            break
        match = re.search(r"-\s*[¥￥]\s*(\d+(?:\.\d{1,2})?)", items[index + forward])
        if match:
            return round(float(match.group(1)) * 100)
    return 0


def read_discount(texts: Iterable[str]) -> dict[str, int | bool | None]:
    """Read back what the order actually charged.

    Returns `paid_cents`, `saved_cents` (已优惠/优惠) and `coupon_used`, which is
    False when the page shows a coupon area with an explicit zero discount -
    the case Sir hit, where a claimed coupon silently did nothing.
    """
    paid = saved = None
    coupon_used: bool | None = None
    for raw in texts:
        text = (raw or "").strip()
        if not text:
            continue
        if paid is None and re.search(r"(实付|合计|共计)", text):
            found = _cents(text)
            if found:
                paid = found[0]
        if saved is None and "优惠" in text:
            found = _cents(text)
            if found:
                saved = found[0]
                coupon_used = saved > 0
        if coupon_used is None and re.search(r"(未使用优惠券|无可用优惠券)", text):
            coupon_used = False
    return {"paid_cents": paid, "saved_cents": saved, "coupon_used": coupon_used}

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "app_savings",
        "domain": "external_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
