"""Ordered model-route group: sticky, at-most-once-safe automatic failover (A2).

Adapted from nanoMuse (GPL-3.0) ``android/src/ios/Providers/ModelGroupRouter.swift``
(``resolve`` / ``nextFallback``: members without a usable credential are filtered
out first, then one wrap-around round starting from the current member) and
``Agent/Chat/AIChatViewModel+Fallback.swift`` (the ``limited`` strategy: only
specific failures advance to the next member; JARVIS has no ``always`` mode).

What differs from nanoMuse, and why:

* Which failures may move a request to another route is fixed by the
  ``model_failures`` safety invariant, not by a user setting: only a provider
  rejection CONFIRMED not to have generated anything (``FAILOVER_CODES``).
  ``timeout`` / ``network`` / ``unknown`` / ``server_error`` may already have
  executed and are never re-sent anywhere (at-most-once); ``local_invalid`` is
  a local problem another route cannot fix; ``too_long`` is a property of the
  request, not of the route's health, so it does not mark a route as failed.
* Only PERSISTENT failures move the data root's pin right away
  (``PERSISTENT_CODES``: key / allowance / model). A transient rejection
  (``TRANSIENT_CODES``: rate_limited / busy) only backs the route off; the
  sticky route is left -- and the pin moved -- only after
  ``TRANSIENT_SWITCH_AFTER`` consecutive transient rejections of that route
  (each one separated by its own growing backoff, so >= 30 s + 60 s of
  sustained refusal). One stray 429 can therefore never move voice/web away
  from a healthy primary or start a long half-open recovery wait.
* Every attempt on every route is its own call identity, budget row and
  launcher attempt record (the caller, ``daemon_wiring.Wiring.model``, mints
  a NEW identity per route); one identity is never re-sent to a second route.
* Sticky: after a backup route succeeds it stays active. The primary route is
  re-tried half-open only after its own per-code backoff (``model_failures``)
  has elapsed; a successful probe switches back. Route state lives in the
  existing ``daemon.db`` (tables ``model_route_state`` / ``model_route_active``)
  so it survives restarts.
* One data root, one timeline: chat_entry pins ``engine-home/config.yaml`` to a
  single route. Switching rewrites that pin -- under the same exclusive
  ``launcher-session.lock`` switch_model uses, so no launch in any process can
  observe a half-switched root -- and ONLY between routes of the group pinned to
  that data root by ``route-group.json`` (``product_config.read_route_group``).
  A fresh root (no engine pin yet) pins its group on first load; an existing
  root needs the explicit ``switch_model --apply`` migration to approve a new
  group, so adding a backup route to config.json alone can never redirect an
  existing timeline. Until approved, the group runs primary-only (no failover).
* Every other launcher of the same root FOLLOWS the pin
  (``resolve_current_route``): voice, web chat/tasks and the daemon's socket
  dialogue read the pin without locking and launch the approved route it
  names. No race: ``chat_launcher.launch`` re-checks the pin under its shared
  lock and a pin is only rewritten under the exclusive one, so a pin that
  moved in between is a proven non-dispatch (``NotDispatched``), never a turn
  on the wrong route.
* ``route-group.json`` also records every approved route's engine-pin hash, so
  a root left on an approved backup route is still recognised after the
  config's fallbacks were edited or removed: the daemon moves it back to the
  primary (``restore_primary_pin``, once the primary is out of its own
  key/allowance/model backoff) and switch_model migrates it.

Credentials: a backup route's key is read through the existing
``product_config.read_key`` (0600 / owner / no symlink / bounded) and only ever
handed to ``chat_launcher.launch`` (anonymous pipe FD to the child). ``Route``
and ``CurrentRoute`` never include the key in ``repr`` and ``status()`` never
includes key or key-file path. No Sir-facing text is produced here.
"""

from __future__ import annotations

import fcntl
import logging
import os
import sqlite3
import stat
import tempfile
import time
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC
from pathlib import Path
from types import MappingProxyType
from typing import cast

import chat_launcher as launcher
import model_failures
import product_config

# Provider rejections confirmed not to have executed (retryable_after defined,
# dispatched=True) that say something about the ROUTE, not about the request.
PERSISTENT_CODES: frozenset[str] = frozenset({"key", "allowance", "model"})
TRANSIENT_CODES: frozenset[str] = frozenset({"rate_limited", "busy"})
FAILOVER_CODES: frozenset[str] = PERSISTENT_CODES | TRANSIENT_CODES
# Consecutive transient rejections of the sticky route before it may be left.
TRANSIENT_SWITCH_AFTER = 3
# Never re-sent to another route: the request may have executed.
NEVER_FAILOVER_CODES: frozenset[str] = frozenset({"timeout", "network", "unknown", "server_error"})
ENGINE_PIN = Path("engine-home/config.yaml")
MAX_ENGINE_PIN_BYTES = 65536
# How long a route switch waits for in-flight launches (any process) on the
# same data root to release their shared lock before giving up for this call.
PIN_LOCK_WAIT_SECONDS = 2.0
PRIMARY_ROUTE_ID = "primary"

_LOG = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS model_route_state(
    route_sha256 TEXT PRIMARY KEY, failures INTEGER NOT NULL, next_at REAL NOT NULL,
    last_code TEXT);
CREATE TABLE IF NOT EXISTS model_route_active(
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), route_sha256 TEXT NOT NULL,
    switches INTEGER NOT NULL, switched_at REAL);
"""


class RouteUnavailable(Exception):
    """A route cannot be used for this call; raised before any dispatch."""


class PinBusy(RouteUnavailable):
    """In-flight launches hold the data root: the pin cannot move right now."""


@dataclass(frozen=True)
class Route:
    """One validated, root-bound route. The key is excluded from repr/eq."""

    route_id: str
    values: Mapping[str, object]
    config_sha256: str
    binding_sha256: str
    key: str | None = field(default=None, repr=False, compare=False)

    def config(self) -> dict[str, object]:
        return dict(self.values)

    def pin_text(self, root: Path | None = None) -> str:
        """Exact pinned text for this route under ``root``'s auxiliary policy."""
        return launcher.engine_pin_text(self.config(), root)

    def pin_identity(self) -> str:
        """Comparison key for the route identity (media mode/policy independent)."""
        return product_config.engine_pin_identity_key(self.config())

    def public(self) -> dict[str, object]:
        """Non-secret description (no key, no key-file path, no endpoint)."""
        return {
            "route_id": self.route_id,
            "model": self.values.get("model"),
            "provider": self.values.get("provider"),
            "config_sha256": self.config_sha256,
        }


@dataclass(frozen=True)
class CurrentRoute:
    """The route a launcher should use right now: the one the pin names.

    ``expected_*`` are None for the primary route (callers keep passing their
    own startup binding exactly as before A2). The key is excluded from
    repr/eq and only ever handed to ``chat_launcher.launch``.
    """

    route_id: str
    values: Mapping[str, object]
    key: str = field(repr=False, compare=False)
    expected_sha256: str | None = None
    expected_binding_sha256: str | None = None

    @property
    def is_primary(self) -> bool:
        return self.route_id == PRIMARY_ROUTE_ID

    def config(self) -> dict[str, object]:
        return dict(self.values)

    def launch_kwargs(self) -> dict[str, object]:
        """Extra ``launch`` arguments; empty for the primary route."""
        if self.is_primary or self.expected_sha256 is None:
            return {}
        return {
            "expected_sha256": self.expected_sha256,
            "expected_binding_sha256": self.expected_binding_sha256,
            "route_id": self.route_id,
        }


class RouteState:
    __slots__ = ("failures", "next_at", "last_code")

    def __init__(self, failures: int = 0, next_at: float = 0.0, last_code: str | None = None):
        self.failures, self.next_at, self.last_code = failures, next_at, last_code


def leavable(state: RouteState | None) -> bool:
    """May the route this state belongs to be passed over for another route?

    Persistent rejections: yes. Transient ones: only after
    ``TRANSIENT_SWITCH_AFTER`` consecutive rejections. No state: nothing to
    leave for.
    """
    if state is None or state.last_code is None:
        return False
    if state.last_code in PERSISTENT_CODES:
        return True
    return state.last_code in TRANSIENT_CODES and state.failures >= TRANSIENT_SWITCH_AFTER


# -- engine pin primitives (shared by the group and the module helpers) ------


def engine_pin_sha256(values: Mapping[str, object]) -> str:
    """sha256 of the route identity a route writes (route-group.json).

    Derived sections (media plug-ins, auxiliary routing) are excluded, so a
    media-mode or auxiliary-policy change never invalidates an approved route
    group -- those sections are recomputed by the writer and calibrated in
    place, they are not part of "which route is this".
    """
    return product_config.engine_pin_identity_sha256(dict(values))


def _read_engine_pin(root: Path) -> str | None:
    try:
        target = launcher.safe_path(root / ENGINE_PIN)
        info = os.lstat(target)
    except FileNotFoundError:
        return None
    except (launcher.LauncherError, OSError):
        raise RouteUnavailable("engine pin is not readable") from None
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_nlink != 1
        or info.st_size > MAX_ENGINE_PIN_BYTES
    ):
        raise RouteUnavailable("engine pin is not a private regular file")
    try:
        return target.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise RouteUnavailable("engine pin is not readable") from None


@contextmanager
def _exclusive_root(root: Path, wait: float) -> Generator[None]:
    """Hold the data root's launcher-session.lock exclusively, or raise PinBusy.

    Exclusive on the same file every launch holds shared and switch_model holds
    exclusive: no launch in ANY process is between its engine-pin check and its
    child's pin check while this is held.
    """
    try:
        lock_fd = os.open(
            launcher.safe_path(root / "launcher-session.lock"),
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
            0o600,
        )
    except (launcher.LauncherError, OSError):
        raise RouteUnavailable("data root lock unavailable") from None
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise PinBusy("data root busy; route switch deferred") from None
                time.sleep(0.05)
        yield
    finally:
        os.close(lock_fd)


def _write_engine_pin(root: Path, text: str) -> None:
    try:
        target = launcher.safe_path(root / ENGINE_PIN)
    except launcher.LauncherError:
        raise RouteUnavailable("engine pin path unsafe") from None
    fd, temporary = tempfile.mkstemp(prefix=".route-switch-", dir=target.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
        launcher.sync_directory(target.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _approved_record(root: Path) -> product_config.RouteGroupRecord | None:
    try:
        return product_config.read_route_group(root)
    except (product_config.ConfigError, OSError):
        return None


class ModelGroup:
    """Primary + backup routes bound to ONE data root (one timeline)."""

    def __init__(
        self,
        root: Path,
        routes: Sequence[Route],
        *,
        approved: bool,
        test_port: int | None = None,
    ) -> None:
        if not routes or routes[0].route_id != PRIMARY_ROUTE_ID:
            raise ValueError("route group must start with the primary route")
        if len({route.config_sha256 for route in routes}) != len(routes):
            raise ValueError("route group contains duplicate routes")
        self.root = root
        self.routes: tuple[Route, ...] = tuple(routes)
        self.approved = approved
        self.test_port = test_port
        self.group_sha256 = product_config.route_group_sha256(
            [route.config_sha256 for route in self.routes]
        )
        self._schema_ready = False
        # Set when putting the pin back on the sticky route was refused by
        # in-flight launches (PinBusy); ``repair_pin`` retries on later ticks.
        self.pin_restore_pending = False

    # -- persistence (existing daemon.db, no new database) -------------------

    @contextmanager
    def _connect(self) -> Generator[sqlite3.Connection]:
        db = sqlite3.connect(self.root / "daemon.db", timeout=2)
        try:
            if not self._schema_ready:
                db.executescript(_SCHEMA)
                self._schema_ready = True
            with db:
                yield db
        finally:
            db.close()

    def _states(self, db: sqlite3.Connection) -> dict[str, RouteState]:
        rows = db.execute(
            "SELECT route_sha256,failures,next_at,last_code FROM model_route_state"
        ).fetchall()
        return {
            str(row[0]): RouteState(int(row[1]), float(row[2]), row[3] if row[3] else None)
            for row in rows
        }

    def _active_row(self, db: sqlite3.Connection) -> tuple[str | None, int, float | None]:
        row = db.execute(
            "SELECT route_sha256,switches,switched_at FROM model_route_active WHERE singleton=1"
        ).fetchone()
        if row is None:
            return None, 0, None
        return str(row[0]), int(row[1]), (float(row[2]) if row[2] is not None else None)

    # -- selection -----------------------------------------------------------

    @property
    def primary(self) -> Route:
        return self.routes[0]

    def usable(self) -> tuple[Route, ...]:
        """Routes eligible at all: credential present, group approved."""
        if not self.approved:
            return (self.primary,)
        return tuple(route for route in self.routes if route.key is not None)

    def _active_in(self, usable: Sequence[Route], active_sha: str | None) -> Route:
        for route in usable:
            if route.config_sha256 == active_sha:
                return route
        return usable[0] if usable else self.primary

    def active(self) -> Route:
        """The sticky current route (primary until a backup has succeeded)."""
        usable = self.usable()
        with self._connect() as db:
            active_sha, _, _ = self._active_row(db)
        return self._active_in(usable, active_sha)

    def _reachable(
        self, usable: Sequence[Route], active: Route, states: Mapping[str, RouteState], now: float
    ) -> tuple[list[Route], list[Route]]:
        """(ready routes in try order, every route this call could reach)."""

        def ready(route: Route) -> bool:
            state = states.get(route.config_sha256)
            return state is None or state.next_at <= now

        start = usable.index(active)
        ring = list(usable[start:]) + list(usable[:start])
        reach: list[Route] = []
        if active is not self.primary and self.primary in usable:
            reach.append(self.primary)
        for route in ring:
            if route in reach:
                continue
            reach.append(route)
            if (
                route is active
                and not ready(route)
                and not leavable(states.get(route.config_sha256))
            ):
                # The sticky route is only paused by a transient rejection:
                # wait for it instead of moving the timeline elsewhere.
                break
        return [route for route in reach if ready(route)], reach

    def candidates(self, now: float) -> list[Route]:
        """Routes to try for ONE logical call, in order, each at most once.

        1. If a backup is active and the primary's backoff has elapsed, the
           primary goes first (half-open probe; success switches back).
        2. Then the active route, then the rest in one wrap-around round from
           the active route (nanoMuse ``nextFallback``), skipping any route
           still inside its own backoff window -- except that a sticky route
           paused by fewer than ``TRANSIENT_SWITCH_AFTER`` transient
           rejections is never skipped: the round stops there.
        An empty list means the call must defer, not dispatch.
        """
        usable = self.usable()
        if not usable:
            return []
        with self._connect() as db:
            states = self._states(db)
            active_sha, _, _ = self._active_row(db)
        ordered, _ = self._reachable(usable, self._active_in(usable, active_sha), states, now)
        return ordered

    def retry_not_before(self, now: float) -> float | None:
        """Earliest moment ``candidates`` is non-empty again (None: now)."""
        usable = self.usable()
        if not usable:
            return None
        with self._connect() as db:
            states = self._states(db)
            active_sha, _, _ = self._active_row(db)
        ready, reach = self._reachable(usable, self._active_in(usable, active_sha), states, now)
        if ready:
            return None
        times = [states[r.config_sha256].next_at for r in reach if r.config_sha256 in states]
        return min(times) if times else None

    def may_leave(self, route: Route, state: RouteState, active: Route) -> bool:
        """After a confirmed rejection on ``route``, may this call try another?

        Leaving a route that is NOT the sticky one (a half-open probe, or a
        backup tried after the sticky route was already left) is always fine:
        the rejection proved nothing executed. The sticky route itself is left
        only for a persistent rejection or after enough transient ones.
        """
        if route.config_sha256 != active.config_sha256:
            return True
        return leavable(state)

    # -- outcomes ------------------------------------------------------------

    def record_failure(self, route: Route, code: str, now: float) -> RouteState:
        """Back off ONE route by its own code policy; returns its new state.

        Only for codes in FAILOVER_CODES (confirmed non-execution). Uncertain
        outcomes never touch route state: nothing is known about the route.
        """
        if code not in FAILOVER_CODES:
            raise ValueError("only confirmed provider rejections mark a route")
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT failures FROM model_route_state WHERE route_sha256=?",
                (route.config_sha256,),
            ).fetchone()
            failures = (int(row[0]) if row else 0) + 1
            next_at = now + model_failures.backoff_seconds(code, failures)
            db.execute(
                "INSERT OR REPLACE INTO model_route_state VALUES(?,?,?,?)",
                (route.config_sha256, failures, next_at, code),
            )
        # 2026-11-18 Sir 令：模型反复失败要推到手机；推送失败绝不影响记账。
        try:
            import model_alerts
            model_alerts.note_failure(
                self.root, getattr(route, "model", "?"), code,
                detail=f"线路 {getattr(route, 'route_id', '?')} 第 {failures} 次失败，退避 {int(next_at - now)}s")
        except Exception:
            pass
        return RouteState(failures, next_at, code)

    def record_success(self, route: Route, now: float) -> Route | None:
        """Clear the route's backoff and make it active (sticky).

        Returns the previously active route when this success is a switch.
        """
        usable = self.usable()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "DELETE FROM model_route_state WHERE route_sha256=?", (route.config_sha256,)
            )
            active_sha, switches, switched_at = self._active_row(db)
            previous = self._active_in(usable, active_sha)
            switched = previous.config_sha256 != route.config_sha256
            db.execute(
                "INSERT OR REPLACE INTO model_route_active VALUES(1,?,?,?)",
                (
                    route.config_sha256,
                    switches + (1 if switched else 0),
                    now if switched else switched_at,
                ),
            )
        return previous if switched else None

    # -- one data root, one timeline: the engine pin -------------------------

    def _read_engine_pin(self) -> str | None:
        return _read_engine_pin(self.root)

    def current_pin_route(self) -> Route | None:
        """The usable route whose engine pin the data root carries right now.

        Read-only, no lock: launch re-checks the pin under its shared lock.
        None when no pin exists yet (first writer pins) or the pin belongs to
        no usable route of this group. Primary first when two routes share
        one pin text (they then differ only in api_mode/reasoning_effort).
        Only the route identity is compared: a media-mode or auxiliary-policy
        section in the file must not make a pinned timeline unreadable.
        """
        current = self._read_engine_pin()
        if current is None:
            return None
        identity = product_config.engine_pin_identity_of_text(current)
        if identity is None:
            return None
        for route in self.usable():
            if route.pin_identity() == identity:
                return route
        return None

    def _group_still_pinned(self) -> bool:
        try:
            return product_config.read_route_group_pin(self.root) == self.group_sha256
        except (product_config.ConfigError, OSError):
            return False

    def _verified(self, route: Route) -> bool:
        """Route values still produce exactly the binding recorded at load."""
        try:
            if product_config.sha256_config(route.config()) != route.config_sha256:
                return False
            binding = launcher.checked_binding(route.config(), self.root, self.test_port)
        except (launcher.LauncherError, product_config.ConfigError, OSError, KeyError):
            return False
        return (
            binding.config_sha256 == route.config_sha256
            and binding.binding_sha256 == route.binding_sha256
        )

    def prepare(self, route: Route, *, wait: float | None = None) -> bool:
        """Make the data root's engine pin match ``route`` before launching it.

        Returns True when the pin was rewritten. Raises RouteUnavailable (a
        proven non-dispatch) when the switch is not allowed or not possible;
        ``PinBusy`` (a subclass) when only in-flight launches are in the way --
        the caller then follows the current pin for this call. Never rewrites
        a pin that is not one of this group's routes, and never on behalf of a
        route whose values no longer match its binding. ``wait`` bounds the
        exclusive-lock wait (default ``PIN_LOCK_WAIT_SECONDS``; 0 = one try).
        """
        target_text = route.pin_text(self.root)
        current = self._read_engine_pin()
        if current is None:
            return False
        current_identity = product_config.engine_pin_identity_of_text(current)
        if current_identity == route.pin_identity():
            # Same route: a stale derived section is the launcher's calibration
            # job (it rewrites before dispatch), never a route switch here.
            return False
        if not self.approved or route not in self.usable() or not self._verified(route):
            raise RouteUnavailable("route switch not approved for this data root")
        allowed = {item.pin_identity() for item in self.routes if self._verified(item)}
        if current_identity not in allowed:
            raise RouteUnavailable("engine pin belongs to no route of this group")
        with _exclusive_root(self.root, PIN_LOCK_WAIT_SECONDS if wait is None else wait):
            # Re-verify everything under the lock (a migration may have run).
            if not self._group_still_pinned():
                raise RouteUnavailable("route group no longer pinned to this data root")
            current = self._read_engine_pin()
            current_identity = (
                None if current is None
                else product_config.engine_pin_identity_of_text(current)
            )
            if current is None or current_identity == route.pin_identity():
                return False
            if current_identity not in allowed:
                raise RouteUnavailable("engine pin belongs to no route of this group")
            _write_engine_pin(self.root, target_text)
            return True

    def restore_pin(self, sticky: Route, *, wait: float | None = None) -> bool:
        """Put the pin back on the sticky route after a call that did not succeed.

        Same checks as ``prepare``. ``PinBusy`` is re-raised after marking the
        restore as pending, so ``repair_pin`` finishes it on a later tick.
        """
        try:
            moved = self.prepare(sticky, wait=wait)
        except PinBusy:
            self.pin_restore_pending = True
            raise
        self.pin_restore_pending = False
        return moved

    def repair_pin(self, now: float) -> Route | None:
        """Cheap per-tick check: move a stray pin back to the sticky route.

        Reads only the engine pin and the two small route tables; never calls
        a model. Acts only when the pin names a usable route other than the
        sticky one AND that route is inside its backoff window or a restore is
        pending. One non-blocking exclusive-lock attempt: in-flight launches
        (PinBusy) simply leave it for the next tick. Returns the sticky route
        when the pin was rewritten, else None. RouteUnavailable (other than
        PinBusy), OSError and sqlite3.Error propagate to the caller.
        """
        if not self.approved:
            return None
        pinned = self.current_pin_route()
        if pinned is None:
            return None
        usable = self.usable()
        with self._connect() as db:
            states = self._states(db)
            active_sha, _, _ = self._active_row(db)
        sticky = self._active_in(usable, active_sha)
        if pinned.pin_identity() == sticky.pin_identity():
            self.pin_restore_pending = False
            return None
        state = states.get(pinned.config_sha256)
        if not (self.pin_restore_pending or (state is not None and state.next_at > now)):
            return None
        try:
            moved = self.restore_pin(sticky, wait=0.0)
        except PinBusy:
            return None
        return sticky if moved else None

    # -- visibility ----------------------------------------------------------

    def status(self, now: float) -> dict[str, object]:
        """Non-secret health snapshot for cognition_health / the heartbeat."""
        usable = self.usable()
        with self._connect() as db:
            states = self._states(db)
            active_sha, switches, switched_at = self._active_row(db)
        active = self._active_in(usable, active_sha)
        try:
            pinned = self.current_pin_route()
            pinned_route: str | None = pinned.route_id if pinned is not None else None
        except RouteUnavailable:
            pinned_route = None
        routes: list[dict[str, object]] = []
        for route in self.routes:
            state = states.get(route.config_sha256, RouteState())
            routes.append(
                {
                    **route.public(),
                    "credential": "ok" if route.key is not None else "unavailable",
                    "eligible": route in usable,
                    "ready": route in usable and state.next_at <= now,
                    "failures": state.failures,
                    "retry_in_seconds": max(0.0, round(state.next_at - now, 3)),
                    "last_code": state.last_code,
                }
            )
        return {
            "routes_configured": len(self.routes),
            "fallbacks_approved": self.approved,
            "group_sha256": self.group_sha256,
            "active_route": active.route_id,
            "active_model": active.values.get("model"),
            "pinned_route": pinned_route,
            "switches": switches,
            "last_switch_at": switched_at,
            "routes": routes,
        }


def _approve(
    root: Path, digests: Sequence[str], pin_digests: Sequence[str], *, may_create: bool
) -> bool:
    """Is this ordered group pinned to ``root``? Pins it on a fresh root only."""
    group_sha = product_config.route_group_sha256(digests)
    try:
        pinned = product_config.read_route_group_pin(root)
        if pinned is not None:
            return pinned == group_sha
        engine = root / ENGINE_PIN
        if engine.exists() or engine.is_symlink() or not may_create:
            # Existing timeline already pinned to one route (or a config with a
            # broken backup entry): approving a new group is switch_model's
            # explicit, operator-consented migration.
            return False
        if product_config.create_route_group_pin(root, digests, pin_digests):
            return True
        return product_config.read_route_group_pin(root) == group_sha
    except (product_config.ConfigError, OSError):
        return False


def load_group(
    config_path: Path,
    root: Path,
    primary_key: str,
    *,
    primary_config: Mapping[str, object] | None = None,
    test_port: int | None = None,
) -> ModelGroup | None:
    """Build the route group for ``config_path``; None when no fallbacks exist.

    ``primary_config`` (the values the caller already loaded) must match the
    primary route read here, so a config replaced between the two reads fails
    closed instead of mixing two documents. Backup routes use the runtime
    (lenient) view: an invalid entry is logged and left out, and such a group
    is never auto-approved on a fresh root. Backup keys are read through the
    same ``read_key`` checks as the primary key; a backup whose key cannot be
    read is kept but marked unavailable (credential-less members are filtered
    first, as in nanoMuse) -- the reason is never exposed beyond that.
    """
    snapshot = product_config.read_config(
        config_path, test_port=test_port, strict_fallbacks=False
    )
    if primary_config is not None and product_config.sha256_config(
        dict(primary_config)
    ) != product_config.sha256_config(dict(snapshot.values)):
        raise product_config.ConfigConflictError("配置在读取期间已改变")
    if not snapshot.fallbacks:
        return None
    complete = snapshot.fallbacks_dropped == 0
    data_root = launcher.prepare_root(root)
    primary_binding = launcher.checked_binding(dict(snapshot.values), data_root, test_port)
    routes = [
        Route(
            PRIMARY_ROUTE_ID,
            primary_binding.values,
            primary_binding.config_sha256,
            primary_binding.binding_sha256,
            primary_key,
        )
    ]
    for index, item in enumerate(snapshot.fallbacks, start=1):
        try:
            binding = launcher.checked_binding(dict(item.values), data_root, test_port)
        except launcher.LauncherError:
            _LOG.warning("model_route_ignored route=fallback-%d reason=binding", index)
            complete = False
            continue
        key: str | None
        try:
            key = product_config.read_key(key_file=item.key_file)
        except (product_config.ConfigError, OSError, ValueError):
            key = None
        routes.append(
            Route(
                f"fallback-{index}",
                binding.values,
                binding.config_sha256,
                binding.binding_sha256,
                key,
            )
        )
    approved = _approve(
        data_root,
        [route.config_sha256 for route in routes],
        [engine_pin_sha256(route.values) for route in routes],
        may_create=complete,
    )
    return ModelGroup(data_root, routes, approved=approved, test_port=test_port)


def _persistently_backed_off(root: Path, route_sha256: str, now: float) -> bool:
    """Does ``daemon.db`` show this route inside a key/allowance/model backoff?

    Read-only (never creates the database or its tables); no row, no table
    or an unreadable database all mean "no known persistent rejection".
    """
    path = root / "daemon.db"
    if not path.is_file():
        return False
    try:
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
    except sqlite3.Error:
        return False
    try:
        row = db.execute(
            "SELECT next_at,last_code FROM model_route_state WHERE route_sha256=?",
            (route_sha256,),
        ).fetchone()
    except sqlite3.Error:
        return False
    finally:
        db.close()
    return row is not None and row[1] in PERSISTENT_CODES and float(row[0]) > now


def restore_primary_pin(
    root: Path, primary_config: Mapping[str, object], *, now: float | None = None
) -> bool:
    """Move a root left on an approved backup pin back to the primary route.

    For a daemon that has no approved group any more (fallbacks edited or
    removed without a migration): as long as BOTH the current pin and the
    current primary route are recorded in this root's ``route-group.json``,
    the timeline only ever ran on approved routes, so returning it to the
    primary is the same move a successful half-open probe would make -- and,
    like that probe, it waits for the primary's own backoff: while
    ``daemon.db`` shows the primary inside a key/allowance/model backoff the
    approved pin is kept (voice/web keep following it). A primary that is not
    an approved route of this root (the model itself was changed) still needs
    switch_model. Returns True when the pin was rewritten; False when nothing
    was needed, allowed, or possible right now.
    """
    try:
        primary_text = launcher.engine_pin_text(dict(primary_config), root)
        primary_identity = product_config.engine_pin_identity_key(dict(primary_config))
        current = _read_engine_pin(root)
        if current is None:
            return False
        current_identity = product_config.engine_pin_identity_of_text(current)
        if current_identity is None or current_identity == primary_identity:
            return False
        record = _approved_record(root)
        primary_sha = product_config.sha256_config(dict(primary_config))
        current_digest = product_config.engine_pin_identity_digest_of_text(current)
        if (
            record is None
            or primary_sha not in record.routes
            or product_config.engine_pin_identity_sha256(dict(primary_config))
            not in record.engine_pins
            or current_digest is None
            or current_digest not in record.engine_pins
        ):
            return False
        if _persistently_backed_off(root, primary_sha, time.time() if now is None else now):
            _LOG.info("model_route_pin_restore_deferred route=%s", PRIMARY_ROUTE_ID)
            return False
        with _exclusive_root(root, PIN_LOCK_WAIT_SECONDS):
            if _approved_record(root) != record or _read_engine_pin(root) != current:
                return False
            _write_engine_pin(root, primary_text)
    except (RouteUnavailable, KeyError, OSError):
        return False
    _LOG.info("model_route_pin_restored route=%s", PRIMARY_ROUTE_ID)
    return True


def resolve_current_route(
    config_path: Path | None,
    data_root: Path,
    *,
    primary_config: Mapping[str, object],
    primary_key: str,
    test_port: int | None = None,
) -> CurrentRoute:
    """The route a voice / web / socket launch should use: follow the pin.

    Read-only: never writes a pin and takes no lock (``launch`` re-checks the
    pin under its shared lock; a pin moved in between is a NotDispatched
    refusal, never a turn on the wrong route). Returns the caller's own
    primary route whenever the pin is absent, is the primary's, or names no
    route that is BOTH recorded in this root's ``route-group.json`` and still
    present (with a readable key) in the current config -- exactly the pre-A2
    behavior, in particular whenever no fallbacks are configured (the config
    file is not even read then: the pin is the primary's or absent).
    """
    primary = CurrentRoute(PRIMARY_ROUTE_ID, MappingProxyType(dict(primary_config)), primary_key)
    try:
        current = _read_engine_pin(data_root)
        if current is None:
            return primary
        current_identity = product_config.engine_pin_identity_of_text(current)
        if current_identity is None or current_identity == product_config.engine_pin_identity_key(
            dict(primary_config)
        ):
            return primary
        record = _approved_record(data_root)
        current_digest = product_config.engine_pin_identity_digest_of_text(current)
        if (
            config_path is None
            or record is None
            or current_digest is None
            or current_digest not in record.engine_pins
        ):
            return primary
        snapshot = product_config.read_config(
            config_path, test_port=test_port, strict_fallbacks=False
        )
        if snapshot.sha256 != product_config.sha256_config(dict(primary_config)):
            return primary
        for index, item in enumerate(snapshot.fallbacks, start=1):
            values = dict(item.values)
            if (
                item.sha256 not in record.routes
                or product_config.engine_pin_identity_key(values) != current_identity
            ):
                continue
            binding = launcher.checked_binding(values, data_root, test_port)
            key = product_config.read_key(key_file=item.key_file)
            return CurrentRoute(
                f"fallback-{index}",
                binding.values,
                key,
                binding.config_sha256,
                binding.binding_sha256,
            )
    except (
        RouteUnavailable,
        launcher.LauncherError,
        product_config.ConfigError,
        OSError,
        ValueError,
        KeyError,
    ) as exc:
        _LOG.warning("model_route_follow_failed error_type=%s", type(exc).__name__)
    return primary


def self_evaluate() -> dict[str, object]:
    """Check the failover policy table against model_failures; no I/O."""
    from datetime import datetime

    profiles = model_failures.PROFILES
    checks = {
        "failover_codes_are_known": FAILOVER_CODES <= set(profiles),
        "failover_codes_confirmed_not_executed": all(
            profiles[cast(model_failures.FailureCode, code)].retryable_after is not None
            and profiles[cast(model_failures.FailureCode, code)].dispatched
            for code in FAILOVER_CODES
        ),
        "uncertain_codes_never_fail_over": not (FAILOVER_CODES & NEVER_FAILOVER_CODES)
        and NEVER_FAILOVER_CODES <= set(profiles)
        and all(
            profiles[cast(model_failures.FailureCode, code)].retryable_after is None
            for code in NEVER_FAILOVER_CODES
        ),
        "local_and_request_codes_never_fail_over": not (
            FAILOVER_CODES & {"local_invalid", "too_long"}
        ),
        "transient_codes_need_consecutive_rejections": not (PERSISTENT_CODES & TRANSIENT_CODES)
        and TRANSIENT_SWITCH_AFTER >= 2
        and not leavable(RouteState(TRANSIENT_SWITCH_AFTER - 1, 0.0, "rate_limited"))
        and leavable(RouteState(1, 0.0, "allowance")),
        "possibly_executed_5xx_never_fail_over": all(
            model_failures.classify_http_status(status) in NEVER_FAILOVER_CODES
            for status in (500, 502, 504, 520, 521, 522, 523, 524)
        ),
        "route_repr_hides_key": "FAKE-SELF-EVALUATE"
        not in repr(Route("primary", {}, "0" * 64, "0" * 64, "FAKE-SELF-EVALUATE"))
        + repr(CurrentRoute("primary", {}, "FAKE-SELF-EVALUATE")),
    }
    return {
        "module": "model_group",
        "domain": "ordered model-route group with sticky failover on confirmed provider "
        "rejections, half-open primary recovery, a data-root route-group pin and "
        "pin-following route resolution for voice/web/socket dialogue",
        "current_version": "1.1.0",
        "known_limitations": [
            "Backup keys are read once at daemon start; rotating a backup key needs a restart "
            "(voice/web re-read the key of the pinned backup route per turn).",
            "Route quality (schema compliance of a backup model) is not measured here; "
            "an approved group is trusted as configured.",
            "A root left on a backup pin after its fallbacks were edited returns to the "
            "primary only when the primary itself is an approved route of that root and "
            "is outside its key/allowance/model backoff; a changed primary model still "
            "needs switch_model.",
        ],
        "improvement_directions": [
            "Gate a backup route on a recorded schema-compliance rate before approval.",
        ],
        "last_evaluated_at": datetime.now(UTC).isoformat(),
        "checks": checks,
        "ok": all(checks.values()),
    }
