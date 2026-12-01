"""Watch the Didi screen and publish the ride it shows.

`GET /v1/rides/active` (see ride_state.py) is only as good as what feeds it. This
module is the feeder: it reads the trip screen's accessibility text every few
seconds, decides which stage the trip is in, and writes whatever the screen
actually shows - driver name, plate, ETA - into the ride store.

Deliberate choices:

* **Text, never coordinates.** These screens relayout between releases.
* **Only publish what is visible.** A missing driver name stays missing; the
  phone hides the row. Inventing "司机师傅" would look like data.
* **Terminal is final.** Once the screen says cancelled/completed we publish that
  state and stop; ride_state already reports those as "no active ride".
"""

from __future__ import annotations

import re
import time
from typing import Any, Callable, Iterable

import ride_state

__all__ = ["RideSnapshot", "parse_trip_screen", "track", "TERMINAL"]

TERMINAL = {"completed", "cancelled"}

#: Order matters: the earliest match wins, so the most specific phrases come
#: first ("订单已取消" must not be read as "已叫车").
STAGE_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("订单已取消", "已取消", "取消成功", "行程已取消"), "cancelled"),
    (("行程结束", "行程已完成", "已到达目的地", "支付完成", "感谢乘坐"), "completed"),
    (("行程中", "已上车", "正在前往目的地", "距目的地"), "riding"),
    (("已到达上车点", "司机已到达", "正在等待", "已在上车点"), "waiting"),
    (("司机正在赶来", "司机已接单", "正在赶来", "接驾中"), "arriving"),
    (("正在为你找车", "正在派单", "寻找司机", "已通知附近司机", "为您寻找司机"),
     "matching"),
    (("已叫车", "呼叫中", "已提交", "正在呼叫", "等待接单"), "requested"),
)

#: Mainland plates. Kept tight: a loose pattern would match order numbers.
PLATE_RE = re.compile(
    r"[京津沪渝冀豫云辽黑湘皖鲁新苏浙赣鄂桂甘晋蒙陕吉闽贵粤青藏川宁琼]"
    r"[A-HJ-NP-Z][·\s\-]?[A-HJ-NP-Z0-9]{5,6}")

DRIVER_RE = re.compile(r"([\u4e00-\u9fa5]{1,3})(师傅|师付|司机)")
ETA_MIN_RE = re.compile(r"(?:约|预计|还有)?\s*(\d{1,3})\s*分钟")
ETA_SEC_RE = re.compile(r"(\d{1,3})\s*秒")
DISTANCE_RE = re.compile(r"(\d+(?:\.\d)?)\s*(公里|km|米)")


class RideSnapshot(dict):
    """A ride payload ready for ride_state.write_ride."""


def _first_match(rules: Iterable[tuple[tuple[str, ...], str]], texts: list[str]) -> str | None:
    joined = " ".join(texts)
    for keywords, status in rules:
        if any(keyword in joined for keyword in keywords):
            return status
    return None


def parse_trip_screen(texts: Iterable[str], *, ride_id: str,
                      pickup: str | None = None,
                      destination: str | None = None) -> RideSnapshot | None:
    """Turn one screen's text into a ride payload, or None if it is not a trip."""
    items = [str(t).strip() for t in texts if str(t).strip()]
    if not items:
        return None
    status = _first_match(STAGE_RULES, items)
    if status is None:
        return None

    snapshot: RideSnapshot = {"ride_id": ride_id, "provider": "didi", "status": status}
    joined = " ".join(items)

    plate = PLATE_RE.search(joined)
    if plate:
        snapshot["car_plate"] = plate.group(0).replace(" ", "")

    driver = DRIVER_RE.search(joined)
    if driver:
        snapshot["driver_name"] = driver.group(1) + driver.group(2)

    eta = ETA_MIN_RE.search(joined)
    if eta:
        snapshot["eta_seconds"] = int(eta.group(1)) * 60
    else:
        seconds = ETA_SEC_RE.search(joined)
        if seconds:
            snapshot["eta_seconds"] = int(seconds.group(1))

    distance = DISTANCE_RE.search(joined)
    if distance:
        value = float(distance.group(1))
        snapshot["distance_meters"] = int(value * 1000 if distance.group(2) in ("公里", "km") else value)

    # The screen's own wording beats ours: Didi knows which stage it is in.
    for item in items:
        if any(word in item for word in ("司机正在", "正在赶来", "已到达", "行程中",
                                         "找车", "取消", "已接单")) and len(item) <= 24:
            snapshot["status_text"] = item
            break

    if pickup:
        snapshot["pickup"] = pickup
    if destination:
        snapshot["destination"] = destination
    return snapshot


def track(driver: Any, store_dir: str | Any, *, ride_id: str,
          interval: float = 10.0, max_seconds: float = 90 * 60,
          pickup: str | None = None, destination: str | None = None,
          clock: Callable[[], float] = time.monotonic,
          sleeper: Callable[[float], None] = time.sleep) -> list[dict[str, Any]]:
    """Poll the screen until the trip ends, publishing each new stage once.

    Returns the stages written, oldest first - useful for the log and for tests.
    """
    started = clock()
    written: list[dict[str, Any]] = []
    last: dict[str, Any] | None = None
    while clock() - started < max_seconds:
        try:
            texts = driver.texts()
        except Exception:  # noqa: BLE001 - a flaky dump is not a reason to die
            sleeper(interval)
            continue
        snapshot = parse_trip_screen(texts, ride_id=ride_id, pickup=pickup,
                                     destination=destination)
        # Publish on ANY visible change, not just on a status change: the driver's
        # name and plate usually appear while the trip is already `arriving`, and
        # keying on status alone meant the phone never saw who was coming.
        if snapshot is not None and snapshot != last:
            ride_state.write_ride(store_dir, snapshot)
            written.append(snapshot)
            last = dict(snapshot)
            if snapshot["status"] in TERMINAL:
                break
        sleeper(interval)
    return written

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "ride_tracker",
        "domain": "external_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
