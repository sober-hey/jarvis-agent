"""Claim every coupon the shopping apps will hand over, and know when not to.

Sir's rule, 2026-11-13:

* **every day**, go and claim whatever is claimable in each app we use;
* when he asks for an **order**, claim first, then place it;
* when he asks for a **ride right now**, do NOT spend time claiming - the
  coupon is worth a few yuan, being late is worth more.

So this module is the coupon half of that: `claim_app` drives one app's claim
screens, `claim_all` walks the apps, and `should_claim_first` is the policy hook
the ordering flow calls before it starts.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

__all__ = [
    "ClaimReport",
    "claim_all",
    "claim_app",
    "claim_buttons",
    "should_claim_first",
    "write_report",
]

#: Text that means "there is something here to claim". Deliberately NOT "领券":
#: that is the name of the page we navigate to (月月领券), and tapping it in a
#: loop just re-enters the page - which is exactly how one claim run recorded 25
#: fake "claims" on 2026-11-13.
CLAIM_WORDS = ("领取", "去领取", "立即领取", "一键领取")

#: Text that means "this one is already taken" - never tap these again.
CLAIMED_WORDS = ("已领取", "已领完", "已抢光", "去使用", "立即使用", "3天失效", "已失效")


@dataclass
class ClaimReport:
    app: str
    claimed: int = 0
    already: int = 0
    seen: list[str] = field(default_factory=list)
    error: str | None = None
    note: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def should_claim_first(intent: str) -> bool:
    """True unless the user wants a ride immediately.

    `intent` is what the brain decided the user asked for. Only the clearly
    time-critical ones skip the coupon detour; anything ambiguous claims first,
    because a coupon costs seconds and money is the thing we are optimising.
    """
    normalized = (intent or "").strip().lower()
    return normalized not in {"ride_immediate", "ride_now", "立刻订车", "马上叫车"}


def claim_buttons(hierarchy: str) -> tuple[list[tuple[str, int, int]], int]:
    """Split the page's tap targets into (claimable, already-taken count)."""
    claimable: list[tuple[str, int, int]] = []
    already = 0
    for node in re.finditer(r"<node[^>]*>", hierarchy):
        segment = node.group(0)
        text = re.search(r' text="([^"]*)"', segment)
        if not text:
            continue
        label = text.group(1).strip()
        if any(word in label for word in CLAIMED_WORDS):
            already += 1
            continue
        if not any(word in label for word in CLAIM_WORDS):
            continue
        # "领取" alone, or a button that starts with it; not a sentence about it.
        if len(label) > 8:
            continue
        bounds = re.search(r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', segment)
        if not bounds:
            continue
        x1, y1, x2, y2 = map(int, bounds.groups())
        if x2 > x1 and y2 > y1:
            claimable.append((label, (x1 + x2) // 2, (y1 + y2) // 2))
    return claimable, already


def claim_app(driver: Any, app: str, *, navigate: Callable[[Any], bool] | None = None,
              max_claims: int = 25, settle: float = 3.5) -> ClaimReport:
    """Walk one app's claim screens and press everything claimable."""
    report = ClaimReport(app=app)
    try:
        if navigate is not None and not navigate(driver):
            report.error = "navigation_failed"
            return report
        tapped: set[tuple[int, int]] = set()
        for _ in range(max_claims):
            claimable, already = claim_buttons(driver.device.dump_hierarchy())
            report.already = max(report.already, already)
            # A button that did not change after a tap (an entry point, or an
            # offer that keeps offering) must not be pressed twice.
            fresh = [c for c in claimable if (c[1], c[2]) not in tapped]
            if not fresh:
                break
            label, x, y = fresh[0]
            tapped.add((x, y))
            driver.device.click(x, y)
            report.claimed += 1
            report.seen.append(label)
            time.sleep(settle)
    except Exception as exc:  # noqa: BLE001 - a claim run must never crash the day
        report.error = type(exc).__name__
    return report


def claim_all(driver: Any, apps: Iterable[str],
              navigators: dict[str, Callable[[Any], bool]]) -> list[ClaimReport]:
    return [claim_app(driver, app, navigate=navigators.get(app))
            for app in apps]


def write_report(reports: list[ClaimReport], directory: str | Path,
                 day: str) -> Path:
    target = Path(directory) / f"{day}.json"
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    payload = {
        "day": day,
        "total_claimed": sum(r.claimed for r in reports),
        "apps": [r.as_dict() for r in reports],
    }
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2))
    return target

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "coupon_runner",
        "domain": "external_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
