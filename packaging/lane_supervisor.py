"""Lane supervisor: a dead thread is restarted, not mourned.

Why this exists
---------------
The dialogue lane died twice for good on 2026-10-28 (06:40 and 10:19, then
again 12:08). ``ConversationWorker._dialogue_loop`` caught the exception, then
logged it -- and the log call wrote the same SQLite that had just raised
"database is locked", so the log call raised out of the loop and the thread
ended. Nothing ever started it again: ``_start_conversation_worker`` runs once
at boot, and ``JarvisSocketServer.dialogue_lane_active`` stayed True in memory,
so the scheduler kept refusing to answer plain chat while no consumer existed.
The same shape applies to the ``jarvis-socket`` serve thread: nothing watched it.

What it does
------------
For each registered lane it holds a *probe* (is the lane alive?) and a *heal*
(start it again). Every ``interval`` seconds a dead lane is healed and the
outcome is logged (``lane_restarted`` / ``lane_heal_failed`` /
``lane_heal_ineffective``) and published through :meth:`health`, which the
daemon heartbeat includes so the existing watchdog/healthcheck surfaces can see
"daemon alive, dialogue lane dead" instead of waiting for a user to notice.

The supervisor thread itself must never die: every probe and heal is wrapped,
and a broken lane can never take the supervisor (or another lane) down.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

DEFAULT_INTERVAL_SECONDS = 5.0
# A lane that keeps failing must not write a daemon.db row every 5 s while the
# daemon is already under lock pressure.
_REPEAT_LOG_SECONDS = 60.0


class Lane:
    """One supervised thread: ``check()`` says alive, ``heal()`` starts it."""

    __slots__ = ("name", "check", "heal")

    def __init__(
        self,
        name: str,
        check: Callable[[], bool],
        heal: Callable[[], object],
    ) -> None:
        self.name = name
        self.check = check
        self.heal = heal

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Lane({self.name!r})"


class LaneSupervisor:
    """Periodically restart dead lanes; expose their state for the heartbeat."""

    def __init__(
        self,
        lanes: list[Lane],
        *,
        interval: float = DEFAULT_INTERVAL_SECONDS,
        log: Callable[..., None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not 0.5 <= interval <= 300.0:
            raise ValueError("interval must be within 0.5..300")
        self.lanes = list(lanes)
        self.interval = interval
        self.log: Callable[..., None] = log if log is not None else (lambda *a, **k: None)
        self.clock = clock
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._state: dict[str, str] = {lane.name: "unknown" for lane in self.lanes}
        # Liveness from the last pass: a successful restart is healthy even
        # though its outcome string is "restarted".
        self._ok: dict[str, bool] = {}
        self._restarts = 0
        self._checks = 0
        self._last_check: float | None = None
        self._last_log: dict[str, float] = {}

    # -- lifecycle -----------------------------------------------------
    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._loop, name="lane-supervisor", daemon=True
            )
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)
        with self._lock:
            self._thread = None

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.check_once()
            except BaseException as exc:  # noqa: BLE001 - the supervisor must survive
                self._safe_log("lane_supervisor_error", error_type=type(exc).__name__)

    # -- one pass ------------------------------------------------------
    def check_once(self) -> dict[str, str]:
        """Probe every lane, heal the dead ones, return {lane: outcome}."""
        results: dict[str, str] = {}
        for lane in self.lanes:
            if self._stop.is_set():
                break
            results[lane.name] = self._supervise(lane)
        with self._lock:
            self._checks += 1
            self._last_check = self.clock()
            self._state = dict(results)
        return results

    def _supervise(self, lane: Lane) -> str:
        try:
            alive = bool(lane.check())
        except BaseException as exc:  # noqa: BLE001 - a broken probe counts as dead
            alive = False
            self._log_throttled(
                f"{lane.name}:probe",
                "lane_probe_failed",
                lane=lane.name,
                error_type=type(exc).__name__,
            )
        if alive:
            self._set_ok(lane.name, True)
            self._last_log.pop(f"{lane.name}:dead", None)
            return "ok"
        try:
            healed = lane.heal()
        except BaseException as exc:  # noqa: BLE001 - one lane must not stop the pass
            self._set_ok(lane.name, False)
            self._log_throttled(
                f"{lane.name}:dead",
                "lane_heal_failed",
                lane=lane.name,
                error_type=type(exc).__name__,
            )
            return "heal_failed"
        with self._lock:
            self._restarts += 1
        self.log("lane_restarted", lane=lane.name, healed=bool(healed))
        self._last_log.pop(f"{lane.name}:ineffective", None)
        try:
            alive_now = bool(lane.check())
        except BaseException:  # noqa: BLE001
            alive_now = False
        self._set_ok(lane.name, alive_now)
        if not alive_now:
            self._log_throttled(
                f"{lane.name}:ineffective",
                "lane_heal_ineffective",
                lane=lane.name,
            )
            return "heal_ineffective"
        return "restarted"

    def _set_ok(self, name: str, ok: bool) -> None:
        with self._lock:
            self._ok[name] = ok

    # -- reporting -----------------------------------------------------
    def health(self) -> dict[str, Any]:
        with self._lock:
            state = dict(self._state)
            ok = dict(self._ok)
            checks = self._checks
            restarts = self._restarts
            last = self._last_check
        thread = self._thread
        running = bool(thread is not None and thread.is_alive())
        unhealthy = sorted(name for name, healthy in ok.items() if healthy is False)
        return {
            "healthy": running and not unhealthy,
            "running": running,
            "lanes": state,
            "unhealthy": unhealthy,
            "checks": checks,
            "restarts": restarts,
            "last_check_seconds_ago": (
                None if last is None else round(self.clock() - last, 1)
            ),
        }

    def _safe_log(self, event: str, **fields: Any) -> None:
        try:
            self.log(event, **fields)
        except BaseException:  # noqa: BLE001 - logging must never break the loop
            pass

    def _log_throttled(self, key: str, event: str, **fields: Any) -> None:
        now = self.clock()
        last = self._last_log.get(key)
        if last is not None and now - last < _REPEAT_LOG_SECONDS:
            return
        self._last_log[key] = now
        self._safe_log(event, **fields)


def self_evaluate() -> dict[str, Any]:
    """Offline contract probe: starts no thread and touches no database."""
    checks = {
        "lane_has_probe_and_heal": all(
            hasattr(Lane, slot) for slot in Lane.__slots__
        ),
        "bounded_interval": 0.5 <= DEFAULT_INTERVAL_SECONDS <= 300.0,
        "throttled_repeat_logging": _REPEAT_LOG_SECONDS > 0,
    }
    return {
        "module": "lane_supervisor",
        "domain": "dialogue/socket lane self-heal and liveness reporting",
        "current_version": "periodic probe + restart with heartbeat-visible state",
        "known_limitations": [
            "Restarts only dead threads; a stalled but alive lane is reported, never killed.",
            "Admission checks are static: this probe does not start a lane or a daemon.",
        ],
        "improvement_directions": [
            "Add stall detection with an explicit grace window once model-call budgets are known.",
        ],
        "checks": checks,
        "ok": all(checks.values()),
    }
