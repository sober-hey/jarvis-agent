#!/usr/bin/env python3
"""Loopback-only development HTTP adapter; no production authentication claim.

Dedicated JSON config and server-side file/FD credentials only. A validated
startup route/data-root binding is retained for every attempt. No CORS or public bind.
"""

from __future__ import annotations

import fcntl
import hashlib
import importlib.util
import json
import os
import re
import signal
import sqlite3
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from datetime import UTC
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

# The product launcher runs with -I: load only our pinned sibling modules,
# never borrow an ambient cwd/PYTHONPATH. Remove the path after their import.
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    import avatar_stream
    import model_group as _model_group
    import product_memory as memory
    import task_workers
    import turn_trace
    import web_tasks

    # 同源网页语音（ASR/TTS）：voice_web 是纯标准库模块，不导入任何语音 SDK；
    # 真实后端在第一次请求时才懒加载，见 packaging/voice_web.py。
    # 与 voice_ledger 一样按可选依赖处理：缺少这个文件时主程序仍要能起。
    try:
        import voice_web as _voice_web_module
    except ModuleNotFoundError as _voice_web_import_error:
        if _voice_web_import_error.name != "voice_web":
            raise
        _voice_web_module = None

    # 公司模式是可选的：company_runner 导入失败只能让它自己降级，
    # 不能把整个面板带走（缺模块时 enabled() 无从判断，按关闭处理）。
    try:
        import company_runner
    except Exception:  # noqa: BLE001 - 可选子系统，坏了自己退场
        company_runner = None

    # 语音子系统已隔离到仓库根 voice/ 目录（见 voice/README.md）。
    # HTTP 适配器必须能在没有语音 SDK 的环境下工作，所以这里仍按可选依赖处理。
    _VOICE_DIR = Path(__file__).resolve().parent.parent / "voice"
    if str(_VOICE_DIR) not in sys.path:
        sys.path.append(str(_VOICE_DIR))
    try:
        import voice_ledger as _voice_ledger_module
    except ModuleNotFoundError as _voice_import_error:
        if _voice_import_error.name != "voice_ledger":
            raise
        _voice_ledger_module = None
    from context_limits import CHAT_CONTEXT_BYTE_LIMIT
finally:
    sys.path.pop(0)

if TYPE_CHECKING:
    import chat_launcher as launcher_types

_spec = importlib.util.spec_from_file_location(
    "jarvis_web_launcher", Path(__file__).with_name("chat_launcher.py")
)
if _spec is None or _spec.loader is None:
    raise RuntimeError("Launcher missing")
launcher = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(launcher)
if TYPE_CHECKING:
    launcher = launcher_types

WEB_CHAT_LOCK_WAIT_SECONDS = 20.0
# SURF-001: /api/timeline/events. Bounded like avatar/voice streams; each tick is
# a primary-key cursor probe (max rowid), and the full transcript is re-read only
# when the cursor advances or at the slow resync that catches in-place edits.
TIMELINE_MAX_CONNECTIONS = 4
TIMELINE_POLL_SECONDS = 0.75
TIMELINE_RESYNC_SECONDS = 30.0
TIMELINE_HEARTBEAT_SECONDS = 5.0
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "img-src 'self'; media-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
)
# Voice WebSocket owns 8765; the existing outreach HTTP server uses 8766.
# Explicit caller ports (including 0 for an ephemeral test port) remain unchanged.
DEFAULT_WEB_PORT = 8767

#: 网页语音要连的是 voice_gateway（流式双工），不是本进程的一次性 voice_web。
VOICE_GATEWAY_URL_ENV = "JARVIS_VOICE_GATEWAY_URL"
DEFAULT_VOICE_GATEWAY_URL = "ws://127.0.0.1:8765"
VOICE_GATEWAY_TOKEN_NAME = "voice-gateway.token"


def voice_gateway_config(
    home: Path | None = None, environ: Mapping[str, str] | None = None
) -> dict[str, object]:
    """网页语音需要的两样东西：网关地址与令牌。

    令牌读不到时 ``token`` 为 None、``configured`` 为 False —— 前端据此把麦克风按钮留灰，
    而不是带着空凭证去连、再报一个看不懂的 401。
    """
    env = os.environ if environ is None else environ
    url = (env.get(VOICE_GATEWAY_URL_ENV) or DEFAULT_VOICE_GATEWAY_URL).strip()
    base = Path(home) if home is not None else Path.home() / ".jarvis"
    token: str | None = None
    try:
        token = (base / VOICE_GATEWAY_TOKEN_NAME).read_text(encoding="utf-8").strip() or None
    except OSError:
        token = None
    return {"url": url, "token": token, "configured": token is not None}

# Local acceptance channel (scripts/jarvis-selftest-chat). It must be reachable
# only from this machine: nginx publishes /chat/ -- including paths that start
# with /api/ -- so the request can arrive from 127.0.0.1 through the proxy. The
# proxy always adds a forwarding header, and a browser cannot set the private
# header cross-origin without a CORS preflight this server never grants, so both
# checks together keep the channel on the box.
SELFTEST_PATH = "/api/selftest/chat"
SELFTEST_HEADER = "X-Jarvis-Selftest"
SELFTEST_SESSION_PREFIX = "selftest-"
SELFTEST_FORWARDING_HEADERS = (
    "X-Forwarded-For",
    "X-Forwarded-Host",
    "X-Forwarded-Proto",
    "X-Real-IP",
    "Forwarded",
)
# Web voice endpoints: one recording/reply at a time is the normal case; these
# caps keep a stuck tab or a script from queueing paid synthesis without bound.
VOICE_TTS_MAX_BODY = 16384
# One sentence per request is the normal case, but the web front end also caps
# the whole reply at MAX_TOTAL = 2000 characters before it starts chunking
# (ops/web/home/js/voice.js). The server-side single-request limit must never be
# smaller than what the client can legitimately send, or a long reply would die
# on its last chunk with a 400. Kept next to the body cap so a drift shows up in
# voice/tests/test_web_voice_endpoints.py rather than in production.
VOICE_TTS_MAX_CHARS = 2000
# The web front end now asks for one sentence at a time, so the old
# one-reply-per-window cap (10) throttled a normal answer. 60/min covers a long
# reply sentence by sentence while still bounding a stuck tab or a script.
VOICE_TTS_RATE_LIMIT = 60
# Request count alone does not bound paid synthesis: 60 requests of 2000
# characters each is 120000 characters a minute. The front end caps one whole
# reply at MAX_TOTAL = 2000 characters, so 6000/min is three full replies'
# worth and still refuses a loop that re-reads the same text.
VOICE_TTS_CHAR_BUDGET = 6000
VOICE_ASR_RATE_LIMIT = 10
VOICE_RATE_WINDOW_SECONDS = 60.0
VOICE_ASR_BODY_TIMEOUT_SECONDS = 60
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
    "/avatar.js": ("avatar.js", "text/javascript; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/tasks.js": ("tasks.js", "text/javascript; charset=utf-8"),
    "/memory.js": ("memory.js", "text/javascript; charset=utf-8"),
    "/turn-trace.html": ("turn-trace.html", "text/html; charset=utf-8"),
    "/turn-trace.js": ("turn-trace.js", "text/javascript; charset=utf-8"),
    # 网页语音（走 voice_gateway 流式双工）。白名单是显式的，所以新文件必须在这里登记，
    # 否则浏览器拿到 404、麦克风按钮只会显示"语音模块没加载"（F75）。
    "/voice.js": ("voice.js", "text/javascript; charset=utf-8"),
    "/voice-ui.js": ("voice-ui.js", "text/javascript; charset=utf-8"),
}


class SlidingWindowLimiter:
    """Per-endpoint request cap; a single-owner box, not an identity system."""

    def __init__(
        self,
        limit: int,
        window: float = VOICE_RATE_WINDOW_SECONDS,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._limit = max(1, int(limit))
        self._window = max(1.0, float(window))
        self._clock = clock
        self._lock = threading.Lock()
        self._hits: list[float] = []

    def allow(self) -> tuple[bool, int]:
        now = self._clock()
        with self._lock:
            cutoff = now - self._window
            if self._hits and self._hits[0] <= cutoff:
                self._hits = [value for value in self._hits if value > cutoff]
            if len(self._hits) >= self._limit:
                retry = int(self._hits[0] + self._window - now) + 1
                return False, max(1, retry)
            self._hits.append(now)
            return True, 0


class SlidingWindowBudget:
    """Character cap per sliding window, for work whose size varies per request.

    The request-count limiter cannot see that one 2000-character sentence costs
    a thousand times a one-word one; this budget sums the amount actually asked
    for. Same window semantics and same ``(allowed, retry_after)`` shape.
    ``reserve`` additionally returns a token so a failed synthesis can release
    exactly its own reservation instead of leaving paid budget spent.
    """

    def __init__(
        self,
        limit: int,
        window: float = VOICE_RATE_WINDOW_SECONDS,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._limit = max(1, int(limit))
        self._window = max(1.0, float(window))
        self._clock = clock
        self._lock = threading.Lock()
        self._spent: list[tuple[float, int, object]] = []

    def _prune(self, now: float) -> None:
        cutoff = now - self._window
        if self._spent and self._spent[0][0] <= cutoff:
            self._spent = [entry for entry in self._spent if entry[0] > cutoff]

    def reserve(self, amount: int) -> tuple[bool, int, object | None]:
        cost = max(0, int(amount))
        now = self._clock()
        with self._lock:
            self._prune(now)
            used = sum(entry[1] for entry in self._spent)
            if used + cost <= self._limit:
                token = object()
                self._spent.append((now, cost, token))
                return True, 0, token
            # A single request larger than the whole budget can never fit.
            if cost > self._limit:
                return False, max(1, int(self._window)), None
            # Release the oldest spends until enough room exists, and report the
            # moment that actually happens -- not merely when the first entry
            # expires (which may still leave the window too full).
            need = used + cost - self._limit
            freed = 0
            for stamp, spent, _ in self._spent:
                freed += spent
                if freed >= need:
                    retry = int(stamp + self._window - now) + 1
                    return False, max(1, retry), None
            return False, max(1, int(self._window)), None

    def allow(self, amount: int) -> tuple[bool, int]:
        allowed, retry, _ = self.reserve(amount)
        return allowed, retry

    def release(self, token: object | None) -> None:
        if token is None:
            return
        with self._lock:
            self._spent = [entry for entry in self._spent if entry[2] is not token]


def reply_voice_fields(text: str) -> dict[str, Any]:
    """Optional display fields for an assistant reply; never rewrites ``text``.

    ``spoken`` is what the web TTS endpoint will read, ``subtitle_zh`` is the
    display-only Chinese meaning carried after ``【中文】``, and ``voice`` is
    ``"zh"`` (思思) or ``"en"`` (Piper Jarvis).  Missing voice_web (older deploy)
    simply means no extra fields.
    """
    if _voice_web_module is None:
        return {}
    try:
        split = _voice_web_module.split_reply(text)
    except Exception:  # noqa: BLE001 - display metadata must never fail a turn
        return {}
    if not split.spoken:
        return {}
    return {"spoken": split.spoken, "subtitle_zh": split.subtitle_zh, "voice": split.voice}


def timeline_with_voice(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Attach the optional voice fields to assistant rows, leaving the rest intact."""
    decorated: list[dict[str, Any]] = []
    for row in rows:
        if row.get("role") == "assistant":
            content = row.get("content")
            if isinstance(content, str):
                row = {**row, **reply_voice_fields(content)}
        decorated.append(row)
    return decorated


def company_enabled(module) -> bool:
    """公司模式开关判定：模块导入失败（None）或 enabled() 自己出错都按关闭处理。

    company_runner 是可选的：它坏了只该让公司模式退场，不该把整个面板带走。
    """
    if module is None:
        return False
    try:
        return bool(module.enabled())
    except Exception:  # noqa: BLE001 - 可选子系统
        return False


def background_task_where(status: str, include_internal: bool) -> tuple[str, str]:
    """背景任务面板的 WHERE 与 ORDER BY。

    低-5：把 audience 过滤放进 SQL WHERE（不只是取回 limit 条后再 Python 过滤），
    这样后台内部单再多，也不会占掉 Sir 面板的 limit 配额。收口条件与
    ``channel_policy.audience_of_task`` 一致：``internal:*`` / 存量 ``feature_guard``、
    ``system`` / ``origin_ref`` 以 ``company:`` 开头 / ``delivery_json`` 含
    ``company_step|feature_guard|spine_run``。Python 层 ``visible_to_sir`` 仍作第二道。
    """
    where = "lane='background'"
    if status == "active":
        where += " AND state IN ('queued','running','waiting_sir','waiting_ceo')"
        ordering = "created_at ASC"
    elif status == "done":
        where += " AND state IN ('done','failed','cancelled','superseded')"
        ordering = "updated_at DESC"
    else:
        where += " AND state IN ('queued','running','waiting_sir','waiting_ceo','done','failed','cancelled','superseded')"
        ordering = "updated_at DESC"
    if not include_internal:
        where += (
            " AND COALESCE(origin_channel,'') NOT LIKE 'internal:%'"
            " AND COALESCE(origin_channel,'') NOT IN ('feature_guard','system')"
            " AND COALESCE(origin_ref,'') NOT LIKE 'company:%'"
            " AND instr(delivery_json,'company_step')=0"
            " AND instr(delivery_json,'feature_guard')=0"
            " AND instr(delivery_json,'spine_run')=0"
        )
    return where, ordering


def company_gate_note(module) -> str:
    """公司模式开着、但红队关口不可用时要附在回复里的话；其余情况返回空串。

    只在服务端问模块自己的判定（``gate_status``），请求里的任何字段都改变不了
    它 —— 谁也不能靠改 payload 让一单绕过红队。公司模式本身没开时也返回空串：
    这时公司路线根本没参与，回复不该多一句无关的话。
    """
    if module is None or not company_enabled(module):
        return ""
    try:
        status = module.gate_status()
    except Exception:  # noqa: BLE001 - 判定不了就当没人说过
        return ""
    if getattr(status, "ok", False):
        return ""
    return str(getattr(module, "GATE_UNAVAILABLE_NOTE", "") or "")


class TimelineCursor:
    """Primary-key high-water mark of the transcript table for one SSE stream.

    ``SELECT max(rowid)`` is a single B-tree seek, unlike the full filtered,
    sorted read_timeline query. One read-only connection per stream, opened
    lazily (state.db may not exist yet) and closed with the stream. Any SQLite
    failure degrades to ``None``; the stream then relies on the slow resync.

    The max is taken over user-visible sessions only (same ``task-%``/
    ``inner-%``/``selftest-%`` exclusion as chat_launcher.read_timeline and
    daemon_wiring's NEW_PUBLIC_USER_TURN_SQL): otherwise an inner/task/acceptance
    write would move the cursor and trigger a full read_timeline for a row the
    user never sees.
    """

    UNREAD: object = object()

    def __init__(self, database: Path) -> None:
        self.database = database
        self._db: sqlite3.Connection | None = None

    def position(self) -> int | None:
        try:
            if self._db is None:
                if not self.database.exists():
                    return None
                self._db = sqlite3.connect(
                    self.database.as_uri() + "?mode=ro", uri=True, timeout=1
                )
            row = self._db.execute(
                "SELECT max(rowid) FROM messages WHERE session_id NOT LIKE 'task-%' "
                "AND session_id NOT LIKE 'inner-%' AND session_id NOT LIKE 'selftest-%'"
            ).fetchone()
        except sqlite3.Error:
            self.close()
            return None
        return None if row is None or row[0] is None else int(row[0])

    def close(self) -> None:
        if self._db is not None:
            try:
                self._db.close()
            finally:
                self._db = None


class DevServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False

    def __init__(
        self,
        port: int,
        config: dict[str, Any],
        key: str,
        root: Path,
        test_port: int | None,
        *,
        config_file: Path | None = None,
    ) -> None:
        self.config, self.key, self.root, self.test_port = config, key, root, test_port
        # A2: the config file is re-read only to FOLLOW a data root pinned to an
        # approved backup route (model_group.resolve_current_route).
        self.config_file = config_file
        self.route_binding = launcher.checked_binding(config, root, test_port)
        self.binding_summary = launcher.binding_summary(self.route_binding)
        self.timeline_id = launcher.timeline_identity(root)
        self.condition = threading.Condition()
        self.inflight = 0
        self.responses_inflight = 0
        self.slots = threading.BoundedSemaphore(2)
        self.active: set[str] = set()
        self.stopping = False
        self.avatar_source = avatar_stream.AvatarSource(root)
        self.avatar_stop = threading.Event()
        self.avatar_slots = threading.BoundedSemaphore(avatar_stream.MAX_CONNECTIONS)
        self.avatar_connections = 0
        self.voice_slots = threading.BoundedSemaphore(4)
        # Web voice service is built on first use (thread + lazy providers);
        # tests may inject a stub by assigning ``voice_web`` directly.
        self.voice_web: Any = None
        self.voice_web_lock = threading.Lock()
        self.voice_tts_limiter = SlidingWindowLimiter(VOICE_TTS_RATE_LIMIT)
        self.voice_tts_budget = SlidingWindowBudget(VOICE_TTS_CHAR_BUDGET)
        self.voice_asr_limiter = SlidingWindowLimiter(VOICE_ASR_RATE_LIMIT)
        self.timeline_slots = threading.BoundedSemaphore(TIMELINE_MAX_CONNECTIONS)
        self.timeline_connections = 0
        self.timeline_stop = threading.Event()
        self.voice_ledger: Any = None
        # Default reads gateway observations for this same data root. Assembly
        # may replace it; a GET never probes cloud credentials or starts services.
        self.voice_status_reader: Any = self._read_voice_status
        self.bindings = launcher.safe_path(root / "web-bindings")
        self.bindings.mkdir(mode=0o700, exist_ok=True)
        if self.bindings.stat().st_mode & 0o777 != 0o700:
            raise ValueError("Unsafe binding directory")
        self.memories = memory.MemoryStore(root / "memory.db")
        self.tasks = web_tasks.TaskService(root, self.generate_task, self.lookup_task)
        super().__init__(("127.0.0.1", port), Handler)
        self.origin = f"http://127.0.0.1:{self.server_port}"
        self.authority = f"127.0.0.1:{self.server_port}"

    def get_voice_web(self) -> Any:
        """Lazily build the web voice facade; ``None`` when the module is absent.

        Construction starts one idle thread and an event loop but no voice
        backend: Piper/SenseVoice/Volcengine are only touched by a real
        request, so a page load never pays a model load or a cloud call.
        """
        with self.voice_web_lock:
            if self.voice_web is None:
                if _voice_web_module is None:
                    return None
                self.voice_web = _voice_web_module.build_default_service()
            return self.voice_web

    def get_voice_ledger(self) -> Any:
        """Share daemon's mind.db, with no model/provider startup side effect."""
        with self.condition:
            if self.voice_ledger is None and _voice_ledger_module is not None:
                self.voice_ledger = _voice_ledger_module.VoiceLedger(
                    _voice_ledger_module.MindStore(self.root)
                )
            # TODO: retain explicit 503 until voice_ledger is installed.
            return self.voice_ledger

    def voice_transcript_events(
        self, ledger: Any, after_seq: int, *, snapshot: bool = False
    ) -> list[dict[str, Any]]:
        """Read bounded committed events forward, including late old-turn replies.

        Initial connection snapshots the last 50 transcripts. A reconnect cursor
        then reads forward in batches, so high traffic and late callbacks cannot
        disappear merely because their turns fell outside the timeline window.
        """
        with ledger.store.connection() as db:
            if not snapshot:
                rows = db.execute(
                    "SELECT seq,category,payload FROM entries WHERE seq>? "
                    "AND category IN ('voice_user','voice_assistant') "
                    "AND json_extract(payload,'$.event') IN ('transcript','response') "
                    "ORDER BY seq LIMIT 100",
                    (after_seq,),
                ).fetchall()
            else:
                rows = list(
                    reversed(
                        db.execute(
                            "SELECT seq,category,payload FROM entries "
                            "WHERE category IN ('voice_user','voice_assistant') "
                            "AND json_extract(payload,'$.event') IN ('transcript','response') "
                            "ORDER BY seq DESC LIMIT 50"
                        ).fetchall()
                    )
                )
        return [
            {"seq": row["seq"], "category": row["category"], "payload": json.loads(row["payload"])}
            for row in rows
        ]

    def _read_voice_status(self) -> object:
        """Read the gateway's private observations, not fabricated Web defaults."""
        # The CLI runs under -I; 语音网关在仓库根 voice/ 下，与这里同级。
        voice_dir = Path(__file__).resolve().parent.parent / "voice"
        sys.path.insert(0, str(voice_dir))
        try:
            from voice_gateway import read_gateway_status
        finally:
            sys.path.pop(0)
        return read_gateway_status(self.root)

    def voice_status(self) -> dict[str, Any]:
        """Read cached runtime observations, never infer remote credential validity.

        Default reader delegates to voice_gateway.read_gateway_status(root).
        Assembly may replace it with a snapshot callback. Unknown is JSON null,
        not a fabricated successful key check or a port scan.
        """
        status: dict[str, Any] = {
            "gateway_running": None,
            "bailian_key_valid": None,
            "last_call_at": None,
            "status_source": "not_connected",
            "ledger_available": _voice_ledger_module is not None or self.voice_ledger is not None,
        }
        if self.voice_status_reader is not None:
            raw = self.voice_status_reader()
            if not isinstance(raw, dict):
                raise ValueError("Invalid voice status snapshot")
            snapshot = cast(dict[str, Any], raw)
            if not snapshot:
                return status  # No gateway heartbeat has ever been observed.
            for name in ("gateway_running", "bailian_key_valid"):
                value = snapshot.get(name)
                if value is not None and type(value) is not bool:
                    raise ValueError("Invalid voice status flag")
                status[name] = value
            last = snapshot.get("last_call_at")
            if last is not None:
                from datetime import datetime

                if not isinstance(last, str) or len(last) > 80:
                    raise ValueError("Invalid last call time")
                parsed = datetime.fromisoformat(last)
                if parsed.tzinfo is None or parsed.utcoffset() is None:
                    raise ValueError("Voice call time must have a timezone")
            status["last_call_at"] = last
            status["status_source"] = "runtime_snapshot"
        return status

    def avatar_voice_level(self, speaker: str, level: float) -> None:
        """Optional voice_port BrainSink callback; not exposed over HTTP."""
        self.avatar_source.on_audio_level(speaker, level)

    def server_close(self) -> None:
        self.avatar_stop.set()
        super().server_close()

    def note_presence(self) -> None:
        import sqlite3

        db = sqlite3.connect(self.root / "web-presence.db")
        try:
            with db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS presence("
                    "singleton INTEGER PRIMARY KEY CHECK(singleton=1), seen_at REAL)"
                )
                db.execute("INSERT OR REPLACE INTO presence VALUES(1,?)", (time.time(),))
        finally:
            db.close()

    def current_route(self) -> tuple[dict[str, Any], str, dict[str, Any]]:
        """(config, key, launch kwargs) of the route the data root's pin names.

        Primary (the startup route and binding, exactly as before A2) unless
        the daemon has moved the shared root to an approved backup route; then
        that route, with its own expected binding. Read-only and lock-free:
        launch re-checks the pin under its shared lock (NotDispatched if it
        moved meanwhile). The key reaches only launch (anonymous pipe FD).
        """
        route = _model_group.resolve_current_route(
            self.config_file,
            self.root,
            primary_config=dict(self.route_binding.values),
            primary_key=self.key,
            test_port=self.test_port,
        )
        if route.is_primary:
            return (
                dict(self.route_binding.values),
                self.key,
                {
                    "expected_sha256": self.route_binding.config_sha256,
                    "expected_binding_sha256": self.route_binding.binding_sha256,
                },
            )
        return route.config(), route.key, route.launch_kwargs()

    def generate_task(self, prompt: str, identity: str) -> str:
        config, key, route_kwargs = self.current_route()
        launcher.launch(
            config,
            key,
            prompt,
            self.root,
            "task-" + identity.removeprefix("semantic-"),
            test_port=self.test_port,
            attempt_id=identity,
            **route_kwargs,
        )
        result = self.lookup_task(identity)
        if result is None:
            raise ValueError("model outcome unknown")
        return result

    def lookup_task(self, identity: str) -> str | None:
        try:
            record = launcher.query_attempt(self.root, identity)
        except launcher.LauncherError:
            return None
        if any(record.get(name) != value for name, value in self.binding_summary.items()):
            raise ValueError("configuration binding conflict")
        if record.get("state") == "local_invalid":
            # ENG-003: confirmed never dispatched, not a still-ambiguous
            # outcome. Returning None here would make generate_task raise the
            # same "model outcome unknown" ValueError as a genuine unknown,
            # and file_task_chain.resume_semantic's `lookup(...)` call site
            # already treats any exception the same as None -- so propagate
            # the launcher's own exception instead of silently conflating the
            # two. (Full propagation into the task's durable chain record is
            # file_task_chain.py's responsibility, out of scope here.)
            raise launcher.NotDispatched("model attempt confirmed never dispatched")
        if record.get("state") != "completed":
            return None
        return self.public(record.get("result"), identity)["text"]

    def stop(self, timeout: float = 70) -> bool:
        with self.condition:
            self.stopping = True
        self.avatar_stop.set()
        self.timeline_stop.set()
        self.shutdown()
        deadline = time.monotonic() + max(0, timeout)

        def busy() -> int:
            return (
                self.inflight
                or self.responses_inflight
                or self.avatar_connections
                or self.timeline_connections
            )

        with self.condition:
            while busy() and time.monotonic() < deadline:
                self.condition.wait(max(0, deadline - time.monotonic()))
            clean = not busy()
            if not clean:
                # Do not kill a request whose provider outcome may be unknown.
                # A durable shutdown marker blocks future POST replay; GET can
                # still show a later completed launcher result after restart.
                for identity in self.active:
                    launcher.atomic_json(
                        self.bindings / (identity + ".shutdown"), {"state": "unknown"}
                    )
        clean = self.tasks.stop(timeout=timeout) and clean
        service = self.voice_web
        if service is not None:
            try:
                service.close()
            except Exception:
                clean = False
        self.server_close()
        return clean

    def _route_binding(self, route_kwargs: dict[str, Any]) -> dict[str, Any]:
        return {
            **self.binding_summary,
            "config_sha256": route_kwargs["expected_sha256"],
            "binding_sha256": route_kwargs["expected_binding_sha256"],
        }

    def _record_retry(self, path: Path, attempt: str, route_kwargs: dict[str, Any]) -> None:
        """Point the client's binding record at its pin-move retry attempt."""
        record = cast(dict[str, Any], json.loads(path.read_text()))
        record["retry_attempt_id"] = attempt
        record.pop("route_binding", None)
        if "route_id" in route_kwargs:
            record["route_binding"] = self._route_binding(route_kwargs)
        launcher.atomic_json(path, record)

    def served_attempt(self, identity: str) -> str:
        """The launcher attempt that serves a client identity (its retry, if any)."""
        try:
            path = launcher.safe_path(self.bindings / (identity + ".json"))
            if not path.exists() or path.stat().st_size > 4096:
                return identity
            retry = json.loads(path.read_text()).get("retry_attempt_id")
        except Exception:
            return identity
        return retry if valid_id(retry) and retry != identity else identity

    def view(self, identity: str) -> dict[str, Any]:
        served = self.served_attempt(identity)
        path = launcher.attempt_path(self.root, served)
        if not path.exists():
            return {"state": "unknown"}
        try:
            record = launcher.query_attempt(self.root, served)
            state = record.get("state")
            if state == "completed":
                result = self.public(record.get("result"), served)
                # The client polls and validates its own identity.
                result["attempt_id"] = identity
                return {"state": "completed", "result": result}
            if state == "local_invalid":
                # ENG-003/MAJOR review fix: chat_launcher proved this attempt
                # never left this process (bad session/config/route/FAKE
                # check), a settled terminal outcome -- never the ambiguous
                # "unknown, might have executed, forbidden to resend" bucket.
                # No extra fields: nothing here may echo the prompt, a path,
                # or a credential (see chat_launcher.NotDispatched's message,
                # which does and must never reach this response).
                return {"state": "local_invalid"}
            if (self.bindings / (identity + ".shutdown")).exists():
                return {"state": "unknown"}
            return {"state": "started" if state == "started" else "unknown"}
        except Exception:
            return {"state": "unknown"}

    def public(self, raw: object, identity: str) -> dict[str, Any]:
        if not isinstance(raw, dict):
            raise ValueError("Invalid result")
        result_data = cast(dict[str, Any], raw)
        text, session = result_data.get("text"), result_data.get("session_id")
        if (
            not isinstance(text, str)
            or not text.strip()
            or len(text.encode()) > 131072
            or not isinstance(session, str)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", session)
            or result_data.get("attempt_id") != identity
        ):
            raise ValueError("Invalid result")
        result = {
            "text": text,
            "session_id": session,
            "attempt_id": identity,
            "generation_degraded": result_data.get("generation_degraded", False),
            **reply_voice_fields(text),
        }
        if self.key in json.dumps(result):
            raise ValueError("Unsafe result")
        return result

    @staticmethod
    def _dispatch_response(view: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Map a ``view()`` result to the (status, body) this file already sends.

        ``completed`` keeps 200 with the chat result. Every other state --
        ``started``, ``unknown``, and now ``local_invalid`` -- keeps 202: the
        HTTP status here only ever meant "no synchronous result, poll
        GET /api/attempts/<id>"; which of those it is lives entirely in the
        JSON ``state`` field, exactly like GET already reports it (unchanged
        so a 2xx keeps flowing through fetch()'s response.ok in apps/web).
        """
        if view["state"] == "completed":
            return 200, view["result"]
        return 202, view

    def chat_request(self, payload: dict[str, Any], *,
                     selftest: bool = False,
                     on_fragment: Callable[[str], object] | None = None) -> tuple[int, dict[str, Any]]:
        """Handle one chat turn.

        ``selftest`` is a **server-side** fact, set only by ``do_POST`` after
        ``/api/selftest/chat`` passed the loopback + private-header guard. It is
        never derived from the request body: a client that sends
        ``session_id="selftest-..."`` to ``/api/chat`` must still be routed
        through the company/red-team path, otherwise anybody could opt out of
        review by naming their session.
        """
        status, result = self._chat_chain(payload, selftest=selftest, on_fragment=on_fragment)
        note = company_gate_note(company_runner) if not selftest else ""
        if note and isinstance(result, dict):
            text = result.get("text")
            if isinstance(text, str) and text.strip():
                result = {**result, "text": text + "\n" + note}
            else:
                result = {**result, "company_note": note}
        return status, result

    def _chat_chain(self, payload: dict[str, Any], *,
                    selftest: bool = False,
                    on_fragment: Callable[[str], object] | None = None) -> tuple[int, dict[str, Any]]:
        identity, prompt = payload["attempt_id"], payload["prompt"]
        _decision = None  # 分档结论（company 未启用时保持 None = 原行为）
        if company_enabled(company_runner) and not selftest:
            # 公司模式：先过秘书。direct/steer 返回 None，原链路行为不变。
            route, key, _ = self.current_route()
            # 「这句话干了会怎样」只有一个真相源：turn_policy.decision()。
            #   chat          → 直接对话（绝不建工单：今天 5 封垃圾邮件就是这么来的）
            #   work_order    → 建工单交工人
            #   confirm_required → 不可逆/花钱/对外，先问 Sir，不自动执行
            handled = None
            _decision, _policy = None, None
            _tp = None  # 显式绑定：避免异常路径下引用未定义名
            try:
                import turn_judge as _tj
                import turn_policy as _tp

                _r = route or {}
                _base = _r.get("base_url") or _r.get("base") or _r.get("endpoint") or ""
                _key = _r.get("api_key") or key or ""
                _completer = (
                    _tj.http_completer(str(_base), str(_key), _tj.judge_model())
                    if (_base and _key) else None
                )
                _decision, _policy = _tp.decision_safe(
                    prompt, lambda text: _tj.classify(text, _completer))
            except Exception as exc:  # noqa: BLE001 - 判定坏了也不能把消息丢掉
                # import 都失败了（比判定异常更狠）：退回旧行为=建工单，绝不吞消息。
                print(json.dumps({"event": "turn_policy_unavailable",
                                  "error": type(exc).__name__}, ensure_ascii=False), flush=True)
                _decision = "work_order"
                handled = company_runner.intercept(
                    self.root, "web", prompt, identity="web:" + identity,
                    route={**route, "api_key": key},
                    service=company_runner.SERVICE_WEB)
            if _policy is not None:
                print(json.dumps({"event": "turn_policy", "decision": _decision,
                                  "detail": _tp.describe(_policy)}, ensure_ascii=False), flush=True)
                if _decision == _tp.DECISION_CONFIRM:
                    _ask = ("Sir，这一步不可逆／涉及对外或花钱，我不擅自动手。"
                            "要办就回「放行」，我立刻执行。")
                    return 200, {
                        "ok": True,
                        "attempt_id": identity,
                        "session_id": self.timeline_id,
                        "text": _ask,
                        **reply_voice_fields(_ask),
                        "requires_confirmation": True,
                        "policy": _tp.describe(_policy),
                    }
                # chat 也要先过秘书：intercept 自己决定接管与否（不接管返回 None，
                # 原链路行为不变）。原来只在 work_order 时调用，导致"在吗"这种
                # direct 应答根本进不了秘书分支，直接掉到 launcher 绑定那一步。
                if _decision in (_tp.DECISION_WORK_ORDER, _tp.DECISION_CHAT):
                    handled = company_runner.intercept(
                        self.root, "web", prompt, identity="web:" + identity,
                        route={**route, "api_key": key},
                        service=company_runner.SERVICE_WEB)
            if handled is not None:
                # A secretary direct answer stores the sanitized prompt, like route_message.
                stored_prompt = prompt
                if handled.get("secretary_direct"):
                    import secretary_reads
                    stored_prompt = secretary_reads._sanitize_text(prompt)
                task_workers.append_timeline(self.root, handled.get("task_id"), stored_prompt,
                                             role="user", key="user-" + identity)
                stored_text = handled["text"]
                if handled.get("secretary_direct"):
                    stored_text = secretary_reads._sanitize_text(stored_text)
                task_workers.append_timeline(self.root, handled.get("task_id"), stored_text,
                                             key="ack-" + identity)
                return 200, {"ok": True, "attempt_id": identity,
                             "session_id": self.timeline_id, **handled}
        if task_workers.enabled() and not selftest:
            ledger = task_workers.open_ledger(self.root)
            route, key, _ = self.current_route()
            old = ledger.task_for_msg("web:" + identity)
            if old:
                task = ledger.get(old)
                if task.brief != prompt:
                    return 409, {"error": "attempt_payload_conflict"}
                task_workers.acknowledge(ledger, {"task_id": old})
                return 200, {"ok": True, "text": "Sir，任务已接收。", "task_id": old, "attempt_id": identity}
            # 分档说了"这句不该建单"（闲聊/只读）就不进 task_workers，
            # 否则前面那道闸白拦 —— 这里还有第二条建单路径（今天实测踩到）。
            handled = None
            if _decision in (None, "work_order"):
                handled = task_workers.route_message(ledger, "web:" + identity,
                    {"text": prompt, "source_channel": "web",
                     "session_id": payload.get("session_id") or self.timeline_id},
                    route={**route, "api_key": key}, root=self.root)
            if handled is not None:
                if handled.get("task_id") or not task_workers._env_on("JARVIS_SECRETARY_ANSWER"):
                    # A taskless reply in answer mode is the secretary's direct
                    # answer, already written by route_message (rsec4b: writing it
                    # again here duplicated the conversation).
                    task_workers.append_timeline(self.root, handled.get("task_id"), prompt, role="user", key="user-" + identity)
                    task_workers.append_timeline(self.root, handled.get("task_id"), handled["text"], key="ack-" + identity)
                task_workers.acknowledge(ledger, handled)
                return 200, {
                    "ok": True,
                    "attempt_id": identity,
                    "session_id": self.timeline_id,
                    **handled,
                    **reply_voice_fields(str(handled.get("text", ""))),
                }
        session = payload.get("session_id")
        try:
            current = launcher.checked_binding(self.config, self.root, self.test_port)
            if launcher.binding_summary(current) != self.binding_summary:
                return 409, {"error": "configuration_binding_conflict"}
        except launcher.LauncherError:
            return 409, {"error": "configuration_binding_conflict"}
        binding = {
            "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
            "session_sha256": hashlib.sha256(json.dumps(session).encode()).hexdigest(),
            "source_channel": payload.get("source_channel", "web"),
            **self.binding_summary,
        }
        path = launcher.safe_path(self.bindings / (identity + ".json"))
        # Reads config.json and possibly a key file: never while holding the
        # condition every other request and stop() contend on.
        route_config, route_key, route_kwargs = self.current_route()
        with self.condition:
            if path.exists():
                try:
                    if path.stat().st_size > 4096:
                        return 202, {"state": "unknown"}
                    old = json.loads(path.read_text())
                    if old.get("binding") != binding:
                        return 409, {"error": "attempt_payload_conflict"}
                except Exception:
                    return 202, {"state": "unknown"}
                view = self.view(identity)
                if view["state"] == "completed":
                    try:
                        record = launcher.query_attempt(
                            self.root, self.served_attempt(identity)
                        )
                        selected = old.get("session_id")
                        # A2: the attempt carries the binding of the route that
                        # served it (an approved backup when the pin said so).
                        served = old.get("route_binding", self.binding_summary)
                        expected = {
                            "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
                            "session_sha256": hashlib.sha256(selected.encode()).hexdigest(),
                            "source_channel": old.get("source_channel", "web"),
                            **served,
                        }
                        if any(record.get(name) != value for name, value in expected.items()):
                            return 409, {"error": "attempt_record_conflict"}
                    except Exception:
                        return 202, {"state": "unknown"}
                return self._dispatch_response(view)
            # IDs created by another entry have no trusted original HTTP binding.
            if launcher.attempt_path(self.root, identity).exists():
                return 409, {"error": "attempt_binding_unavailable"}
            if self.stopping or not self.slots.acquire(blocking=False):
                return 503, {"error": "busy"}
            selected = session or "web-" + uuid.uuid4().hex
            record_binding: dict[str, Any] = {"binding": binding}
            if "route_id" in route_kwargs:
                # Same root, other route: the attempt record will carry this
                # route's config/binding hashes (checked again by launch).
                record_binding["route_binding"] = self._route_binding(route_kwargs)
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "w") as stream:
                    json.dump(
                        {
                            **record_binding,
                            "session_id": selected,
                            "source_channel": payload.get("source_channel", "web"),
                        },
                        stream,
                    )
                    stream.flush()
                    os.fsync(stream.fileno())
                launcher.sync_directory(self.bindings)
            except FileExistsError:
                self.slots.release()
                return 202, {"state": "unknown"}
            except Exception:
                self.slots.release()
                raise
            self.inflight += 1
            self.active.add(identity)
        try:
            attempt = identity
            for retry in (False, True):
                try:
                    launcher.launch(
                        route_config,
                        route_key,
                        prompt,
                        self.root,
                        selected,
                        test_port=self.test_port,
                        attempt_id=attempt,
                        source_channel=payload.get("source_channel", "web"),
                        # Same patience as voice: a chat turn on the same
                        # timeline (or a call sharing its session lock lane) is
                        # queued, not refused.
                        lock_wait_timeout=WEB_CHAT_LOCK_WAIT_SECONDS,
                        on_fragment=on_fragment,
                        **route_kwargs,
                    )
                except launcher.NotDispatched:
                    # Proven never dispatched. If the daemon moved the shared
                    # pin meanwhile, retry ONCE on the route it names now under
                    # a NEW launcher attempt id, recorded as this identity's
                    # retry so view()/replays of the client's id follow it.
                    moved = None if retry else self.current_route()
                    if moved is None or (dict(moved[0]), moved[2]) == (
                        dict(route_config),
                        route_kwargs,
                    ):
                        raise
                    route_config, route_key, route_kwargs = moved
                    attempt = str(uuid.uuid4())
                    self._record_retry(path, attempt, route_kwargs)
                    continue
                break
            view = self.view(identity)
            return self._dispatch_response(view)
        except launcher.NotDispatched:
            # ENG-003: chat_launcher proved this attempt never left this
            # process -- do not let the broad `except Exception` below fold it
            # into the ambiguous "unknown" bucket. When the refusal happened
            # after the attempt was reserved (session lock, local validation)
            # state=local_invalid is on disk and view() reads it back; a refusal
            # while waiting for the root lock happens before any reservation,
            # so there is no record and view() reports what it always did.
            return self._dispatch_response(self.view(identity))
        except Exception:
            return 202, self.view(identity)
        finally:
            with self.condition:
                self.inflight -= 1
                self.slots.release()
                self.active.discard(identity)
                self.condition.notify_all()


class Handler(BaseHTTPRequestHandler):
    @property
    def dev(self) -> DevServer:
        return cast(DevServer, self.server)

    def log_message(self, format: str, *args: object) -> None:
        pass  # No prompt, request target, credentials or arbitrary diagnostics.

    def send(
        self,
        status: int,
        value: object,
        mime: str = "application/json; charset=utf-8",
        extra: dict[str, str] | None = None,
    ) -> None:
        blob = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status)
        for name, content in (
            ("Content-Type", mime),
            ("Content-Length", str(len(blob))),
            ("Cache-Control", "no-store"),
            ("X-Content-Type-Options", "nosniff"),
            ("Content-Security-Policy", CSP),
            ("Connection", "close"),
        ):
            self.send_header(name, content)
        for name, content in (extra or {}).items():
            self.send_header(name, content)
        self.end_headers()
        self.wfile.write(blob)
        self.close_connection = True

    def send_stream_headers(self) -> None:
        """SSE headers for /api/chat/stream (no Content-Length, no buffering)."""
        self.send_response(200)
        for name, content in (
            ("Content-Type", "text/event-stream; charset=utf-8"),
            ("Cache-Control", "no-store"),
            ("X-Content-Type-Options", "nosniff"),
            ("Content-Security-Policy", CSP),
            ("X-Accel-Buffering", "no"),
            ("Connection", "close"),
        ):
            self.send_header(name, content)
        self.end_headers()
        self.close_connection = True
        try:
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def authorized(self, *, read_only: bool = False) -> bool:
        if self.headers.get_all("Host") != [self.dev.authority]:
            return False
        origins = self.headers.get_all("Origin")
        sites = self.headers.get_all("Sec-Fetch-Site")
        # GET fetches normally omit Origin. Missing browser metadata permits
        # local read-only clients; this is not authentication or a public API.
        return (origins == [self.dev.origin] or (read_only and origins is None)) and (
            sites is None or sites in (["same-origin"], ["none"])
        )

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(5)

    def selftest_allowed(self) -> bool:
        """True only for a direct loopback request carrying the private header.

        The peer address alone cannot decide this: the public proxy forwards to
        127.0.0.1. A forwarding header therefore means "arrived through a proxy"
        and is rejected even when the peer is loopback.
        """
        if self.client_address[0] not in {"127.0.0.1", "::1"}:
            return False
        for name in SELFTEST_FORWARDING_HEADERS:
            if self.headers.get_all(name):
                return False
        return self.headers.get_all(SELFTEST_HEADER) == ["1"]

    def do_POST(self) -> None:
        if self.path in {"/api/voice/asr", "/api/voice/tts"}:
            if not self.authorized():
                self.send(403, {"error": "local_origin_required"})
                return
            if self.path == "/api/voice/asr":
                self.voice_asr_post()
            else:
                self.voice_tts_post()
            return
        if self.path == "/api/voice/playback":
            if not self.authorized():
                self.send(403, {"error": "local_origin_required"})
                return
            self.voice_playback_post()
            return
        selftest = self.path == SELFTEST_PATH
        if selftest:
            if not self.selftest_allowed() or not self.authorized():
                self.send(403, {"error": "selftest_loopback_required"})
                return
        elif not self.authorized():
            self.send(403, {"error": "local_origin_required"})
            return
        if self.path == "/api/tasks" or re.fullmatch(
            r"/api/tasks/chain-[0-9a-f]{64}/resume", self.path
        ):
            self.task_post()
            return
        if re.fullmatch(r"/api/memories/[0-9a-f]{32}/(correct|delete)", self.path):
            self.memory_post()
            return
        if self.path not in {"/api/chat", "/api/timeline/chat", "/api/chat/stream", SELFTEST_PATH}:
            self.send(404, {"error": "not_found"})
            return
        if self.headers.get_all("Content-Type") != ["application/json"]:
            self.send(415, {"error": "json_required"})
            return
        lengths = self.headers.get_all("Content-Length")
        if (
            self.headers.get("Transfer-Encoding") is not None
            or not lengths
            or len(lengths) != 1
            or not re.fullmatch(r"[0-9]{1,6}", lengths[0])
        ):
            self.send(400, {"error": "invalid_length"})
            return
        length = int(lengths[0])
        if not 1 <= length <= 65536:
            self.send(413, {"error": "body_too_large"})
            return
        try:
            blob = self.rfile.read(length)
            if len(blob) != length:
                raise ValueError("Incomplete")

            def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
                result: dict[str, Any] = {}
                for name, value in pairs:
                    if name in result:
                        raise ValueError("Duplicate")
                    result[name] = value
                return result

            raw_payload: object = json.loads(blob.decode("utf-8"), object_pairs_hook=unique)
            if not isinstance(raw_payload, dict):
                raise ValueError("Object")
            payload = cast(dict[str, Any], raw_payload)
            if not {"prompt", "attempt_id"} <= set(payload) or set(payload) - {
                "prompt",
                "attempt_id",
                "session_id",
                "source_channel",
            }:
                raise ValueError("Fields")
            prompt, identity = payload["prompt"], payload["attempt_id"]
            if (
                not isinstance(prompt, str)
                or not prompt.strip()
                or len(prompt.encode("utf-8")) > CHAT_CONTEXT_BYTE_LIMIT
                or not valid_id(identity)
            ):
                raise ValueError("Input")
            if "session_id" in payload and (
                not isinstance(payload["session_id"], str)
                or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", payload["session_id"])
            ):
                raise ValueError("Session")
            if payload.get("source_channel", "web") not in {"web", "voice", "email", "imessage"}:
                raise ValueError("Channel")
        except (TimeoutError, ValueError, UnicodeError):
            self.send(400, {"error": "invalid_request"})
            return
        # Drain the admitted HTTP response too, not only the model operation.
        # chat_request releases its model slot before this handler sends bytes.
        with self.dev.condition:
            admitted = not self.dev.stopping
            if admitted:
                self.dev.responses_inflight += 1
        if not admitted:
            self.send(503, {"error": "busy"})
            return
        try:
            # Measure the systems JARVIS hosts here, in the unrestricted parent:
            # the bounded chat child cannot run systemctl or reach a loopback
            # port, so its own probe sees "no channel" while the service is up.
            # A probe failure must never block the turn.
            try:
                import hosted_systems

                if hosted_systems.wants_state(prompt):
                    hosted_systems.refresh(self.dev.root)
            except Exception:  # noqa: BLE001 - inventory is knowledge, not a gate
                pass
            if selftest:
                # Server-owned identity, exactly like the timeline: a call must
                # never be able to append into Sir's own session. Each call gets
                # a fresh one-turn session so an acceptance run never builds up
                # history the next run would see.
                if "session_id" in payload:
                    self.send(400, {"error": "selftest_identity_is_server_owned"})
                    return
                payload["session_id"] = SELFTEST_SESSION_PREFIX + uuid.uuid4().hex
                payload["source_channel"] = "web"
            elif self.path in ("/api/timeline/chat", "/api/chat/stream"):
                if "session_id" in payload:
                    self.send(400, {"error": "timeline_identity_is_server_owned"})
                    return
                payload["session_id"] = self.dev.timeline_id
            if self.path == "/api/chat/stream":
                self.send_stream_headers()
                seq = 0
                broken = False

                def _emit(delta: str) -> None:
                    nonlocal seq, broken
                    if broken or not delta:
                        return
                    seq += 1
                    frame = json.dumps({"type": "delta", "seq": seq, "delta": delta},
                                       ensure_ascii=False)
                    try:
                        self.wfile.write(("id: %d\ndata: %s\n\n" % (seq, frame)).encode("utf-8"))
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        broken = True

                try:
                    status, result = self.dev.chat_request(
                        payload, selftest=selftest, on_fragment=_emit)
                except Exception:
                    status, result = 202, {"state": "unknown"}
                if not broken:
                    done = {"type": "done", "seq": seq + 1, "status": status, **result}
                    try:
                        self.wfile.write(("id: %d\ndata: %s\n\n" % (
                            done["seq"], json.dumps(done, ensure_ascii=False))).encode("utf-8"))
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                return
            status, result = self.dev.chat_request(payload, selftest=selftest)
            self.send(status, result)
        except Exception:
            import traceback
            traceback.print_exc()
            self.send(202, {"state": "unknown"})
        finally:
            with self.dev.condition:
                self.dev.responses_inflight -= 1
                self.dev.condition.notify_all()

    def voice_playback_post(self) -> None:
        """Append a client observation only; never call chat or cancel work.

        started: turn_id, assistant_id, device_id
        ended: turn_id, playback_id, optional interrupted (bool)
        interrupted: turn_id, playback_id, interrupted_by, optional device_id
        All variants accept an optional timezone-aware timestamp.
        """
        if self.headers.get_all("Content-Type") != ["application/json"]:
            self.send(415, {"error": "json_required"})
            return
        lengths = self.headers.get_all("Content-Length")
        if (
            self.headers.get("Transfer-Encoding") is not None
            or not lengths
            or len(lengths) != 1
            or not re.fullmatch(r"[0-9]{1,5}", lengths[0])
        ):
            self.send(400, {"error": "invalid_length"})
            return
        length = int(lengths[0])
        if not 1 <= length <= 8192:
            self.send(413, {"error": "body_too_large"})
            return
        try:
            blob = self.rfile.read(length)
            if len(blob) != length:
                raise ValueError("Incomplete body")

            def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
                result: dict[str, Any] = {}
                for key, value in pairs:
                    if key in result:
                        raise ValueError("Duplicate field")
                    result[key] = value
                return result

            value = json.loads(blob, object_pairs_hook=unique)
            if not isinstance(value, dict):
                raise ValueError("Object required")
            payload = cast(dict[str, Any], value)
            state = payload.get("status")
            fields: dict[str, tuple[set[str], set[str]]] = {
                "started": ({"turn_id", "assistant_id", "device_id"}, set()),
                "ended": ({"turn_id", "playback_id"}, {"interrupted"}),
                "interrupted": (
                    {"turn_id", "playback_id", "interrupted_by"},
                    {"device_id", "interrupting_turn_id"},
                ),
            }
            if not isinstance(state, str) or state not in fields:
                raise ValueError("Unknown playback status")
            required, optional = fields[state]
            if not required <= payload.keys() or payload.keys() - (
                required | optional | {"status", "timestamp"}
            ):
                raise ValueError("Invalid playback fields")
            for name, item in payload.items():
                if name == "interrupted":
                    if type(item) is not bool:
                        raise ValueError("Boolean required")
                elif not isinstance(item, str) or not item.strip() or len(item) > 200:
                    raise ValueError("Invalid playback string")
        except (ValueError, UnicodeError, TimeoutError, RecursionError):
            self.send(400, {"error": "invalid_request"})
            return
        # Reuse existing response accounting to drain ledger appends on shutdown.
        with self.dev.condition:
            admitted = not self.dev.stopping
            if admitted:
                self.dev.responses_inflight += 1
        if not admitted:
            self.send(503, {"error": "busy"})
            return
        try:
            ledger = self.dev.get_voice_ledger()
            if ledger is None:
                self.send(503, {"error": "voice_ledger_unavailable"})
                return
            stamp = {"timestamp": payload["timestamp"]} if "timestamp" in payload else {}
            if state == "started":
                event = ledger.record_playback_start(
                    payload["turn_id"],
                    payload["assistant_id"],
                    device_id=payload["device_id"],
                    **stamp,
                )
                playback_id = event["id"]
            elif state == "ended":
                event = ledger.record_playback_end(
                    payload["turn_id"],
                    payload["playback_id"],
                    interrupted=payload.get("interrupted", False),
                    **stamp,
                )
                playback_id = payload["playback_id"]
            else:
                extra = {
                    name: payload[name]
                    for name in ("device_id", "interrupting_turn_id")
                    if name in payload
                }
                event = ledger.record_interrupt(
                    payload["turn_id"],
                    target_id=payload["playback_id"],
                    interrupted_by=payload["interrupted_by"],
                    **extra,
                    **stamp,
                )
                playback_id = payload["playback_id"]
            self.send(201, {"event": event, "playback_id": playback_id})
        except (ValueError, TypeError, KeyError):
            self.send(400, {"error": "invalid_playback_reference"})
        except Exception:
            # Do not echo SQL/provider diagnostics or retry an uncertain append.
            self.send(503, {"error": "voice_ledger_unavailable"})
        finally:
            with self.dev.condition:
                self.dev.responses_inflight -= 1
                self.dev.condition.notify_all()

    # -- web voice (same-origin ASR/TTS) -----------------------------------

    def voice_json_body(self, *, limit: int) -> dict[str, Any] | None:
        """Read one bounded strict-JSON object; sends the error itself."""
        if self.headers.get_all("Content-Type") != ["application/json"]:
            self.send(415, {"error": "json_required"})
            return None
        lengths = self.headers.get_all("Content-Length")
        if (
            self.headers.get("Transfer-Encoding") is not None
            or not lengths
            or len(lengths) != 1
            or not re.fullmatch(r"[0-9]{1,6}", lengths[0])
        ):
            self.send(400, {"error": "invalid_length"})
            return None
        length = int(lengths[0])
        if not 1 <= length <= limit:
            self.send(413, {"error": "body_too_large"})
            return None
        try:
            blob = self.rfile.read(length)
            if len(blob) != length:
                raise ValueError("Incomplete")

            def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
                result: dict[str, Any] = {}
                for name, value in pairs:
                    if name in result:
                        raise ValueError("Duplicate")
                    result[name] = value
                return result

            payload: object = json.loads(blob.decode("utf-8"), object_pairs_hook=unique)
            if not isinstance(payload, dict):
                raise ValueError("Object")
        except (TimeoutError, ValueError, UnicodeError):
            self.send(400, {"error": "invalid_request"})
            return None
        return cast(dict[str, Any], payload)

    def voice_tts_post(self) -> None:
        allowed, retry_after = self.dev.voice_tts_limiter.allow()
        if not allowed:
            self.send(
                429,
                {"error": "rate_limited", "retry_after": retry_after},
                extra={"Retry-After": str(retry_after)},
            )
            return
        voice_api = _voice_web_module
        if voice_api is None:
            self.send(503, {"error": "voice_web_unavailable"})
            return
        payload = self.voice_json_body(limit=VOICE_TTS_MAX_BODY)
        if payload is None:
            return
        text = payload.get("text")
        if set(payload) - {"text"} or not isinstance(text, str) or not text.strip():
            self.send(400, {"error": "invalid_request"})
            return
        if len(text) > min(VOICE_TTS_MAX_CHARS, voice_api.MAX_TTS_CHARS):
            self.send(400, {"error": "text_too_long"})
            return
        # Characters, not requests: a loop that keeps sending the longest allowed
        # text would spend the synthesis budget 60 times a minute without this.
        # Reserve only once the service is known to exist; a failed synth is
        # released below, so an outage cannot eat the next legitimate request's
        # budget.
        try:
            service = self.dev.get_voice_web()
        except Exception:
            service = None
        if service is None:
            self.send(503, {"error": "voice_web_unavailable"})
            return
        affordable, budget_retry, reservation = self.dev.voice_tts_budget.reserve(len(text))
        if not affordable:
            self.send(
                429,
                {"error": "rate_limited", "retry_after": budget_retry},
                extra={"Retry-After": str(budget_retry)},
            )
            return
        try:
            result = service.synthesize(text)
        except voice_api.VoiceWebError as exc:
            self.dev.voice_tts_budget.release(reservation)
            self.send(exc.status, {"error": exc.code})
            return
        except Exception:
            self.dev.voice_tts_budget.release(reservation)
            self.send(502, {"error": "tts_failed"})
            return
        self.send(
            200,
            result.audio,
            result.mime,
            extra={
                "X-Voice-Engine": ",".join(result.engines),
                "X-Voice-Lang": result.voice,
                "X-Voice-Cache": "hit" if result.cached else "miss",
            },
        )

    def voice_asr_post(self) -> None:
        allowed, retry_after = self.dev.voice_asr_limiter.allow()
        if not allowed:
            self.send(
                429,
                {"error": "rate_limited", "retry_after": retry_after},
                extra={"Retry-After": str(retry_after)},
            )
            return
        voice_api = _voice_web_module
        if voice_api is None:
            self.send(503, {"error": "voice_web_unavailable"})
            return
        types = self.headers.get_all("Content-Type")
        if not types or len(types) != 1:
            self.send(415, {"error": "unsupported_media_type"})
            return
        media_type = types[0].split(";", 1)[0].strip().lower()
        if media_type not in voice_api.ACCEPTED_AUDIO_TYPES:
            self.send(415, {"error": "unsupported_media_type"})
            return
        lengths = self.headers.get_all("Content-Length")
        if (
            self.headers.get("Transfer-Encoding") is not None
            or not lengths
            or len(lengths) != 1
            or not re.fullmatch(r"[0-9]{1,8}", lengths[0])
        ):
            self.send(400, {"error": "invalid_length"})
            return
        length = int(lengths[0])
        if not 1 <= length <= voice_api.MAX_ASR_BYTES:
            self.send(413, {"error": "audio_too_large"})
            return
        try:
            service = self.dev.get_voice_web()
        except Exception:
            service = None
        if service is None:
            self.send(503, {"error": "voice_web_unavailable"})
            return
        # A 5 MB recording legitimately takes longer than the default 5 s
        # socket timeout on a slow uplink (nginx buffers, but the upload to
        # the proxy still happens on this connection's clock).
        self.connection.settimeout(VOICE_ASR_BODY_TIMEOUT_SECONDS)
        try:
            blob = self.rfile.read(length)
            if len(blob) != length:
                raise ValueError("Incomplete")
        except (TimeoutError, ValueError):
            self.send(400, {"error": "invalid_request"})
            return
        try:
            result = service.transcribe(blob, media_type)
        except voice_api.VoiceWebError as exc:
            self.send(exc.status, {"error": exc.code})
            return
        except Exception:
            self.send(502, {"error": "asr_failed"})
            return
        self.send(200, result)

    def turn_trace_get(self) -> None:
        """F5: read-only turn-trace list/detail. Local diagnostic surface

        only -- loopback + Host/Origin checks already ran in do_GET, and
        turn_trace itself never raises, so any failure here degrades to 503
        rather than ever leaking a provider/credential diagnostic.
        """
        from urllib.parse import parse_qs, urlsplit

        target = urlsplit(self.path)
        limit = 80
        phase: str | None = None
        since: str | None = None
        attempt_id: str | None = None
        try:
            parsed_query = parse_qs(
                target.query, keep_blank_values=True, strict_parsing=bool(target.query)
            )
            if target.fragment:
                raise ValueError("Unexpected fragment")
            if target.path == "/api/turn-trace":
                if parsed_query.keys() - {"limit", "phase", "since"}:
                    raise ValueError("Unknown query")
                limit_values = parsed_query.get("limit", ["80"])
                if len(limit_values) != 1 or not re.fullmatch(r"[0-9]{1,3}", limit_values[0]):
                    raise ValueError("Invalid limit")
                limit = int(limit_values[0])
                if not 1 <= limit <= 500:
                    raise ValueError("Invalid limit")
                phase_values = parsed_query.get("phase")
                if phase_values is not None and (
                    len(phase_values) != 1 or phase_values[0] not in {"chat", "inner", "extraction"}
                ):
                    raise ValueError("Invalid phase")
                phase = phase_values[0] if phase_values else None
                since_values = parsed_query.get("since")
                if since_values is not None and (
                    len(since_values) != 1 or len(since_values[0]) > 40
                ):
                    raise ValueError("Invalid since")
                since = since_values[0] if since_values else None
                attempt_id = None
            else:
                if parsed_query:
                    raise ValueError("Unexpected query")
                attempt_id = target.path.removeprefix("/api/turn-trace/")
                if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", attempt_id):
                    raise ValueError("Invalid attempt id")
        except ValueError:
            self.send(400, {"error": "invalid_request"})
            return
        try:
            if attempt_id is None:
                items = turn_trace.list_summaries(
                    self.dev.root, limit=limit, phase=phase, since=since
                )
                self.send(200, {"traces": items, "limit": limit})
                return
            entries = turn_trace.get_detail(self.dev.root, attempt_id)
        except Exception:
            self.send(503, {"error": "turn_trace_unavailable"})
            return
        if not entries:
            self.send(404, {"error": "not_found"})
            return
        self.send(200, {"attempt_id": attempt_id, "entries": entries})

    def voice_get(self) -> None:
        from urllib.parse import parse_qs, urlsplit

        try:
            target = urlsplit(self.path)
            query = parse_qs(target.query, keep_blank_values=True, strict_parsing=True)
            if target.fragment or target.path != "/api/voice/timeline" and query:
                raise ValueError("Unexpected query")
            if query.keys() - {"limit"}:
                raise ValueError("Unknown query")
            values = query.get("limit", ["50"])
            if len(values) != 1 or not re.fullmatch(r"[0-9]{1,3}", values[0]):
                raise ValueError("Invalid limit")
            limit = int(values[0])
            if not 1 <= limit <= 200:
                raise ValueError("Invalid limit")
        except ValueError:
            self.send(400, {"error": "invalid_request"})
            return
        try:
            if target.path == "/api/voice/status":
                self.send(200, self.dev.voice_status())
                return
            ledger = self.dev.get_voice_ledger()
            if ledger is None:
                self.send(503, {"error": "voice_ledger_unavailable"})
                return
            if target.path == "/api/voice/stream":
                self.voice_stream(ledger)
            else:
                self.send(200, {"turns": ledger.recent_voice_turns(limit=limit), "limit": limit})
        except Exception:
            self.send(503, {"error": "voice_subsystem_unavailable"})

    def voice_stream(self, ledger: Any) -> None:
        """Poll committed final transcripts; no extra model, ASR or thread bus.

        Snapshot on connect, then ordered idempotent sequence IDs. ASR partials
        are not persisted by VoiceLedger and are not invented here. The gateway
        must commit its transcript callbacks to that same ledger at assembly.
        """
        ids = self.headers.get_all("Last-Event-ID")
        if ids is not None and (
            len(ids) != 1
            or re.fullmatch(r"[0-9]{1,19}", ids[0]) is None
            or int(ids[0]) > 9223372036854775807
        ):
            self.send(400, {"error": "invalid_event_id"})
            return
        with self.dev.condition:
            admitted = not self.dev.stopping and self.dev.voice_slots.acquire(blocking=False)
            if admitted:
                self.dev.responses_inflight += 1
        if not admitted:
            self.send(503, {"error": "voice_stream_busy"})
            return
        headers_sent = False
        try:
            previous = int(ids[0]) if ids else 0
            # Read before sending headers: backend failures remain JSON 503s.
            events = self.dev.voice_transcript_events(ledger, previous, snapshot=ids is None)
            headers_sent = True
            self.send_response(200)
            for name, content in (
                ("Content-Type", "text/event-stream; charset=utf-8"),
                ("Cache-Control", "no-store"),
                ("X-Accel-Buffering", "no"),
                ("X-Content-Type-Options", "nosniff"),
                ("Content-Security-Policy", CSP),
                ("Connection", "close"),
            ):
                self.send_header(name, content)
            self.end_headers()
            self.close_connection = True
            self.wfile.write(b"retry: 3000\n\n")
            self.wfile.flush()
            deadline = time.monotonic() + 30
            heartbeat = time.monotonic()
            while not self.dev.avatar_stop.is_set() and time.monotonic() < deadline:
                for event in events:
                    if event["seq"] <= previous:
                        continue
                    payload = json.dumps(
                        {
                            "turn_id": event["payload"]["turn_id"],
                            "role": "user" if event["category"] == "voice_user" else "assistant",
                            "text": event["payload"]["text"],
                            "final": True,
                            "timestamp": event["payload"]["timestamp"],
                        },
                        ensure_ascii=False,
                        allow_nan=False,
                    )
                    self.wfile.write(
                        f"id: {event['seq']}\nevent: transcript\ndata: {payload}\n\n".encode()
                    )
                    self.wfile.flush()
                    previous = event["seq"]
                if time.monotonic() - heartbeat >= 5:
                    self.wfile.write(b": heartbeat\n\n")
                    self.wfile.flush()
                    heartbeat = time.monotonic()
                if self.dev.avatar_stop.wait(0.1):
                    break
                events = self.dev.voice_transcript_events(ledger, previous)
        except Exception:
            # After headers, close the stream rather than writing a second HTTP
            # response. Client reconnect is bounded, never a model resend.
            if not headers_sent:
                self.send(503, {"error": "voice_subsystem_unavailable"})
            return
        finally:
            with self.dev.condition:
                self.dev.responses_inflight -= 1
                self.dev.voice_slots.release()
                self.dev.condition.notify_all()

    def memory_post(self) -> None:
        if self.headers.get_all("Content-Type") != ["application/json"]:
            self.send(415, {"error": "json_required"})
            return
        lengths = self.headers.get_all("Content-Length")
        if (
            self.headers.get("Transfer-Encoding") is not None
            or not lengths
            or len(lengths) != 1
            or not re.fullmatch(r"[0-9]{1,5}", lengths[0])
        ):
            self.send(400, {"error": "invalid_length"})
            return
        length = int(lengths[0])
        if not 1 <= length <= 8192:
            self.send(413, {"error": "body_too_large"})
            return
        lock_fd: int | None = None
        try:
            raw: object = json.loads(self.rfile.read(length))
            if not isinstance(raw, dict):
                raise ValueError("Object required")
            payload = cast(dict[str, Any], raw)
            identity, action = self.path.split("/")[3:5]
            if set(payload) != ({"content"} if action == "correct" else set()):
                raise ValueError("Invalid memory edit")
            # Refuse edits while any model process holds old context; once the
            # lock is ours there are no stale in-flight replies or extraction.
            lock_fd = os.open(
                launcher.safe_path(self.dev.root / "launcher-session.lock"),
                os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                0o600,
            )
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                self.send(
                    409,
                    {"error": "conversation_busy", "detail": "请等待当前对话完成后再修改记忆。"},
                )
                return
            if action == "correct":
                if not isinstance(payload["content"], str):
                    raise ValueError("Invalid content")
                row = self.dev.memories.correct(identity, payload["content"])
                self.send(200, {"memory": row})
            else:
                self.dev.memories.delete(identity)
                self.send(200, {"deleted": identity})
        except KeyError:
            self.send(404, {"error": "memory_not_found"})
        except (ValueError, TypeError, OSError, TimeoutError, memory.sqlite3.Error):
            self.send(400, {"error": "memory_edit_rejected"})
        finally:
            if lock_fd is not None:
                os.close(lock_fd)

    def task_post(self) -> None:
        if self.headers.get_all("Content-Type") != ["application/json"]:
            self.send(415, {"error": "json_required"})
            return
        lengths = self.headers.get_all("Content-Length")
        if (
            self.headers.get("Transfer-Encoding") is not None
            or not lengths
            or len(lengths) != 1
            or not re.fullmatch(r"[0-9]{1,7}", lengths[0])
        ):
            self.send(400, {"error": "invalid_length"})
            return
        length = int(lengths[0])
        if not 1 <= length <= 1500000:
            self.send(413, {"error": "body_too_large"})
            return
        try:
            blob = self.rfile.read(length)
            if len(blob) != length:
                raise ValueError("incomplete body")

            def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
                result: dict[str, Any] = {}
                for name, value in pairs:
                    if name in result:
                        raise ValueError("duplicate field")
                    result[name] = value
                return result

            value = json.loads(blob, object_pairs_hook=unique)
            if not isinstance(value, dict):
                raise ValueError("object required")
            if self.path == "/api/tasks":
                self.send(201, self.dev.tasks.upload(cast(dict[str, Any], value)))
            else:
                if value:
                    raise ValueError("empty resume required")
                self.send(202, self.dev.tasks.resume(self.path.split("/")[3]))
        except FileNotFoundError:
            self.send(404, {"error": "task_not_found"})
        except (TimeoutError, OSError, ValueError, UnicodeError, TypeError, KeyError):
            self.send(
                400,
                {
                    "error": "task_rejected",
                    "detail": (
                        "请检查文件格式、大小、任务类型；PDF须有文字层和提取依赖。"
                        "未知模型结果只能查询恢复，不会自动重发。"
                    ),
                },
            )

    def task_get(self) -> None:
        try:
            from urllib.parse import parse_qs, unquote
            path = unquote(self.path.split("?", 1)[0])
            if path == "/api/tasks/background":
                raw_query = self.path.split("?", 1)[1] if "?" in self.path else ""
                query = parse_qs(raw_query, keep_blank_values=True)
                if set(query) - {"status", "limit", "include_internal"}:
                    self.send(400, {"error": "invalid_query"})
                    return
                status_values = query.get("status", ["all"])
                limit_values = query.get("limit", ["20"])
                if len(status_values) != 1 or len(limit_values) != 1:
                    self.send(400, {"error": "invalid_query"})
                    return
                status = status_values[0]
                raw_limit = limit_values[0]
                if status not in {"active", "done", "all"} or len(raw_limit) > 2 or not re.fullmatch(
                    r"[0-9]+", raw_limit
                ):
                    self.send(400, {"error": "invalid_query"})
                    return
                limit = int(raw_limit)
                if not 1 <= limit <= 50:
                    self.send(400, {"error": "invalid_query"})
                    return
                include_internal = query.get("include_internal", ["0"])[0] not in {"", "0", "false", "off"}
                where, ordering = background_task_where(status, include_internal)
                ledger = task_workers.open_ledger(self.dev.root, readonly=True)
                with ledger.connection() as db:
                    rows = db.execute(
                        # error 也读出来：waiting_sir 的状态标签要按原因说，输出字段不变。
                        # origin_channel/origin_ref/delivery_json 供 audience 过滤（内部单默认不进 Sir 面板）。
                        "SELECT task_id,title,state,revision,created_at,updated_at,error,origin_channel,origin_ref,delivery_json FROM tasks WHERE "
                        + where + " ORDER BY " + ordering + " LIMIT ?",
                        (limit,),
                    ).fetchall()
                    from task_presentation import review_phase
                    from channel_policy import visible_to_sir
                    if not include_internal:
                        # 低-5：SQL 已按 audience 预过滤，这里再兜一层（双保险）。
                        rows = [r for r in rows if visible_to_sir(r)]
                    phases = {row["task_id"]: review_phase(db, row) for row in rows}
                self.send(200, {"tasks": [
                    {
                        **phases[row["task_id"]],
                        "task_id": row["task_id"],
                        "title": str(row["title"] or "")[:80],
                        "state": row["state"],
                        "created_at": row["created_at"],
                        "updated_at": row["updated_at"],
                    }
                    for row in rows
                ]})
                return
            if path.startswith("/api/tasks/t-"):
                match = re.fullmatch(r"/api/tasks/(t-[0-9a-f]{12})(?:/files/(.+))?", path)
                if match is None:
                    raise FileNotFoundError(path)
                ledger = task_workers.open_ledger(self.dev.root, readonly=True)
                if match[2]:
                    blob, mime = task_workers.read_file(ledger, self.dev.root, match[1], match[2])
                    self.send(200, blob, mime)
                else:
                    from task_presentation import review_phase
                    view = task_workers.public_task(ledger, match[1])
                    with ledger.connection() as db:
                        task = db.execute("SELECT * FROM tasks WHERE task_id=?", (match[1],)).fetchone()
                        view.update(review_phase(db, task))
                    self.send(200, view)
                return
            if self.path == "/api/tasks":
                self.send(200, self.dev.tasks.list())
                return
            match = re.fullmatch(r"/api/tasks/(chain-[0-9a-f]{64})(/download)?", self.path)
            if match is None:
                self.send(404, {"error": "not_found"})
                return
            if match[2]:
                self.send(200, self.dev.tasks.download(match[1]), "text/markdown; charset=utf-8")
            else:
                self.send(200, self.dev.tasks.query(match[1]))
        except FileNotFoundError:
            self.send(404, {"error": "task_not_found"})
        except (OSError, ValueError, KeyError, TypeError):
            self.send(409, {"error": "task_not_ready_or_changed"})

    def do_OPTIONS(self) -> None:
        self.send(403, {"error": "cors_disabled"})

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        self.send(code, {"error": "invalid_http_request"})

    def avatar_get(self) -> None:
        # Slot acquisition and stop admission are atomic with lifecycle shutdown.
        with self.dev.condition:
            admitted = not self.dev.stopping and self.dev.avatar_slots.acquire(blocking=False)
            if admitted:
                self.dev.avatar_connections += 1
        if not admitted:
            self.send(503, {"error": "avatar_stream_busy"})
            return
        try:
            self.send_response(200)
            for name, value in (
                ("Content-Type", "text/event-stream; charset=utf-8"),
                ("Cache-Control", "no-store"),
                ("X-Accel-Buffering", "no"),
                ("X-Content-Type-Options", "nosniff"),
                ("Content-Security-Policy", CSP),
                ("Connection", "close"),
            ):
                self.send_header(name, value)
            self.end_headers()
            self.close_connection = True
            self.wfile.write(b"retry: 3000\n\n")
            self.wfile.flush()
            deadline = time.monotonic() + avatar_stream.STREAM_SECONDS
            while not self.dev.avatar_stop.is_set() and time.monotonic() < deadline:
                with self.dev.condition:
                    thinking = bool(self.dev.inflight)
                frame = self.dev.avatar_source.frame(thinking=thinking)
                payload = json.dumps(frame, allow_nan=False, separators=(",", ":"))
                self.wfile.write(
                    f"id: {frame['sequence']}\nevent: avatar\ndata: {payload}\n\n".encode()
                )
                self.wfile.flush()
                # Delay measured after write: slow readers cannot cause bursts.
                self.dev.avatar_stop.wait(avatar_stream.PUSH_INTERVAL)
        except (OSError, TimeoutError):
            pass
        finally:
            with self.dev.condition:
                self.dev.avatar_connections -= 1
                self.dev.avatar_slots.release()
                self.dev.condition.notify_all()

    def timeline_events(self) -> None:
        # Stream the authoritative transcript, not outreach's parallel delivery
        # ledger. Reconnect starts with a snapshot so a lost event cannot lose text.
        # SURF-001: admission is atomic with shutdown and counted in stop().
        with self.dev.condition:
            admitted = not self.dev.stopping and self.dev.timeline_slots.acquire(blocking=False)
            if admitted:
                self.dev.timeline_connections += 1
        if not admitted:
            self.send(503, {"error": "timeline_stream_busy"})
            return
        cursor = TimelineCursor(self.dev.root / "engine-home/state.db")
        try:
            self.send_response(200)
            for name, value in (
                ("Content-Type", "text/event-stream; charset=utf-8"),
                ("Cache-Control", "no-cache"),
                ("X-Accel-Buffering", "no"),
                ("X-Content-Type-Options", "nosniff"),
                ("Content-Security-Policy", CSP),
                ("Connection", "close"),
            ):
                self.send_header(name, value)
            self.end_headers()
            self.close_connection = True
            self.wfile.write(b"retry: 3000\n\n")
            self.wfile.flush()
            previous: str | None = None
            seen: object = TimelineCursor.UNREAD
            last_presence = last_sync = float("-inf")
            while not self.dev.stopping and not self.dev.timeline_stop.is_set():
                now = time.monotonic()
                if now - last_presence >= TIMELINE_HEARTBEAT_SECONDS:
                    self.dev.note_presence()
                    last_presence = now
                    self.wfile.write(b": heartbeat\n\n")
                    self.wfile.flush()
                # Probe before reading: a row committed in between is either in
                # this read or advances the cursor again, so none is missed.
                position = cursor.position()
                if position != seen or now - last_sync >= TIMELINE_RESYNC_SECONDS:
                    seen, last_sync = position, now
                    rows = timeline_with_voice(launcher.read_timeline(self.dev.root))
                    payload = json.dumps(
                        {"timeline_id": self.dev.timeline_id, "entries": rows}, ensure_ascii=False
                    )
                    digest = hashlib.sha256(payload.encode()).hexdigest()
                    if digest != previous:
                        self.wfile.write(
                            f"id: {digest}\nevent: timeline\ndata: {payload}\n\n".encode()
                        )
                        self.wfile.flush()
                        previous = digest
                self.dev.timeline_stop.wait(TIMELINE_POLL_SECONDS)
        except (OSError, TimeoutError):
            pass
        finally:
            cursor.close()
            with self.dev.condition:
                self.dev.timeline_connections -= 1
                self.dev.timeline_slots.release()
                self.dev.condition.notify_all()

    def voice_config_get(self) -> None:
        """把网关地址与令牌交给同源页面。

        这不是新增权限：这个页面本来就能发任意 prompt 驱动 brain。单独给一个端点的理由是
        浏览器的 WebSocket 握手带不了 Authorization 头，只能走 ?token=（见
        voice_gateway.browser_origins 与 F72 的 Origin 白名单）。
        """
        self.send(200, voice_gateway_config())

    def do_GET(self) -> None:
        if self.path.split("?", 1)[0] == "/api/voice/config":
            if not self.authorized(read_only=True):
                self.send(403, {"error": "local_origin_required"})
                return
            self.voice_config_get()
            return
        if self.path.split("?", 1)[0] in {
            "/api/voice/timeline",
            "/api/voice/status",
            "/api/voice/stream",
        }:
            if not self.authorized(read_only=True):
                self.send(403, {"error": "local_origin_required"})
                return
            self.voice_get()
            return
        if not self.authorized(read_only=True):
            self.send(403, {"error": "local_origin_required"})
            return
        if self.path == "/api/avatar/stream":
            self.avatar_get()
            return
        if self.path == "/api/tasks" or self.path.startswith("/api/tasks/"):
            self.task_get()
            return
        if self.path == "/api/timeline/events":
            self.timeline_events()
            return
        if self.path == "/api/timeline":
            rows = timeline_with_voice(launcher.read_timeline(self.dev.root))
            self.send(200, {"timeline_id": self.dev.timeline_id, "entries": rows})
            return
        if self.path == "/api/memories":
            self.send(200, {"memories": self.dev.memories.list()})
            return
        if self.path.split("?", 1)[0] == "/api/global-view":
            from urllib.parse import parse_qs, urlparse

            from global_view import build_view

            qs = parse_qs(urlparse(self.path).query)
            try:
                page = int((qs.get("page") or ["0"])[0])
            except (TypeError, ValueError):
                page = 0
            self.send(200, build_view(self.dev.root, page=page))
            return
        if self.path.split("?", 1)[0] == "/api/turn-trace" or self.path.split("?", 1)[0].startswith(
            "/api/turn-trace/"
        ):
            self.turn_trace_get()
            return
        if self.path.startswith("/api/"):
            if self.path == "/api/health":
                self.send(
                    200, {"status": "ok", "scope": "loopback development", "model_verified": False}
                )
            elif self.path.startswith("/api/attempts/") and valid_id(
                self.path.removeprefix("/api/attempts/")
            ):
                self.send(200, self.dev.view(self.path.removeprefix("/api/attempts/")))
            else:
                self.send(404, {"error": "not_found"})
        elif self.path in STATIC and self.headers.get_all("Host") == [self.dev.authority]:
            name, mime = STATIC[self.path]
            target = Path(__file__).parents[1] / "apps/web" / name
            self.send(200, target.read_bytes(), mime)
        else:
            self.send(404, {"error": "not_found"})


def valid_id(value: object) -> bool:
    return (
        isinstance(value, str)
        and re.fullmatch(
            r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", value
        )
        is not None
    )


def create_server(
    *,
    config_file: Path,
    key_file: Path | None = None,
    key_fd: int | None = None,
    data_dir: Path | None = None,
    host: str = "127.0.0.1",
    port: int = DEFAULT_WEB_PORT,
    test_local_port: int | None = None,
    acceptance_mode: bool = False,
) -> DevServer:
    if acceptance_mode:
        if data_dir is None:
            raise ValueError("Acceptance requires an explicit temporary data directory")
        # Canonical root is passed unchanged through normal launcher/child checks.
        data_dir = launcher.chat.home.validate_root(data_dir, validation_mode="acceptance")
    if host != "127.0.0.1" or isinstance(port, bool) or not 0 <= port <= 65535:
        raise ValueError("Only explicit 127.0.0.1 binding is supported")
    config = launcher.read_config(config_file, test_local_port)
    key = launcher.read_key(key_file=key_file, key_fd=key_fd)
    if test_local_port is not None and not key.startswith("FAKE-"):
        raise ValueError("Explicit test mode requires FAKE credentials")
    return DevServer(
        port, config, key, launcher.prepare_root(data_dir), test_local_port, config_file=config_file
    )


def self_evaluate() -> dict[str, Any]:
    """Inspect live declarations and pure guards; never construct DevServer."""
    from datetime import datetime
    from email.message import Message
    from types import SimpleNamespace

    authority = "127.0.0.1:8123"
    origin = "http://" + authority

    def authorized(host: str, request_origin: str) -> bool:
        headers = Message()
        headers["Host"] = host
        headers["Origin"] = request_origin
        headers["Sec-Fetch-Site"] = "same-origin"
        request = SimpleNamespace(
            headers=headers, dev=SimpleNamespace(authority=authority, origin=origin)
        )
        return Handler.authorized(request)  # type: ignore[arg-type]

    return {
        "module": "web_server",
        "domain": "loopback HTTP chat timeline memory task and avatar development adapter",
        "current_version": "1",
        "version_scope": "offline evaluation contract, not a deployed release",
        "known_limitations": [
            "Loopback development adapter has no production authentication claim.",
            "Pure guard checks do not verify HTTP/SSE delivery or running server state.",
            "No config, credentials, model availability or production stores are inspected.",
        ],
        "improvement_directions": [
            "Keep isolated HTTP/SSE acceptance distinct from guard checks and runtime deployment."
        ],
        "last_evaluated_at": datetime.now(UTC).isoformat(),
        "runtime_verified": False,
        "scope": "in-memory request guard probes and route declarations only",
        "static_routes": sorted(STATIC),
        "chat_context_byte_limit": CHAT_CONTEXT_BYTE_LIMIT,
        "content_security_policy": CSP,
        "offline_probe": {
            "valid_uuid_accepted": valid_id("65a70552-1e70-4c43-82a0-520ab8cf10d2"),
            "invalid_uuid_rejected": not valid_id("not-an-attempt-id"),
            "same_origin_accepted": authorized(authority, origin),
            "cross_origin_rejected": not authorized(authority, "http://other.invalid"),
            "wrong_host_rejected": not authorized("other.invalid", origin),
        },
    }


def main() -> int:
    import mode_flags

    _errors = mode_flags.validate_all()
    if _errors:
        for _e in _errors:
            print(_e, file=sys.stderr)
        return 2

    parser = launcher.Parser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--key-file", type=Path)
    source.add_argument("--key-fd", type=int)
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_WEB_PORT,
        help=f"Loopback Web port (default {DEFAULT_WEB_PORT}; explicit 0 is ephemeral)",
    )
    parser.add_argument("--test-local-port", type=int)
    parser.add_argument("--acceptance-mode", action="store_true")
    server: DevServer | None = None
    thread: threading.Thread | None = None
    clean = True

    def terminate(signum: int, frame: object) -> None:
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, terminate)
    try:
        args = parser.parse_args()
        server = create_server(
            config_file=args.config,
            key_file=args.key_file,
            key_fd=args.key_fd,
            data_dir=args.data_dir,
            host=args.host,
            port=args.port,
            test_local_port=args.test_local_port,
            acceptance_mode=args.acceptance_mode,
        )
        print(json.dumps({"url": server.origin, "scope": "loopback development only"}), flush=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        while thread.is_alive():
            thread.join(0.5)
    except KeyboardInterrupt:
        pass
    except Exception as exc:  # noqa: BLE001
        # 启动失败必须说出为什么：这里原来只打一个 startup_failed，
        # 排查时等于没有信息（今天为它绕了一个小时）。
        import traceback

        print(json.dumps({"error": "startup_failed",
                          "type": type(exc).__name__,
                          "detail": str(exc)[:300],
                          "where": (traceback.extract_tb(exc.__traceback__)[-1].filename.split("/")[-1]
                                    + ":" + str(traceback.extract_tb(exc.__traceback__)[-1].lineno))
                          if exc.__traceback__ else ""},
                         ensure_ascii=False), flush=True)
        traceback.print_exc()
        return 1
    finally:
        signal.signal(signal.SIGTERM, previous)
        if server is not None and thread is not None:
            clean = server.stop(timeout=70)
            thread.join(2)
            if not clean:
                print('{"state":"unknown","retry_allowed":false}', flush=True)
    return 0 if clean else 2


if __name__ == "__main__":
    raise SystemExit(main())
