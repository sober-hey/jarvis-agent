"""Bounded resident scheduler. No service is installed by this entrypoint."""

from __future__ import annotations

import argparse
import fcntl
import json
import math
import os
import signal
import sys
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, Protocol, cast
from zoneinfo import ZoneInfo

from context_limits import INNER_CONTEXT_BYTE_LIMIT

if TYPE_CHECKING:  # pragma: no cover - typing only
    from think_schedule import ThinkSchedule

CST = ZoneInfo("Asia/Shanghai")
# Late enough to include the working day, before midnight to avoid date races.
REFLECTION_HOUR = 23
REFLECTION_MINUTE = 30
# Catch-up for days the nightly block (above) could not run on the night itself:
# how far back to look, how often to scan, and how many model attempts one day
# gets in total before it is left alone (bounded retry, not an infinite loop).
REFLECTION_LOOKBACK_DAYS = 7
REFLECTION_SCAN_SECONDS = 3600.0
REFLECTION_MAX_ATTEMPTS = 3
POLL_SECONDS = 15.0
# One thought per five idle minutes is 288/day; active input targets 15 seconds.
ACTIVE_SECONDS = 15.0
IDLE_SECONDS = 300.0
TASK_SECONDS = 15.0
DISPATCH_SECONDS = 5.0
TICK_SECONDS = 0.25
# Wall-clock limits; model work additionally has launcher's effort-specific bound.
LOCAL_BUDGET_SECONDS = 15.0
MODEL_BUDGET_SECONDS = 2100.0
CONTEXT_BYTE_LIMIT = INNER_CONTEXT_BYTE_LIMIT
# BRAIN-016: ticks run at 4Hz, but nothing downstream reads the heartbeat file
# at that resolution. The real safety basis is daemon_wiring.component()'s
# supervisor Health("heartbeat", ..., timeout=2130, interval=2) check, which
# polls this file every 2s and only alarms past 2130s of age -- comfortably
# above any gap this throttle introduces. (scripts/healthcheck.py also alarms
# past 900s of age, but that is not a basis for anything here: it reads
# <JARVIS_HOME>/loop-data/heartbeat.json, a different path that nothing in
# this repo writes -- AUDIT_COWORK_20261023/01_brain.md ENG-009.) Collapsing
# writes (and the cognition_health() query each one costs) to at most one
# every HEARTBEAT_MIN_INTERVAL_SECONDS cannot make the supervisor misjudge
# liveness; it just stops re-deriving/writing the same snapshot ~8x more
# often than anyone ever looks at it.
HEARTBEAT_MIN_INTERVAL_SECONDS = 2.0
# Single source of truth for the file the external watchdog stats. stage() also
# needs it (to refresh liveness mid-stage) and healthcheck.py's sister script
# reads the same name, so keep it in one place.
HEARTBEAT_FILENAME = "daemon.heartbeat"
# deploy-local reads JSON wall_time with a 30s ceiling; the POSIX supervisor
# reads mtime. Long stages must atomically refresh BOTH, at the same cadence.
# The old 60s os.utime-only helper left JSON stale during valid model calls.
STAGE_PROGRESS_BEAT_SECONDS = 5.0
# BRAIN-002/015: a persistent fault (locked daemon.db, full disk) must not
# flood the ledger at tick cadence (4 lines/sec). Backoff is for *logging*
# only -- the schedule itself (tick cadence, heartbeat retry) never slows, so
# voice/ingress responsiveness is unaffected while a fault is outstanding.
ERROR_LOG_MAX_BACKOFF_SECONDS = 60.0
# MAJOR (independent review): a persistent non-think failure (contact/tasks/
# dispatch/background/tick, or the scheduler's own thought_delay/heartbeat
# plumbing) was previously only ever logged, throttled by the backoff above --
# the heartbeat `status` field reflected only cognition_health(), so "alive
# but some stage is permanently broken" was invisible to anything watching
# the heartbeat file. Three consecutive failures rules out a single transient
# blip (one dropped SQLite lock, one GC pause); 60 continuous seconds rules
# out a fault that a single retry already cleared before the next heartbeat
# write even happened. Both must hold so a fault that is merely slow (e.g. one
# 45s stage timeout) is not flagged on its very first occurrence.
FAILING_STAGE_MIN_CONSECUTIVE = 3
FAILING_STAGE_MIN_SECONDS = 60.0


class Hooks(Protocol):
    root: Path
    timeline_id: str
    interrupt_event: threading.Event
    thinking_event: threading.Event

    def poll_imessage(self) -> int: ...
    def poll(self) -> int: ...
    def think(self) -> bool: ...
    def cognition_health(self) -> dict[str, object]: ...
    def activity_pending(self) -> bool: ...
    def thought_delay(self, active: bool) -> float: ...
    def budget_status(self, phase: str = "thought") -> dict[str, object]: ...
    def contact(self) -> None: ...
    def tasks(self) -> None: ...
    def dispatch(self) -> None: ...
    def reflect(self, day: str) -> None: ...
    def once(self, key: str) -> bool: ...
    def log(self, event: str, **fields: object) -> None: ...


def _diagnose(event: str, exc: BaseException) -> None:
    """Message + innermost frames to stderr (journald) for the throttled log line.

    The ledger keeps type-only fields; the type alone ("OperationalError") cannot
    tell a locked database from a read-only file. Frames carry file/line/source
    text only, never locals, and sqlite/OS messages do not contain credentials.
    """
    import traceback

    try:
        frames = traceback.format_tb(exc.__traceback__)[-4:]
        print(
            f"daemon_failure event={event} type={type(exc).__name__} message={str(exc)[:240]!r}\n"
            + "".join(frames),
            file=sys.stderr,
            flush=True,
        )
    except Exception:
        pass


class StopRequested(BaseException):
    """Cooperative cancellation also unwinds launcher subprocess cleanup."""


class StepTimeout(BaseException):
    """A stage exhausted its wall-clock allowance."""


@contextmanager
def deadline(seconds: float) -> Generator[None]:
    """Bound main-thread stages without leaving timed-out worker threads alive."""
    if threading.current_thread() is not threading.main_thread():
        raise RuntimeError("scheduler requires the main thread")
    previous = signal.getsignal(signal.SIGALRM)

    def expired(signum: int, frame: object) -> None:
        raise StepTimeout()

    signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


class _FailureState(NamedTuple):
    """Per-key persistent-fault tracking, consulted by both the logging
    backoff (BRAIN-015) and the heartbeat `failing_stages` field (MAJOR,
    independent review). Never carries the exception message/credentials,
    only its type name.
    """

    count: int  # consecutive failures since the last recovery
    since: float  # wall time of the first failure in this streak
    error_type: str  # most recent exception's type name
    last_logged: float  # wall time this streak last appended a log line
    logged: int  # how many times this streak has actually been logged


class Daemon:
    def __init__(
        self,
        hooks: Hooks,
        *,
        clock: Callable[[], float] = time.time,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        from inner_runtime import InnerLoop

        self.hooks = hooks
        self.clock = clock
        # Separate from `clock`: fixture/acceptance mode can run `clock` far
        # faster than real time (--speed up to 3600x), but heartbeat/log writes
        # are real IO that must stay throttled against wall time regardless of
        # how fast the simulated schedule runs. Production never sets this
        # (main() leaves it at the default time.time, same object as `clock`).
        self.wall_clock = wall_clock
        self.stopping = threading.Event()
        self._interrupt_event = hooks.interrupt_event
        # Alias keeps the cancellation vocabulary usable by future channels.
        self.interrupt_flag = self._interrupt_event
        # BRAIN-008: wire the same Event the daemon watches for urgent ingress
        # into the mind, if the concrete hooks object exposes one. Hooks stays
        # a minimal Protocol (no `mind` member) so any Hooks implementation
        # works here unchanged; only the real Wiring has `.mind`, and
        # InnerLoop.interrupt_event defaults to None so nothing else changes.
        mind = getattr(hooks, "mind", None)
        if isinstance(mind, InnerLoop):
            mind.interrupt_event = self._interrupt_event
        self.next_due: dict[str, float] = {}
        self.last_active = False
        self.ticks = 0
        # think_schedule (Sir 2026-10-30): None until the first tick builds it,
        # and stays None in the default `off` mode so the pre-existing cadence
        # runs byte-identically. See _schedule/_schedule_tick/_schedule_round.
        self._think_schedule: object | None = None
        self._schedule_resolved = False
        # 固定时点闸（Sir 2026-11-27）：只在 JARVIS_THINK_WINDOWS 列出的时刻
        # 自己思考。未设变量时 _windows() 返回 None，原节奏逐字节不变。
        self._think_windows: object | None = None
        self._windows_resolved = False
        # 这一轮是不是被"提前唤醒"的（Sir 说话/告警/任务完成）。唤醒轮不参与
        # 下次间隔决策，跑完回到默认时点（Sir 2026-11-27）。
        self._woke_reason: str | None = None
        self._schedule_started = False
        self._wake_scan_at = 0.0
        self._k0_deliver_at = 0.0
        self._heartbeat_written_at = 0.0
        self._heartbeat_lock = threading.Lock()
        self._heartbeat_payload: dict[str, object] | None = None
        # error key -> _FailureState; see that class and _note_failure/
        # _note_recovered/_failing_stages below.
        self._error_state: dict[str, _FailureState] = {}
        # Days we already logged a `reflection_gave_up` line for this process,
        # so an hourly scan over an exhausted day logs once, not once per hour.
        self._reflection_gave_up_logged: set[str] = set()

    @property
    def interrupt_event(self) -> threading.Event:
        return self._interrupt_event

    @contextmanager
    def listening_during_think(self) -> Generator[None]:
        """Ingress only runs concurrently; deadlines/model/mind stay on main."""
        finished = threading.Event()

        def listen() -> None:
            while not finished.wait(0.25) and not self.stopping.is_set():
                try:
                    self.hooks.poll_imessage()
                except Exception as exc:
                    self._safe_log("imessage_listener_error", error_type=type(exc).__name__)

        listener = threading.Thread(target=listen, name="jarvis-imessage-listener", daemon=True)
        self.hooks.thinking_event.set()
        try:
            listener.start()
            yield
        finally:
            finished.set()
            self.hooks.thinking_event.clear()
            if listener.ident is not None:
                # poll_imessage is bounded SQLite ingress, never model/transport.
                # Join before another round can clear its flag or drain its inbox.
                listener.join()

    def _safe_log(self, event: str, **fields: object) -> None:
        """Logging must never be a reason the scheduler loop dies (BRAIN-002)."""
        try:
            self.hooks.log(event, **fields)
        except Exception as exc:
            # No ledger left to write to; stderr is the fallback of last resort.
            print(
                f"jarvis_daemon: log failed event={event} log_error={type(exc).__name__}",
                file=sys.stderr,
            )

    def _note_failure(self, key: str, event: str, exc: BaseException, **fields: object) -> None:
        """Record a step failure (type only, never credentials/content).

        Two independent things are tracked per key in the resulting
        _FailureState, both reset together only on recovery (_note_recovered):
        - `count`/`since`: the full consecutive-failure streak, consulted by
          `_failing_stages()` for the heartbeat (MAJOR, independent review) --
          a key is "failing" once this streak has lasted >= FAILING_STAGE_MIN_
          SECONDS and reached >= FAILING_STAGE_MIN_CONSECUTIVE calls.
        - `logged`/`last_logged`: how many times this streak has actually
          appended a ledger line, and when. Backoff below is keyed on
          `logged`, not on `count`: at the 4Hz tick cadence, exponentiating by
          raw call count reaches the 60s cap within ~1.5s of wall time,
          skipping the 2/4/8/16/32s rungs the ERROR_LOG_MAX_BACKOFF_SECONDS
          comment describes (BRAIN-015 MINOR). Keyed on `logged` instead, the
          wall-clock gap between successive log lines is 1,2,4,8,16,32,60,60s,
          ... as intended: the 1st failure logs immediately, each later log
          waits 2**(logged-1) seconds (capped at ERROR_LOG_MAX_BACKOFF_SECONDS)
          since the previous log line.
        """
        previous = self._error_state.get(key)
        now = self.wall_clock()
        count = (previous.count if previous else 0) + 1
        since = previous.since if previous else now
        logged = previous.logged if previous else 0
        last_logged = previous.last_logged if previous else 0.0
        interval = (
            0.0 if logged == 0 else min(ERROR_LOG_MAX_BACKOFF_SECONDS, 2.0 ** min(logged - 1, 6))
        )
        if logged == 0 or now - last_logged >= interval:
            self._safe_log(event, error_type=type(exc).__name__, consecutive=count, **fields)
            _diagnose(event, exc)
            logged += 1
            last_logged = now
        self._error_state[key] = _FailureState(
            count, since, type(exc).__name__, last_logged, logged
        )

    def _note_recovered(self, key: str) -> None:
        self._error_state.pop(key, None)

    def _failing_stages(self, now: float) -> dict[str, dict[str, object]]:
        """Keys with an outstanding fault persistent enough (MAJOR,
        independent review) to surface on the heartbeat rather than just the
        throttled log line: >=FAILING_STAGE_MIN_CONSECUTIVE consecutive
        failures AND >=FAILING_STAGE_MIN_SECONDS since the first one in the
        streak. Disappears on its own once _note_recovered pops the key.
        """
        return {
            key: {
                "consecutive": state.count,
                "since": state.since,
                "error_type": state.error_type,
            }
            for key, state in self._error_state.items()
            if state.count >= FAILING_STAGE_MIN_CONSECUTIVE
            and now - state.since >= FAILING_STAGE_MIN_SECONDS
        }

    def _thought_delay(self, active: bool) -> float:
        """BRAIN-002: thought_delay() reaches budget_status()/reconcile_model_
        calls() (file+sqlite IO) outside any stage() protection. A transient
        failure here (locked daemon.db, disk full) must fall back to the plain
        cadence constant instead of unwinding tick() and killing the process.
        """
        try:
            delay = self.hooks.thought_delay(active)
        except Exception as exc:
            self._note_failure("thought_delay", "thought_delay_error", exc)
            return IDLE_SECONDS
        self._note_recovered("thought_delay")
        return delay

    def _windows(self):
        """固定时点闸；未配置（默认）返回 None。"""
        if self._windows_resolved:
            return self._think_windows
        self._windows_resolved = True
        import think_windows as module

        windows = module.ThinkWindows(self.hooks.root)
        if not windows.enabled:
            return None
        self._think_windows = windows
        return windows

    def _schedule(self) -> ThinkSchedule | None:
        """Lazy think_schedule handle; None in the default `off` mode.

        Built once per process: JARVIS_THINK_SCHEDULE is read at start, like
        every other mode flag. `off` returns None *before* touching the data
        root, so nothing about the pre-existing cadence changes. The verdict is
        cached even when it is "off": tick() runs at 4 Hz and re-reading the
        state file (or re-resolving the flag) on every tick would be pointless
        IO in the default mode.
        """
        if self._schedule_resolved:
            return cast("ThinkSchedule | None", self._think_schedule)
        self._schedule_resolved = True
        import think_schedule as module

        mind = getattr(self.hooks, "mind", None)
        store = getattr(mind, "store", None)
        windows = self._windows()
        schedule = module.ThinkSchedule(
            self.hooks.root,
            clock=self.clock,
            log=self._safe_log,
            store=lambda: store,
            # 默认时点 = JARVIS_THINK_WINDOWS（12:00/24:00）；模型每轮可自选
            # 10 分钟~12 小时，rails 由 think_schedule 自己把住。
            seed_due=(lambda now: windows.next_after(now)) if windows is not None else None,
        )
        if not schedule.enabled:
            return None
        self._think_schedule = schedule
        return schedule

    def _schedule_tick(self, schedule: ThinkSchedule, now: float) -> None:
        """First-tick restore + (while waiting) the closed early-wake list."""
        if not self._schedule_started:
            self._schedule_started = True
            due = schedule.start(now)
            if due is not None:
                # A persisted due time survives the restart: restarting is not
                # evidence and must not buy an extra round.
                self.next_due["think"] = due
        if not schedule.active or now >= self.next_due.get("think", 0.0):
            return
        if now - self._wake_scan_at < POLL_SECONDS:
            return
        self._wake_scan_at = now
        reason = schedule.scan_wake(now)
        if reason is not None:
            self._woke_reason = reason
            self.next_due["think"] = now
            self._safe_log("think_schedule_woke", reason=reason)
            return
        # Finished K0 work is delivered without running new jobs, so a result
        # that landed during a long wait can become the wake above.
        if now - self._k0_deliver_at >= 300.0:
            self._k0_deliver_at = now
            deliver = getattr(self.hooks, "deliver_finished_tasks", None)
            if callable(deliver):
                self.stage("k0_deliver", deliver, LOCAL_BUDGET_SECONDS)

    def _schedule_facts(self, schedule: ThinkSchedule, now: float) -> None:
        """Hand the next round facts (never rules) for its own decision."""
        import think_schedule as module

        mind = getattr(self.hooks, "mind", None)
        store = getattr(mind, "store", None)
        if store is None:
            return
        rounds, tokens, work = 0, 0, 0
        try:
            rounds, tokens, work = module.daily_stats(store, now)
        except Exception as exc:  # noqa: BLE001 - facts are optional, never fatal
            self._note_failure("think_schedule_stats", "think_schedule_stats_error", exc)
        pending = 0
        queue = getattr(self.hooks, "queue_accounting", None)
        if callable(queue):
            try:
                pending = int((queue() or {}).get("pending") or 0)
            except Exception:  # noqa: BLE001
                pending = 0
        facts = schedule.facts(
            now,
            rounds_24h=rounds,
            tokens_24h=tokens,
            work_24h=work,
            pending_senses=pending,
        )
        mind.schedule_facts = facts

    def _round_marker(self) -> int:
        mind = getattr(self.hooks, "mind", None)
        store = getattr(mind, "store", None)
        if store is None:
            return 0
        try:
            return int(store.latest_seq("model_response"))
        except Exception:  # noqa: BLE001
            return 0

    def _round_skip_reason(self) -> str | None:
        """Why ``think()`` itself returned before calling the model.

        The round's own statement, not a probe of the gates afterwards: probing
        cannot tell a planned pause from a round that died before the model call
        while the cap happened to be reached, and read the fault as a plan
        (red-team rts3 medium). ``think()`` clears it as soon as it reaches the
        model, so a stale value can only mean the previous round's own skip.

        Read-only; an object that does not publish one has simply made no claim,
        which keeps the round counted as a real failure.
        """
        reason = getattr(self.hooks, "last_round_skip", None)
        return reason if isinstance(reason, str) and reason else None

    def _ledger_tail(self) -> int:
        """Ledger tail *before* the round reads its context.

        Handed to after_round() as covered_seq: everything up to here was in
        the round's context, so acknowledging it stops the next wake scan from
        pulling the round in again for events he already handled. Taken before
        think() and never after -- rows that arrive during the round must stay
        unread so they can still wake him (red-team rts1 medium).
        """
        mind = getattr(self.hooks, "mind", None)
        store = getattr(mind, "store", None)
        if store is None:
            return 0
        try:
            return int(store.latest_seq(None))
        except Exception:  # noqa: BLE001 - unknown tail is not a verdict
            return 0

    def heartbeat(self, phase: str, *, force: bool = False) -> None:
        try:
            with self._heartbeat_lock:
                try:
                    self._write_heartbeat_throttled(phase, force=force)
                except Exception:
                    # Revoke under the same lock used by stage refreshes.
                    self._heartbeat_payload = None
                    raise
        except Exception as exc:
            self._note_failure("heartbeat", "heartbeat_error", exc)
        else:
            self._note_recovered("heartbeat")

    def _write_heartbeat_throttled(self, phase: str, *, force: bool) -> None:
        now = self.wall_clock()
        if not force and now - self._heartbeat_written_at < HEARTBEAT_MIN_INTERVAL_SECONDS:
            return
        # Set before the write attempt (not after): a write that then fails
        # still consumes this interval, so a persistent fault retries at the
        # throttled cadence instead of hammering the same broken path 4x/sec.
        self._heartbeat_written_at = now
        target = self.hooks.root / HEARTBEAT_FILENAME
        pending = target.with_suffix(".pending")
        cognition = self.hooks.cognition_health()
        failing_stages = self._failing_stages(now)
        lanes = self._lane_health()
        schedule = self._think_schedule
        schedule_status = (
            cast("ThinkSchedule", schedule).status(self.clock())
            if schedule is not None
            else {}
        )
        # "No thought for N minutes" is not a fault any more: past the due time
        # plus one model budget is. Anything watching this file gets both the
        # planned due time and the overdue seconds instead of inferring from age.
        overdue = bool(schedule_status.get("overdue_seconds"))
        # A live daemon whose dialogue lane is dead looks healthy from the
        # outside: pid alive, ticks advancing, but no consumer for plain chat
        # (2026-10-28). Surface that in the same status the watchdog reads.
        lanes_down = lanes.get("healthy") is False
        # MAJOR (independent review): cognition_health() only ever observes
        # think()'s own cognitive_rounds ledger, so a persistent failure in
        # any other stage (contact/tasks/dispatch/background/tick, or the
        # scheduler's own thought_delay/heartbeat plumbing) was previously
        # invisible to anything watching this file -- "alive but some
        # function is permanently broken" never flipped `status`. Only ever
        # upgrade to "degraded" here, never downgrade: a cognition_health()
        # status that is already something worse than "healthy" must win.
        status = (
            "degraded"
            if (failing_stages or lanes_down or overdue)
            else cast(str, cognition["status"])
        )
        payload: dict[str, object] = {
            "status": status,
            "cognition": cognition,
            "failing_stages": failing_stages,
            "lanes": lanes,
            "pid": os.getpid(),
            "wall_time": time.time(),
            "logical_time": self.clock(),
            "ticks": self.ticks,
            "phase": phase,
            "timeline_id": self.hooks.timeline_id,
        }
        if schedule_status:
            # Present only when the schedule is enabled, so an `off` heartbeat
            # stays exactly what it was.
            payload["think_schedule"] = schedule_status
        pending.write_text(json.dumps(payload))
        os.replace(pending, target)
        self._heartbeat_payload = payload

    def _refresh_stage_heartbeat(self) -> None:
        """Advance liveness only for a payload this daemon actually produced.

        Never reload an old file and re-stamp it: startup/health failures must
        not turn a previous PID's cached healthy snapshot into a fresh one.
        Cognition, lane and failure status remain the last real observation;
        the stage is still bounded by its main-thread deadline.
        """
        with self._heartbeat_lock:
            if self._heartbeat_payload is None or self.stopping.is_set():
                return
            payload = dict(self._heartbeat_payload)
            payload["wall_time"] = time.time()
            target = self.hooks.root / HEARTBEAT_FILENAME
            pending = target.with_suffix(".pending")
            pending.write_text(json.dumps(payload))
            os.replace(pending, target)
            self._heartbeat_payload = payload

    def _lane_health(self) -> dict[str, object]:
        """Chat-lane liveness from the wiring; never makes the heartbeat raise."""
        reader = getattr(self.hooks, "lane_health", None)
        if not callable(reader):
            return {}
        try:
            health = reader()
        except Exception as exc:  # noqa: BLE001 - a broken probe must not lose the beat
            return {"healthy": False, "error_type": type(exc).__name__}
        return health if isinstance(health, dict) else {"healthy": False, "error": "invalid"}

    def stage(self, name: str, action: Callable[[], object], budget: float) -> object:
        if self.stopping.is_set():
            return None
        self.heartbeat(name)
        # A model stage can run longer than the 30s release freshness bound.
        # Refresh atomic JSON and mtime together, serialised with the main
        # writer. Never report activity past this stage's own deadline.
        beat = threading.Event()
        beat_deadline = time.monotonic() + budget

        def beating() -> None:
            while not beat.wait(STAGE_PROGRESS_BEAT_SECONDS):
                if time.monotonic() >= beat_deadline:
                    return
                try:
                    self._refresh_stage_heartbeat()
                except OSError:
                    # Path gone/unwritable: heartbeat("idle") in the finally
                    # block re-creates it at stage exit, and the ledger already
                    # records write failures. Stopping the thread avoids one
                    # silent retry per minute on a broken path.
                    return

        thread = None
        on_main = threading.current_thread() is threading.main_thread()
        if on_main and budget > STAGE_PROGRESS_BEAT_SECONDS * 2:
            thread = threading.Thread(target=beating, name="stage-beat:" + name, daemon=True)
            thread.start()
        try:
            with deadline(budget):
                result = action()
        except (Exception, StepTimeout) as exc:
            self._note_failure("stage:" + name, "stage_error", exc, stage=name)
            if name == "background" and isinstance(exc, StepTimeout):
                self._feature_guard_timeout()
            return None
        finally:
            beat.set()
            if thread is not None:
                thread.join(timeout=STAGE_PROGRESS_BEAT_SECONDS)
            self.heartbeat("idle")
        self._note_recovered("stage:" + name)
        if name == "background" and getattr(self, "_fg_timeouts", 0):
            self._fg_timeouts = 0
            self._feature_guard_call("note_background_ok_all")
        return result

    # feature_guard 急刹接线：background 连续超时 → 计到当前 on 的新功能开关上（≥3 次急刹并立刻交 CEO）；
    # 启动时记一次非正常重启（上次未写 stopped）。任何失败都不影响主循环。
    def _feature_guard_call(self, what: str) -> None:
        try:
            import feature_guard as fg
            root = self.hooks.root
            if what == "note_background_ok_all":
                for flag in fg.FEATURE_FLAGS:
                    fg.note_background_ok(root, flag)
            elif what == "crash_restart":
                fg.note_crash_restart(root)
        except Exception:  # noqa: BLE001
            pass

    def _feature_guard_timeout(self) -> None:
        self._fg_timeouts = getattr(self, "_fg_timeouts", 0) + 1
        try:
            import feature_guard as fg
            import mode_flags
            root = self.hooks.root
            for flag in fg.FEATURE_FLAGS:
                if flag in fg.PROTECTED_FLAGS:
                    continue
                try:
                    if mode_flags.mode(flag) == "off":
                        continue
                except Exception:  # noqa: BLE001
                    continue
                fg.note_background_timeout(root, flag)
        except Exception:  # noqa: BLE001
            pass

    def tick(self) -> None:
        now = self.clock()
        self.ticks += 1
        windows = self._windows()
        schedule = self._schedule()
        if schedule is None and windows is not None and "think" not in self.next_due:
            # 没开自定节奏时才由时刻表硬管：第一跳就钉到时刻表。
            self.next_due["think"] = windows.startup_due(now)
        if schedule is not None:
            self._schedule_tick(schedule, now)
        # Integration schedulers run first so think's early returns never skip them.
        background = getattr(self.hooks, "background", None)
        if callable(background):
            self.stage("background", background, LOCAL_BUDGET_SECONDS)
        spine_tick = getattr(self.hooks, "spine_tick", None)
        if callable(spine_tick):
            self.stage("spine", spine_tick, LOCAL_BUDGET_SECONDS)
        if now >= self.next_due.get("poll", 0) or self.interrupt_event.is_set():
            self.next_due["poll"] = now + POLL_SECONDS
            count = self.stage("poll", self.hooks.poll, LOCAL_BUDGET_SECONDS)
            if isinstance(count, int):
                self.interrupt_event.clear()  # Inbox has reached the main-thread mind.
            active = self.stage("activity", self.hooks.activity_pending, LOCAL_BUDGET_SECONDS)
            # On a schedule, ordinary sensing does not pull the next round in:
            # it is read at the next scheduled round. Only the closed wake list
            # in think_schedule may do that (_schedule_tick). `shadow` is not a
            # schedule yet -- it must keep the pre-existing cadence exactly.
            if (
                (isinstance(count, int) and count > 0) or active is True
            ) and (schedule is None or not schedule.active) and windows is None:
                self.last_active = True
                delay = self._thought_delay(True)
                self.next_due["think"] = min(self.next_due.get("think", now), now + delay)
        if now >= self.next_due.get("think", 0):
            if self.interrupt_event.is_set():
                # A failed inbox drain must not silently erase a pending interrupt.
                self.next_due["poll"] = 0
                return
            self.interrupt_event.clear()
            if schedule is not None and schedule.active:
                self._schedule_facts(schedule, now)
            marker = self._round_marker() if schedule is not None else 0
            # Tail taken before the model call: what the round could see, not
            # what landed while it was thinking.
            covered = self._ledger_tail() if schedule is not None else 0
            with self.listening_during_think():
                self.stage("think", self.hooks.think, MODEL_BUDGET_SECONDS)
            if self.interrupt_event.is_set():
                # Cooperative checkpoint, not a provider response.cancel: keep
                # existing durable thought/audit records, but skip this tick's
                # contact/tasks/dispatch and prioritize the newly committed inbox.
                self._safe_log("think_interrupted")
                self.last_active = True
                self.next_due["poll"] = 0
                if schedule is None or schedule.request_wake(self.clock(), "sir_message"):
                    self.next_due["think"] = self.clock()
                else:
                    # Refused (hour quota or the 60s gap) but *not consumed*:
                    # request_wake keeps it pending. Come back when the limiter
                    # itself frees up -- a hard-coded 60s floor thought again
                    # inside the hour's quota and left this due time disagreeing
                    # with the state file (red-team rts1 #1, rts2 medium). The
                    # refused reason is named here: another reason's parked slot
                    # must not set Sir's release time (red-team rts4 medium),
                    # and an already-due round is taken at once (core-loop rts4)
                    # -- unless it was due *because of the round that just ran*,
                    # which consumed it (rts5 ①). Hence `round_started`.
                    self.next_due["think"] = schedule.defer_wake(
                        self.clock(),
                        "sir_message",
                        round_started=now,
                        round_ok=schedule.round_succeeded(marker),
                    )
                self.stage("poll", self.hooks.poll, LOCAL_BUDGET_SECONDS)
                return
            baseline = self.clock() + self._thought_delay(self.last_active)
            woke, self._woke_reason = self._woke_reason, None
            default_due = (
                self._think_windows.next_after(self.clock())
                if woke is not None and self._think_windows is not None
                else None
            )
            receipt = (
                schedule.after_round(
                    self.clock(),
                    since_seq=marker,
                    covered_seq=covered,
                    skip_reason=self._round_skip_reason() if schedule.active else None,
                    default_due=default_due,
                )
                if schedule
                else None
            )
            if schedule is not None and schedule.active and receipt is not None:
                self.next_due["think"] = float(receipt["next_due"])
            elif windows is not None:
                # 一轮只对应一个时点；跑完就等下一个时点，不按 5 分钟循环。
                self.next_due["think"] = windows.after_round(self.clock())
            else:
                self.next_due["think"] = baseline
            self.last_active = False
        # Contact transfers durable intent only; model authoring occurs at dispatch.
        self.stage("contact", self.hooks.contact, LOCAL_BUDGET_SECONDS)
        for name, interval, action in (
            ("tasks", TASK_SECONDS, self.hooks.tasks),
            ("dispatch", DISPATCH_SECONDS, self.hooks.dispatch),
        ):
            if now >= self.next_due.get(name, 0):
                self.next_due[name] = now + interval
                self.stage(name, action, MODEL_BUDGET_SECONDS)
        local = datetime.fromtimestamp(now, CST)
        if (local.hour, local.minute) >= (REFLECTION_HOUR, REFLECTION_MINUTE):
            day = local.date().isoformat()
            self.stage("reflection", lambda: self.reflect_once(day), MODEL_BUDGET_SECONDS)
        # INCIDENT: the block above only ever names *today*, so any night the
        # daemon spent stopped is a permanent hole, and so is a night whose model
        # call failed (its row stays status='invalid' and the once-key is spent).
        # Measured: after 2026-10-22 the process exited 10-23T00:00:08 and did not
        # come back until 10-26T19:44:06, so 10-23/24/25 have no rows at all, and
        # 10-26 is status='invalid' ("model call failed; no automatic retry").
        # Catch up at most one older day per hour, oldest first.
        if now >= self.next_due.get("reflection_scan", 0):
            self.next_due["reflection_scan"] = now + REFLECTION_SCAN_SECONDS
            self.stage("reflection_scan", self.reflect_pending, MODEL_BUDGET_SECONDS)
        self.heartbeat("idle")

    def reflect_pending(self) -> None:
        """Reflect the oldest *attemptable* day that has no completed reflection.

        Days already at REFLECTION_MAX_ATTEMPTS are skipped here, not merely
        handed to reflect_once() to bounce off its guard: otherwise the oldest
        exhausted day is re-selected on every scan, reflect_once() returns
        immediately, and every younger pending day is starved until the stuck
        day ages out of the lookback window. Incident shape: with 10-23/24/25
        all pending and 10-23 burning all 3 attempts, a "take the first
        candidate" scan reflects 10-24/10-25 never -- not until 10-23 is gone.
        """
        days_of = getattr(self.hooks, "pending_reflection_days", None)
        if callable(days_of):
            days = list(days_of(REFLECTION_LOOKBACK_DAYS))
        elif hasattr(self.hooks, "pending_reflection_day"):
            # Backward-compatible thin path for older Hooks implementations.
            only = self.hooks.pending_reflection_day(REFLECTION_LOOKBACK_DAYS)
            days = [only] if only is not None else []
        else:
            return
        attempts_of = getattr(self.hooks, "reflection_attempts", None)
        for day in days:
            attempts = attempts_of(day) if callable(attempts_of) else 0
            if attempts >= REFLECTION_MAX_ATTEMPTS:
                self._note_reflection_gave_up(day, attempts)
                continue
            self.reflect_once(day)
            return

    def _note_reflection_gave_up(self, day: str, attempts: int) -> None:
        """Make "we stopped retrying this day" visible in daemon.db.log.

        Without this the give-up state lives only in once_keys/reflections and
        an operator has to infer why a past day never backfilled. Logged at most
        once per process per day so an hourly scan does not spam the ledger.
        """
        if day in self._reflection_gave_up_logged:
            return
        self._reflection_gave_up_logged.add(day)
        self._safe_log("reflection_gave_up", day=day, attempts=attempts)

    def reflect_once(self, day: str) -> None:
        # Reserve before model work: once() is the durable guard against a second
        # tick/daemon reflecting the same day concurrently.
        if not self.hooks.budget_status("reflection")["allowed"]:
            return
        attempts_of = getattr(self.hooks, "reflection_attempts", None)
        attempts = attempts_of(day) if callable(attempts_of) else 0
        if attempts >= REFLECTION_MAX_ATTEMPTS:
            # Reached only when the nightly "today" block names a day that has
            # already burned its retries; the catch-up scan filters these out.
            self._note_reflection_gave_up(day, attempts)
            return
        # A transient model failure used to be permanent ("no automatic retry"):
        # 2026-10-26 stayed status='invalid' forever. Retries get their own
        # once-key, so the first attempt keeps the historical key unchanged.
        key = "reflection:" + day if attempts == 0 else f"reflection:{day}#{attempts + 1}"
        if self.hooks.once(key):
            self.hooks.reflect(day)

    def stop(self, signum: int, frame: object) -> None:
        self.stopping.set()
        # BaseException bypasses module fallback/retry handlers while their finally
        # blocks still reap launcher children and close database transactions.
        raise StopRequested()

    def run(self) -> int:
        lock = os.open(self.hooks.root / "daemon.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            for signum in (signal.SIGTERM, signal.SIGINT):
                signal.signal(signum, self.stop)
            # Unclean previous exit (heartbeat never reached "stopped") counts toward feature_guard's crash brake.
            try:
                prev_phase = json.loads((self.hooks.root / HEARTBEAT_FILENAME).read_text()).get("phase")
            except Exception:  # noqa: BLE001
                prev_phase = "stopped"
            if prev_phase not in (None, "stopped"):
                self._feature_guard_call("crash_restart")
            # The daemon owns this runtime pointer, including supervisor starts.
            self.heartbeat("starting", force=True)
            self._safe_log("daemon_started", pid=os.getpid(), timeline_id=self.hooks.timeline_id)
            try:
                while not self.stopping.is_set():
                    # BRAIN-002: tick() delegates every stage to stage(), which
                    # already recovers from a stage's own exception; this is
                    # the last-resort net for anything outside that (e.g. a
                    # bug in the scheduling logic itself). StopRequested/
                    # KeyboardInterrupt are BaseException, not Exception, so
                    # the one real stop signal still unwinds through here.
                    try:
                        self.tick()
                    except Exception as exc:
                        self._note_failure("tick", "tick_error", exc)
                    self.stopping.wait(TICK_SECONDS)
            except StopRequested:
                pass
            close = getattr(self.hooks, "close_integrations", None)
            if callable(close):
                try:
                    close()
                except Exception as exc:
                    self._note_failure("close_integrations", "close_integrations_error", exc)
            self._safe_log("daemon_stopped", pid=os.getpid())
            self.heartbeat("stopped", force=True)
            return 0
        finally:
            os.close(lock)


def main() -> int:
    from daemon_wiring import Wiring, make_clock

    import mode_flags

    _errors = mode_flags.validate_all()
    if _errors:
        for _e in _errors:
            print(_e, file=sys.stderr)
        return 2

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", required=True, type=Path)
    parser.add_argument("--acceptance-mode", action="store_true")
    parser.add_argument("--fixture", action="store_true")
    parser.add_argument("--speed", type=float, default=1)
    parser.add_argument("--config", type=Path)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--key-file", type=Path)
    source.add_argument("--key-fd", type=int)
    args = parser.parse_args()
    if not math.isfinite(args.speed) or not 0 < args.speed <= 3600:
        parser.error("speed must be finite and in (0,3600]")
    if (args.fixture or args.speed != 1) and not args.acceptance_mode:
        parser.error("fixture and accelerated clock require acceptance-mode")
    clock = make_clock(args.data_root, args.speed) if args.fixture else time.time
    wiring = Wiring.create(
        args.data_root,
        fixture=args.fixture,
        acceptance=args.acceptance_mode,
        clock=clock,
        config=args.config,
        key_file=args.key_file,
        key_fd=args.key_fd,
    )
    if not args.fixture:
        # 上一次被强杀时正在跑的模型调用会留下「结果未知」占位，而它会让同一条
        # 路由上之后每一次模型任务都被拒（记忆蒸馏就是这样停了 10 天）。开机先按
        # 证据对账一次：不重发、不伪造，只把这些单子关掉并告诉你。
        try:
            import attempt_reconcile

            resolved = attempt_reconcile.reconcile_stale_attempts(args.data_root)
            if resolved:
                wiring.log("attempts_reconciled", count=len(resolved))
                attempt_reconcile.alert(args.data_root, resolved)
        except Exception as exc:  # noqa: BLE001 - 对账失败不能拦住守护进程启动
            wiring.log("attempt_reconcile_error", error_type=type(exc).__name__)
    return Daemon(wiring, clock=clock).run()


if __name__ == "__main__":
    raise SystemExit(main())
