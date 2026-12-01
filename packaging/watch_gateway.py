"""Device-token gateway for the JARVIS Watch client.

Scope, stated precisely: this process authenticates a paired watch/phone with a
bearer token, then forwards a small allow-list of calls to the local jarvis-web
upstream. It owns no business data - no tasks, no conversation store - and it
never imports JARVIS product modules. It is deliberately thin so that a review
can read the whole thing in one sitting.

The documented exception (S3, 2026-11-25; narrowed by S6): the engine still has
no write path for notification preferences or push tokens, so the gateway keeps
two small *gateway-local* JSON documents under the data root
(watch-notification-prefs.json, watch-push-tokens.json). They are written
atomically (tmp+replace) under a file lock, and they are NOT the engine's
memory store.

S7 (2026-11-25 晚) retired memory from the client surface completely, routes
included - "纠错/删除不要保留；并且 App 记忆页也不要，这些都是 jarvis 后端的事儿".
Memories are something JARVIS summarises from conversations; the client neither
reads nor writes them, so the gateway carries **no** /v1/memories route at all:
GET / POST / PATCH / DELETE on anything under /v1/memories answers
`404 not_found` and never touches the upstream. Gone with S3/S4/S6 are the facts
proxy, the correct/delete calls, the create-refused 405, the `mem-<16hex>` local
namespace, Gateway.map_memories() and the `memories_v1` capability key.

A watch-memories.json left over from S3/S4 is never imported into the engine's
facts table (that would let the app invent JARVIS's memory); `watch_gateway.py
retire-memories-store` renames it to watch-memories.json.retired-<stamp> and
prints what was inside, so the owner can decide what to do with it. That one CLI
command is the only memory-shaped thing left here, and it never calls the
upstream.

Why a separate service instead of exposing jarvis-web directly:
  * `web_server.authorized()` checks Host/Origin, its own source comment says
    that is not public authentication;
  * 8443 currently exposes only /healthz and /ingest/ and 301s everything else;
  * the watch needs a device-scoped bearer token, not a browser session.

Environment:
  JARVIS_WATCH_DEVICES_FILE  token ledger, default /var/lib/jarvis-watch/watch-devices.json
                             (mode 0600). Missing/corrupt/loose permissions =
                             every request is refused (fail closed).
  JARVIS_WATCH_STATE_DIR     pairing state, default /var/lib/jarvis-watch
                             (mode 0700).
  JARVIS_WATCH_CAPABILITIES_FILE  capability flags, default
                             <JARVIS_WATCH_STATE_DIR>/capabilities.json.
                             Missing file = everything off except shortcuts_v1
                             (which stays on until explicitly retired).
  JARVIS_WATCH_UPSTREAM      host:port of jarvis-web, default 127.0.0.1:8767.
                             Loopback only.
  JARVIS_WATCH_BIND          listen host:port, default 127.0.0.1:8768. Loopback
                             only by default. Set an explicit LAN/Tailscale address
                             when nginx is not the caller; wildcard binds are rejected.

CLI:
  python3 packaging/watch_gateway.py serve
  python3 packaging/watch_gateway.py list
  python3 packaging/watch_gateway.py revoke <device_id>
  python3 packaging/watch_gateway.py retire-memories-store   (one-time cleanup)

The logs deliberately contain only time, device id, path, status and elapsed
milliseconds. Tokens, pairing codes, audio bytes and conversation text are never
logged.

Public route table for the 2026-11-25 additions (methods, body limits, switches,
error codes): docs/contracts/GATEWAY_ROUTES_20261125.md; capability semantics:
docs/contracts/CLIENT_REPLY_20261111.md §1.
"""
from __future__ import annotations

try:
    from site_paths import site_path as _site_path
except ImportError:
    from packaging.site_paths import site_path as _site_path

import contextlib
import fcntl
import hashlib
import hmac
import http.client
import ipaddress
import errno
import json
import os
import posixpath
import re
import secrets
import socket
import socketserver
import stat
import struct
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass, field

try:
    from mobile_approval_bridge import BridgeError, MobileApprovalBridge
except ImportError:
    from packaging.mobile_approval_bridge import BridgeError, MobileApprovalBridge
try:
    from watch_minutes import MinutesError, WatchMinutes
except ImportError:
    from packaging.watch_minutes import MinutesError, WatchMinutes
try:
    import shortcut_studio
    from watch_capabilities import Capabilities
    from watch_chat_origin import DEVICE_ID_RE, ChatOrigin
except ImportError:
    from packaging import shortcut_studio
    from packaging.watch_capabilities import Capabilities
    from packaging.watch_chat_origin import DEVICE_ID_RE, ChatOrigin
try:
    import health_upload
except ImportError:
    from packaging import health_upload
try:
    import recording_upload
except ImportError:
    from packaging import recording_upload
try:
    import chelaile_bus
except ImportError:
    from packaging import chelaile_bus
try:
    import spend_ledger
    import spend_notify
except ImportError:
    from packaging import spend_ledger
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, NoReturn

# ---------------------------------------------------------------- constants

UPSTREAM_DEFAULT = "127.0.0.1:8767"
DEVICES_FILE_DEFAULT = _site_path("/var/lib/jarvis-watch/watch-devices.json")
STATE_DIR_DEFAULT = _site_path("/var/lib/jarvis-watch")
BIND_DEFAULT = "127.0.0.1:8768"
INTERNAL_SOCK_DEFAULT = _site_path("/run/jarvis-watch/gateway.sock")

# Account-scoped voice gateway (duplex-v1.1): the public Funnel endpoint
# (https://tailscale.com/kb/1223/funnel). Only public wss:// URLs are ever
# handed to a remote client - the LAN addresses are never in the reply.
# 手机会在各种网络下连（含境外漫游/VPN），8443 这种非标端口容易被挡，
# 所以主入口走 443 的 /voice（与 /watch 同一个证书）；8443 只是内部 ingest/health，不再下发。
DEFAULT_VOICE_GATEWAY_URL = "wss://sobermacbook-air.tail38c527.ts.net/voice"
# :8443 is the internal ingest/health listener; it does not serve /voice and
# 301s WebSocket upgrades. Do not advertise it as a fallback. Operators can
# still provide a verified public wss:// /voice fallback via env.
DEFAULT_VOICE_GATEWAY_FALLBACK = ""


def _abbreviated_numeric_host(host: str) -> bool:
    """True for inet_aton-style IP shorthands: ``127.1``, ``0x7f.0.0.1``, ``2130706433``.

    Every label is decimal or 0x-hex and there are at most four of them - a
    dotted name that is all numbers is an IP literal in disguise, not a DNS
    name, and gets socket-level loopback/RFC1918 treatment when connected to.
    """
    labels = host.split(".")
    if not 1 <= len(labels) <= 4:
        return False
    for label in labels:
        if not label:
            return False
        try:
            if label.lower().startswith("0x"):
                int(label, 16)
            else:
                int(label, 10)
        except ValueError:
            return False
    return True


# Local-only DNS names: never handed to a remote client as a voice route.
_LOCAL_HOST_NAMES = {"localhost", "localhost.localdomain"}
_LOCAL_HOST_SUFFIXES = (".localhost", ".localdomain", ".local", ".lan", ".internal")


def _public_voice_url(raw: str) -> str | None:
    """Validate one voice-gateway URL: public wss://, nothing else.

    Rules: scheme must be wss (no plaintext ws to a remote client), a host
    must be present, and no userinfo, query or fragment may ride along -
    those are credential slots, not routing data. Literal intranet targets
    are refused: RFC1918, loopback, link-local, CGNAT 100.64.0.0/10 and IPv6
    ULA/link-local/::1. A DNS name that merely contains a dot is NOT
    automatically public either: local-only names (localhost, *.localhost,
    *.local, *.lan, *.internal, localhost.localdomain) and abbreviated
    numeric IP literals (``127.1``, ``0x7f.0.0.1``, ``2130706433``) are
    refused exactly like a literal intranet address. A real public DNS name
    (the tailnet's public Funnel hostname) is the only name literal that is
    public by construction here.
    """
    if not raw:
        return None
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return None
    if parts.scheme != "wss" or not parts.hostname:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    if parts.query or parts.fragment:
        return None
    if parts.port is not None and not (1 <= parts.port <= 65535):
        return None
    host = parts.hostname
    if host in _LOCAL_HOST_NAMES or host.endswith(_LOCAL_HOST_SUFFIXES):
        return None  # mDNS/LLMNR-style local name, never a public route
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        if _abbreviated_numeric_host(host):
            return None  # 127.1 / 0x7f.0.0.1 / 2130706433: an IP literal in disguise
        return raw  # DNS name: public by construction here
    if addr.version == 4 and addr in ipaddress.ip_network("100.64.0.0/10"):
        return None  # CGNAT/tailnet overlay, not a public internet address
    if addr.is_private or addr.is_loopback or addr.is_link_local:
        return None
    if addr.is_multicast or addr.is_reserved or addr.is_unspecified:
        return None
    if addr.version == 6 and (
        addr in ipaddress.ip_network("fc00::/7")
        or addr in ipaddress.ip_network("fe80::/10")
        or addr == ipaddress.ip_address("::1")
    ):
        return None
    return raw


PAIR_CODE_TTL_SECONDS = 300
PAIR_MAX_ATTEMPTS = 5        # used as the "burned" marker in the state file
PAIR_SOURCE_MAX_ATTEMPTS = 5  # per-source wrong guesses before 429
PAIR_GLOBAL_MAX_ATTEMPTS = 30  # cumulative wrong guesses before the code burns
PAIR_SOURCE_MAX_KEYS = 4096   # rwg5 medium #2: cap on distinct source entries
PAIR_CODE_LENGTH = 6

# Request ceilings (bytes). Kept next to the routes that use them so a reviewer
# can check "body limit" and "route" in one place.
LIMIT_PAIR = 1 * 1024
LIMIT_LOGIN = 4 * 1024
LIMIT_CHAT = 64 * 1024
LIMIT_TTS = 16 * 1024
LIMIT_ASR = 5 * 1024 * 1024
LIMIT_TRACK = 256 * 1024  # 一批最多 500 个点，256KB 足够
LIMIT_TIMELINE = 0  # GET, no body
LIMIT_SHORTCUT = 16 * 1024  # prompt <=2000 chars + optional name
LIMIT_SPEND_DECISION = 4 * 1024  # signature + reason <= 500 codepoints
LIMIT_SPEND_ENROLL = 16 * 1024  # attestation CBOR (cert chain) as base64url
LIMIT_SPEND_DISCARD = 1 * 1024  # POSTs without a meaningful body
# S3 (2026-11-25)：补齐客户端活栈缺失入口时新增的上限，命名与上面同一套。
LIMIT_TASK_CREATE = 256 * 1024      # POST /v1/tasks 原样转发（上游自己另限 1.5 MB）
LIMIT_TASK_ACTION = 4 * 1024        # {"action":"cancel"|"retry"}
LIMIT_NOTIFY_PREFS = 8 * 1024       # 通知偏好整份文档
LIMIT_NOTIFY_REGISTER = 8 * 1024    # 推送 token(<=512 字节) + platform
LIMIT_PLAYBACK_RECEIPT = 8 * 1024   # 上游 /api/voice/playback 自己就限 8192 字节
LIMIT_HEALTH_BACKFILL = 4 * 1024    # {"before":ISO,"reason":"..."}，任务书钉死 4 KiB

TIMELINE_DEFAULT_LIMIT = 20
TIMELINE_MAX_LIMIT = 50
TIMELINE_CONTENT_CHARS = 4000

# 通知偏好：GET 未设置时回的默认值（任务书 S3 §3 明文规定）。
NOTIFICATION_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "quiet_hours": {"start": "22:00", "end": "08:00"},
    "channels": {"bark": True, "inapp": True},
}
NOTIFICATION_MAX_TOKENS = 10  # 推送 token 最多留 10 条
HHMM_RE = re.compile(r"([01][0-9]|2[0-3]):[0-5][0-9]")

# Answer to Hermes (07): health may reveal this only to an authenticated device.
GATEWAY_VERSION = "0.1.4"   # S7: 记忆整组路由退役（/v1/memories 一律 404，memories_v1 键删除）


def _health_store_target(state: Path) -> Path:
    """Where the health-upload store lives.

    ``data-watch/health_store.json`` (``{"database": "<abs path>"}``) lets
    operations point uploads at the shared senses database without restarting
    the whole supervisor, whose environment is fixed at spawn time. A missing or
    unreadable file keeps the historical private location.
    """
    try:
        config = json.loads((state / "health_store.json").read_text(encoding="utf-8"))
        database = config.get("database") if isinstance(config, dict) else None
        if isinstance(database, str) and database.strip():
            return Path(database)
    except (OSError, ValueError):
        pass
    return state / "health" / "health_upload.sqlite3"


def gateway_version() -> str:
    """GATEWAY_VERSION, plus the release tag when JARVIS_WATCH_RELEASE is set."""
    release = os.environ.get("JARVIS_WATCH_RELEASE")
    return f"{GATEWAY_VERSION}+{release}" if release else GATEWAY_VERSION

# Per-device per-minute budgets. The upstream has its own global limits; these
# only stop one device from spending the whole budget.
AUTH_FAIL_LIMIT = 30  # per-client-IP auth failures per minute
RATE_LIMIT_MAX_KEYS = 4096  # rwg3 high #1: hard cap on distinct limiter keys

RATE_LIMITS = {
    "watch_login": 6,
    "recording_submit": 6,
    # Transcription polling: the recording_upload_v1 contract sets the floor at
    # 30/min for this bucket (10 s default polling with backoff).
    "recording_status": 30,
    "health": 60,
    "chat": 20,
    "attempt": 60,
    "asr": 10,
    "tts": 10,
    "timeline": 60,   # 后台 5 秒轮询 = 12/分，留余量给前台手动刷新
    "task": 60,
    "tasks": 60,
    "devices": 60,
    # The watch polls this while showing its sign-in QR (every 2s), so it needs
    # far more headroom than the one-shot login endpoint.
    "watch_relay": 120,
    # Shortcut studio. generate spends an LLM call and a signing process, so it
    # is tight and per device. The two anonymous routes are limited per client
    # IP (capped table), see Gateway.anon_limiter.
    "shortcut_generate": 6,
    "shortcut_file": 120,       # all anonymous downloads per client IP
    "shortcut_file_miss": 30,   # misses (404) per client IP: id guessing
    "shortcut_health": 60,
    # Capability snapshot poll (CLIENT_REPLY_20261111 §1): 300 s TTL, so a
    # 60/min budget is already aggressive polling.
    "capabilities": 60,
    # health_upload_v1 (CLIENT_REPLY_20261111 §2.6): per device per minute.
    # The status bucket also serves batch and deletion lookups (contract §3).
    "health_write": 30,
    "health_status": 60,
    "health_delete": 2,
    # recording_upload_v1 (RECORDING_UPLOAD_CONTRACT §2): per device per
    # minute. recording_status serves the shared transcription GET; the
    # contract floor for it is 30 (10 s polling with backoff), so it comes
    # up from the interim 20. The object-status GET has its own 30/min bucket.
    "recording_create": 6,
    "recording_chunk": 120,
    "recording_control": 12,
    "recording_object": 30,
    # spend_v1 (SPEND_APPROVAL_CONTRACT §2): reads are polled, challenges and
    # decisions are interactive, enrollment is one-shot.
    "spend_read": 60,
    "spend_challenge": 30,
    "spend_decision": 30,
    # Manual settlement backfill: interactive, same shape as a decision.
    "spend_settlement": 30,
    "spend_enroll_challenge": 6,
    "spend_enroll": 2,
    # system-alerts 是客户端告警台（模型失败等）的增量拉取入口，前台
    # didBecomeActive + 定时刷新，60/分足够且与 timeline 同级。
    "system_alerts": 60,
    # S3 补齐的入口，预算按调用性质给：读按 timeline 的 60/分，
    # 写按交互频率（建任务/记回执很勤，注册与调下限是一次性动作）。
    "tasks_write": 12,
    "task_action": 12,
    "notification_prefs": 60,
    "notification_register": 6,
    "playback_receipts": 60,
    "health_backfill": 6,
}

# Upstream timeouts in seconds, per route.
TIMEOUTS = {
    "health": 5,
    "chat": 300,
    "attempt": 10,
    "asr": 90,
    "tts": 90,
    "timeline": 30,
    "task": 10,
    "tasks": 10,
    "devices": 10,
    "track": 15,
    # 建任务上游要解析文件，给宽一点。
    "tasks_write": 60,
    "playback_receipts": 10,
}

ACCEPTED_AUDIO = {
    "audio/mp4",
    "audio/x-m4a",
    "audio/aac",
    "audio/webm",
    "audio/ogg",
    "audio/wav",
    "audio/x-wav",
    "audio/mpeg",
    "audio/mp3",
}

UUID4_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
TASK_ID_RE = re.compile(r"t-[0-9a-f]{12}")


# ---------------------------------------------------------------- errors


# Codes added by health_upload_v1 (CLIENT_REPLY_20261111 §2.6 / contract §7)
# and approval_reason_v1 (SPEND_APPROVAL_CONTRACT §1); they carry the
# {"error": code, "code": code} body shape.
NEW_CODED_ERRORS = frozenset({
    "device_mismatch",
    "capability_disabled",
    "schema_version_unsupported",
    "batch_conflict",
    "batch_receipt_expired",
    "cursor_conflict",
    "data_epoch_mismatch",
    "ingest_paused",
    "deletion_conflict",
    "deletion_in_progress",
    "deletion_key_expired",
    "too_many_records",
    "body_too_large",
    "health_unavailable",
    "delete_incomplete",
    # S1 (2026-11-25): 采集下限不能落在还没发生的时间上。
    "collection_floor_in_future",
    "reason_not_allowed",
    "invalid_reason",
    # Codes added by recording_upload_v1 (RECORDING_UPLOAD_CONTRACT §8).
    "recording_conflict",
    "chunk_conflict",
    "session_mismatch",
    "recording_closed",
    "chunks_incomplete",
    "recording_hash_mismatch",
    "completion_conflict",
    "upload_expired",
    "checksum_mismatch",
    "invalid_manifest",
    "recording_too_large",
    "recording_too_long",
    "queue_full",
    "insufficient_storage",
    "transcript_delivery_unavailable",
    "recording_unavailable",
    "lark_busy",
    "lark_unconfirmed",
    "invalid_audio",
    # Codes added by spend_v1 (SPEND_APPROVAL_CONTRACT §2-§3,
    # CLIENT_REPLY_20261111 §1/§4.1); same {"error": code, "code": code} body.
    "budget_insufficient",
    "strong_auth_failed",
    "attestation_invalid",
    "reason_required",
    "invalid_request_id",
    "invalid_decision",
    "request_id_payload_conflict",
    "stale_revision_or_digest",
    # mobile-approval-v2: distinct 409 meanings; keep the old code for
    # compatibility with deployed clients.
    "already_decided",
    "stale_revision",
    "digest_mismatch",
    "not_allowed",
    "decision_in_progress",
    "decision_outcome_unknown",
    "spend_not_actionable",
    "spend_expired",
    "not_configured",
    "spend_unavailable",
    # Manual settlement backfill (方案 A)
    "invalid_settlement",
    "invalid_settlement_id",
    "invalid_paid_at",
    "amount_mismatch",
    "already_settled",
    "settlement_id_payload_conflict",
    # S3 (2026-11-25)：网关本地存储与「上游还没这个能力」的如实回执。
    "not_implemented",
    "local_store_unavailable",
})


def _origin_log(action: str, exc: BaseException) -> None:
    """Origin-store failures are logged by class name only: never prompt text."""
    sys.stderr.write("%s chat-origin %s failed (%s)\n"
                     % (time.strftime("%Y-%m-%dT%H:%M:%S"), action, type(exc).__name__))


class GatewayError(Exception):
    """A refusal that maps to a documented status/code pair."""

    def __init__(self, status: int, code: str, retry_after: int | None = None,
                 headers: dict[str, str] | None = None,
                 data: dict[str, Any] | None = None) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.retry_after = retry_after
        # Extra response headers (e.g. the health 413 X-Max-* limits).
        self.headers = headers
        # Extra body fields (e.g. budget_insufficient's month_remaining_cents).
        self.data = data


# ---------------------------------------------------------------- token store


@dataclass
class Device:
    device_id: str
    name: str
    kind: str
    sha256: str
    created_at: int
    revoked_at: int | None = None
    last_seen: int | None = None


class DeviceStore:
    """Token ledger with mtime-based reload and fail-closed semantics.

    The file holds only SHA-256 digests. A missing file, invalid JSON, a
    non-regular file or permissions looser than 0600 all make every
    authentication fail (503 gateway_unavailable) rather than "allow by default".
    """

    def __init__(self, path: str) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._mtime: float | None = None
        self._devices: dict[str, Device] = {}
        self._by_hash: dict[str, str] = {}
        self._unavailable: str | None = None

    # -- reading ---------------------------------------------------------

    def _fail(self, reason: str) -> None:
        self._devices = {}
        self._by_hash = {}
        self._unavailable = reason

    def _load_unlocked(self, *, force: bool = False) -> None:
        try:
            st = self.path.stat()
        except FileNotFoundError:
            self._mtime = None
            self._fail("devices_file_missing")
            return
        except OSError as exc:
            self._mtime = None
            self._fail(f"devices_file_unreadable:{exc.__class__.__name__}")
            return

        if not stat.S_ISREG(st.st_mode):
            self._mtime = None
            self._fail("devices_file_not_regular")
            return
        if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            self._mtime = None
            self._fail("devices_file_permissions_too_open")
            return

        if not force and self._mtime is not None and st.st_mtime == self._mtime:
            return

        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._mtime = None
            self._fail("devices_file_invalid_json")
            return

        rows = payload.get("devices") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            self._mtime = None
            self._fail("devices_file_invalid_shape")
            return

        devices: dict[str, Device] = {}
        by_hash: dict[str, str] = {}
        for row in rows:
            if not isinstance(row, dict):
                self._mtime = None
                self._fail("devices_file_invalid_row")
                return
            try:
                device = Device(
                    device_id=str(row["device_id"]),
                    name=str(row.get("name", "")),
                    kind=str(row.get("kind", "")),
                    sha256=str(row["sha256"]),
                    created_at=int(row.get("created_at", 0)),
                    revoked_at=row.get("revoked_at"),
                    last_seen=row.get("last_seen"),
                )
            except (KeyError, TypeError, ValueError):
                self._mtime = None
                self._fail("devices_file_invalid_row")
                return
            devices[device.device_id] = device
            by_hash[device.sha256.lower()] = device.device_id

        self._devices = devices
        self._by_hash = by_hash
        self._unavailable = None
        self._mtime = st.st_mtime

    def reload(self) -> None:
        with self._lock:
            self._load_unlocked()

    # -- authentication --------------------------------------------------

    def authenticate(self, token: str | None) -> Device:
        if not token:
            raise GatewayError(401, "unauthenticated")
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self._lock:
            # Always run the loader: it short-circuits on an unchanged mtime but
            # still re-evaluates a missing/corrupt/loose file, so a deleted
            # ledger turns into 503 instead of a stale 401.
            self._load_unlocked()
            if self._unavailable is not None:
                raise GatewayError(503, "gateway_unavailable")
            device_id = self._by_hash.get(digest)
            if device_id is None:
                # Also offer a constant-time comparison against every digest so
                # a timing signal cannot confirm a near-miss hash prefix.
                for known in self._by_hash:
                    hmac.compare_digest(known, digest)
                raise GatewayError(401, "unauthenticated")
            device = self._devices[device_id]
            if device.revoked_at is not None:
                raise GatewayError(401, "unauthenticated")
            device.last_seen = int(time.time())
            return device

    # -- mutation --------------------------------------------------------

    def _write_atomic(self, payload: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = _mkstemp(tmp_dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def add_device(self, *, device_id: str, name: str, kind: str, token: str, retry: bool = False) -> None:
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self._guard_write():
            rows = self._snapshot_rows()
            if retry:
                for row in rows:
                    if row["device_id"] == device_id:
                        if row["kind"] == kind and row["revoked_at"] is None and hmac.compare_digest(row["sha256"], digest):
                            return
                        raise GatewayError(409, "watch_login_conflict")
            rows.append(
                {
                    "device_id": device_id,
                    "name": name,
                    "kind": kind,
                    "sha256": digest,
                    "created_at": int(time.time()),
                    "revoked_at": None,
                }
            )
            self._write_atomic({"devices": rows})
            self._load_unlocked(force=True)

    def revoke(self, device_id: str) -> bool:
        with self._guard_write():
            rows = self._snapshot_rows()
            found = False
            for row in rows:
                if row.get("device_id") == device_id:
                    row["revoked_at"] = int(time.time())
                    found = True
            if not found:
                return False
            self._write_atomic({"devices": rows})
            self._load_unlocked(force=True)
            return True

    def list_devices(self) -> list[Device]:
        with self._lock:
            self._load_unlocked()
            return list(self._devices.values())

    def _snapshot_rows(self) -> list[dict[str, Any]]:
        with self._lock:
            self._load_unlocked()
            return [
                {
                    "device_id": d.device_id,
                    "name": d.name,
                    "kind": d.kind,
                    "sha256": d.sha256,
                    "created_at": d.created_at,
                    "revoked_at": d.revoked_at,
                }
                for d in self._devices.values()
            ]

    class _WriteGuard:
        def __init__(self, path: Path) -> None:
            self.path = path
            self.handle: Any = None

        def __enter__(self) -> None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            lock_path = self.path.with_suffix(self.path.suffix + ".lock")
            self.handle = open(lock_path, "a+")
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX)

        def __exit__(self, *exc: object) -> None:
            if self.handle is not None:
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
                self.handle.close()

    def _guard_write(self) -> "DeviceStore._WriteGuard":
        return DeviceStore._WriteGuard(self.path)


def _mkstemp(*, tmp_dir: str, prefix: str = ".watch-devices-") -> tuple[int, str]:
    """mkstemp wrapper returning (fd, path)."""
    import tempfile as _tempfile

    return _tempfile.mkstemp(prefix=prefix, dir=tmp_dir)


# ------------------------------------------------------- 网关本地 JSON 文档
#
# S3 (2026-11-25): 记忆写入、通知偏好、推送 token 这三类入口引擎都还没有，
# 网关自己落一份小文档（见模块头部说明：本地存储、未接引擎）。
# 写法照抄 devices 账本：同一把文件锁（flock）串行化读改写，先写临时文件并
# fsync，再 os.replace，所以任何时刻读到的都是一个完整的 JSON，不会读到半截。
# 文件读坏一律 503（local_store_unavailable），绝不当成空文档 —— 那会把
# Sir 的设置静默清空。


def _data_root() -> Path:
    """本地文档的落点：与 system-alerts 同一个 data root。"""
    return Path(os.environ.get("JARVIS_DATA_ROOT", _site_path("/var/lib/jarvis/loop-data")))


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


@contextlib.contextmanager
def _document_lock(path: Path):
    """同一文档的读改写串行化（跨线程、跨进程都算）。

    父目录还不存在时没有任何数据可读，也就不需要锁：读的一侧回默认值，
    写的一侧自己建目录。
    """
    handle = None
    try:
        handle = open(str(path) + ".lock", "a+")
    except OSError:
        handle = None
    if handle is not None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    try:
        yield
    finally:
        if handle is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            handle.close()


def _store_broken() -> GatewayError:
    return GatewayError(
        503, "local_store_unavailable",
        data={"message": "网关本地存储读不出来，这次请求没有改动任何数据；请稍后重试。"})


class LocalDocument:
    """一份网关本地 JSON 文档：缺失=默认值，读坏=503，绝不静默清空。"""

    def __init__(self, path: Path, default: dict[str, Any]) -> None:
        self.path = Path(path)
        self._default = default

    def read(self) -> dict[str, Any]:
        with _document_lock(self.path):
            return self._read_unlocked()

    def update(self, mutate: Any) -> Any:
        """在锁里读-改-写；mutate(document) 的返回值原样带回。

        整段读改写都在同一把 flock 里，所以两次并发 PUT 不会互相覆盖掉对方的
        半份内容，落盘永远是一份完整文档。
        """
        with _document_lock(self.path):
            document = self._read_unlocked()
            result = mutate(document)
            self._write_unlocked(document)
            return result

    def _read_unlocked(self) -> dict[str, Any]:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            # 深拷贝，免得调用方改到模块级默认值上。
            fresh: dict[str, Any] = json.loads(json.dumps(self._default))
            return fresh
        except UnicodeError:
            raise _store_broken() from None
        except OSError:
            raise _store_broken() from None
        try:
            payload = json.loads(raw)
        except (ValueError, RecursionError):
            raise _store_broken() from None
        if not isinstance(payload, dict):
            raise _store_broken()
        return payload

    def _write_unlocked(self, payload: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = _mkstemp(tmp_dir=str(self.path.parent), prefix=".watch-doc-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)


def _retired_memories_path() -> Path:
    """S3/S4 那个网关本地记忆库的位置。

    S6 之后这里**只**用于退役改名（`retire-memories-store`）：不再有读，也不
    再有写。留在文件里是为了让一个接手的人能一眼看到旧库落在哪，而不是去
    git 历史里翻。
    """
    return _data_root() / "watch-memories.json"


def retire_memories_store() -> dict[str, Any]:
    """把 S3/S4 的本地记忆库改名退役，并如实回报里面原有条数。

    **不迁移进 facts**：那些条目是 App 自己造的，不是 JARVIS 从对话里总结出来
    的记忆；用户明确不要 App 造记忆，把旧条目塞进引擎等于换个地方继续造。
    也不删:改名留证,让 Sir 自己判断要不要手工处理。
    """
    path = _retired_memories_path()
    result: dict[str, Any] = {"path": str(path), "exists": False, "count": 0,
                              "items": [], "renamed_to": None}
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return result                      # 从来没写过：什么都不用做
    except OSError as exc:
        result["error"] = type(exc).__name__
        return result
    result["exists"] = True
    try:
        document = json.loads(raw)
    except (ValueError, RecursionError):
        result["unreadable"] = True        # 读坏了也照样退役，只如实标注
        document = {}
    rows = document.get("memories") if isinstance(document, dict) else None
    if not isinstance(rows, list):
        rows = []
    rows = [row for row in rows if isinstance(row, dict)]
    result["count"] = len(rows)
    result["items"] = [
        {"id": row.get("id"), "kind": row.get("kind"),
         "created_at": row.get("created_at"),
         "text": str(row.get("text") or "")[:120]}
        for row in rows[:20]
    ]
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    target = path.with_name(path.name + ".retired-" + stamp)
    try:
        os.replace(path, target)
    except OSError as exc:
        result["error"] = type(exc).__name__
        return result
    result["renamed_to"] = str(target)
    return result


def _notification_prefs_document() -> LocalDocument:
    return LocalDocument(_data_root() / "watch-notification-prefs.json",
                         {"schema_version": 1})


def _push_tokens_document() -> LocalDocument:
    return LocalDocument(_data_root() / "watch-push-tokens.json",
                         {"schema_version": 1, "tokens": []})


# ---------------------------------------------------------------- pairing


class WatchRelay:
    """Hand-off slot for the phone→watch token transfer.

    WCSession cannot reach a watch app that was installed directly with
    devicectl (the phone reports isWatchAppInstalled=false), so the phone parks
    the freshly minted watch token here and the watch collects it. Single use,
    two-minute TTL, memory only: a restart simply makes the watch renew its QR.
    """

    TTL = 120

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._slots: dict[str, tuple[float, dict[str, Any]]] = {}

    def put(self, challenge: str, payload: dict[str, Any]) -> None:
        now = time.time()
        with self._lock:
            self._slots = {k: v for k, v in self._slots.items() if v[0] > now}
            self._slots[challenge] = (now + self.TTL, payload)

    def take(self, challenge: str) -> dict[str, Any] | None:
        now = time.time()
        with self._lock:
            slot = self._slots.pop(challenge, None)
        if slot is None or slot[0] < now:
            return None
        return slot[1]


class PairCodes:
    """One active 6-digit code, hashed on disk, single use, 5-minute TTL.

    Only a hash and an expiry are stored, so reading the state file does not
    yield a usable code. A new code invalidates the previous one. Five wrong
    attempts burn the code; the caller must ask for a new one.
    """

    def __init__(self, state_dir: str) -> None:
        self.path = Path(state_dir) / "pair-code.json"
        self.key_path = Path(state_dir) / "pair-hmac.key"
        self._lock = threading.Lock()
        self._key = self._load_or_create_key()
        # rwg4 medium #2: per-source and global wrong-guess counters live in
        # memory only (reset on restart is acceptable), never in the ledger.
        self._source_attempts: dict[str, int] = {}
        self._global_attempts = 0

    def _load_or_create_key(self) -> bytes:
        # rwg1 low: pair codes were stored as unsalted SHA-256, which a reader of
        # the state file could brute-force (six digits). Use a server-side HMAC
        # key instead, persisted 0600 next to the state file.
        try:
            st = self.key_path.stat()
        except (FileNotFoundError, OSError):
            st = None
        regenerated = False
        if st is not None:
            # rwg2 low: refuse to reuse a key that is not a regular 0600 file.
            if not stat.S_ISREG(st.st_mode):
                raise RuntimeError("pair-hmac.key is not a regular file")
            if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
                raise RuntimeError("pair-hmac.key permissions too open")
            key = self.key_path.read_bytes()
            if len(key) == 32:
                return key
            # rwg6 low: a corrupt / wrong-length key was silently replaced, which
            # invalidated any live pair code without anyone noticing. Log it.
            regenerated = True
        key = secrets.token_bytes(32)
        self.key_path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.key_path.parent, 0o700)
        fd = os.open(self.key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(key)
        finally:
            pass
        if regenerated:
            sys.stderr.write(
                "%s pair-hmac.key regenerated (corrupt or wrong length); "
                "any live pair code was invalidated\n"
                % time.strftime("%Y-%m-%dT%H:%M:%S")
            )
        return key

    def _digest(self, code: str) -> str:
        return hmac.new(self._key, code.encode("utf-8"), hashlib.sha256).hexdigest()

    def _read(self) -> dict[str, Any] | None:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return payload if isinstance(payload, dict) else None

    def _write(self, payload: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.path.parent, 0o700)
        fd, tmp = _mkstemp(tmp_dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def issue(self) -> str:
        code = f"{secrets.randbelow(10 ** PAIR_CODE_LENGTH):0{PAIR_CODE_LENGTH}d}"
        digest = self._digest(code)
        now = int(time.time())
        with self._lock:
            # rwg5 high #1: a fresh code starts from a clean slate.
            self._source_attempts.clear()
            self._global_attempts = 0
            self._write({"sha256": digest, "expires_at": now + PAIR_CODE_TTL_SECONDS, "attempts": 0})
        return code

    def consume(self, code: str, source: str) -> bool:
        # rwg4 medium #2 / rwg5 high #1: a source that guessed wrong too often is
        # throttled (429), the code only burns after a high CUMULATIVE count, and
        # both counters reset when a new code is issued. Source check, compare and
        # counting all sit in one lock.
        if not isinstance(code, str) or not code.isdigit() or len(code) != PAIR_CODE_LENGTH:
            return False
        digest = self._digest(code)
        now = int(time.time())
        with self._lock:
            payload = self._read()
            if payload is None:
                # no live code: nothing to count
                return False
            if int(payload.get("expires_at", 0)) < now:
                # expired: reset counters on the first request after expiry
                self._source_attempts.clear()
                self._global_attempts = 0
                return False
            if int(payload.get("attempts", 0)) >= PAIR_MAX_ATTEMPTS:
                return False
            if self._source_attempts.get(source, 0) >= PAIR_SOURCE_MAX_ATTEMPTS:
                raise GatewayError(429, "rate_limited")
            stored = str(payload.get("sha256", ""))
            if not hmac.compare_digest(stored, digest):
                is_new_source = source not in self._source_attempts
                self._source_attempts[source] = self._source_attempts.get(source, 0) + 1
                self._global_attempts += 1
                if is_new_source and len(self._source_attempts) > PAIR_SOURCE_MAX_KEYS:
                    self._evict_source()
                if self._global_attempts >= PAIR_GLOBAL_MAX_ATTEMPTS:
                    self._write({"sha256": "", "expires_at": 0, "attempts": PAIR_MAX_ATTEMPTS})
                    sys.stderr.write(
                        "%s pair-code burned after %d cumulative failures\n"
                        % (time.strftime("%Y-%m-%dT%H:%M:%S"), self._global_attempts)
                    )
                return False
            # Success: burn it so a second request cannot reuse the same code.
            self._write({"sha256": "", "expires_at": 0, "attempts": PAIR_MAX_ATTEMPTS})
            return True

    def _evict_source(self) -> None:
        # rwg5 medium #2: cap the source table; evict the earliest-inserted key
        # (dict preserves insertion order), never reject a new source.
        while len(self._source_attempts) > PAIR_SOURCE_MAX_KEYS:
            del self._source_attempts[next(iter(self._source_attempts))]


# ---------------------------------------------------------------- owner login


ITOA64 = "./0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
LOGIN_FAIL_LIMIT = 5
LOGIN_FAIL_WINDOW = 900
def _default_htpasswd() -> str:
    """Same account file sir-auth uses; /etc/sir-auth is not in site_paths."""
    base = os.environ.get("JARVIS_BASE", "").strip()
    if base:
        return str(Path(base) / "etc/sir-auth/jarvis-web.htpasswd")
    return "/etc/nginx/jarvis-web.htpasswd"


HTPASSWD_DEFAULT = _default_htpasswd()


def _to64(value: int, count: int) -> str:
    out = []
    for _ in range(count):
        out.append(ITOA64[value & 0x3F])
        value >>= 6
    return "".join(out)


def apr1_hash(password: str, salt: str) -> str:
    """Apache apr1 (crypt-md5); byte-compatible with sir-auth's htpasswd."""
    pw = password.encode("utf-8")
    sl = salt.encode("utf-8")[:8]
    ctx = pw + b"$apr1$" + sl
    digest = hashlib.md5(pw + sl + pw).digest()
    remaining = len(pw)
    while remaining > 0:
        ctx += digest[: min(16, remaining)]
        remaining -= 16
    index = len(pw)
    while index:
        ctx += b"\x00" if index & 1 else pw[:1]
        index >>= 1
    digest = hashlib.md5(ctx).digest()
    for round_index in range(1000):
        block = pw if round_index & 1 else digest
        if round_index % 3:
            block += sl
        if round_index % 7:
            block += pw
        block += digest if round_index & 1 else pw
        digest = hashlib.md5(block).digest()
    encoded = "$apr1$" + sl.decode("utf-8", "replace") + "$"
    encoded += _to64((digest[0] << 16) | (digest[6] << 8) | digest[12], 4)
    encoded += _to64((digest[1] << 16) | (digest[7] << 8) | digest[13], 4)
    encoded += _to64((digest[2] << 16) | (digest[8] << 8) | digest[14], 4)
    encoded += _to64((digest[3] << 16) | (digest[9] << 8) | digest[15], 4)
    encoded += _to64((digest[4] << 16) | (digest[10] << 8) | digest[5], 4)
    encoded += _to64(digest[11], 2)
    return encoded


class AccountFile:
    """Read-only htpasswd view for the owner login. Never writes, never logs."""

    def __init__(self, path: str) -> None:
        self.path = Path(path)
        self._mtime = -1.0
        self._users: dict[str, str] = {}
        self._lock = threading.Lock()

    def _load(self) -> None:
        info = self.path.stat()
        if info.st_mtime == self._mtime:
            return
        if not stat.S_ISREG(info.st_mode) or info.st_size > 1_000_000:
            raise GatewayError(503, "account_unavailable")
        users: dict[str, str] = {}
        for line in self.path.read_text("utf-8", "replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or ":" not in line:
                continue
            user, _, hashed = line.partition(":")
            if user and hashed.startswith("$apr1$"):
                users[user] = hashed
        self._users = users
        self._mtime = info.st_mtime

    def verify(self, user: str, password: str) -> bool:
        with self._lock:
            try:
                self._load()
            except OSError:
                raise GatewayError(503, "account_unavailable")
            stored = self._users.get(user)
        if stored is None:
            # Spend comparable work so a missing user is not faster than a wrong one.
            apr1_hash(password, "saltsalt")
            return False
        parts = stored.split("$")
        if len(parts) != 4 or parts[1] != "apr1":
            return False
        return hmac.compare_digest(apr1_hash(password, parts[2]), stored)


class LoginThrottle:
    """Per-source failures only; a correct login never consumes a slot."""

    def __init__(self) -> None:
        self._fails: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def blocked(self, ip: str) -> bool:
        now = time.monotonic()
        with self._lock:
            hits = [at for at in self._fails.get(ip, []) if now - at < LOGIN_FAIL_WINDOW]
            if hits:
                self._fails[ip] = hits
            else:
                self._fails.pop(ip, None)
            return len(hits) >= LOGIN_FAIL_LIMIT

    def record(self, ip: str) -> None:
        now = time.monotonic()
        with self._lock:
            if len(self._fails) > PAIR_SOURCE_MAX_KEYS:
                self._fails.clear()
            self._fails.setdefault(ip, []).append(now)

    def clear(self, ip: str) -> None:
        with self._lock:
            self._fails.pop(ip, None)


# ---------------------------------------------------------------- rate limit


class RateLimiter:
    """Two independent tables.

    rwg4 high #1: the device quota table is keyed by (device_id, bucket) and only
    written after a successful auth, so an attacker cannot fill it; it has no cap
    and never rejects a new key. The auth-failure table is keyed by source
    address, capped at RATE_LIMIT_MAX_KEYS, and evicts the oldest key when full
    instead of rejecting (so a flood cannot lock out a legitimate device).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._device: dict[tuple, list[float]] = {}
        self._failures: dict[str, list[float]] = {}

    def check(self, device_id: str, bucket: str) -> None:
        key = (device_id, bucket)
        limit = RATE_LIMITS.get(bucket, 60)
        now = time.monotonic()
        with self._lock:
            hits = [t for t in self._device.get(key, []) if now - t < 60.0]
            if len(hits) >= limit:
                retry_after = max(1, int(60.0 - (now - hits[0])) + 1)
                self._device[key] = hits
                raise GatewayError(429, "rate_limited", retry_after=retry_after)
            hits.append(now)
            self._device[key] = hits

    def failures(self, ip: str) -> int:
        now = time.monotonic()
        with self._lock:
            if ip not in self._failures:
                return 0
            hits = [t for t in self._failures[ip] if now - t < 60.0]
            if hits:
                self._failures[ip] = hits
            else:
                # rwg5 low: never leave an empty list behind for a fresh address.
                del self._failures[ip]
            return len(hits)

    def record_failure(self, ip: str) -> None:
        now = time.monotonic()
        with self._lock:
            hits = [t for t in self._failures.get(ip, []) if now - t < 60.0]
            hits.append(now)
            self._failures[ip] = hits
            if len(self._failures) > RATE_LIMIT_MAX_KEYS:
                self._evict(now)

    def _evict(self, now: float) -> None:
        # Drop expired keys, then evict the least-recently-active one. Never
        # reject: a flood may push a key out, but it cannot lock everyone out.
        for k in [k for k, ts in self._failures.items() if not any(now - t < 60.0 for t in ts)]:
            del self._failures[k]
        while len(self._failures) > RATE_LIMIT_MAX_KEYS:
            # rwg5 low: drop the key whose most recent failure is oldest, not the
            # one that first appeared - an active attacker stays throttled.
            stalest = min(self._failures, key=lambda k: (self._failures[k][-1] if self._failures[k] else now))
            del self._failures[stalest]


# ---------------------------------------------------------------- routing


@dataclass(frozen=True)
class Route:
    method: str
    pattern: re.Pattern[str]
    bucket: str
    upstream: str  # template; "" means locally handled
    body_limit: int
    auth: bool = True


def _compile(method: str, path: str, bucket: str, upstream: str, body_limit: int, auth: bool = True) -> Route:
    return Route(method, re.compile("^" + path + "$"), bucket, upstream, body_limit, auth)


# approval_reason_v1 (SPEND_APPROVAL_CONTRACT §1): per-item decision history.
# Kept as constants so the ROUTES entry, the dispatcher's query allowlist and
# the handler all match the same pattern.
APPROVAL_DECISIONS_HISTORY_PATH = r"/v1/mobile-approvals/(?P<approval_id>apr-[0-9a-f]{32}|t-[0-9a-f]{12})/decisions"
APPROVAL_DECISIONS_HISTORY_PATTERN = "^" + APPROVAL_DECISIONS_HISTORY_PATH + "$"

# approval_reason_v1 gate, applied in _dispatch right after authentication and
# before the request body is read, so a disabled switch answers the same
# 404 capability_disabled whether or not the caller sent a body.
CAPABILITY_PATTERNS: tuple[tuple[str, str], ...] = (
    (APPROVAL_DECISIONS_HISTORY_PATTERN, "approval_reason_v1"),
)

# S3 (2026-11-25): every new client entry rides an existing capability switch.
# Consulted in _dispatch right after authentication and before any body byte is
# read, so a disabled switch answers the same 404 capability_disabled whether or
# not the caller sent a body (same shape as recording_upload_v1 / spend_v1).
# health/epoch-backfill has no switch of its own: lowering the upload floor is a
# health-upload operation, so it rides health_upload_v1.
CAPABILITY_FOR_BUCKET: dict[str, str] = {
    "tasks_write": "tasks_write_v1",
    "task_action": "tasks_write_v1",
    "notification_prefs": "notifications_v1",
    "notification_register": "notifications_v1",
    "playback_receipts": "playback_receipts_v1",
    "health_backfill": "health_upload_v1",
}

ROUTES: tuple[Route, ...] = (
    # health is public: no token, and it never reaches the upstream's details.
    _compile("GET", r"/v1/health", "health", "", 0, auth=False),
    _compile("POST", r"/v1/pair", "pair", "", LIMIT_PAIR, auth=False),
    _compile("POST", r"/v1/auth/login", "login", "", LIMIT_LOGIN, auth=False),
    _compile("POST", r"/v1/auth/watch-token", "watch_login", "", LIMIT_PAIR),
    # Phone writes the minted watch token, watch polls it out; no WCSession.
    _compile("POST", r"/v1/auth/watch-relay/(?P<challenge>J[0-9A-F]{24})", "watch_relay", "", LIMIT_PAIR),
    _compile("GET", r"/v1/auth/watch-relay/(?P<challenge>J[0-9A-F]{24})", "watch_relay", "", 0, auth=False),
    _compile("POST", r"/v1/recordings/(?P<recording>[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12})/transcription", "recording_submit", "", LIMIT_ASR),
    _compile("GET", r"/v1/recordings/(?P<recording>[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12})/transcription", "recording_status", "", 0),
    # recording_upload_v1 (RECORDING_UPLOAD_CONTRACT §3): five Bearer-gated
    # local routes behind the recording_upload_v1 capability switch. The
    # chunk body limit is the fixed 1 MiB chunk size; the index regex rejects
    # leading zeros so "01" is simply an unknown path.
    # P0-2: the numbers the client was told to read instead of guessing.
    # realtime_bus_v1：客户端只直连这三条，上游签名/AES/缓存全部在 chelaile_bus 里。
    _compile("GET", r"/v1/bus/config", "bus_config", "", 0),
    _compile("GET", r"/v1/bus/lines", "bus_lines", "", 0),
    _compile("GET", r"/v1/bus/snapshot", "bus_snapshot", "", 0),
    _compile("GET", r"/v1/recordings/limits", "recording_limits", "", 0),
    # 归档清单:客户端据此删除自己本地的录音(只在音频已有第二份时出现)。
    _compile("GET", r"/v1/recordings/archived", "recording_archived", "", 0),
    _compile("POST", r"/v1/recordings", "recording_create", "", recording_upload.MAX_CREATE_BODY_BYTES),
    _compile("PUT", r"/v1/recordings/(?P<recording>[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12})/chunks/(?P<index>0|[1-9][0-9]*)", "recording_chunk", "", recording_upload.CHUNK_SIZE),
    _compile("GET", r"/v1/recordings/(?P<recording>[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12})", "recording_object", "", 0),
    _compile("POST", r"/v1/recordings/(?P<recording>[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12})/complete", "recording_control", "", recording_upload.MAX_CONTROL_BODY_BYTES),
    _compile("DELETE", r"/v1/recordings/(?P<recording>[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12})", "recording_control", "", recording_upload.MAX_CONTROL_BODY_BYTES),
    _compile("POST", r"/v1/chat", "chat", "/api/timeline/chat", LIMIT_CHAT),
    # 流式对话：上游 /api/chat/stream（SSE），网关逐块透传，不缓冲。
    _compile("POST", r"/v1/chat/stream", "chat_stream", "/api/chat/stream", LIMIT_CHAT),
    # 轨迹上报（2026-11-23 新协议 v2）：网关只做搬运，格式校验全在接收器里，
    # 报错也是中文的，原样回给手机。设备鉴权复用现有 Bearer 令牌。
    _compile("POST", r"/v1/track", "track", "/v2/track", LIMIT_TRACK),
    _compile("GET", r"/v1/attempts/(?P<attempt>[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12})", "attempt", "/api/attempts/{attempt}", 0),
    _compile("POST", r"/v1/asr", "asr", "/api/voice/asr", LIMIT_ASR),
    _compile("POST", r"/v1/tts", "tts", "/api/voice/tts", LIMIT_TTS),
    _compile("GET", r"/v1/timeline", "timeline", "/api/timeline", 0),
    _compile("GET", r"/v1/tasks/(?P<task>t-[0-9a-f]{12})", "task", "/api/tasks/{task}", 0),
    # Hermes 07: background task list (read-only), not the document-upload task
    # list under /api/tasks. Forwarded with a validated status/limit.
    _compile("GET", r"/v1/tasks", "tasks", "/api/tasks/background", 0),
    _compile("GET", r"/v1/mobile-approvals", "mobile_approvals", "", 0),
    _compile("GET", r"/v1/mobile-approvals/(?P<approval_id>apr-[0-9a-f]{32}|t-[0-9a-f]{12})", "mobile_approvals", "", 0),
    _compile("POST", r"/v1/mobile-approvals/(?P<approval_id>apr-[0-9a-f]{32}|t-[0-9a-f]{12})/decision", "mobile_approvals", "", 16 * 1024),
    _compile("GET", r"/v1/mobile-approval-decisions/(?P<request_id>[A-Za-z0-9][A-Za-z0-9_.:-]{0,127})", "mobile_approvals", "", 0),
    # approval_reason_v1: all decisions for one item, newest first, behind
    # the capability switch (404 capability_disabled while off).
    _compile("GET", APPROVAL_DECISIONS_HISTORY_PATH, "mobile_approvals", "", 0),
    # Device list/revoke are served locally from the token ledger, not the
    # upstream. Never return sha256 or any token material.
    _compile("GET", r"/v1/devices", "devices", "", 0),
    # System alerts the client shows *in-app* (model failures, gateway/key/quota
    # anomalies that Bark also pushes). Read-only, served locally from the
    # durable system-alerts log under the data root; the query is limited to
    # since/limit. A missing log is an empty page, never an error.
    _compile("GET", r"/v1/system-alerts", "system_alerts", "", 0),
    # Account-scoped voice gateway endpoint (duplex-v1.1): the same device
    # Bearer is returned for the 8765 voice gateway, which verifies it against
    # this token ledger. No separate token issuance.
    _compile("GET", r"/v1/voice/gateway", "voice_gateway", "", 0),
    # Server-side capability flags (CLIENT_REPLY_20261111 §1). Authenticated
    # only: it names capabilities and their rollout state.
    _compile("GET", r"/v1/capabilities", "capabilities", "", 0),
    # health_upload_v1 (CLIENT_REPLY_20261111 §2 + HEALTH_UPLOAD_CONTRACT §3).
    # All five are Bearer-gated local routes (upstream="") behind the
    # health_upload_v1 capability switch; DELETE shares the POST path.
    _compile("GET", r"/v1/health/sync-status", "health_status", "", 0),
    # The read bound is 2 MiB (the drain bound): bodies between the 1 MiB
    # contract limit and 2 MiB are read and then refused with a readable 413;
    # beyond 2 MiB the gateway refuses before reading, like every other
    # body-limited route.
    _compile("POST", r"/v1/health/records", "health_write", "", 2 * health_upload.MAX_BODY_BYTES),
    _compile("GET", r"/v1/health/batches/(?P<batch_id>[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12})", "health_status", "", 0),
    _compile("DELETE", r"/v1/health/records", "health_delete", "", health_upload.MAX_DELETE_BODY_BYTES),
    _compile("GET", r"/v1/health/deletions/(?P<deletion_id>[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12})", "health_status", "", 0),
    # spend_v1 (SPEND_APPROVAL_CONTRACT §2 / CLIENT_REPLY_20261111 §4.1): all
    # Bearer-gated local routes behind the spend_v1 capability switch. Reads
    # share the spend_read bucket; queries (status/month/cursor) are parsed
    # inside the module.
    _compile("GET", r"/v1/spend/requests", "spend_read", "", 0),
    _compile("GET", r"/v1/spend/requests/(?P<spend_id>spd-[0-9a-f]{32})", "spend_read", "", 0),
    _compile("POST", r"/v1/spend/requests/(?P<spend_id>spd-[0-9a-f]{32})/challenge", "spend_challenge", "", LIMIT_SPEND_DISCARD),
    _compile("POST", r"/v1/spend/requests/(?P<spend_id>spd-[0-9a-f]{32})/decision", "spend_decision", "", LIMIT_SPEND_DECISION),
    # spend_v1 manual payment loop (方案 A): the phone backfills the outcome
    # of a hand-made payment. Same Bearer + spend_v1 capability gate as the
    # other spend routes (the switch is checked in _dispatch); the body is
    # a signed settlement, so it gets the decision-sized limit.
    _compile("POST", r"/v1/spend/requests/(?P<spend_id>spd-[0-9a-f]{32})/settlement", "spend_settlement", "", LIMIT_SPEND_DECISION),
    # 实时行程: one read route, no push, no outbound links (CLIENT 实时行程 v2).
    _compile("GET", r"/v1/rides/active", "rides_active", "", 0),
    _compile("GET", r"/v1/spend/(?P<view>budget)", "spend_read", "", 0),
    _compile("GET", r"/v1/spend/(?P<view>ledger)", "spend_read", "", 0),
    _compile("POST", r"/v1/spend/keys/challenge", "spend_enroll_challenge", "", LIMIT_SPEND_DISCARD),
    _compile("POST", r"/v1/spend/keys", "spend_enroll", "", LIMIT_SPEND_ENROLL),
    # Shortcut studio (native, no reverse proxy). Download and health are
    # anonymous by contract: the iOS Shortcuts app opens the URL without a token
    # and the 128-bit random id is the capability.
    _compile("POST", r"/v1/shortcuts/generate", "shortcut_generate", "", LIMIT_SHORTCUT),
    _compile("GET", r"/v1/shortcuts/files/(?P<sid>[^/]{1,128})\.shortcut", "shortcut_file", "", 0, auth=False),
    _compile("GET", r"/v1/shortcuts/health", "shortcut_health", "", 0, auth=False),
    # Revoke carries no meaningful body, but the iOS client sends a JSON
    # skeleton; allow and discard it so a stray "{}" cannot turn into a 400.
    _compile("POST", r"/v1/devices/(?P<device>[A-Za-z0-9_-]+)/revoke", "devices", "", 1024),
    # ---- S3 (2026-11-25)：客户端活栈缺的入口 ------------------------------
    # 每条都在 CAPABILITY_FOR_BUCKET 里挂一个能力开关（默认 on，关掉 404
    # capability_disabled），behaviour 与既有 local/upstream 两套写法一致。
    #
    # 记忆（S7，2026-11-25 晚）：**一条路由都没有**。记忆是 JARVIS 后端从对话里
    # 总结出来的产物，客户端不读不写，App 记忆页也不做了，所以 /v1/memories
    # 及其任何子路径在这里都匹配不到 → 404 not_found，且不碰上游。
    # 建任务：请求体原样转给上游 POST /api/tasks（上游回 201 + 任务号）。
    _compile("POST", r"/v1/tasks", "tasks_write", "/api/tasks", LIMIT_TASK_CREATE),
    # 任务动作：上游没有 t-<12hex> 的取消/重试端点，只认这两个动作名，
    # 并且如实回 501 not_implemented（绝不假装成功）。
    _compile("POST", r"/v1/tasks/(?P<task>t-[0-9a-f]{12})/actions", "task_action", "", LIMIT_TASK_ACTION),
    # 通知偏好 + 推送 token：网关本地 JSON 文档（未接引擎）。
    _compile("GET", r"/v1/notifications/preferences", "notification_prefs", "", 0),
    _compile("PUT", r"/v1/notifications/preferences", "notification_prefs", "", LIMIT_NOTIFY_PREFS),
    # The phone sends a partial update with PATCH. The store is the same one,
    # so both verbs land in _notifications().
    _compile("PATCH", r"/v1/notifications/preferences", "notification_prefs", "", LIMIT_NOTIFY_PREFS),
    _compile("POST", r"/v1/notifications/register", "notification_register", "", LIMIT_NOTIFY_REGISTER),
    # 播报回执：代理上游 /api/voice/playback；上游 404 时回幂等的
    # {"ok":true,"recorded":false}，不把「上游没有这个端点」算成客户端失败。
    _compile("POST", r"/v1/voice/playback-receipts", "playback_receipts", "/api/voice/playback", LIMIT_PLAYBACK_RECEIPT),
    # 健康补传下限：调 S1 的 health_upload.lower_collection_not_before，
    # 返回原样回给客户端；S1 未落地时如实回 501（见 _health_epoch_backfill）。
    _compile("POST", r"/v1/health/epoch-backfill", "health_backfill", "", LIMIT_HEALTH_BACKFILL),
)

# Paths that must never be forwarded even if a future route regex would match.
# Kept explicit so a reviewer can see the deny list, not infer it.
FORBIDDEN_PREFIXES = (
    "/api/memories",
    "/api/selftest",
    "/api/turn-trace",
    "/api/voice/stream",
    "/api/avatar/stream",
)

# S3/S4/S6 曾在这里为 GET /v1/memories 放行一个例外；S7（2026-11-25 晚）把
# 记忆整组路由退役后，网关再也没有任何一条路径需要落到 /api/memories，
# 所以 FORBIDDEN_EXCEPTIONS 连同例外逻辑一起删掉：deny 名单回到「一律拒绝」。


def match_route(method: str, path: str) -> tuple[Route, dict[str, str]] | None:
    for route in ROUTES:
        if route.method != method:
            continue
        found = route.pattern.fullmatch(path)
        if found:
            return route, found.groupdict()
    return None


# ---------------------------------------------------------------- gateway


@dataclass
class Gateway:
    devices: DeviceStore
    pairs: PairCodes
    limiter: RateLimiter = field(default_factory=RateLimiter)
    accounts: AccountFile = field(
        default_factory=lambda: AccountFile(os.environ.get("JARVIS_WATCH_HTPASSWD") or HTPASSWD_DEFAULT)
    )
    login_throttle: LoginThrottle = field(default_factory=LoginThrottle)
    watch_relay: WatchRelay = field(default_factory=WatchRelay)
    upstream: str = UPSTREAM_DEFAULT
    # 轨迹接收器（senses hub）不是主上游，走自己的 loopback 端口。
    track_upstream: str = field(
        default_factory=lambda: os.environ.get("JARVIS_TRACK_UPSTREAM") or "127.0.0.1:8776")
    mobile_approvals: MobileApprovalBridge | None = None
    watch_minutes: WatchMinutes = field(init=False)
    shortcuts: Any = field(init=False)
    chat_origin: Any = field(init=False)
    capabilities: Any = field(init=False)
    health: health_upload.HealthUpload = field(init=False)
    recordings: Any = field(init=False)
    spend: spend_ledger.SpendLedger = field(init=False)
    anon_limiter: Any = field(default_factory=shortcut_studio.Limiter)

    def __post_init__(self) -> None:
        host, _, port = self.upstream.partition(":")
        if host not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("upstream must be loopback")
        if not port.isdigit():
            raise ValueError("upstream must be host:port")
        track_host, _, track_port = self.track_upstream.partition(":")
        if track_host not in {"127.0.0.1", "localhost", "::1"} or not track_port.isdigit():
            raise ValueError("track upstream must be loopback host:port")
        root = os.environ.get("JARVIS_WATCH_MINUTES_DIR")
        minutes_root = Path(root) if root else self.pairs.path.parent / "lark-minutes"
        self.watch_minutes = WatchMinutes(minutes_root)
        state = self.pairs.path.parent
        self.shortcuts = shortcut_studio.ShortcutStudio(
            Path(os.environ.get("JARVIS_WATCH_SHORTCUTS_DIR") or state / "shortcuts"),
            key_file=Path(os.environ.get("JARVIS_SHORTCUT_LLM_KEY_FILE")
                          or _site_path("/etc/jarvis/deepseek-official.key")),
        )
        self.chat_origin = ChatOrigin(state / "chat-origin.sqlite")
        # Capability flags live next to the pairing state unless overridden;
        # a missing file means "all off except shortcuts_v1 on" (see
        # watch_capabilities for the rationale).
        self.capabilities = Capabilities(
            Path(os.environ.get("JARVIS_WATCH_CAPABILITIES_FILE") or state / "capabilities.json"))
        # health_upload_v1 store: by default the SAME database the senses hub
        # reads (data/senses/health/health.db), so uploaded samples reach the
        # digest and the health rules instead of piling up somewhere nobody
        # looks. Resolution order: JARVIS_SENSES_HEALTH_DB, then a small
        # data-watch/health_store.json written by operations, then the old
        # private file. Created lazily, so a disabled capability never touches
        # the filesystem.
        self.health = health_upload.HealthUpload(
            Path(os.environ.get("JARVIS_SENSES_HEALTH_DB")
                 or os.environ.get("JARVIS_WATCH_HEALTH_DB")
                 or _health_store_target(state)))
        # recording_upload_v1 store: chunks and metadata under
        # <state>/recordings/, created lazily so a disabled capability never
        # touches the filesystem. Override with JARVIS_WATCH_RECORDINGS_DIR;
        # the ffmpeg binary for segments assembly with JARVIS_WATCH_FFMPEG.
        self.recordings = recording_upload.RecordingUpload(
            Path(os.environ.get("JARVIS_WATCH_RECORDINGS_DIR") or state / "recordings"),
            backend=recording_upload.LarkCliBackend(minutes_root),
            ffmpeg=os.environ.get("JARVIS_WATCH_FFMPEG", recording_upload.FFMPEG_DEFAULT))
        # spend_v1 ledger: its own SQLite database, deliberately not the
        # data/loop-data/allowance.db named in the contract (phase 1 keeps an
        # independent store; the migration point is recorded in the acceptance
        # report). Created lazily, so a disabled capability never touches the
        # filesystem. Override with JARVIS_WATCH_SPEND_DB. The monthly budget
        # comes from spend/budget.json - operations-owned, read-only here;
        # override path with JARVIS_WATCH_SPEND_BUDGET_FILE.
        # The executor is opt-in through spend/executor.json: absent or
        # disabled means the manual-payment behaviour, which is what ships.
        # Imported here so a broken executor cannot stop the gateway booting.
        try:
            import spend_executor
            spend_exec = spend_executor.build_from_env(state)
        except Exception as exc:  # noqa: BLE001 - class name only
            _origin_log("spend executor unavailable", exc)
            spend_exec = None
        self.spend = spend_ledger.SpendLedger(
            Path(os.environ.get("JARVIS_WATCH_SPEND_DB") or state / "spend" / "spend.sqlite3"),
            budget_path=Path(os.environ.get("JARVIS_WATCH_SPEND_BUDGET_FILE")
                              or state / "spend" / "budget.json"),
            executor=spend_exec,
            # 方案 A (manual payment): the production executor is Sir paying
            # by hand, so with no executor configured an approval enters
            # pay_pending and the phone backfills the outcome through
            # POST .../settlement. Not a capability switch - the spend_v1
            # bucket still gates every route; a wired executor would simply
            # keep the legacy reserved behavior.
            manual_pay=True,
            # A card lands in Sir's pocket the moment a request starts waiting
            # for him. Best effort: the ledger swallows failures, because a
            # push that cannot be sent must not undo a committed approval.
            notifier=spend_notify.BarkNotifier(),
            # charge_unknown keeps the budget hold and cannot clear itself; it
            # must reach a human, not sit in a state file.
            unknown_notifier=lambda sid: spend_notify.send_text(
                "付款结果未知", f"{sid} 的扣款结果不确定,已保留额度,请核对支付宝账单",
                group="jarvis-spend"))
        try:
            self.chat_origin.purge_expired()
        except Exception as exc:  # noqa: BLE001 - class name only, never the message
            _origin_log("startup purge", exc)

    @property
    def upstream_host(self) -> str:
        return self.upstream.partition(":")[0]

    @property
    def upstream_port(self) -> int:
        return int(self.upstream.partition(":")[2])

    # -- forwarding ------------------------------------------------------

    def forward(
        self,
        method: str,
        upstream_path: str,
        *,
        body: bytes | None,
        content_type: str | None,
        timeout: float,
    ) -> tuple[int, dict[str, str], bytes]:
        headers = {
            "Host": "127.0.0.1:8767",
            "Origin": "http://127.0.0.1:8767",
            "Accept-Encoding": "identity",
            "Connection": "close",
        }
        if content_type:
            headers["Content-Type"] = content_type
        if body is not None:
            headers["Content-Length"] = str(len(body))

        # A read that only failed because the upstream was restarting should not
        # surface as a 502 on the watch. Second attempt is safe only for a GET -
        # there is no way to know whether a POST's body reached the upstream.
        attempts = 2 if method == "GET" else 1
        for attempt in range(attempts):
            conn = http.client.HTTPConnection(self.upstream_host, self.upstream_port, timeout=timeout)
            try:
                conn.request(method, upstream_path, body=body, headers=headers)
                response = conn.getresponse()
                payload = response.read()
                out_headers = {}
                for name in ("Content-Type", "Retry-After", "X-Voice-Engine", "X-Voice-Lang", "X-Voice-Cache"):
                    value = response.getheader(name)
                    if value is not None:
                        out_headers[name] = value
                return response.status, out_headers, payload
            except TimeoutError:
                raise GatewayError(504, "upstream_timeout")
            except (OSError, http.client.HTTPException) as exc:
                if attempt + 1 < attempts:
                    time.sleep(0.3)
                    continue
                raise GatewayError(502, "upstream_failed") from None
            finally:
                conn.close()
        raise GatewayError(502, "upstream_failed")

    def forward_stream(
        self,
        method: str,
        upstream_path: str,
        *,
        body: bytes | None,
        content_type: str | None,
        timeout: float,
    ) -> tuple[int, dict[str, str], http.client.HTTPResponse, http.client.HTTPConnection]:
        """Open an upstream SSE response and hand the caller the live object.

        The caller owns ``response``/``conn`` and must read until EOF and close
        the connection; nothing here buffers the body.
        """
        headers = {
            "Host": "127.0.0.1:8767",
            "Origin": "http://127.0.0.1:8767",
            "Accept": "text/event-stream",
            "Accept-Encoding": "identity",
            "Connection": "close",
        }
        if content_type:
            headers["Content-Type"] = content_type
        if body is not None:
            headers["Content-Length"] = str(len(body))
        conn = http.client.HTTPConnection(self.upstream_host, self.upstream_port, timeout=timeout)
        try:
            conn.request(method, upstream_path, body=body, headers=headers)
            response = conn.getresponse()
        except TimeoutError:
            conn.close()
            raise GatewayError(504, "upstream_timeout") from None
        except (OSError, http.client.HTTPException):
            conn.close()
            raise GatewayError(502, "upstream_failed") from None
        out_headers = {}
        for name in ("Content-Type", "Cache-Control"):
            value = response.getheader(name)
            if value is not None:
                out_headers[name] = value
        return response.status, out_headers, response, conn

    # -- 轨迹上报转发（协议 v2，见 docs/contracts/client-comm/TRACK_PROTOCOL.md）

    TRACK_TOKEN_KEY = "RECEIVER_TOKEN"

    def _track_token(self) -> str:
        """读接收器令牌；只从文件读，绝不写进日志或错误信息。"""
        path = Path(os.environ.get("JARVIS_TRACK_TOKEN_FILE")
                    or _site_path("/etc/jarvis/receiver_token.env"))
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                key, sep, value = line.partition("=")
                if sep and key.strip() == self.TRACK_TOKEN_KEY and value.strip():
                    return value.strip()
        except OSError:
            pass
        raise GatewayError(503, "track_receiver_unconfigured")

    def forward_track(self, body: bytes) -> tuple[int, dict[str, str], bytes]:
        """把手机发来的轨迹批次原样转给本机接收器，把它的（中文）回执原样带回。"""
        host, _, port = self.track_upstream.partition(":")
        headers = {
            "Host": self.track_upstream,
            "Origin": "http://" + self.track_upstream,
            "Accept-Encoding": "identity",
            "Connection": "close",
            "Content-Type": "application/json",
            "Content-Length": str(len(body)),
            "X-Hermes-Token": self._track_token(),
        }
        conn = http.client.HTTPConnection(host, int(port), timeout=TIMEOUTS["track"])
        try:
            conn.request("POST", "/v2/track", body=body, headers=headers)
            response = conn.getresponse()
            payload = response.read()
            out: dict[str, str] = {}
            ctype = response.getheader("Content-Type")
            if ctype:
                out["Content-Type"] = ctype
            return response.status, out, payload
        except TimeoutError:
            raise GatewayError(504, "upstream_timeout") from None
        except (OSError, http.client.HTTPException):
            raise GatewayError(502, "upstream_failed") from None
        finally:
            conn.close()

    def brain_reachable(self) -> bool:
        """Probe the upstream /api/health. Only exposed to authenticated devices."""
        try:
            conn = http.client.HTTPConnection(self.upstream_host, self.upstream_port, timeout=5)
            try:
                conn.request(
                    "GET", "/api/health",
                    headers={"Host": "127.0.0.1:8767", "Origin": "http://127.0.0.1:8767", "Connection": "close"},
                )
                return conn.getresponse().status == 200
            finally:
                conn.close()
        except (TimeoutError, OSError):
            return False

    # -- timeline trimming -----------------------------------------------

    @staticmethod
    def trim_timeline(payload: bytes, limit: int, after_id: str | None, origin: Any = None) -> bytes:
        try:
            data = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise GatewayError(502, "upstream_failed")
        entries = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            raise GatewayError(502, "upstream_failed")

        def key(value: object) -> tuple[int, object]:
            # Entry ids may be ints or strings; compare numerically when possible
            # so "5" does not sort after "50".
            try:
                return (0, int(str(value)))
            except (TypeError, ValueError):
                return (1, str(value))

        # The upstream's own source_device_id is never trusted: drop it first,
        # then add back only what the gateway matched locally.
        entries = [{k: v for k, v in e.items() if k != "source_device_id"} if isinstance(e, dict) else e
                   for e in entries]
        if origin is not None:
            # Optional, best effort: a broken origin store must never break the timeline.
            try:
                entries = origin.annotate(entries)
            except Exception as exc:  # noqa: BLE001
                _origin_log("annotate", exc)
        after = key(after_id) if after_id is not None else None
        selected: list[dict[str, Any]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            entry_id = entry.get("id")
            if after is not None and key(entry_id) <= after:
                continue
            content = str(entry.get("content", ""))
            row: dict[str, Any] = {
                "id": entry_id,
                "role": entry.get("role"),
                "content": content[:TIMELINE_CONTENT_CHARS],
            }
            if len(content) > TIMELINE_CONTENT_CHARS:
                row["truncated"] = True
            for optional in ("timestamp", "spoken", "voice", "source_channel"):
                if optional in entry:
                    row[optional] = entry[optional]
            # jarvis_proactive rows never carry a device (clients keep notifying everywhere).
            device = entry.get("source_device_id")
            if (isinstance(device, str) and DEVICE_ID_RE.fullmatch(device)
                    and entry.get("source_channel") != "jarvis_proactive"):
                row["source_device_id"] = device
            selected.append(row)
        selected = selected[-limit:]
        return json.dumps({"entries": selected}, ensure_ascii=False).encode("utf-8")


# ---------------------------------------------------------------- HTTP layer


class Handler(BaseHTTPRequestHandler):
    server_version = "jarvis-watch-gateway/1.0"
    protocol_version = "HTTP/1.1"

    def version_string(self) -> str:
        # rwg2 low: do not leak the Python version in the Server header.
        return self.server_version

    # rwg1 medium #7: a slow client must not pin a worker thread.
    timeout = 15

    # Injected by make_server.
    gateway: Gateway

    # -- helpers ---------------------------------------------------------

    def log_message(self, fmt: str, *args: object) -> None:  # noqa: A003
        # Silence the default access log: it prints the client address and path
        # with query strings. We emit our own redacted line in `_log`.
        return

    def _log(self, device_id: str, bucket: str, status: int, started: float) -> None:
        elapsed = int((time.monotonic() - started) * 1000)
        sys.stderr.write(
            "%s device=%s route=%s status=%d ms=%d\n"
            % (time.strftime("%Y-%m-%dT%H:%M:%S"), device_id or "-", bucket or "-", status, elapsed)
        )

    def _reply(self, status: int, body: bytes, content_type: str = "application/json", extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if self.close_connection:
            self.send_header("Connection", "close")
        for name, value in (extra or {}).items():
            # rwg4 low: Content-Type is already the positional argument; never
            # send it a second time.
            if name.lower() == "content-type":
                continue
            self.send_header(name, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _error(self, exc: GatewayError) -> None:
        # rwg1 critical #1: every early return happens before the request body is
        # read. Closing the connection discards the unread bytes, so a smuggled
        # second request cannot be parsed off the keep-alive stream.
        self.close_connection = True
        # `code` is added only for codes introduced after the original contract.
        coded = exc.code in NEW_CODED_ERRORS
        body = json.dumps({"error": exc.code, **({"code": exc.code} if coded else {}), **(exc.data or {})}).encode("utf-8")
        extra = dict(exc.headers or {})
        if exc.retry_after:
            extra["Retry-After"] = str(exc.retry_after)
        self._reply(exc.status, body, extra=extra or None)

    def _read_body(self, limit: int) -> bytes:
        # rwg2 medium #4: duplicate or ambiguous framing must be rejected, and
        # the connection closed (which _error does for every GatewayError).
        if self.headers.get("Transfer-Encoding"):
            raise GatewayError(400, "invalid_request")
        lengths = self.headers.get_all("Content-Length") or []
        if len(lengths) > 1:
            raise GatewayError(400, "invalid_request")

        if limit == 0:
            # rwg2 low: a GET-style route must not carry a body. Any non-empty
            # Content-Length closes the connection.
            if lengths and any((v or "").strip() not in ("", "0") for v in lengths):
                raise GatewayError(400, "invalid_request")
            return b""

        if not lengths:
            raise GatewayError(400, "invalid_request")
        raw = lengths[0]
        raw = raw.strip() if raw else raw
        # ASCII digits only: str.isdigit() also accepts '²', which int() then
        # rejects with a ValueError outside every handler.
        if not raw or not (raw.isascii() and raw.isdigit()):
            raise GatewayError(400, "invalid_request")
        # A 'Content-Length' of thousands of digits passes isdigit() but trips
        # CPython's int-conversion limit; treat it as an oversized body so the
        # client gets the documented 413 (with the limit headers) instead of a
        # 500. 20 digits already exceeds every route limit here.
        if len(raw) > 20:
            raise GatewayError(413, "body_too_large")
        try:
            length = int(raw)
        except ValueError:
            raise GatewayError(400, "invalid_request") from None
        if length < 0:
            raise GatewayError(400, "invalid_request")
        if length > limit:
            # Do not read the body: refuse before spending bandwidth.
            raise GatewayError(413, "body_too_large")
        return self.rfile.read(length) if length else b""

    def _bearer(self) -> str | None:
        value = self.headers.get("Authorization", "")
        prefix = "Bearer "
        if not value.startswith(prefix):
            return None
        return value[len(prefix):].strip() or None

    def _client_ip(self) -> str:
        # rwg2 critical: every public request arrives from nginx (127.0.0.1), so
        # the peer address is useless for per-client limiting. nginx sets
        # X-Real-IP; only trust it when the peer really is nginx. A direct
        # connection falls back to the peer address.
        peer = self.client_address[0]
        if peer in {"127.0.0.1", "::1"}:
            forwarded = (self.headers.get("X-Real-IP") or "").strip()
            if forwarded:
                # rwg3 medium #3: only a real IP address is trusted; anything
                # else falls back to the peer (so it cannot be used to forge a
                # victim's bucket).
                try:
                    ipaddress.ip_address(forwarded)
                    return forwarded
                except ValueError:
                    pass
        return peer

    # -- dispatch --------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch("PUT")

    def do_PATCH(self) -> None:  # noqa: N802
        self._dispatch("PATCH")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def _dispatch(self, method: str) -> None:
        started = time.monotonic()
        path = self.path.split("?", 1)[0]
        query = self.path.split("?", 1)[1] if "?" in self.path else ""
        device_id = ""
        device_kind = ""
        bucket = ""
        self._origin_ctx = None
        try:
            matched = match_route(method, path)
            if matched is None:
                raise GatewayError(404, "not_found")
            route, groups = matched
            bucket = route.bucket

            if route.auth:
                # rwg2 critical: only FAILURES consume the bucket, and they are
                # keyed by the real client IP (via X-Real-IP), not the shared
                # nginx peer. A successful auth costs nothing and never checks
                # the bucket, so normal traffic cannot lock itself out.
                ip = self._client_ip()
                if self.gateway.limiter.failures(ip) >= AUTH_FAIL_LIMIT:
                    raise GatewayError(429, "rate_limited")
                try:
                    device = self.gateway.devices.authenticate(self._bearer())
                except GatewayError as exc:
                    if exc.status == 401:
                        self.gateway.limiter.record_failure(ip)
                    raise
                device_id = device.device_id
                device_kind = device.kind
                self.gateway.limiter.check(device_id, bucket)

            # S3: the new client entries ride the existing capability switches.
            # Consulted here - after auth, before a single body byte is read and
            # before the upstream is touched - so a disabled switch answers the
            # same 404 capability_disabled whether or not the caller sent a body.
            capability = CAPABILITY_FOR_BUCKET.get(bucket)
            if capability is not None and not self.gateway.capabilities.enabled(capability, device_id):
                raise GatewayError(404, "capability_disabled")

            if route.upstream == "":
                # Local approval routes need the body passed to the adapter; the
                # legacy pair/login handlers read their own body and retain that
                # framing behavior.
                if bucket == "mobile_approvals":
                    # Kill switch first: the history route belongs to
                    # approval_reason_v1 and must answer 404 before any body is
                    # read or the bridge is created.
                    for pattern, capability in CAPABILITY_PATTERNS:
                        if route.pattern.pattern == pattern and not \
                                self.gateway.capabilities.enabled(capability, device_id):
                            raise GatewayError(404, "capability_disabled")
                    if query and route.pattern.pattern in (r"^/v1/mobile-approvals$", APPROVAL_DECISIONS_HISTORY_PATTERN):
                        pass
                    elif query:
                        raise GatewayError(400, "invalid_request")
                    body = self._read_body(route.body_limit)
                    status = self._local(route, groups, method, device_id, device_kind, query=query, body=body)
                elif bucket in ("recording_create", "recording_chunk",
                                "recording_control", "recording_object",
                                "recording_limits", "recording_archived"):
                    # recording_upload_v1: consulted HERE, in dispatch, before a
                    # single body byte is read and before the store is touched;
                    # the handler re-checks for defence in depth.
                    if not self.gateway.capabilities.enabled(
                            "recording_upload_v1", device_id):
                        raise GatewayError(404, "capability_disabled")
                    # The archive list takes since/limit/cursor; every other
                    # recording route answers 400 to a query of its own.
                    status = self._local(route, groups, method, device_id,
                                         device_kind, query=query)
                elif bucket.startswith("spend_"):
                    # spend_v1: consulted HERE, in dispatch, before any body
                    # byte is read and before the ledger is touched; the handler
                    # re-checks for defence in depth.
                    if not self.gateway.capabilities.enabled("spend_v1", device_id):
                        raise GatewayError(404, "capability_disabled")
                    # Spend routes carry a query (status/month/cursor); the
                    # handler reads its own body after the gate.
                    status = self._local(route, groups, method, device_id, device_kind, query=query)
                else:
                    # 公交三条路各带自己的查询串(city_id/line_id/...),
                    # 由 _bus 逐键白名单校验,不原样透传上游。
                    if query and bucket not in ("recording_status", "system_alerts") \
                            and not bucket.startswith("bus_"):
                        raise GatewayError(400, "invalid_request")
                    self._read_body(0) if route.body_limit == 0 else None
                    status = self._local(route, groups, method, device_id, device_kind, query=query)
                self._log(device_id, bucket, status, started)
                return

            # rwg1 medium #5: query strings are rebuilt per-route, never passed
            # through verbatim. Only tasks and timeline accept a query at all.
            timeline_limit, timeline_after = TIMELINE_DEFAULT_LIMIT, None
            if bucket == "tasks":
                query = self._tasks_params(query)
            elif bucket == "timeline":
                # 上游 /api/timeline 不接受任何查询串：带 ?limit=N 直接 404。
                # limit/after_id 本来就是网关在 200 之后本地裁剪用的，不下传。
                if query:
                    timeline_limit, timeline_after = self._timeline_params(query)
                query = ""
            elif query:
                raise GatewayError(400, "invalid_request")

            if bucket == "track":
                # 轨迹不上主上游：交给接收器。总开关先于读 body —— 关掉时连一个字节都不收，
                # 与 recording_upload_v1 / spend_v1 的处理保持一致。
                if not self.gateway.capabilities.enabled("track_upload_v1", device_id):
                    raise GatewayError(404, "capability_disabled")
                ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                if ctype != "application/json":
                    raise GatewayError(415, "json_required")
                body = self._read_body(route.body_limit)
                status, headers, payload = self.gateway.forward_track(body)
                self._reply(status, payload, headers.get("Content-Type", "application/json"), headers)
                self._log(device_id, bucket, status, started)
                return
            body = self._read_body(route.body_limit)
            upstream_path = route.upstream.format(**groups)
            # rwg1 medium #4: check the FINAL upstream path, normalised, not the
            # client's original /v1/... path.
            normalized = posixpath.normpath(upstream_path)
            for forbidden in FORBIDDEN_PREFIXES:
                if normalized == forbidden or normalized.startswith(forbidden + "/"):
                    raise GatewayError(404, "not_found")
            if query:
                upstream_path += "?" + query
            content_type = self.headers.get("Content-Type")

            if bucket == "chat_stream":
                body, content_type = self._validate_chat(body, device_id)
                status, headers, response, conn = self.gateway.forward_stream(
                    method, upstream_path, body=body, content_type=content_type,
                    timeout=TIMEOUTS["chat"],
                )
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", headers.get(
                        "Content-Type", "text/event-stream; charset=utf-8"))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Accel-Buffering", "no")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.close_connection = True
                    while True:
                        chunk = response.read1(4096)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    conn.close()
                self._settle_origin(status)
                self._log(device_id, bucket, status, started)
                return
            if bucket == "chat":
                body, content_type = self._validate_chat(body, device_id)
            elif bucket == "asr":
                content_type = self._validate_audio(content_type)
            elif bucket == "tts":
                self._validate_tts(body, content_type)
            elif bucket in ("tasks_write", "playback_receipts"):
                # 建任务与播报回执都是 JSON 写：请求体原样转发，但必须是 JSON
                # 对象，且上游两条端点只认裸 "application/json"（带 charset 会
                # 415），所以在网关上就归一化掉，不把这个坑留给客户端。
                self._json_object(body, content_type)
                content_type = "application/json"

            try:
                status, headers, payload = self.gateway.forward(
                    method,
                    upstream_path,
                    body=body if method == "POST" else None,
                    content_type=content_type if method == "POST" else None,
                    timeout=TIMEOUTS[bucket],
                )
            except GatewayError as exc:
                self._settle_origin(exc.status)
                raise
            except BaseException:
                # No reliable upstream outcome exists; retain only uncertain evidence.
                self._settle_origin(504)
                raise
            self._settle_origin(status)

            if bucket == "timeline" and status == 200:
                payload = Gateway.trim_timeline(payload, timeline_limit, timeline_after, self.gateway.chat_origin)
            elif bucket == "playback_receipts" and status == 404:
                # 上游没有 /api/voice/playback（旧部署）或者端点在这次发布里不
                # 存在：回执是「记一笔」的旁路，没记也不算客户端失败，所以按
                # 幂等语义回 200 + recorded:false，而不是把 404 抛给手机。
                payload = json.dumps({"ok": True, "recorded": False}).encode("utf-8")
                self._reply(200, payload)
                self._log(device_id, bucket, 200, started)
                return

            self._reply(status, payload, headers.get("Content-Type", "application/json"), headers)
            self._log(device_id, bucket, status, started)
        except GatewayError as exc:
            try:
                self._error(exc)
            except (BrokenPipeError, ConnectionResetError):
                pass
            self._log(device_id, bucket, exc.status, started)

    # -- local handlers --------------------------------------------------

    def _local(self, route: Route, groups: dict[str, str], method: str, device_id: str = "", device_kind: str = "", *, query: str = "", body: bytes | None = None) -> int:
        pattern = route.pattern.pattern
        if route.bucket == "mobile_approvals":
            return self._mobile_approvals(route, groups, method, device_id, query=query, body=body)
        if route.bucket == "rides_active":
            # Rides ride the spend switch: placing one is the same autonomous
            # money decision, so one kill switch covers both.
            if not self.gateway.capabilities.enabled("spend_v1", device_id):
                raise GatewayError(404, "capability_disabled")
            try:
                import ride_state
                ride = ride_state.read_active(
                    os.environ.get("JARVIS_WATCH_RIDES_DIR")
                    or Path(os.environ.get("JARVIS_WATCH_STATE_DIR", STATE_DIR_DEFAULT))
                    / "rides")
            except Exception:  # noqa: BLE001 - never leak a path into the reply
                raise GatewayError(503, "rides_unavailable") from None
            self._reply(200, json.dumps({"schema_version": 1, "ride": ride},
                                        ensure_ascii=False).encode("utf-8"))
            return 200

        if route.bucket == "system_alerts":
            return self._system_alerts(query)
        # S3 (2026-11-25)：新入口的本地侧处理。能力开关已在 _dispatch 查过
        # （health_backfill 也在这里再确认一次，纵深防御）。
        if route.bucket == "task_action":
            return self._task_action(groups)
        if route.bucket in ("notification_prefs", "notification_register"):
            return self._notifications(route, method, device_id)
        if route.bucket == "health_backfill":
            if not self.gateway.capabilities.enabled("health_upload_v1", device_id):
                raise GatewayError(404, "capability_disabled")
            return self._health_epoch_backfill(device_id)
        if route.bucket in ("health_write", "health_status", "health_delete"):
            # Kill switch first: a disabled capability answers 404 before any
            # body read or store access, so no database is even created.
            if not self.gateway.capabilities.enabled("health_upload_v1", device_id):
                raise GatewayError(404, "capability_disabled")
            return self._health(route, groups, method, device_id, device_kind)
        if route.bucket in ("recording_create", "recording_chunk",
                            "recording_control", "recording_object",
                            "recording_limits", "recording_archived"):
            return self._recordings(route, groups, method, device_id, query=query)
        if route.bucket.startswith("bus_"):
            # Kill switch first, same shape as the other capabilities.
            if not self.gateway.capabilities.enabled("realtime_bus_v1", device_id):
                raise GatewayError(404, "capability_disabled")
            return self._bus(route, method, query)
        if route.bucket.startswith("spend_"):
            # Kill switch first: a disabled capability answers 404 before any
            # body read or store access, so no database is even created.
            if not self.gateway.capabilities.enabled("spend_v1", device_id):
                raise GatewayError(404, "capability_disabled")
            return self._spend(route, groups, device_id, device_kind, query)
        if pattern == r"^/v1/health$":
            # Hermes 07: authenticated callers get version + brain liveness;
            # anonymous callers only see ok (no version leak).
            payload: dict[str, Any] = {"ok": True}
            token = self._bearer()
            if token:
                # rwg2 medium #3: an invalid token must count toward the failure
                # bucket; once the address is over the limit, health answers with
                # a bare ok instead of probing auth forever. rwg4 low: this bare
                # ok is an intentional degradation, not a 429 - health stays up.
                ip = self._client_ip()
                if self.gateway.limiter.failures(ip) < AUTH_FAIL_LIMIT:
                    try:
                        device = self.gateway.devices.authenticate(token)
                        # rwg3 low: a valid-token health still spends the health
                        # bucket, so health cannot be hammered for free.
                        self.gateway.limiter.check(device.device_id, "health")
                        payload["gateway_version"] = GATEWAY_VERSION
                        payload["brain_reachable"] = self.gateway.brain_reachable()
                    except GatewayError as exc:
                        if exc.status == 401:
                            self.gateway.limiter.record_failure(ip)
            self._reply(200, json.dumps(payload).encode("utf-8"))
            return 200
        if pattern == r"^/v1/pair$":
            return self._pair()
        if pattern == r"^/v1/auth/login$":
            return self._login()
        if pattern == r"^/v1/auth/watch-token$":
            return self._watch_login(device_id, device_kind)
        if pattern == r"^/v1/auth/watch-relay/(?P<challenge>J[0-9A-F]{24})$":
            if method == "POST":
                return self._watch_relay_put(groups["challenge"], device_kind)
            return self._watch_relay_take(groups["challenge"])
        if "recording" in groups:
            return self._watch_transcription(method, device_id, device_kind, groups["recording"], query=query)
        if route.bucket == "capabilities":
            return self._capabilities(device_id)
        if route.bucket == "shortcut_generate":
            self._require_shortcuts(device_id)
            return self._shortcut_generate()
        if route.bucket == "shortcut_file":
            self._require_shortcuts()
            return self._shortcut_file(groups["sid"])
        if route.bucket == "shortcut_health":
            self._require_shortcuts()
            return self._shortcut_health()
        if pattern == r"^/v1/voice/gateway$":
            return self._voice_gateway()
        if pattern == r"^/v1/devices$":
            return self._devices_list(query)
        if pattern == r"^/v1/devices/(?P<device>[A-Za-z0-9_-]+)/revoke$":
            return self._devices_revoke(groups["device"], device_id, device_kind)
        raise GatewayError(404, "not_found")

    def _mobile_approvals(self, route: Route, groups: dict[str, str], method: str, device_id: str, *, query: str, body: bytes | None) -> int:
        # approval_reason_v1: the history route answers before the bridge is
        # created, so a disabled switch never touches storage.
        if route.pattern.pattern == APPROVAL_DECISIONS_HISTORY_PATTERN:
            return self._approval_decisions_history(groups, device_id, query)
        bridge = self.gateway.mobile_approvals
        if bridge is None:
            root = Path(os.environ.get("JARVIS_DATA_ROOT", _site_path("/var/lib/jarvis/loop-data")))
            try:
                bridge = MobileApprovalBridge(root, policy_root=root, device_lookup=self.gateway.devices.authenticate)
            except OSError:
                raise GatewayError(503, "approval_bridge_unavailable") from None
            self.gateway.mobile_approvals = bridge
        try:
            if route.pattern.pattern == r"^/v1/mobile-approvals$":
                if method != "GET":
                    raise GatewayError(405, "method_not_allowed")
                params = urllib.parse.parse_qs(query, keep_blank_values=True)
                if any(key not in {"kind", "status", "limit", "cursor"} for key in params):
                    raise GatewayError(400, "invalid_request")
                for key in ("kind", "status", "limit", "cursor"):
                    if len(params.get(key, [])) > 1:
                        raise GatewayError(400, "invalid_request")
                kind = params.get("kind", [None])[0]
                status = params.get("status", [None])[0]
                rows = bridge.list_items(kind=kind, status=status)
                # Stable order before slicing: two devices paging the same list
                # must not interleave differently.
                rows.sort(key=lambda row: str(row.get("id") or ""))
                limit = 100
                if params.get("limit"):
                    raw = params["limit"][0]
                    if not raw.isdigit():
                        raise GatewayError(400, "invalid_request")
                    limit = max(1, min(int(raw), 200))
                cursor = params.get("cursor", [None])[0]
                if cursor:
                    after = cursor
                    rows = [row for row in rows if str(row.get("id") or "") > after]
                page = rows[:limit]
                payload = {
                    "approvals": page,
                    "next_cursor": str(page[-1].get("id")) if len(rows) > limit and page else None,
                }
                return self._reply_maybe_not_modified(payload)
            if route.pattern.pattern.endswith("/decision$"):
                if method != "POST" or body is None:
                    raise GatewayError(400, "invalid_request")
                try:
                    payload = json.loads(body.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    raise GatewayError(400, "invalid_request") from None
                if not isinstance(payload, dict):
                    raise GatewayError(400, "invalid_request")
                # approval_reason_v1 (contract §1): `reason` rides on reject
                # only and only while the switch is on; a disabled switch
                # refuses the field outright so old clients are untouched.
                if "reason" in payload:
                    if not self.gateway.capabilities.enabled("approval_reason_v1", device_id):
                        raise GatewayError(400, "reason_not_allowed")
                    if payload.get("decision") == "approve":
                        raise GatewayError(400, "reason_not_allowed")
                if set(payload) - {"request_id", "decision", "revision", "digest", "reason"} or not {"request_id", "decision", "revision", "digest"} <= set(payload) or type(payload.get("revision")) is not int or not isinstance(payload.get("request_id"), str) or not isinstance(payload.get("decision"), str) or not isinstance(payload.get("digest"), str):
                    raise GatewayError(400, "invalid_request")
                receipt = bridge.decide(groups["approval_id"], payload["request_id"], payload["decision"], revision=payload["revision"], digest=payload["digest"], reason=payload.get("reason"), device=self.gateway.devices.authenticate(self._bearer() or ""))
                self._reply(202 if receipt.get("status") == "accepted" else 200, json.dumps(receipt, ensure_ascii=False).encode())
                return 202 if receipt.get("status") == "accepted" else 200
            if route.pattern.pattern.startswith("^/v1/mobile-approval-decisions/"):
                receipt = bridge.receipt(groups["request_id"], device=self.gateway.devices.authenticate(self._bearer() or ""))
                self._reply(200, json.dumps(receipt, ensure_ascii=False).encode())
                return 200
            self._reply(200, json.dumps(bridge.detail(groups["approval_id"]), ensure_ascii=False).encode())
            return 200
        except BridgeError as exc:
            raise GatewayError(exc.status, exc.code, data=exc.data) from None
        except (KeyError, TypeError, ValueError):
            raise GatewayError(400, "invalid_request") from None

    def _approval_decisions_history(self, groups: dict[str, str], device_id: str, query: str) -> int:
        # approval_reason_v1: kill switch first - 404 before the bridge is
        # created, so a disabled capability never touches storage.
        if not self.gateway.capabilities.enabled("approval_reason_v1", device_id):
            raise GatewayError(404, "capability_disabled")
        params = urllib.parse.parse_qs(query, keep_blank_values=True)
        if any(key not in {"limit", "cursor"} for key in params) or len(params.get("limit", [])) > 1 or len(params.get("cursor", [])) > 1:
            raise GatewayError(400, "invalid_request")
        bridge = self.gateway.mobile_approvals
        if bridge is None:
            root = Path(os.environ.get("JARVIS_DATA_ROOT", _site_path("/var/lib/jarvis/loop-data")))
            try:
                bridge = MobileApprovalBridge(root, policy_root=root, device_lookup=self.gateway.devices.authenticate)
            except OSError:
                raise GatewayError(503, "approval_bridge_unavailable") from None
            self.gateway.mobile_approvals = bridge
        try:
            result = bridge.decision_history(
                groups["approval_id"],
                device=self.gateway.devices.authenticate(self._bearer() or ""),
                limit=params.get("limit", [None])[0],
                cursor=params.get("cursor", [None])[0])
        except BridgeError as exc:
            raise GatewayError(exc.status, exc.code, data=exc.data) from None
        self._reply(200, json.dumps(result, ensure_ascii=False).encode())
        return 200

    # -- capability flags ------------------------------------------------

    def _capabilities(self, device_id: str) -> int:
        # CLIENT_REPLY_20261111 §1: the reply is device-scoped (rollout lists)
        # and carries no secrets; _reply already sets Cache-Control: no-store.
        payload = self.gateway.capabilities.response(device_id, gateway_version())
        self._reply(200, json.dumps(payload).encode("utf-8"))
        return 200

    # -- health upload ---------------------------------------------------

    def _health_call(self, fn: Any) -> Any:
        try:
            return fn()
        except health_upload.HealthError as exc:
            raise GatewayError(exc.status, exc.code, retry_after=exc.retry_after,
                               headers=exc.headers) from None

    def _health(self, route: Route, groups: dict[str, str], method: str,
                device_id: str, device_kind: str) -> int:
        # Version negotiation happens on every health route via the contract
        # header (contract §3); no body or query carries a version.
        if self.headers.get("X-Jarvis-Contract") != health_upload.CONTRACT:
            raise GatewayError(400, "invalid_request")
        if route.bucket == "health_status":
            if "batch_id" in groups:
                receipt = self._health_call(
                    lambda: self.gateway.health.batch_receipt(device_id, groups["batch_id"]))
                if receipt is None:
                    # Same body as an unknown path: no cross-device oracle.
                    raise GatewayError(404, "not_found")
                self._reply(200, self._health_json(receipt))
                return 200
            if "deletion_id" in groups:
                receipt = self._health_call(
                    lambda: self.gateway.health.deletion_status(device_id, groups["deletion_id"]))
                if receipt is None:
                    raise GatewayError(404, "not_found")
                self._reply(200, self._health_json(receipt))
                return 200
            payload = self._health_call(lambda: self.gateway.health.sync_status(device_id))
            self._reply(200, self._health_json(payload))
            return 200
        if route.bucket == "health_write":
            body = self._health_body()
            try:
                envelope = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError):
                # RecursionError: a deeply nested body must not escape as a 500.
                raise GatewayError(400, "invalid_request") from None
            receipt = self._health_call(
                lambda: self.gateway.health.upload(device_id, device_kind, envelope))
            # A 200 that writes nothing is indistinguishable from a real commit
            # in the route log; print what the receipt actually says.
            sys.stderr.write(
                "%s health_write device=%s epoch=%s accepted=%s dup=%s rejected=%s replay=%s\n"
                % (time.strftime("%Y-%m-%dT%H:%M:%S"), device_id,
                   envelope.get("data_epoch"), receipt.get("accepted"),
                   receipt.get("duplicates"), len(receipt.get("rejected") or []),
                   receipt.get("replayed")))
            sys.stderr.flush()
            self._reply(200, self._health_json(receipt))
            return 200
        # health_delete: authorization before the payload (contract §6).
        if device_kind != "phone":
            raise GatewayError(403, "forbidden")
        body = self._read_body(health_upload.MAX_DELETE_BODY_BYTES)
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            # Deeply nested JSON must be a 400 here too, not a 500.
            raise GatewayError(400, "invalid_request") from None
        receipt, is_new = self._health_call(
            lambda: self.gateway.health.request_deletion(device_id, payload))
        status = 202 if is_new else 200
        self._reply(status, self._health_json(receipt))
        return status

    @staticmethod
    def _health_json(payload: Any) -> bytes:
        return json.dumps(payload, ensure_ascii=False,
                          separators=(",", ":")).encode("utf-8")

    # -- spend approval ---------------------------------------------------

    def _spend(self, route: Route, groups: dict[str, str],
               device_id: str, device_kind: str, query: str) -> int:
        # The capability gate already ran in _local, so the body is read here,
        # after the switch, never before it.
        payload: Any = None
        if route.bucket in ("spend_challenge", "spend_enroll_challenge"):
            # No meaningful body, but the iOS client sends a JSON skeleton;
            # read and discard it, like devices/revoke.
            self._read_body(route.body_limit)
        elif route.bucket in ("spend_decision", "spend_enroll",
                              "spend_settlement"):
            try:
                payload = json.loads(self._read_body(route.body_limit).decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                raise GatewayError(400, "invalid_request") from None
        try:
            result, status = self.gateway.spend.handle(
                route.bucket, groups, device_id, device_kind, query, payload)
        except spend_ledger.SpendError as exc:
            raise GatewayError(exc.status, exc.code, retry_after=exc.retry_after,
                               headers=exc.headers, data=exc.data) from None
        self._reply(status, self._health_json(result))
        return status

    def _health_body(self) -> bytes:
        # The contract's 413 must carry the X-Max-* limits and stay readable
        # by a mid-upload client. Bodies up to the 2 MiB drain bound are read
        # (bounded), then refused; beyond it the gateway refuses before
        # reading, like every other body-limited route.
        drain = 2 * health_upload.MAX_BODY_BYTES
        lengths = self.headers.get_all("Content-Length") or []
        if len(lengths) == 1:
            raw = lengths[0].strip()
            if raw.isascii() and raw.isdigit():
                # A hundreds-of-digits length passes isdigit() but trips
                # CPython's int-conversion limit; call it oversized instead of
                # letting a ValueError become a 500.
                if len(raw) > 20 or int(raw) > drain:
                    raise GatewayError(413, "body_too_large",
                                       headers=dict(health_upload.LIMIT_HEADERS))
        body = self._read_body(drain)
        if len(body) > health_upload.MAX_BODY_BYTES:
            raise GatewayError(413, "body_too_large",
                               headers=dict(health_upload.LIMIT_HEADERS))
        return body

    def _require_shortcuts(self, device_id: str = "") -> None:
        # shortcuts_v1 kill switch: a refusal must be byte-identical to an
        # unknown path (same GatewayError(404, "not_found")), raised before
        # any studio side effect - no LLM call, no signing, no store read,
        # no anonymous-limit spend. Anonymous routes carry no device id, so
        # rollout/shadow read as closed; only a full "on" serves them.
        if not self.gateway.capabilities.enabled("shortcuts_v1", device_id):
            raise GatewayError(404, "not_found")

    # -- shortcut studio -------------------------------------------------

    def _studio_error(self, exc: Any) -> int:
        extra = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
        self._reply(exc.status, json.dumps(exc.body(), ensure_ascii=False).encode("utf-8"),
                    "application/json; charset=utf-8", extra)
        return int(exc.status)

    def _shortcut_generate(self) -> int:
        body = self._read_body(LIMIT_SHORTCUT)
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise GatewayError(400, "invalid_request") from None
        if not isinstance(payload, dict):
            raise GatewayError(400, "invalid_request")
        prompt, name = payload.get("prompt"), payload.get("name")
        if not isinstance(prompt, str) or not prompt.strip() or not (name is None or isinstance(name, str)):
            raise GatewayError(400, "invalid_request")
        # r11: optional DingTalk corp id for multi-org users. Absent key keeps
        # the r10 behavior byte-identical; the studio validates the charset.
        corp_id = payload.get("corp_id")
        if corp_id is not None and not isinstance(corp_id, str):
            raise GatewayError(400, "invalid_request")
        try:
            result = self.gateway.shortcuts.generate(prompt, name, corp_id)
        except shortcut_studio.StudioError as exc:
            return self._studio_error(exc)
        except Exception:  # noqa: BLE001 - never leak internals to the client
            sys.stderr.write("%s shortcut generate failed\n" % time.strftime("%Y-%m-%dT%H:%M:%S"))
            return self._studio_error(shortcut_studio.StudioError(
                500, "internal", shortcut_studio.MSG_INTERNAL))
        self._reply(200, json.dumps(result, ensure_ascii=False).encode("utf-8"),
                    "application/json; charset=utf-8")
        return 200

    def _anon_limit(self, bucket: str, *, consume: bool = True) -> None:
        try:
            self.gateway.anon_limiter.check(self._client_ip(), bucket, RATE_LIMITS[bucket], consume=consume)
        except shortcut_studio.StudioError as exc:
            raise GatewayError(429, "rate_limited", retry_after=exc.retry_after) from None

    def _shortcut_file(self, sid: str) -> int:
        self._anon_limit("shortcut_file")
        self._anon_limit("shortcut_file_miss", consume=False)
        data = self.gateway.shortcuts.store.get(sid)
        if data is None:
            self._anon_limit("shortcut_file_miss")
            self._reply(404, json.dumps({"error": "文件已过期，请重新生成"}, ensure_ascii=False).encode("utf-8"),
                        "application/json; charset=utf-8")
            return 404
        self._reply(200, data, "application/octet-stream", {
            "Content-Disposition": 'attachment; filename="jarvis.shortcut"',
            "X-Content-Type-Options": "nosniff",
        })
        return 200

    def _shortcut_health(self) -> int:
        self._anon_limit("shortcut_health")
        self._reply(200, json.dumps(self.gateway.shortcuts.health()).encode("utf-8"))
        return 200

    def _reply_maybe_not_modified(self, payload: dict, status: int = 200) -> int:
        """Send a body with an ETag, or a bare 304 when the client already has it."""
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        etag = '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
        if (self.headers.get("If-None-Match") or "").strip() == etag:
            self._reply(304, b"", "application/json", {"ETag": etag})
            return 304
        self._reply(status, body, "application/json", {"ETag": etag})
        return status

    def _system_alerts(self, query: str) -> int:
        """GET /v1/system-alerts — 客户端内告警台的服务端增量源。

        读取 ``<data_root>/system-alerts.jsonl``（Bark 推送方也会写同一账本），
        只允许 ``since``/``limit`` 两个查询键；按追加顺序分页，回包恒带
        ``alerts``/``next_cursor``/``has_more``/``cursor_reset``。账本不存在是空页；
        账本存在却读不出可信内容回 503，不能伪装成空页让客户端以为已读完。
        """
        # 自己解析查询串：parse_qs 会把 "+" 当空格，游标必须原样往返。
        # 约定：空格必须编成 %20（iOS URLComponents 即如此），"+" 一律按字面处理；
        # 按表单编码把空格写成 "+" 的第三方客户端不在支持范围。
        params: dict[str, str] = {}
        for part in query.split("&") if query else []:
            key, sep, value = part.partition("=")
            if not sep or key not in ("limit", "since") or key in params:
                raise GatewayError(400, "invalid_request")
            try:
                params[key] = urllib.parse.unquote(value, errors="strict")
            except UnicodeDecodeError:
                raise GatewayError(400, "invalid_request") from None
        limit_raw = params.get("limit", "30")
        # 长度先挡：超过 4300 位的数字串 int() 会抛 ValueError，连接直接断掉而不是回 400。
        if not (limit_raw.isascii() and limit_raw.isdigit()) or len(limit_raw) > 6:
            raise GatewayError(400, "invalid_request")
        limit = max(1, min(int(limit_raw), 100))
        since = params.get("since") or None
        root = Path(os.environ.get("JARVIS_DATA_ROOT", _site_path("/var/lib/jarvis/loop-data")))
        import system_alerts

        try:
            body = system_alerts.page(root, since=since, limit=limit)
        except system_alerts.SystemAlertsUnavailable:
            # 读坏账回 503：200 空页会让手机误判「已追平」并停在旧游标。
            raise GatewayError(503, "system_alerts_unavailable") from None
        self._reply(200, json.dumps(body, ensure_ascii=False).encode("utf-8"))
        return 200

    # -- S3 (2026-11-25)：记忆 / 任务动作 / 通知偏好 / 健康补传 --------------

    @staticmethod
    def _json_bytes(payload: Any) -> bytes:
        return json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def _json_object(self, body: bytes, content_type: str | None = None) -> dict[str, Any]:
        """严格读一个 JSON 对象体：类型不对 415，内容不对 400（中文人话）。"""
        if content_type is not None:
            base = content_type.split(";", 1)[0].strip().lower()
            if base != "application/json":
                raise GatewayError(415, "json_required")
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise GatewayError(400, "invalid_request",
                               data={"message": "请求体必须是 JSON 对象。"}) from None
        if not isinstance(payload, dict):
            raise GatewayError(400, "invalid_request",
                               data={"message": "请求体必须是 JSON 对象。"})
        return payload

    # -- 任务动作 ----------------------------------------------------------

    def _task_action(self, groups: dict[str, str]) -> int:
        """POST /v1/tasks/{task}/actions：只认 cancel / retry，且如实回 501。

        上游 packaging/web_server.py 只有 GET /api/tasks/<id>、GET
        /api/tasks/background 和 POST /api/tasks/chain-<64hex>/resume，**没有**
        对 t-<12hex> 的取消或重试端点。所以这里不假装成功：动作名合法时回
        501 not_implemented + 中文说明，什么都不改。
        """
        payload = self._json_object(self._read_body(LIMIT_TASK_ACTION))
        if set(payload) != {"action"} or not isinstance(payload.get("action"), str):
            raise GatewayError(400, "invalid_request",
                               data={"message": '任务动作只接受 {"action":"cancel"} 或 {"action":"retry"}。'})
        action = payload["action"]
        if action not in ("cancel", "retry"):
            raise GatewayError(400, "invalid_request",
                               data={"message": "任务动作只支持 cancel（取消）与 retry（重试）。"})
        task = groups["task"]
        action_label = "取消" if action == "cancel" else "重试"
        sys.stderr.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} "
                         f"task_action not_implemented action={action} task={task}\n")
        raise GatewayError(501, "not_implemented", data={
            "message": f"任务{action_label}还没接到引擎：服务端没有{action_label}端点，"
                       f"这次请求没有改动任何任务。",
            "task": task,
            "action": action,
        })

    # -- 通知偏好 / 推送 token（本地存储，未接引擎） ------------------------

    @staticmethod
    def _notification_prefs(document: dict[str, Any]) -> dict[str, Any]:
        """把本地文档补齐成契约形状；缺什么用默认值，脏值也退回默认值。"""
        enabled = document.get("enabled")
        quiet = document.get("quiet_hours")
        channels = document.get("channels")
        quiet = quiet if isinstance(quiet, dict) else {}
        channels = channels if isinstance(channels, dict) else {}
        start = quiet.get("start")
        end = quiet.get("end")
        level = document.get("level")
        digest = document.get("digest_frequency")
        private = document.get("private_preview")
        resolved_enabled = enabled if isinstance(enabled, bool) else NOTIFICATION_DEFAULTS["enabled"]
        return {
            "enabled": resolved_enabled,
            # The phone's contract (C1 §3) names the same setting `level`.
            "level": level if isinstance(level, str) and level
                     else ("off" if resolved_enabled is False else "all"),
            "digest_frequency": digest if isinstance(digest, str) and digest else "daily",
            "private_preview": private if isinstance(private, bool) else True,
            "provider_configured": isinstance(document.get("provider_configured"), bool)
                                   and document["provider_configured"],
            "quiet_hours": {
                "start": start if isinstance(start, str) and HHMM_RE.fullmatch(start)
                         else NOTIFICATION_DEFAULTS["quiet_hours"]["start"],
                "end": end if isinstance(end, str) and HHMM_RE.fullmatch(end)
                       else NOTIFICATION_DEFAULTS["quiet_hours"]["end"],
            },
            "channels": {
                key: channels.get(key) if isinstance(channels.get(key), bool)
                else NOTIFICATION_DEFAULTS["channels"][key]
                for key in ("bark", "inapp")
            },
        }

    def _notifications(self, route: Route, method: str, device_id: str) -> int:
        """通知偏好（GET/PUT）与推送 token 注册（POST），全部本地存储。"""
        if route.bucket == "notification_register":
            return self._notification_register(device_id)
        store = _notification_prefs_document()
        if method == "GET":
            document = store.read()
            payload = self._notification_prefs(document)
            updated = document.get("updated_at")
            payload["updated_at"] = updated if isinstance(updated, str) else None
            self._reply(200, self._json_bytes(payload))
            return 200

        body = self._json_object(self._read_body(LIMIT_NOTIFY_PREFS))
        unknown = set(body) - {"enabled", "quiet_hours", "channels",
                               "level", "digest_frequency", "private_preview"}
        if unknown:
            raise GatewayError(400, "invalid_request",
                               data={"message": "通知偏好只接受 enabled/quiet_hours/channels 三个字段。"})
        changes: dict[str, Any] = {}
        if "enabled" in body:
            if not isinstance(body["enabled"], bool):
                raise GatewayError(400, "invalid_request",
                                   data={"message": "enabled 只能是 true 或 false。"})
            changes["enabled"] = body["enabled"]
        if "level" in body:
            level = body["level"]
            if not isinstance(level, str) or level not in ("off", "all", "important"):
                raise GatewayError(400, "invalid_request",
                                   data={"message": "level 只能是 off / important / all。"})
            changes["level"] = level
            changes["enabled"] = level != "off"
        if "digest_frequency" in body:
            digest = body["digest_frequency"]
            if not isinstance(digest, str) or digest not in ("off", "daily", "weekly"):
                raise GatewayError(400, "invalid_request",
                                   data={"message": "digest_frequency 只能是 off / daily / weekly。"})
            changes["digest_frequency"] = digest
        if "private_preview" in body:
            if not isinstance(body["private_preview"], bool):
                raise GatewayError(400, "invalid_request",
                                   data={"message": "private_preview 只能是 true 或 false。"})
            changes["private_preview"] = body["private_preview"]
        if "quiet_hours" in body:
            quiet = body["quiet_hours"]
            if isinstance(quiet, str):
                parts = quiet.split("-")
                if len(parts) != 2:
                    raise GatewayError(400, "invalid_request",
                                       data={"message": "quiet_hours 要写成 HH:MM-HH:MM。"})
                quiet = {"start": parts[0].strip(), "end": parts[1].strip()}
            if not isinstance(quiet, dict) or set(quiet) - {"start", "end"}:
                raise GatewayError(400, "invalid_request",
                                   data={"message": "quiet_hours 只接受 start/end 两个 HH:MM 时刻。"})
            for value in quiet.values():
                if not isinstance(value, str) or not HHMM_RE.fullmatch(value):
                    raise GatewayError(400, "invalid_request",
                                       data={"message": "quiet_hours 的时刻必须是 HH:MM（24 小时制）。"})
            changes["quiet_hours"] = dict(quiet)
        if "channels" in body:
            channels = body["channels"]
            if not isinstance(channels, dict) or set(channels) - {"bark", "inapp"}:
                raise GatewayError(400, "invalid_request",
                                   data={"message": "channels 只接受 bark/inapp 两个开关。"})
            for value in channels.values():
                if not isinstance(value, bool):
                    raise GatewayError(400, "invalid_request",
                                       data={"message": "channels 的开关只能是 true 或 false。"})
            changes["channels"] = dict(channels)
        if not changes:
            raise GatewayError(400, "invalid_request",
                               data={"message": "这次请求没有带任何要改的偏好。"})

        def apply(document: dict[str, Any]) -> dict[str, Any]:
            merged = self._notification_prefs(document)
            if "enabled" in changes:
                merged["enabled"] = changes["enabled"]
            if "quiet_hours" in changes:
                merged["quiet_hours"].update(changes["quiet_hours"])
            if "channels" in changes:
                merged["channels"].update(changes["channels"])
            if "level" in changes:
                merged["level"] = changes["level"]
            if "digest_frequency" in changes:
                merged["digest_frequency"] = changes["digest_frequency"]
            if "private_preview" in changes:
                merged["private_preview"] = changes["private_preview"]
            document["schema_version"] = 1
            document["enabled"] = merged["enabled"]
            document["quiet_hours"] = merged["quiet_hours"]
            document["channels"] = merged["channels"]
            document["level"] = merged["level"]
            document["digest_frequency"] = merged["digest_frequency"]
            document["private_preview"] = merged["private_preview"]
            document["updated_at"] = _now_iso()
            merged["updated_at"] = document["updated_at"]
            return merged

        merged = store.update(apply)
        self._reply(200, self._json_bytes(merged))
        return 200

    def _notification_register(self, device_id: str) -> int:
        """POST /v1/notifications/register：存设备推送 token（本地，去重，最多 10 条）。"""
        payload = self._json_object(self._read_body(LIMIT_NOTIFY_REGISTER))
        unknown = set(payload) - {"token", "platform"}
        if unknown:
            raise GatewayError(400, "invalid_request",
                               data={"message": "注册只接受 token 与 platform 两个字段。"})
        token = payload.get("token")
        if (not isinstance(token, str) or not 8 <= len(token.strip()) <= 512
                or any(ch.isspace() or ord(ch) < 0x20 for ch in token)):
            raise GatewayError(400, "invalid_request",
                               data={"message": "推送 token 必须是 8~512 个可见字符。"})
        platform = payload.get("platform", "ios")
        if not isinstance(platform, str) or not platform.strip() or len(platform) > 32:
            raise GatewayError(400, "invalid_request",
                               data={"message": "platform 必须是 32 个字符以内的短标识。"})
        token = token.strip()
        store = _push_tokens_document()

        def upsert(document: dict[str, Any]) -> int:
            rows = [row for row in document.get("tokens") or [] if isinstance(row, dict)]
            # 同一个 token 只留最新一条：重装/重注册不会让列表被自己挤满。
            rows = [row for row in rows if row.get("token") != token]
            rows.append({"token": token, "platform": platform.strip(),
                         "device_id": device_id, "registered_at": _now_iso()})
            document["schema_version"] = 1
            document["tokens"] = rows[-NOTIFICATION_MAX_TOKENS:]
            return len(document["tokens"])

        count = store.update(upsert)
        self._reply(200, self._json_bytes({"ok": True, "count": count}))
        return 200

    # -- 健康补传下限（S1 的 lower_collection_not_before） -------------------

    def _health_epoch_backfill(self, device_id: str) -> int:
        """POST /v1/health/epoch-backfill：把健康上传的采集下限往前调。

        S1 会提供 ``health_upload.lower_collection_not_before(root, before=,
        reason=, actor=)``；它落地后这里不用改。函数还没落地时如实回 501，
        绝不让客户端以为下限已经调过（它决定了用户在手机上能不能补更早的历史）。
        """
        payload = self._json_object(self._read_body(LIMIT_HEALTH_BACKFILL))
        unknown = set(payload) - {"before", "reason"}
        if unknown:
            raise GatewayError(400, "invalid_request",
                               data={"message": '只接受 {"before": "<ISO 时间>", "reason": "<为什么>"}。'})
        before = payload.get("before")
        if not isinstance(before, str) or health_upload.parse_rfc3339(before) is None:
            raise GatewayError(400, "invalid_request",
                               data={"message": "before 必须是带时区的 ISO8601 时间，例如 2026-01-01T00:00:00Z。"})
        reason = payload.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise GatewayError(400, "invalid_request",
                               data={"message": "reason 必填：一句话说明为什么要往前补。"})
        if len(reason) > 500:
            raise GatewayError(400, "invalid_request",
                               data={"message": "reason 最多 500 个字。"})
        # TODO(S1, 2026-11-25): health_upload.lower_collection_not_before 由 S1 提供；
        # 落地后本调用点无需改动（只降不升、epoch+1、审计都由它负责）。还没落地时
        # 如实回 501，不允许假装成功。
        lower = getattr(health_upload, "lower_collection_not_before", None)
        if lower is None:
            raise GatewayError(501, "not_implemented", data={
                "message": "服务端还没接上「健康补传下限」调整能力，这次没有改动任何数据；"
                           "等引擎升级（S1）后再补。",
            })
        try:
            # 直接交网关自己那个 HealthUpload：它与上传路径共用同一把锁，
            # 于是「调下限」和「收记录」不会互相插队。
            result = lower(self.gateway.health, before=before,
                           reason=reason.strip(), actor=device_id or "unknown")
        except health_upload.HealthError as exc:
            # code 是客户端解码的冻结词表，message 是给运维看的中文原因：
            # 前者进回包，后者只进日志（契约里不许塞 message）。
            if exc.message:
                sys.stderr.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} "
                                 f"health_backfill refused code={exc.code} {exc.message}\n")
            raise GatewayError(exc.status, exc.code, retry_after=exc.retry_after,
                               headers=exc.headers) from None
        except ValueError:
            raise GatewayError(400, "invalid_request",
                               data={"message": "补传下限没有改动：参数不被接受"
                                                "（只能往前调，且必须是过去的时间）。"}) from None
        if not isinstance(result, dict):
            raise GatewayError(502, "upstream_failed", data={
                "message": "引擎返回的补传结果无法解析，这次是否生效请以 /v1/health/sync-status 为准。"})
        self._reply(200, self._json_bytes(result))
        return 200

    def _voice_gateway(self) -> int:
        token = self._bearer()
        if not token:
            raise GatewayError(401, "unauthenticated")
        now = int(time.time())
        primary = _public_voice_url(
            os.environ.get("JARVIS_VOICE_GATEWAY_URL") or DEFAULT_VOICE_GATEWAY_URL)
        if primary is None:
            # An illegal primary must never be handed to a remote client as a
            # usable route: fail loudly instead of pointing at the LAN.
            raise GatewayError(503, "voice_gateway_unavailable")
        fallbacks: list[str] = []
        seen = {primary}
        env_fallbacks = os.environ.get("JARVIS_VOICE_GATEWAY_FALLBACKS", "")
        for builtin in (DEFAULT_VOICE_GATEWAY_FALLBACK,):
            if builtin and builtin not in seen:
                seen.add(builtin)
                fallbacks.append(builtin)
        for item in env_fallbacks.split(","):
            url = _public_voice_url(item.strip())
            if url is not None and url not in seen:
                seen.add(url)
                fallbacks.append(url)
        payload = {
            "gateway_url": primary,
            "fallback_urls": fallbacks,
            "token": token,
            "expires_at": now + 365 * 86400,
            "protocol": "duplex-v1.1",
            "auth": "device_token",
        }
        self._reply(200, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        return 200

    def _devices_list(self, query: str = "") -> int:
        """CLIENT P0-7: tombstones + a cheap 304 when nothing changed.

        A revoked device is a deletion from the phone's point of view, and a
        client that only ever sees the current list can never tell "gone" from
        "not fetched yet". So the ids of revoked devices ride along as
        `deleted_ids`, and the whole reply carries an ETag: polling with
        If-None-Match costs a 304 and no body.
        """
        if query:
            raise GatewayError(400, "invalid_request")
        rows = []
        deleted: list[str] = []
        for device in self.gateway.devices.list_devices():
            revoked = device.revoked_at is not None
            if revoked:
                deleted.append(device.device_id)
            rows.append(
                {
                    "id": device.device_id,
                    "name": device.name,
                    "kind": device.kind,
                    "last_seen": device.last_seen or device.created_at,
                    "revoked": revoked,
                    "last_seen_persisted": False,
                }
            )
        payload = {"devices": rows, "deleted_ids": deleted}
        return self._reply_maybe_not_modified(payload)

    def _devices_revoke(self, target: str, actor: str, actor_kind: str) -> int:
        # rwg2 high #2: a watch token must not be able to revoke a phone. Only a
        # phone may revoke another device. Self-revoke stays 400; the server-side
        # `watch_gateway.py revoke` command is the un-fenced fallback.
        if target == actor:
            # Distinct code so clients can tell "this is me" from a malformed
            # request instead of guessing from a bare 400.
            raise GatewayError(400, "self_revoke_forbidden")
        if actor_kind != "phone":
            raise GatewayError(403, "forbidden")
        if not self.gateway.devices.revoke(target):
            raise GatewayError(404, "not_found")
        # Audit: who revoked whom, never a token.
        sys.stderr.write(
            "%s revoke actor=%s target=%s\n"
            % (time.strftime("%Y-%m-%dT%H:%M:%S"), actor, target)
        )
        self._reply(200, json.dumps({"revoked": target}).encode("utf-8"))
        return 200

    @staticmethod
    def _tasks_params(query: str) -> str:
        status = "all"
        limit = 20
        for part in query.split("&"):
            if not part:
                continue
            key, _, value = part.partition("=")
            if key == "status":
                if value not in {"active", "done", "all"}:
                    raise GatewayError(400, "invalid_request")
                status = value
            elif key == "limit":
                try:
                    limit = int(value)
                except ValueError:
                    raise GatewayError(400, "invalid_request")
                if not (1 <= limit <= 50):
                    raise GatewayError(400, "invalid_request")
            else:
                # rwg1 medium #5: strict whitelist, not "ignore the rest".
                raise GatewayError(400, "invalid_request")
        return urllib.parse.urlencode({"status": status, "limit": limit})

    def _login(self) -> int:
        """Owner login: verifies the sir-auth htpasswd and mints a device token."""
        body = self._read_body(LIMIT_LOGIN)
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise GatewayError(400, "invalid_request")
        if not isinstance(payload, dict) or set(payload) - {"username", "password", "device_name", "device_kind"}:
            raise GatewayError(400, "invalid_request")
        username = payload.get("username")
        password = payload.get("password")
        device_kind = payload.get("device_kind", "phone")
        if device_kind not in ("phone", "watch"):
            raise GatewayError(400, "invalid_request")
        default_name = "Apple Watch" if device_kind == "watch" else "iPhone"
        device_name = payload.get("device_name") or default_name
        if (not isinstance(username, str) or not isinstance(password, str)
                or not isinstance(device_name, str)):
            raise GatewayError(400, "invalid_request")
        username = username.strip()
        if not username or len(username) > 64 or not password or len(password) > 512 or "\x00" in password:
            raise GatewayError(401, "invalid_credentials")
        device_name = "".join(ch for ch in device_name if ch.isprintable())[:64] or default_name
        ip = self._client_ip()
        if self.gateway.login_throttle.blocked(ip):
            raise GatewayError(429, "rate_limited", LOGIN_FAIL_WINDOW)
        if not self.gateway.accounts.verify(username, password):
            self.gateway.login_throttle.record(ip)
            raise GatewayError(401, "invalid_credentials")
        self.gateway.login_throttle.clear(ip)
        token = secrets.token_urlsafe(32)
        device_id = device_kind + "-" + secrets.token_hex(4)
        self.gateway.devices.add_device(device_id=device_id, name=device_name, kind=device_kind, token=token)
        # One physical device per kind: retire earlier tokens so the trust list
        # reflects real hardware instead of every past login. A second device of
        # the same kind would have to log in again after this one.
        retired = self._retire_previous(device_kind, keep=device_id)
        # Audit line carries the account and device, never the password or token.
        sys.stderr.write(
            "%s login user=%s device=%s retired=%d\n"
            % (time.strftime("%Y-%m-%dT%H:%M:%S"), username, device_id, retired)
        )
        self._reply(
            200,
            json.dumps(
                {"device_id": device_id, "device_kind": device_kind, "token": token, "user": username},
                ensure_ascii=False,
            ).encode("utf-8"),
        )
        return 200

    def _retire_previous(self, kind: str, *, keep: str) -> int:
        """Revoke other live tokens of the same kind; returns how many were retired."""
        retired = 0
        for device in self.gateway.devices.list_devices():
            if device.kind == kind and device.device_id != keep and device.revoked_at is None:
                if self.gateway.devices.revoke(device.device_id):
                    retired += 1
        return retired

    def _watch_transcription(self, method: str, device_id: str, device_kind: str, recording: str, query: str = "") -> int:
        # recording_upload_v1 carve-out: a recording created through the new
        # POST /v1/recordings chain (i.e. present in the new store for THIS
        # device) is served by the new state machine - GET answers the §5
        # shape, POST is refused 409 recording_closed (a chunked upload does
        # not take whole-body submits). Everything else, including every call
        # while the switch is off, keeps the legacy watch-only flow untouched.
        if self.gateway.capabilities.enabled("recording_upload_v1", device_id) \
                and self.gateway.recordings.exists(device_id, recording):
            if method != "GET":
                raise GatewayError(409, "recording_closed")
            return self._recording_transcription(device_id, recording, query)
        if query:
            # Legacy behaviour, byte for byte: no query is accepted here.
            raise GatewayError(400, "invalid_request")
        if device_kind != "watch":
            raise GatewayError(403, "forbidden")
        audio = None
        if method == "POST":
            if self.headers.get_content_type() != "audio/mp4":
                raise GatewayError(415, "unsupported_media")
            audio = self._read_body(LIMIT_ASR)
            if len(audio) < 12 or audio[4:8] != b"ftyp":
                raise GatewayError(400, "invalid_audio")
        try:
            state = self.gateway.watch_minutes.get(device_id, recording, audio)
        except MinutesError as exc:
            raise GatewayError(exc.status, exc.code) from None
        self._reply(200, json.dumps(state, ensure_ascii=False).encode("utf-8"))
        return 200

    # -- recording upload ------------------------------------------------

    def _recording_error(self, exc: "recording_upload.RecordingError") -> NoReturn:
        # The route log shows only the status, and every 409 looks identical
        # there; the code is what tells recording_conflict from upload_expired.
        # It is client-visible anyway (the response body carries it), so putting
        # it in the service log leaks nothing.
        sys.stderr.write("%s route=recording error=%s status=%s\n" % (
            time.strftime("%Y-%m-%dT%H:%M:%S"), exc.code, exc.status))
        sys.stderr.flush()
        raise GatewayError(exc.status, exc.code, retry_after=exc.retry_after,
                           headers=exc.headers) from None

    def _bus(self, route: Route, method: str, query: str) -> int:
        """realtime_bus_v1 的三条路由；规则全在 chelaile_bus 适配层。"""
        if method != "GET":
            raise GatewayError(405, "method_not_allowed")
        params = urllib.parse.parse_qs(query, keep_blank_values=True)
        if any(len(values) > 1 for values in params.values()):
            raise GatewayError(400, "invalid_request")
        root = Path(os.environ.get("JARVIS_WATCH_STATE_DIR", STATE_DIR_DEFAULT))
        try:
            if route.bucket == "bus_config":
                if any(key not in {"source"} for key in params):
                    raise GatewayError(400, "invalid_request")
                source = (params.get("source") or [chelaile_bus.DEFAULT_SOURCE])[0]
                payload = chelaile_bus.bus_config(root, source=source)
            elif route.bucket == "bus_lines":
                if any(key not in {"city_id"} for key in params):
                    raise GatewayError(400, "invalid_request")
                city_id = (params.get("city_id") or ["366"])[0]
                if not city_id.isdigit():
                    raise GatewayError(400, "invalid_request")
                payload = chelaile_bus.bus_lines(root, city_id)
            else:
                allowed = {"city_id", "line_id", "line_name", "direction",
                           "line_no", "target_order", "station_name",
                           "next_station_name"}
                if any(key not in allowed for key in params):
                    raise GatewayError(400, "invalid_request")
                city_id = (params.get("city_id") or ["366"])[0]
                if not city_id.isdigit():
                    raise GatewayError(400, "invalid_request")
                payload = chelaile_bus.bus_snapshot(params, city_id=city_id)
        except chelaile_bus.UpstreamError as exc:
            raise GatewayError(exc.status, exc.code) from None
        self._reply(200, json.dumps(payload, ensure_ascii=False).encode())
        return 200

    def _recordings(self, route: Route, groups: dict[str, str], method: str,
                    device_id: str, *, query: str = "") -> int:
        """Thin handler for the five recording_upload_v1 routes; every rule
        lives in recording_upload.RecordingUpload."""
        # Kill switch first: 404 before the body is read or the store is
        # touched, same shape as an unknown path plus the disabled code.
        if not self.gateway.capabilities.enabled("recording_upload_v1", device_id):
            raise GatewayError(404, "capability_disabled")
        store = self.gateway.recordings
        if route.bucket == "recording_archived":
            # The phone's delete list. Informational like limits, so no contract
            # header is demanded; a bad query is still a 400.
            if method != "GET":
                raise GatewayError(405, "method_not_allowed")
            params = urllib.parse.parse_qs(query, keep_blank_values=True)
            if any(key not in {"since", "limit", "cursor"} for key in params) or \
                    any(len(values) > 1 for values in params.values()):
                raise GatewayError(400, "invalid_request")
            since = params.get("since", [None])[0]
            if since and not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", since):
                raise GatewayError(400, "invalid_request")
            raw_limit = params.get("limit", ["100"])[0]
            if not raw_limit.isdigit():
                raise GatewayError(400, "invalid_request")
            payload = store.archived_since(device_id, since,
                                           max(1, min(int(raw_limit), 200)),
                                           params.get("cursor", [None])[0])
            self._reply(200, json.dumps(payload, ensure_ascii=False).encode())
            return 200

        if route.bucket == "recording_limits":
            # Informational, and deliberately reachable before a client knows
            # the contract header: that is the point of publishing limits.
            if method != "GET":
                raise GatewayError(405, "method_not_allowed")
            self._reply(200, json.dumps(store.limits(), ensure_ascii=False).encode())
            return 200
        # Version negotiation is header-only (contract §2), checked before
        # the body too.
        if self.headers.get("X-Jarvis-Contract") != recording_upload.CONTRACT:
            raise GatewayError(400, "invalid_request")
        body = self._read_body(route.body_limit)
        try:
            if route.bucket == "recording_create":
                status, payload = store.create(device_id, body)
            elif route.bucket == "recording_chunk":
                status, payload = store.put_chunk(
                    device_id, groups["recording"], int(groups["index"]), body,
                    self.headers.get("X-Upload-Session-Id"),
                    self.headers.get("Content-Range"),
                    self.headers.get("X-Chunk-SHA256"),
                    self.headers.get("Content-Type"))
            elif route.bucket == "recording_object":
                status, payload = store.status(device_id, groups["recording"])
            elif method == "POST":
                status, payload = store.complete(device_id, groups["recording"], body)
            else:
                status, payload = store.delete(device_id, groups["recording"], body)
        except recording_upload.RecordingError as exc:
            self._recording_error(exc)
        self._reply(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        return status

    def _recording_transcription(self, device_id: str, recording: str,
                                 query: str) -> int:
        """GET /v1/recordings/{id}/transcription for a new-chain recording.
        The capability switch and the store lookup already happened in
        _watch_transcription; this is the §5 response, side-effect free."""
        if self.headers.get("X-Jarvis-Contract") != recording_upload.CONTRACT:
            raise GatewayError(400, "invalid_request")
        try:
            status, payload = self.gateway.recordings.transcription(
                device_id, recording, query)
        except recording_upload.RecordingError as exc:
            self._recording_error(exc)
        self._reply(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        return status

    def _watch_relay_put(self, challenge: str, device_kind: str) -> int:
        if device_kind != "phone":
            raise GatewayError(403, "forbidden")
        body = self._read_body(LIMIT_PAIR)
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise GatewayError(400, "invalid_request")
        if not isinstance(payload, dict) or set(payload) != {"device_id", "token"}:
            raise GatewayError(400, "invalid_request")
        watch_device = payload["device_id"]
        token = payload["token"]
        if not isinstance(watch_device, str) or re.fullmatch(r"watch-[A-Za-z0-9_-]{1,40}", watch_device) is None:
            raise GatewayError(400, "invalid_request")
        if not isinstance(token, str) or re.fullmatch(r"[0-9a-f]{64}", token) is None:
            raise GatewayError(400, "invalid_request")
        self.gateway.watch_relay.put(challenge, {"device_id": watch_device, "token": token})
        self._reply(200, b'{"stored":true}')
        return 200

    def _watch_relay_take(self, challenge: str) -> int:
        payload = self.gateway.watch_relay.take(challenge)
        if payload is None:
            raise GatewayError(404, "not_found")
        self._reply(200, json.dumps(payload).encode("utf-8"))
        return 200

    def _watch_login(self, device_id: str, device_kind: str) -> int:
        if device_kind != "phone":
            raise GatewayError(403, "forbidden")
        body = self._read_body(LIMIT_PAIR)
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise GatewayError(400, "invalid_request")
        if not isinstance(payload, dict) or set(payload) != {"challenge"}:
            raise GatewayError(400, "invalid_request")
        challenge = payload["challenge"]
        if not isinstance(challenge, str) or re.fullmatch(r"J[0-9A-F]{24}", challenge) is None:
            raise GatewayError(400, "invalid_request")

        binding = f"{device_id}:{challenge}".encode("utf-8")
        watch_id = "watch-" + hashlib.sha256(binding).hexdigest()[:16]
        # Bind retries to the same credential while the ledger stores only its hash.
        token = hmac.new(self._bearer().encode("utf-8"), b"jarvis-watch-qr-v1:" + binding, hashlib.sha256).hexdigest()
        self.gateway.devices.add_device(device_id=watch_id, name="Apple Watch", kind="watch", token=token, retry=True)
        self._retire_previous("watch", keep=watch_id)
        self._reply(200, json.dumps({"device_id": watch_id, "device_kind": "watch", "token": token}).encode("utf-8"))
        return 200

    def _pair(self) -> int:
        body = self._read_body(LIMIT_PAIR)
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise GatewayError(400, "invalid_request")
        if not isinstance(payload, dict):
            raise GatewayError(400, "invalid_request")
        code = str(payload.get("code", ""))
        name = str(payload.get("name", ""))
        # rwg4 low: `kind` was validated but unused - pairing always issues both
        # a phone and a watch token. The field is ignored.
        if not self.gateway.pairs.consume(code, self._client_ip()):
            raise GatewayError(401, "invalid_code")

        phone_token = secrets.token_urlsafe(32)
        watch_token = secrets.token_urlsafe(32)
        phone_id = "phone-" + secrets.token_hex(4)
        watch_id = "watch-" + secrets.token_hex(4)
        self.gateway.devices.add_device(
            device_id=phone_id, name=name or "iPhone", kind="phone", token=phone_token
        )
        self.gateway.devices.add_device(
            device_id=watch_id, name=(name or "iPhone") + " watch", kind="watch", token=watch_token
        )
        self._reply(
            200,
            json.dumps({"device_id": phone_id, "token": phone_token, "watch_token": watch_token}).encode("utf-8"),
        )
        return 200

    # -- validators ------------------------------------------------------

    def _settle_origin(self, status: int) -> None:
        """Tie the pre-written origin record to the upstream outcome.

        2xx -> confirmed; 504 (timeout, outcome unknown) -> kept as unconfirmed;
        any other failure -> the record is deleted so it cannot match later.
        """
        ctx, self._origin_ctx = getattr(self, "_origin_ctx", None), None
        if not ctx:
            return
        origin_id, device = ctx
        try:
            if 200 <= status < 300:
                self.gateway.chat_origin.confirm(origin_id, device)
            elif status == 504:
                self.gateway.chat_origin.mark_unconfirmed(origin_id, device)
            else:
                self.gateway.chat_origin.discard(origin_id, device)
        except Exception as exc:  # noqa: BLE001
            _origin_log("settle", exc)

    def _validate_chat(self, body: bytes, device_id: str = "") -> tuple[bytes, str]:
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise GatewayError(400, "invalid_request")
        if not isinstance(payload, dict):
            raise GatewayError(400, "invalid_request")
        allowed = {"prompt", "attempt_id", "source_device_id"}
        if set(payload) - allowed:
            # source_channel is fixed by the gateway, never accepted from a client.
            raise GatewayError(400, "invalid_request")
        prompt = payload.get("prompt")
        attempt = payload.get("attempt_id")
        if not isinstance(prompt, str) or not prompt.strip():
            raise GatewayError(400, "invalid_request")
        if not isinstance(attempt, str) or not UUID4_RE.fullmatch(attempt):
            raise GatewayError(400, "invalid_request")
        claimed = payload.get("source_device_id")
        if claimed is not None:
            if not isinstance(claimed, str) or not DEVICE_ID_RE.fullmatch(claimed):
                raise GatewayError(400, "invalid_request")
            # The token's device is authoritative; a different claim is refused
            # before anything reaches the upstream.
            if claimed != device_id:
                raise GatewayError(409, "device_mismatch")
        if device_id:
            # Each forwarding call has its own identity; attempt_id may be reused.
            try:
                origin_id = self.gateway.chat_origin.record(attempt, device_id, prompt)
                self._origin_ctx = (origin_id, device_id) if origin_id else None
            except Exception as exc:  # noqa: BLE001 - best effort, never blocks a chat
                _origin_log("record", exc)
        forwarded = {"prompt": prompt, "attempt_id": attempt, "source_channel": "voice"}
        return json.dumps(forwarded, ensure_ascii=False).encode("utf-8"), "application/json"

    def _validate_audio(self, content_type: str | None) -> str:
        if not content_type:
            raise GatewayError(415, "unsupported_media_type")
        base = content_type.split(";", 1)[0].strip().lower()
        if base not in ACCEPTED_AUDIO:
            raise GatewayError(415, "unsupported_media_type")
        return base

    def _validate_tts(self, body: bytes, content_type: str | None) -> None:
        base = (content_type or "").split(";", 1)[0].strip().lower()
        if base != "application/json":
            raise GatewayError(415, "unsupported_media_type")
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise GatewayError(400, "invalid_request")
        if not isinstance(payload, dict) or set(payload) != {"text"}:
            raise GatewayError(400, "invalid_request")
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            raise GatewayError(400, "invalid_request")
        if len(text) > 2000:
            raise GatewayError(400, "text_too_long")

    @staticmethod
    def _timeline_params(query: str) -> tuple[int, str | None]:
        limit = TIMELINE_DEFAULT_LIMIT
        after = None
        for part in query.split("&"):
            if not part:
                continue
            key, _, value = part.partition("=")
            if key == "limit":
                try:
                    limit = int(value)
                except ValueError:
                    raise GatewayError(400, "invalid_request")
                limit = max(1, min(limit, TIMELINE_MAX_LIMIT))
            elif key == "after_id":
                if not value or not value.isdigit():
                    raise GatewayError(400, "invalid_request")
                after = value
            else:
                raise GatewayError(400, "invalid_request")
        return limit, after


_SERVICE_UNAVAILABLE = (
    b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
)


class LimitedThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with a hard cap on concurrent connections.

    rwg3 medium #4: a semaphore inside the handler still lets ThreadingMixIn
    spawn one thread per connection first. Acquire the slot here, before a
    thread is created, and refuse (503 + close) when the pool is full.
    """
    daemon_threads = True

    def __init__(self, *args: object, max_connections: int = 64, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self._slots = threading.BoundedSemaphore(max_connections)

    def handle_error(self, request: object, client_address: object) -> None:
        """Stay quiet when the peer hung up; log everything else.

        A phone or watch that closes the socket mid-response raises
        BrokenPipe/ConnectionReset here. Nothing was lost that a retry cannot
        recover, and printing a traceback for it both pollutes the log and
        trips the deploy guard that looks for real unhandled exceptions.
        """
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError,
                            ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)

    def process_request(self, request: object, client_address: object) -> None:
        if not self._slots.acquire(blocking=False):
            try:
                request.sendall(_SERVICE_UNAVAILABLE)  # type: ignore[attr-defined]
            except OSError:
                pass
            try:
                request.close()  # type: ignore[attr-defined]
            except OSError:
                pass
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request: object, client_address: object) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class IPv6LimitedThreadingHTTPServer(LimitedThreadingHTTPServer):
    address_family = socket.AF_INET6


def make_server(gateway: Gateway, bind: str = BIND_DEFAULT) -> ThreadingHTTPServer:
    host, port = _parse_bind(bind)
    handler = type("BoundHandler", (Handler,), {"gateway": gateway})
    server_class = IPv6LimitedThreadingHTTPServer if ":" in host else LimitedThreadingHTTPServer
    address = (host, port, 0, 0) if ":" in host else (host, port)
    return server_class(address, handler)


def _parse_bind(bind: str) -> tuple[str, int]:
    """Parse an explicit listener address; never turn a typo into a wildcard."""
    value = bind.strip()
    host: str
    port_text: str
    if value.startswith("["):
        closing = value.find("]")
        if closing < 0 or value[closing + 1 : closing + 2] != ":":
            raise ValueError("bind must be host:port")
        host, port_text = value[1:closing], value[closing + 2 :]
    else:
        host, separator, port_text = value.rpartition(":")
        if not separator:
            raise ValueError("bind must be host:port")
    if not host or not port_text.isdigit():
        raise ValueError("bind must be host:port")
    port = int(port_text)
    if not 0 <= port <= 65535:
        raise ValueError("bind port out of range")
    if host in {"localhost", "ip6-localhost"}:
        return host, port
    try:
        address = ipaddress.ip_address(host)
    except ValueError as exc:
        raise ValueError("bind host must be an IP address or localhost") from exc
    if address.is_unspecified or address.is_multicast:
        raise ValueError("bind host must be an explicit loopback, LAN, or Tailscale address")
    return host, port


def _allowed_uid_from_env() -> int | None:
    # rwg2 medium #5: no implicit default. Unset / empty / non-integer means
    # the pair-code endpoint refuses every caller.
    raw = os.environ.get("JARVIS_WATCH_INTERNAL_UID", "").strip()
    if not raw or not raw.isdigit():
        return None
    return int(raw)


class ThreadingUnixStreamServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, *args: object, max_connections: int = 8, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self._slots = threading.BoundedSemaphore(max_connections)

    @staticmethod
    def _peer_uid(sock: object) -> int | None:
        try:
            cred = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))  # type: ignore[attr-defined]
            _, uid, _ = struct.unpack("3i", cred)
            return uid
        except (OSError, AttributeError, ValueError):
            return None

    def process_request(self, request: object, client_address: object) -> None:
        # rwg4 medium #3: cap connections and check the peer credential BEFORE a
        # thread is spawned, so a wrong-uid peer never costs a thread.
        if not self._slots.acquire(blocking=False):
            try:
                request.close()  # type: ignore[attr-defined]
            except OSError:
                pass
            return
        try:
            if self._peer_uid(request) != _allowed_uid_from_env():
                try:
                    request.close()  # type: ignore[attr-defined]
                except OSError:
                    pass
                self._slots.release()
                return
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request: object, client_address: object) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class InternalHandler(BaseHTTPRequestHandler):
    """Serves only /internal/pair-code over a Unix socket, gated by SO_PEERCRED.

    rwg1 high #2: the pair-code page used to live on the TCP listener and trust a
    forgeable header. It now lives on a local Unix socket and checks the kernel
    credential of the peer (the nginx worker), so a remote request or another
    local process cannot mint codes.
    """
    server_version = "jarvis-watch-gateway/1.0"
    protocol_version = "HTTP/1.1"
    timeout = 15
    gateway: Gateway

    def version_string(self) -> str:
        return self.server_version

    def log_message(self, fmt: str, *args: object) -> None:  # noqa: A003
        return

    def _peer_uid(self) -> int | None:
        # Linux only. On non-Linux (e.g. a dev Mac) the option does not exist and
        # getsockopt raises, which is treated as "not the peer" -> 403.
        try:
            cred = self.connection.getsockopt(
                socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
            )
            _, uid, _ = struct.unpack("3i", cred)
            return uid
        except (OSError, AttributeError, ValueError):
            return None

    def _pair_code_page(self) -> None:
        code = self.gateway.pairs.issue()
        minutes = PAIR_CODE_TTL_SECONDS // 60
        html = (
            "<!doctype html><html lang='zh-CN'><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>JARVIS Watch 配对</title>"
            "<body style='font-family:-apple-system,sans-serif;background:#0b1220;color:#e6edf7;"
            "display:flex;align-items:center;justify-content:center;height:100vh;margin:0'>"
            "<div style='text-align:center'>"
            "<div style='opacity:.7;font-size:14px'>iPhone 上打开 JARVIS 输入此码</div>"
            "<div style='font-size:64px;letter-spacing:12px;margin:24px 0;font-variant-numeric:tabular-nums'>"
            f"{code}</div>"
            f"<div style='opacity:.55;font-size:13px'>{minutes} 分钟内有效，仅可使用一次</div>"
            "</div></body></html>"
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(html)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(html)

    def do_GET(self) -> None:  # noqa: N802
        # rwg4 low: the internal page is one-shot and takes no body.
        self.close_connection = True
        if self.headers.get("Transfer-Encoding") or (self.headers.get("Content-Length") or "").strip() not in ("", "0"):
            self.send_error(400)
            return
        if self.path.split("?", 1)[0] != "/internal/pair-code":
            self.send_error(404)
            return
        allowed = _allowed_uid_from_env()
        if allowed is None:
            sys.stderr.write(
                "%s pair-code: JARVIS_WATCH_INTERNAL_UID not configured, refusing\n"
                % time.strftime("%Y-%m-%dT%H:%M:%S")
            )
            self.send_error(403)
            return
        if self._peer_uid() != allowed:
            self.send_error(403)
            return
        self._pair_code_page()


def make_internal_server(gateway: Gateway, sock_path: str = INTERNAL_SOCK_DEFAULT) -> ThreadingUnixStreamServer:
    handler = type("BoundInternalHandler", (InternalHandler,), {"gateway": gateway})
    return ThreadingUnixStreamServer(sock_path, handler)


def _prepare_internal_socket(gateway: Gateway, sock_path: str) -> ThreadingUnixStreamServer:
    # rwg3 #0: directory 0711 and socket 0666, so the nginx worker (uid 994,
    # NOT in the jarvis group) can connect. Access control is SO_PEERCRED uid
    # matching, not the file mode.
    sock_dir = os.path.dirname(sock_path) or "."
    os.makedirs(sock_dir, mode=0o711, exist_ok=True)
    try:
        os.unlink(sock_path)
    except FileNotFoundError:
        pass
    internal = make_internal_server(gateway, sock_path)
    os.chmod(sock_path, 0o666)
    return internal


# ---------------------------------------------------------------- CLI


def _gateway_from_env() -> Gateway:
    devices = DeviceStore(os.environ.get("JARVIS_WATCH_DEVICES_FILE", DEVICES_FILE_DEFAULT))
    pairs = PairCodes(os.environ.get("JARVIS_WATCH_STATE_DIR", STATE_DIR_DEFAULT))
    upstream = os.environ.get("JARVIS_WATCH_UPSTREAM", UPSTREAM_DEFAULT)
    return Gateway(devices=devices, pairs=pairs, upstream=upstream)


def self_evaluate() -> dict[str, object]:
    """Static edge-service contract; never opens sockets or reads token state."""
    return {
        "module": "watch_gateway",
        "listener": os.environ.get("JARVIS_WATCH_BIND", BIND_DEFAULT),
        "upstream": os.environ.get("JARVIS_WATCH_UPSTREAM", UPSTREAM_DEFAULT),
        "authentication": "paired device bearer token; ledger failures are unavailable",
        "reads_from": ["jarvis-web", "watch-devices.json"],
        "runtime_verified": False,
        "known_limitations": [
            "默认监听回环；局域网/Tailscale 必须显式设置 JARVIS_WATCH_BIND，反代 TLS 与鉴权仍需部署侧验收",
            "公网或局域网入口必须保留令牌路径/头鉴权；/healthz 仅返回存活时间戳",
        ],
    }


def _bind_with_retry(make: Any, *, seconds: float = 40.0) -> Any:
    """Bind the listening socket, riding out a predecessor that is still closing.

    The supervisor restarts us 3s after an exit, and the old process can still be
    draining a slow request (`timeline` answers in ~10s under load). Without this
    the new process dies with EADDRINUSE, the supervisor counts a failure and
    backs off - which is exactly how a deploy ends in "restart failed" while the
    code itself is fine.
    """
    deadline = time.monotonic() + seconds
    last: OSError | None = None
    while True:
        try:
            return make()
        except OSError as exc:
            if exc.errno not in (errno.EADDRINUSE, errno.EACCES) or \
                    time.monotonic() >= deadline:
                raise
            last = exc
            time.sleep(0.5)


def _parse_flags(argv: list[str]) -> dict[str, str]:
    """--flag value 形式的极简解析,供 spend-* 子命令用。"""
    out: dict[str, str] = {}
    i = 0
    while i < len(argv):
        token = argv[i]
        if token.startswith("--"):
            key = token[2:]
            if i + 1 < len(argv) and not argv[i + 1].startswith("--"):
                out[key] = argv[i + 1]
                i += 2
                continue
            out[key] = "1"
        i += 1
    return out


def main(argv: list[str]) -> int:
    command = argv[1] if len(argv) > 1 else "serve"

    # S6：退役旧本地记忆库只需要 data root，不需要设备账本 / 配对密钥 / 上游，
    # 所以放在建 gateway 之前 —— 否则在一台还没部署设备账本的机器上，这个维护
    # 命令会先因为 /var/lib/jarvis-watch 权限而失败，一个字都退役不了。
    if command == "retire-memories-store":
        # **不迁移**进引擎 facts —— 那些条目是 App 自己造的，用户明确不要 App
        # 造记忆；改名留证，并如实报出里面原有几条、都写了什么，让 Sir 自己
        # 判断要不要手工处理。
        print(json.dumps(retire_memories_store(), ensure_ascii=False, sort_keys=True))
        return 0

    gateway = _gateway_from_env()

    if command == "serve":
        bind = os.environ.get("JARVIS_WATCH_BIND", BIND_DEFAULT)
        server = _bind_with_retry(lambda: make_server(gateway, bind))

        sock_path = os.environ.get("JARVIS_WATCH_INTERNAL_SOCK", INTERNAL_SOCK_DEFAULT)
        internal = _prepare_internal_socket(gateway, sock_path)

        print(f"watch_gateway listening on {bind}, internal socket {sock_path}, upstream {gateway.upstream}")
        try:
            threading.Thread(target=internal.serve_forever, daemon=True).start()
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            internal.shutdown()
            internal.server_close()
            server.server_close()
        return 0

    if command == "list":
        for device in gateway.devices.list_devices():
            state = "revoked" if device.revoked_at else "active"
            print(f"{device.device_id}\t{device.kind}\t{state}\t{device.name}")
        return 0

    if command == "revoke":
        if len(argv) < 3:
            print("usage: watch_gateway.py revoke <device_id>", file=sys.stderr)
            return 2
        ok = gateway.devices.revoke(argv[2])
        print("revoked" if ok else "not found")
        return 0 if ok else 1

    if command == "memory-retry":
        # 补偿:要点没写进记忆的录音,用行里已存的摘要重试(不联网)。
        try:
            result = gateway.recordings.retry_failed_memory(
                int(argv[2]) if len(argv) > 2 else 10)
        except Exception as exc:  # noqa: BLE001 - report, never traceback
            print(json.dumps({"ok": False, "error": type(exc).__name__}))
            return 1
        print(json.dumps({"ok": True, **result}))
        return 0

    if command == "archive-retry":
        # Low-frequency compensation for recordings whose 百度网盘 archive failed.
        # Silent when there is nothing to do; the cron wrapper only speaks up
        # when it actually archived something or when a retry failed again.
        try:
            result = gateway.recordings.retry_failed_archives(
                int(argv[2]) if len(argv) > 2 else 5)
        except Exception as exc:  # noqa: BLE001 - report, never traceback
            print(json.dumps({"ok": False, "error": type(exc).__name__}))
            return 1
        print(json.dumps({"ok": True, **result}))
        return 0

    # --- operator entry for spend (the "建单入口"): JARVIS's brain is the only
    # caller, so it is a local CLI, not an HTTP route. Keeping it off the network
    # means no remote process can mint an order or mark one paid.
    if command in ("ride-set", "ride-clear"):
        # What JARVIS calls while a car is on the way: publish, update, clear.
        import ride_state as _rides
        rides_dir = (os.environ.get("JARVIS_WATCH_RIDES_DIR")
                     or Path(os.environ.get("JARVIS_WATCH_STATE_DIR", STATE_DIR_DEFAULT))
                     / "rides")
        try:
            if command == "ride-clear":
                _rides.clear_ride(rides_dir)
                print(json.dumps({"ok": True, "ride": None}))
                return 0
            raw = argv[2] if len(argv) > 2 else "-"
            payload = sys.stdin.read() if raw == "-" else Path(raw).read_text(encoding="utf-8")
            ride = _rides.write_ride(rides_dir, json.loads(payload))
        except ride_state.RideError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            return 1
        except (OSError, ValueError) as exc:
            print(json.dumps({"ok": False, "error": type(exc).__name__},
                             ensure_ascii=False))
            return 1
        print(json.dumps({"ok": True, "ride": ride}, ensure_ascii=False, sort_keys=True))
        return 0

    if command in ("spend-create", "spend-approve", "spend-settle",
                   "spend-appeal"):
        if len(argv) < 3:
            print(
                "usage:\n"
                "  watch_gateway.py spend-create <amount_cents> <payee_name> <purpose>"
                " [--platform P] [--sir-message TEXT]\n"
                "  watch_gateway.py spend-approve <spend_id>  (已取消)\n"
                "  watch_gateway.py spend-appeal <spend_id> <理由>\n"
                "  watch_gateway.py spend-settle <spend_id>"
                " [--amount-cents N] [--channel-ref R] [--note TEXT]",
                file=sys.stderr)
            return 2
        import json as _json
        flags = _parse_flags(argv[3:])
        try:
            if command == "spend-create":
                amount = int(argv[2])
                view = gateway.spend.create_request(
                    amount_cents=amount,
                    payee={"name": argv[3], "platform": flags.get("platform", "manual")},
                    purpose=argv[4] if len(argv) > 4 else "",
                    sir_message=flags.get("sir-message"))
                # 2026-11-14: Sir 撤销了"机器自己批"。下单就停在 pending,
                # 等他在 App 里点批准;这里不再有 --auto-approve 这条路。
            elif command == "spend-appeal":
                view = gateway.spend.appeal(
                    argv[2], reason=argv[3] if len(argv) > 3 else "")
            elif command == "spend-approve":
                sys.stderr.write("spend-approve 已取消:批准只能由 Sir 在 App 里点,"
                                 "机器不能批自己的单\n")
                raise SystemExit(2)
            else:
                amount = flags.get("amount-cents")
                view = gateway.spend.auto_settle(
                    argv[2],
                    amount_cents=int(amount) if amount else None,
                    channel_ref=flags.get("channel-ref"),
                    note=flags.get("note"))
        except spend_ledger.SpendError as exc:
            print(_json.dumps({"ok": False, "error": exc.code,
                               "status": exc.status,
                               "data": exc.data}, ensure_ascii=False))
            return 1
        print(_json.dumps(view, ensure_ascii=False, sort_keys=True))
        return 0

    print("usage: watch_gateway.py"
          " [serve|list|revoke <device_id>|spend-create|spend-approve|spend-settle"
          "|ride-set <json|->|ride-clear|archive-retry [limit]|memory-retry [limit]"
          "|retire-memories-store]",
          file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
