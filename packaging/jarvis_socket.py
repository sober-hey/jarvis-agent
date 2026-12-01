"""Private Unix-socket ingress and read-only mind queries for the resident daemon.

Wire format: one JSON object per connection (optionally newline terminated), then
one newline-terminated JSON response. Chat waits at most 30 seconds; a timeout
never cancels/retries an admitted request. Durable chat is claimed from the inbox
by the dialogue worker (see conversation_worker.py) so a reply never queues behind
the daemon's think stage; streaming turns stay on the scheduler's process_pending
path. This module never calls the model itself.
Importing this module does not bind sockets or create databases.
"""

from __future__ import annotations

try:
    from site_paths import site_path as _site_path
except ImportError:
    from packaging.site_paths import site_path as _site_path

import ctypes
import ctypes.util
import errno
import hashlib
import json
import math
import os
import socket
import sqlite3
import stat
import struct
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from stream_response import StreamChunk

StreamHandler = Callable[[str, str, Callable[[StreamChunk], None]], str]

DEFAULT_SOCKET = Path("/tmp/jarvis.sock")
DEFAULT_DB = Path.home() / ".jarvis/loop-data/mind.db"
QUERIES = (
    "24thoughts",
    "status",
    "beliefs",
    "location",
    "health",
    "actions",
    "goals",
    "sessions",
    "evolution",
    "tools",
    "skills",
    "memory",
)
QUERY_ALIASES = {"goal": "goals"}
MAX_REQUEST_BYTES = 65536
MAX_CHAT_BYTES = 16000
# One query, exported so the test can assert its plan: the socket queue shares
# the ``inbox`` table with the sensor ingestion path (~30k undelivered rows on
# the production daemon.db). Written as a CROSS JOIN so SQLite cannot choose
# ``inbox`` as the outer loop: that plan cost 61 ms per 50 ms poll and starved
# every other writer of the database ("database is locked", 2026-10-28).
DIALOGUE_PENDING_SQL = (
    "SELECT count(*) FROM socket_replies r CROSS JOIN inbox i "
    "ON i.id=r.request_id WHERE r.state='pending' AND i.delivered=0 "
    "AND json_extract(i.payload,'$.streaming') IS NOT 1"
)


SIR_EMAIL_ENV = "JARVIS_SIR_EMAIL"  # K1 已有的 Sir 地址配置（k1_approval_outbox.SIR_EMAIL_ENV）
SMTP_ENV_VAR = "JARVIS_SMTP_ENV"  # mail_bridge 读的同一份发信配置（MAIL_TO 就是 Sir 的邮箱）
SMTP_ENV_FILE = _site_path("/etc/jarvis/smtp.env")


def _addresses(raw: object) -> set[str]:
    """把 ``a@x, b@y`` 这类配置值收敛成小写地址集合；空值给空集。"""
    if not isinstance(raw, str):
        return set()
    out: set[str] = set()
    for part in raw.replace(";", ",").split(","):
        name = part.strip().strip('"').strip("'").lower()
        if "@" in name:
            out.add(name)
    return out


def _mail_to_addresses(path: str) -> set[str]:
    """从 mail_bridge 的配置文件里读 ``MAIL_TO``（只读，不新建配置）。"""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return set()
    found: set[str] = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        if key.strip() == "MAIL_TO":
            found |= _addresses(value)
    return found


def company_sender_whitelist() -> set[str]:
    """守护进程**自己**读出来的 Sir 授权地址；空集 = 邮件不进公司路线。

    两个来源都是既有配置项，没有新造开关：
    * ``JARVIS_SIR_EMAIL``：K1 发件人判定用的 Sir 地址（k1_approval_outbox）。
    * mail_bridge 的 ``MAIL_TO``（``JARVIS_SMTP_ENV``，缺省 /etc/jarvis/smtp.env）：
      那正是「Sir 的邮箱」，mail_bridge 自己也拿它判发件人。

    绝不读请求里的 ``from``/``company_ok`` 当授权依据 —— 那是调用方自述。
    """
    allowed = _addresses(os.environ.get(SIR_EMAIL_ENV, ""))
    allowed |= _mail_to_addresses(os.environ.get(SMTP_ENV_VAR, SMTP_ENV_FILE))
    return allowed


def peer_uid(connection: socket.socket) -> int | None:
    """连到这个 unix socket 的本地进程 uid；拿不到返回 None。

    Linux 用 ``SO_PEERCRED``；macOS/BSD 用 libc 的 ``getpeereid``（Python 没暴露）。
    拿不到就是「身份未知」，公司邮件入口对 None 一律拒绝。
    """
    opt = getattr(socket, "SO_PEERCRED", None)
    if opt is not None:  # Linux
        try:
            raw = connection.getsockopt(socket.SOL_SOCKET, opt, struct.calcsize("3i"))
            return int(struct.unpack("3i", raw)[1])
        except OSError:
            return None
    try:  # pragma: no cover - macOS 专用分支，生产是 Linux
        libc = ctypes.CDLL(ctypes.util.find_library("c") or "", use_errno=True)
        uid, gid = ctypes.c_uint(), ctypes.c_uint()
        if libc.getpeereid(int(connection.fileno()), ctypes.byref(uid), ctypes.byref(gid)) == 0:
            return int(uid.value)
    except Exception:  # noqa: BLE001 - 平台没有这个能力 = 身份未知
        return None
    return None


def company_email_admit(
    request: dict[str, Any],
    *,
    k1_checked: bool = False,
    peer_uid_value: int | None = None,
) -> dict[str, Any] | None:
    """邮件进公司路线的唯一入口（守护进程侧）。

    权限顺序就是判定顺序，任何一步不成立都不进公司路线：

    1. 这封信必须已经过 ``k1_approval_bridge`` 的判定（审批批复在上一步就返回了，
       不会走到这里；K1 模块不可用也算「没判过」，一律不进）；
    2. 连接方的 uid 必须等于守护进程自己的 uid（``SO_PEERCRED``/``getpeereid``），
       拿不到连接身份就拒绝；
    3. 发件人地址必须精确落在守护进程自己读到的 Sir 白名单里
       （``company_sender_whitelist``）。请求里的 ``company_ok`` **一律忽略**：
       调用方说自己已被授权不算数。

    残留边界（如实写在这里）：能连上这个 socket 且 uid 相同的本地进程仍可以自称
    ``channel=email`` —— 那道边界是 socket 的 0600 权限与进程隔离（见 ``start``），
    不是本函数。本函数挡住的是「调用方给自己发授权」。
    """
    if not k1_checked:
        return None
    if request.get("channel") != "email":
        return None
    # 公司模式关：立刻返回，连白名单文件都不读（off 模式不多做任何事）。
    try:
        import company_runner
    except Exception:  # noqa: BLE001 - 公司模块未部署：邮件走原对话链路
        return None
    if not company_runner.enabled():
        return None
    if peer_uid_value is None or peer_uid_value != os.geteuid():
        return None
    sender = request.get("from")
    if not isinstance(sender, str) or "@" not in sender:
        return None
    if sender.strip().lower() not in company_sender_whitelist():
        return None
    try:
        text = str(request.get("text") or "")
        message_id = str(request.get("message_id") or "")
        root = Path(os.environ.get("JARVIS_DATA_ROOT", _site_path("/var/lib/jarvis/loop-data")))
        ack = company_runner.intercept(
            root, "email", text,
            identity="email:" + (message_id or hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]),
            # 裁决 D-P2-4：回复链只用 references + message_id，不传 in_reply_to
            # （空串也要省掉，否则下游看到的是“有个空的回复指向”）。
            delivery={"subject": str(request.get("subject") or ""),
                      "message_id": message_id,
                      "references": str(request.get("references") or "")},
            sender=sender,
            # 服务身份由进程入口给：守护进程是 daemon，web_server 是 web。
            service=company_runner.SERVICE_DAEMON)
    except Exception:  # noqa: BLE001 - 公司层坏了交回原链路
        return None
    if not isinstance(ack, dict):
        return None
    if not ack.get("task_id"):
        import secretary  # same switch as triage (secretary.answer_enabled)
        if not secretary.answer_enabled():
            return None
        if ack.get("secretary_direct") is True and isinstance(ack.get("text"), str) and ack["text"].strip():
            from task_workers import append_timeline
            reply_text = secretary.secretary_tools._sanitize_text(ack["text"])
            try:
                append_timeline(root, None, secretary.secretary_tools._sanitize_text(text), role="user", key="user-" + message_id)
                append_timeline(root, None, reply_text, key="secretary-" + message_id)
            except Exception as exc:  # noqa: BLE001 - a timeline write failure must not drop the answer
                import logging
                logging.getLogger(__name__).warning("secretary timeline write failed: %s", type(exc).__name__)
            return {"text": reply_text, "secretary_reply": True, "task_id": None, "existing": False}
        return None
    return {"task_id": str(ack["task_id"]), "text": str(ack.get("text") or ""),
            "existing": bool(ack.get("existing"))}


class JarvisSocketServer:
    """Bounded local server. Call start(), and stop() when its owner shuts down.

    Two consumers pull from the durable inbox: the dialogue worker claims plain
    chat bursts (claim_dialogue_batch) so replies do not queue behind thinking,
    and the daemon's scheduler calls process_pending() for streaming turns.
    chat_handler receives (text, stable_request_id), and must return real text.
    Each request is marked dispatched before that callback: uncertain outcomes
    stay uncertain across restart instead of being automatically submitted again.
    """

    def __init__(
        self,
        wiring: Any = None,
        *,
        db_path: Path | str | None = None,
        inbox_path: Path | str | None = None,
        socket_path: Path | str = DEFAULT_SOCKET,
        chat_handler: Callable[[str, str], str] | None = None,
        stream_handler: StreamHandler | None = None,
        stream_config: dict[str, Any] | None = None,
        stream_key_file: Path | str | None = None,
        notify: Callable[[], None] | None = None,
        chat_timeout: float = 30,
        max_clients: int = 16,
        k0_service: Any = None,
    ) -> None:
        if not math.isfinite(chat_timeout) or not 0 < chat_timeout <= 30 or max_clients < 1:
            raise ValueError("chat_timeout must be in (0,30]; max_clients must be positive")
        self.db_path = Path(db_path or (wiring.mind.store.path if wiring else DEFAULT_DB))
        self.inbox_path = Path(
            inbox_path or (wiring.path if wiring else self.db_path.with_name("daemon.db"))
        )
        self.socket_path = Path(socket_path)
        self.chat_handler = chat_handler
        self.stream_handler = stream_handler
        if (stream_config is None) != (stream_key_file is None):
            raise ValueError("stream config and key file must be supplied together")
        if self.stream_handler is None and stream_config is not None:
            # Server-owned route only; clients cannot supply an endpoint or key path.
            route = dict(stream_config)
            key_path = str(stream_key_file)

            def provider_stream(
                text: str, identity: str, callback: Callable[[StreamChunk], None]
            ) -> str:
                from chat_entry import stream_chat

                return stream_chat(text, route, key_path, callback)

            self.stream_handler = provider_stream
        self.notify = notify
        self.chat_timeout = chat_timeout
        # Keep the wiring reference: k0_submit/k0_status fall back to
        # ``wiring.k0_service`` when no executor was injected, and the daemon may
        # build the socket before the K0 service exists. Stored even when None so
        # the getattr fallback below never raises AttributeError.
        self.wiring = wiring
        # A daemon-owned executor can be injected; when absent we fall back to
        # the Wiring attribute so a single service instance is shared.
        self.k0_service = k0_service
        self.started_at = time.monotonic()
        self.thread: threading.Thread | None = None
        self._socket: socket.socket | None = None
        self._identity: tuple[int, int] | None = None
        self._stop = threading.Event()
        self._slots = threading.BoundedSemaphore(max_clients)
        self._processing = threading.Lock()
        # The dialogue claim must not queue behind a long streaming turn: the
        # scheduler holds _processing for the whole stream, while a claimed
        # dialogue burst is over in a few milliseconds. BEGIN IMMEDIATE is the
        # real authority; this lock only stops two dialogue threads duplicating
        # the same scan.
        self._dialogue_claim_lock = threading.Lock()
        self.dialogue_revision_lock = threading.RLock()
        # True once a dialogue worker owns plain chat. process_pending() then
        # restricts itself to streaming rows so plain chat cannot be served by
        # the scheduler after all (that is exactly the latency this lane removes).
        self.dialogue_lane_active = False
        self._lifecycle = threading.Lock()

    @contextmanager
    def _inbox(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.inbox_path, timeout=1)
        try:
            with db:
                yield db
        finally:
            db.close()

    def _prepare_inbox(self) -> None:
        # Never use the mind DB as a queue, nor replace an existing inbox schema.
        if self.inbox_path == self.db_path:
            raise ValueError("inbox and mind databases must be separate")
        fd = os.open(self.inbox_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        if stat.S_IMODE(self.inbox_path.stat().st_mode) != 0o600:
            raise ValueError("inbox must have mode 0600")
        with self._inbox() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS inbox(
                    id TEXT PRIMARY KEY, payload TEXT NOT NULL, delivered INTEGER DEFAULT 0);
                CREATE TABLE IF NOT EXISTS socket_replies(
                    request_id TEXT PRIMARY KEY, state TEXT NOT NULL,
                    reply TEXT, error TEXT, created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS socket_stream_chunks(
                    request_id TEXT NOT NULL, chunk_index INTEGER NOT NULL,
                    text TEXT NOT NULL, done INTEGER NOT NULL, error TEXT,
                    PRIMARY KEY(request_id,chunk_index));
            """
            )
            # Best-effort, not required for correctness: it keeps the (dozens of
            # rows) socket_replies side indexable so the hot lane queries never
            # depend on table statistics to avoid scanning the shared inbox.
            try:
                db.execute(
                    "CREATE INDEX IF NOT EXISTS socket_replies_pending "
                    "ON socket_replies(state)"
                )
            except sqlite3.OperationalError:
                pass

    def _remove_stale(self) -> None:
        try:
            info = self.socket_path.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
            raise PermissionError("refusing to replace a non-owned or non-socket path")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(0.2)
            try:
                probe.connect(str(self.socket_path))
            except OSError as exc:
                if exc.errno not in (errno.ECONNREFUSED, errno.ENOENT):
                    raise
            else:
                raise OSError(errno.EADDRINUSE, "JARVIS socket is already active")
        current = self.socket_path.lstat()
        if (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino):
            raise RuntimeError("socket path changed while checking liveness")
        self.socket_path.unlink()

    def start(self) -> JarvisSocketServer:
        with self._lifecycle:
            if self.thread and self.thread.is_alive():
                return self
            # A dead serve thread leaves its own listener open. Without this,
            # _remove_stale() would probe, connect to our own stale socket and
            # refuse with EADDRINUSE -- i.e. the socket lane could never be
            # restarted (the supervisor needs start() to be re-entrant after a
            # death, not only after a clean stop()).
            self._discard_dead_listener()
            self._prepare_inbox()
            self._remove_stale()
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                # Bind under an unguessable name in the same directory, chmod
                # before publication, then link without overwriting another owner.
                temporary = self.socket_path.with_name(".jv-" + uuid.uuid4().hex[:12])
                listener.bind(str(temporary))
                try:
                    temporary.chmod(0o600)
                    listener.listen(16)
                    os.link(temporary, self.socket_path, follow_symlinks=False)
                finally:
                    temporary.unlink(missing_ok=True)
                info = self.socket_path.lstat()
                self._identity = info.st_dev, info.st_ino
                listener.settimeout(0.2)
            except BaseException:
                listener.close()
                raise
            self._socket = listener
            self._stop.clear()
            self.thread = threading.Thread(target=self._serve, name="jarvis-socket", daemon=True)
            self.thread.start()
        return self

    def _discard_dead_listener(self) -> None:
        """Close/unlink a listener whose serve thread is gone (see start())."""
        stale = self._socket
        self._socket = None
        if stale is not None:
            try:
                stale.close()
            except OSError:
                pass
        self._unlink_owned()
        self._identity = None

    def _unlink_owned(self) -> None:
        try:
            info = self.socket_path.lstat()
            if self._identity == (info.st_dev, info.st_ino):
                self.socket_path.unlink()
        except FileNotFoundError:
            pass

    def stop(self) -> None:
        with self._lifecycle:
            self._stop.set()
            if self._socket:
                self._socket.close()
            if self.thread and self.thread is not threading.current_thread():
                self.thread.join(timeout=2)
            self._unlink_owned()
            self._socket = None

    def _serve(self) -> None:
        listener = self._socket
        assert listener is not None
        try:
            while not self._stop.is_set():
                try:
                    connection, _ = listener.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                if not self._slots.acquire(blocking=False):
                    connection.close()
                    continue
                threading.Thread(
                    target=self._client, args=(connection,), name="jarvis-socket-client", daemon=True
                ).start()
        finally:
            # Never leave a listening fd behind a dead thread: start() must be
            # able to rebind after the supervisor restarts this lane.
            try:
                listener.close()
            except OSError:
                pass

    @staticmethod
    def _read_request(connection: socket.socket) -> dict[str, Any]:
        deadline = time.monotonic() + 5
        data = bytearray()
        while len(data) <= MAX_REQUEST_BYTES:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("request_timeout")
            connection.settimeout(remaining)
            chunk = connection.recv(min(8192, MAX_REQUEST_BYTES + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > MAX_REQUEST_BYTES:
                raise ValueError("request_too_large")
            framed = b"\n" in data
            raw = bytes(data).split(b"\n", 1)[0] if framed else bytes(data)
            try:
                value = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                if framed:
                    raise ValueError("invalid_json") from None
                continue
            if not isinstance(value, dict):
                raise ValueError("request_must_be_object")
            return value
        raise ValueError("invalid_json")

    def _client(self, connection: socket.socket) -> None:
        try:
            with connection:
                # 连接身份在这里读一次：公司邮件入口要求它是守护进程自己的 uid。
                try:
                    peer = peer_uid(connection)
                except Exception:  # noqa: BLE001 - 身份读不到就是 None
                    peer = None
                try:
                    request = self._read_request(connection)
                    if request.get("type") == "stream_chat":
                        for chunk in self._stream_request(request):
                            connection.settimeout(5)
                            connection.sendall(
                                (json.dumps(chunk, ensure_ascii=False) + "\n").encode("utf-8")
                            )
                        return
                    result = self.handle_request(request, peer_uid=peer)
                except (ValueError, UnicodeError, TimeoutError):
                    result = {"error": "invalid_request"}
                except (sqlite3.Error, OSError):
                    result = {"error": "storage_unavailable"}
                except Exception:
                    result = {"error": "internal_error"}
                connection.settimeout(5)
                connection.sendall((json.dumps(result, ensure_ascii=False) + "\n").encode())
        except OSError:
            pass  # Caller disconnected; admitted chat is not retried or cancelled.
        finally:
            self._slots.release()

    def handle_request(
        self, request: dict[str, Any], *, peer_uid: int | None = None
    ) -> dict[str, Any]:
        kind = request.get("type")
        if isinstance(kind, str) and (kind in QUERIES or kind in QUERY_ALIASES):
            return self.query(QUERY_ALIASES.get(kind, kind))
        if kind == "query":
            name = request.get("query")
            if isinstance(name, str):
                name = QUERY_ALIASES.get(name, name)
            if not isinstance(name, str) or name not in QUERIES:
                return {"error": "unknown_query"}
            return self.query(name)
        if kind == "chat_result":
            # A chat answer can take longer than the 30 s admission window (the
            # scheduler may be mid-thought); the admitted request keeps running and
            # its answer lands in socket_replies. This read-only lookup lets the
            # caller collect it by request_id instead of losing it.
            identity = request.get("request_id")
            if not isinstance(identity, str) or not identity.startswith("socket:") or len(identity) > 80:
                return {"error": "invalid_request_id"}
            return self._chat_result(identity)
        if kind == "chat":
            text = request.get("text")
            if (
                not isinstance(text, str)
                or not text.strip()
                or len(text.encode("utf-8")) > MAX_CHAT_BYTES
            ):
                return {"error": "invalid_text"}
            if text.strip().startswith("解除审查"):
                # Resolve on the existing Sir confirmation ingress, never via a model.
                try:
                    from k1_approval_bridge import review_resolution_for_email
                    service = self.k0_service or getattr(self.wiring, "k0_service", None)
                    resolution = review_resolution_for_email(request,
                        runner=getattr(service, "runner", None), peer_uid=peer_uid)
                    if resolution is not None:
                        return resolution
                except Exception:  # fail closed: do not turn a failed command into work
                    return {"error": "review_resolution_failed", "reply": "解除失败，未授权重新执行。"}
            if request.get("channel") == "email":
                # Sir 的一行确认（放行/重做/取消 <编号>）：邮件渠道专用，不进模型。
                try:
                    from k1_approval_bridge import CONFIRM_PREFIXES as confirm_prefixes
                except Exception:  # noqa: BLE001 - 桥坏了就当普通邮件，不吞 Sir 的信
                    confirm_prefixes = ()
                if text.strip().startswith(confirm_prefixes):
                    try:
                        from k1_approval_bridge import sir_confirm_for_email

                        confirmation = sir_confirm_for_email(request, peer_uid=peer_uid, server=self)
                    except Exception:  # fail closed: 失败的命令不得变成工作
                        return {"error": "sir_confirm_failed", "reply": "确认失败，未执行任何动作。"}
                    if confirmation is not None:
                        return confirmation
            if request.get("channel") == "email":
                # K1 判定先跑：审批批复在这里就返回，不进公司路线。
                # K1 模块不可用/抛异常 = 这封信没被判过，公司入口一律拒绝。
                k1_checked, approval_reply = False, None
                try:
                    from k1_approval_bridge import approval_reply_for_email

                    approval_reply = approval_reply_for_email(request)
                    k1_checked = True
                except Exception:  # noqa: BLE001 - K1 是可选子系统
                    approval_reply = None
                if approval_reply is not None:
                    return {"reply": approval_reply}
                # 公司分流由守护进程自己判定（发件人白名单 + 连接方 uid）。
                # 请求里的 company_ok 是历史字段，客户端可伪造，这里一律不看。
                admitted = company_email_admit(
                    request, k1_checked=k1_checked, peer_uid_value=peer_uid
                )
                if admitted is not None:
                    return {"reply": admitted["text"], "company_task_id": admitted["task_id"],
                            "channel": "email", "company_existing": admitted["existing"]}
            from task_workers import enabled as task_workers_enabled
            if task_workers_enabled():
                return self._chat(text, metadata={k: request[k] for k in
                    ("channel", "message_id", "references", "subject", "task_id") if k in request})
            return self._chat(text)
        if kind == "k0_submit":
            # Only a workspace-relative directory is accepted; the client can
            # never choose an absolute path, an output name, or escape the root.
            service = self.k0_service or getattr(self.wiring, "k0_service", None)
            if service is None:
                return {"error": "k0_disabled"}
            relative = request.get("directory")
            if not isinstance(relative, str) or not relative or len(relative) > 200:
                return {"error": "invalid_directory"}
            if any(ch in relative for ch in ("\x00", "\n", "\r")):
                return {"error": "invalid_directory"}
            candidate = Path(relative)
            if candidate.is_absolute() or ".." in candidate.parts:
                return {"error": "invalid_directory"}
            raw_root = os.environ.get("JARVIS_K0_ROOT", "")
            if not raw_root:
                return {"error": "k0_disabled"}
            try:
                root = Path(raw_root).resolve(strict=True)
                target = (root / candidate).resolve(strict=True)
                target.relative_to(root)
            except (OSError, ValueError):
                return {"error": "invalid_directory"}
            if not target.is_dir():
                return {"error": "invalid_directory"}
            spec = {
                "schema_version": 1,
                "request_key": f"k0-socket-{uuid.uuid4().hex}",
                "task_kind": "inventory.generate",
                "input": {"root": str(target)},
                "output": {"name": "inventory.json"},
            }
            try:
                return {"task": service.submit(spec)}
            except Exception as exc:  # noqa: BLE001 - never leak paths or secrets
                return {"error": "k0_submit_failed", "detail": type(exc).__name__}
        if kind == "k0_status":
            service = self.k0_service or getattr(self.wiring, "k0_service", None)
            if service is None:
                return {"error": "k0_disabled"}
            task_id = request.get("task_id")
            if task_id is not None and (not isinstance(task_id, str) or len(task_id) > 80):
                return {"error": "invalid_task_id"}
            try:
                return service.status(task_id)
            except Exception as exc:  # noqa: BLE001
                return {"error": "k0_status_failed", "detail": type(exc).__name__}
        return {"error": "unknown_type"}

    @staticmethod
    def _read_rows(
        path: Path, sql: str, params: tuple[Any, ...] = ()
    ) -> tuple[list[dict[str, Any]], str]:
        """Read existing stores only; never run writer constructors/migrations."""
        if not path.is_file():
            return [], "missing"
        try:
            db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
            try:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA query_only=ON")
                return [dict(row) for row in db.execute(sql, params)], "available"
            finally:
                db.close()
        except (sqlite3.Error, OSError):
            return [], "unavailable"

    @staticmethod
    def _decode_fields(rows: list[dict[str, Any]], fields: tuple[str, ...]) -> list[dict[str, Any]]:
        for row in rows:
            for field in fields:
                if isinstance(row.get(field), str):
                    try:
                        row[field] = json.loads(row[field])
                    except ValueError:
                        pass  # A malformed optional field must not hide other records.
        return rows

    @staticmethod
    def _listing(rows: list[dict[str, Any]], status: str, empty_message: str) -> dict[str, Any]:
        message = "" if rows else empty_message
        if status == "unavailable":
            message = "数据暂时不可读取，请稍后再试。"
        return {"entries": rows, "status": status, "message": message}

    def _query_goals(self) -> dict[str, Any]:
        rows, status = self._read_rows(
            self.db_path.parent / "goals.db",
            "SELECT * FROM goals WHERE completed=0 ORDER BY created_at DESC,goal_id DESC LIMIT 50",
        )
        self._decode_fields(rows, ("success_criteria", "notes"))
        return self._listing(rows, status, "暂无活跃目标；目标记录尚未建立或当前没有进行中的目标。")

    def _query_sessions(self) -> dict[str, Any]:
        directory = self.db_path.parent / "sessions"
        if not directory.is_dir():
            return self._listing([], "missing", "暂无可恢复的会话检查点。")
        rows = []
        skipped = 0
        try:
            paths = list(directory.glob("*.json"))
        except OSError:
            return self._listing([], "unavailable", "暂无可恢复的会话检查点。")
        for path in paths:
            try:
                # Do not follow checkpoint symlinks or read unbounded context files.
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "r", encoding="utf-8") as source:
                    if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                        raise ValueError("not a checkpoint file")
                    body = source.read(1024 * 1024 + 1)
                if len(body) > 1024 * 1024:
                    raise ValueError("checkpoint too large")
                state = json.loads(body)
                context = state["context"]
                saved_at = state["saved_at"]
                stamp = datetime.fromisoformat(saved_at.replace("Z", "+00:00"))
                if (
                    state["session_id"] != path.stem
                    or stamp.tzinfo is None
                    or not isinstance(context["current_task"], str)
                    or type(context["progress"]) not in (float, int)
                    or not math.isfinite(context["progress"])
                    or not 0 <= context["progress"] <= 1
                    or not isinstance(context["pending_items"], list)
                    or any(not isinstance(v, str) for v in context["pending_items"])
                    or not isinstance(context["think_history"], list)
                    or any(not isinstance(v, dict) for v in context["think_history"])
                ):
                    raise ValueError("invalid checkpoint")
                rows.append(
                    {
                        "session_id": state["session_id"],
                        "saved_at": saved_at,
                        "current_task": context["current_task"],
                        "progress": context["progress"],
                        "_stamp": stamp.timestamp(),
                    }
                )
            except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
                skipped += 1
        rows.sort(key=lambda row: (row["_stamp"], row["session_id"]), reverse=True)
        rows = rows[:10]
        for row in rows:
            del row["_stamp"]
        result = self._listing(rows, "available", "暂无可恢复的会话检查点。")
        if skipped:
            result["skipped_invalid"] = skipped
        return result

    def _query_evolution(self) -> dict[str, Any]:
        rows, status = self._read_rows(
            self.db_path,
            "SELECT * FROM entries WHERE category IN ('evolution_proposal','evolution_cycle') "
            "ORDER BY julianday(created_at) DESC,created_at DESC,rowid DESC LIMIT 20",
        )
        self._decode_fields(rows, ("payload", "refs"))
        return self._listing(rows, status, "暂无自进化提案或周期记录。")

    def _query_tools(self) -> dict[str, Any]:
        # Metadata only: never instantiate a router or invoke any tool.
        import importlib

        descriptors = None
        source = "capabilities"
        try:
            router = importlib.import_module("tool_router")
            listing = getattr(router, "list_tools", None)
            if callable(listing):
                descriptors = listing()
                source = "tool_router"
        except Exception:
            pass  # An absent/optional router is not required to inspect capabilities.
        if descriptors is None:
            try:
                capabilities = importlib.import_module("capabilities")
                descriptors = capabilities.catalog()
            except Exception:
                return self._listing([], "unavailable", "工具目录尚未就绪。")
        if not isinstance(descriptors, (list, tuple)):
            return self._listing([], "unavailable", "工具目录尚未就绪。")
        rows = []
        for item in descriptors:
            if not isinstance(item, dict):
                continue
            call = item.get("call")
            identity = item.get("id") or (call.get("name") if isinstance(call, dict) else None)
            name = identity or item.get("name")
            if not isinstance(name, str) or not name:
                continue
            rows.append(
                {
                    "name": name,
                    "label": item.get("name", name),
                    "description": item.get("description_zh")
                    or item.get("provides")
                    or item.get("persona_description")
                    or item.get("description")
                    or item.get("name", name),
                    "available": item.get("available"),
                }
            )
        result = self._listing(rows, "available", "暂无可用工具描述。")
        result["source"] = source
        return result

    def _query_skills(self) -> dict[str, Any]:
        root = self.db_path.parent
        # Standalone registry's real default is ~/.jarvis/skills/registry.db.
        # Isolated data roots never fall through into the user's production registry.
        paths = [root / "skill_registry.db", root / "skills" / "registry.db"]
        if root == DEFAULT_DB.parent:
            paths.append(root.parent / "skills" / "registry.db")
        path = next((path for path in paths if path.is_file()), paths[0])
        rows, status = self._read_rows(
            path,
            "SELECT name,version,manifest FROM skill_versions "
            "WHERE active=1 AND deleted=0 ORDER BY name LIMIT 100",
        )
        for row in rows:
            try:
                manifest = json.loads(row.pop("manifest"))
                if isinstance(manifest, dict):
                    for field in ("description", "tags", "dependencies"):
                        if field in manifest:
                            row[field] = manifest[field]
            except (ValueError, TypeError):
                row["description"] = "技能说明暂时不可读取"
        return self._listing(rows, status, "暂无已安装技能。")

    def _query_memory(self) -> dict[str, Any]:
        root = self.db_path.parent
        metrics = (
            (
                "high_confidence_facts",
                "sir_profile.db",
                "SELECT count(*) AS count FROM facts WHERE confidence>=0.8",
            ),
            (
                "active_hypotheses",
                "hypotheses.db",
                "SELECT count(*) AS count FROM hypotheses WHERE status IN ('pending','confirmed')",
            ),
            ("kg_nodes", "knowledge_graph.db", "SELECT count(*) AS count FROM nodes"),
            ("kg_edges", "knowledge_graph.db", "SELECT count(*) AS count FROM edges"),
        )
        result: dict[str, Any] = {"confidence_threshold": 0.8}
        sources = {}
        for key, filename, sql in metrics:
            rows, status = self._read_rows(root / filename, sql)
            # Missing/unreadable is unknown, not a fabricated zero count.
            result[key] = rows[0]["count"] if rows else None
            sources[key] = status
        result["sources"] = sources
        result["message"] = (
            "部分记忆数据尚未建立或暂时不可读取；未知数量显示为 null。"
            if any(s != "available" for s in sources.values())
            else ""
        )
        return result

    def query(self, name: str) -> dict[str, Any]:
        name = QUERY_ALIASES.get(name, name)
        if name not in QUERIES:
            raise ValueError("unknown_query")
        handlers = {
            "goals": self._query_goals,
            "sessions": self._query_sessions,
            "evolution": self._query_evolution,
            "tools": self._query_tools,
            "skills": self._query_skills,
            "memory": self._query_memory,
        }
        if name in handlers:
            return handlers[name]()
        # URI read-only prevents an unavailable/mistyped mind DB being created.
        db = sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA query_only=ON")
            if name == "status":
                count = db.execute("SELECT count(*) FROM entries").fetchone()[0]
                latest = db.execute(
                    "SELECT created_at FROM entries ORDER BY julianday(created_at) DESC, "
                    "created_at DESC, rowid DESC LIMIT 1"
                ).fetchone()
                return {
                    "pid": os.getpid(),
                    "uptime_seconds": time.monotonic() - self.started_at,
                    "entry_count": count,
                    "latest_entry_at": latest[0] if latest else None,
                }
            where, params, limit = "", (), ""
            if name == "24thoughts":
                where = (
                    "category IN ('thought','knowledge_gap','observation','reflection','task') "
                    "AND julianday(created_at)>=julianday('now','-1 day') "
                    "AND julianday(created_at)<=julianday('now')"
                )
                limit = " LIMIT 50"
            elif name == "beliefs":
                where = "source=?"
                params = ("self_report",)
            elif name == "location":
                where, params, limit = "category=?", ("location",), " LIMIT 1"
            elif name == "health":
                where, params, limit = "category=?", ("health",), " LIMIT 5"
            elif name == "actions":
                where, limit = "category IN ('task','action')", " LIMIT 10"
            rows = db.execute(
                "SELECT * FROM entries WHERE "
                + where
                + " ORDER BY julianday(created_at) DESC, created_at DESC, rowid DESC"
                + limit,
                params,
            ).fetchall()
            entries = []
            for row in rows:
                item = dict(row)
                for field in ("payload", "refs"):
                    if isinstance(item.get(field), str):
                        try:
                            item[field] = json.loads(item[field])
                        except ValueError:
                            pass  # Preserve stored data instead of inventing a replacement.
                entries.append(item)
            return (
                {"entry": entries[0] if entries else None}
                if name == "location"
                else {"entries": entries}
            )
        finally:
            db.close()

    def _enqueue_chat(self, text: str, *, streaming: bool = False, metadata=None) -> str:
        with self.dialogue_revision_lock:
            return self._enqueue_chat_locked(text, streaming=streaming, metadata=metadata)

    def _enqueue_chat_locked(self, text: str, *, streaming: bool = False, metadata=None) -> str:
        identity = "socket:" + uuid.uuid4().hex
        stamp = datetime.now(UTC).isoformat()
        with self._inbox() as db:
            db.execute(
                "INSERT INTO inbox(id,payload,delivered) VALUES(?,?,0)",
                (
                    identity,
                    json.dumps(
                        {
                            "source": "socket",
                            "text": text,
                            "timestamp": stamp,
                            "streaming": streaming,
                            **(metadata or {}),
                        },
                        ensure_ascii=False,
                    ),
                ),
            )
            db.execute(
                "INSERT INTO socket_replies VALUES(?,'pending',NULL,NULL,?)", (identity, stamp)
            )
        if self.notify:
            self.notify()
        return identity

    def _stream_request(self, request: dict[str, Any]) -> Iterator[dict[str, Any]]:
        """NDJSON deltas; model execution stays on process_pending's scheduler."""
        index = 0
        identity: str | None = None
        try:
            text = request.get("text", request.get("prompt"))
            if (
                not isinstance(text, str)
                or not text.strip()
                or len(text.encode("utf-8")) > MAX_CHAT_BYTES
            ):
                raise ValueError("invalid_text")
            if self.stream_handler is None:
                yield {"text": "", "done": True, "error": "stream_chat_unavailable", "index": 0}
                return
            identity = self._enqueue_chat(text, streaming=True)
            deadline = time.monotonic() + self.chat_timeout
            while True:
                with self._inbox() as db:
                    rows = db.execute(
                        "SELECT chunk_index,text,done,error FROM socket_stream_chunks "
                        "WHERE request_id=? AND chunk_index>=? ORDER BY chunk_index LIMIT 256",
                        (identity, index),
                    ).fetchall()
                    state = db.execute(
                        "SELECT state,error FROM socket_replies WHERE request_id=?", (identity,)
                    ).fetchone()
                for seq, content, done, error in rows:
                    index = seq + 1
                    yield {
                        "text": content,
                        "done": bool(done),
                        "error": error,
                        "index": seq,
                        "request_id": identity,
                    }
                    if done:
                        return
                if rows:
                    continue  # Drain already committed chunks before checking timeout.
                if state and state[0] == "unknown":
                    error = state[1] or "chat_outcome_unknown"
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self._stop.wait(min(0.02, remaining)):
                    error = "reply_timeout"
                    break
        except ValueError:
            error = "invalid_text"
        except Exception:
            error = "stream_transport_error"
        yield {
            "text": "",
            "done": True,
            "error": error,
            "index": index,
            "request_id": identity,
            "retryable": False,
        }

    def _chat_result(self, identity: str) -> dict[str, Any]:
        with self._inbox() as db:
            row = db.execute(
                "SELECT state,reply,error FROM socket_replies WHERE request_id=?", (identity,)
            ).fetchone()
        if row is None:
            return {"error": "unknown_request_id", "request_id": identity}
        state, reply, error = row
        if state == "completed":
            return {"reply": reply, "request_id": identity, "state": state}
        if state == "superseded":
            return {"request_id": identity, "state": state, "superseded_by": error}
        if state == "unknown":
            return {"error": error or "chat_outcome_unknown", "request_id": identity, "state": state}
        return {"request_id": identity, "state": state, "pending": True}

    def _chat(self, text: str, metadata=None) -> dict[str, Any]:
        if self.chat_handler is None:
            return {"error": "chat_unavailable"}
        identity = self._enqueue_chat(text, metadata=metadata) if metadata else self._enqueue_chat(text)
        deadline = time.monotonic() + self.chat_timeout
        while True:
            with self._inbox() as db:
                row = db.execute(
                    "SELECT state,reply,error FROM socket_replies WHERE request_id=?", (identity,)
                ).fetchone()
            if row and row[0] == "completed":
                return {"reply": row[1], "request_id": identity}
            if row and row[0] == "superseded":
                return {"request_id": identity, "state": "superseded", "superseded_by": row[2]}
            if row and row[0] == "unknown":
                return {"error": row[2] or "chat_outcome_unknown", "request_id": identity}
            remaining = deadline - time.monotonic()
            if remaining <= 0 or self._stop.wait(min(0.05, remaining)):
                return {
                    "error": "reply_timeout",
                    "request_id": identity,
                    "state": row[0] if row else "unknown",
                    "retryable": False,
                }

    def has_pending(self) -> bool:
        with self._inbox() as db:
            return (
                db.execute("SELECT 1 FROM socket_replies WHERE state='pending' LIMIT 1").fetchone()
                is not None
            )

    def _process_stream(self, text: str, identity: str) -> str:
        if self.stream_handler is None:
            raise ValueError("stream_chat_unavailable")
        index = 0
        terminal: StreamChunk | None = None
        total_bytes = 0
        parts: list[str] = []

        def emit(chunk: StreamChunk) -> None:
            nonlocal index, terminal, total_bytes
            if terminal is not None:
                return
            if not isinstance(chunk, StreamChunk) or not isinstance(chunk.text, str):
                raise ValueError("invalid_stream_chunk")
            total_bytes += len(chunk.text.encode("utf-8"))
            if total_bytes > 128 * 1024 or index >= 32768:
                raise ValueError("stream_response_too_large")
            if chunk.text:
                parts.append(chunk.text)
            if chunk.done:
                # Hold completion until the provider callback returns successfully.
                terminal = chunk
                if not chunk.text:
                    return
            with self._inbox() as db:
                db.execute(
                    "INSERT INTO socket_stream_chunks VALUES(?,?,?,0,NULL)",
                    (identity, index, chunk.text),
                )
            index += 1

        self.stream_handler(text, identity, emit)
        if terminal is None:
            raise ValueError("stream_interrupted")
        # Store terminal and state atomically, preserving partial error output.
        reply = "".join(parts)
        with self._inbox() as db:
            db.execute(
                "INSERT INTO socket_stream_chunks VALUES(?,?,?,1,?)",
                (identity, index, "", terminal.error),
            )
            db.execute(
                "UPDATE socket_replies SET state=?,reply=?,error=? WHERE request_id=?",
                ("unknown" if terminal.error else "completed", reply, terminal.error, identity),
            )
            if terminal.error is None:
                db.execute("UPDATE inbox SET delivered=1 WHERE id=?", (identity,))
        return reply

    def process_pending(self, *, limit: int = 1) -> int:
        """Run only from Wiring's existing scheduler. Never repeat claimed work."""
        if (
            self.chat_handler is None and self.stream_handler is None
        ) or not self._processing.acquire(blocking=False):
            return 0
        processed = 0
        try:
            for _ in range(max(0, limit)):
                if self._stop.is_set():
                    break
                with self._inbox() as db:
                    db.execute("BEGIN IMMEDIATE")
                    # When the dialogue lane is live it owns plain chat; the
                    # scheduler must take only streaming rows, or a plain message
                    # could still be answered on this thread (the old latency).
                    stream_clause = (
                        " AND json_extract(i.payload,'$.streaming') IS 1"
                        if self.dialogue_lane_active
                        else ""
                    )
                    # CROSS JOIN fixes the loop order (socket_replies first):
                    # `inbox` also holds ~30k undelivered sensor rows, and
                    # letting SQLite start there scanned all of them inside a
                    # write transaction, starving every other writer of the
                    # 800 MB daemon.db for ~60 ms per tick.
                    row = db.execute(
                        "SELECT i.id,i.payload FROM socket_replies r CROSS JOIN inbox i "
                        "ON i.id=r.request_id WHERE r.state='pending' AND i.delivered=0"
                        + stream_clause
                        + " ORDER BY i.rowid LIMIT 1"
                    ).fetchone()
                    if not row:
                        break
                    identity, payload = row
                    db.execute("UPDATE inbox SET delivered=2 WHERE id=?", (identity,))
                    db.execute(
                        "UPDATE socket_replies SET state='dispatched_unknown' WHERE request_id=?",
                        (identity,),
                    )
                try:
                    request = json.loads(payload)
                    if request.get("streaming"):
                        self._process_stream(request["text"], identity)
                        processed += 1
                        continue
                    if self.chat_handler is None:
                        raise ValueError("chat_unavailable")
                    reply = self.chat_handler(request["text"], identity)
                    if not isinstance(reply, str) or not reply.strip():
                        raise ValueError("empty_reply")
                except Exception:
                    with self._inbox() as db:
                        db.execute(
                            "UPDATE socket_replies SET state='unknown',error="
                            "'chat_outcome_unknown' WHERE request_id=?",
                            (identity,),
                        )
                    continue
                with self._inbox() as db:
                    db.execute(
                        "UPDATE socket_replies SET state='completed',reply=? WHERE request_id=?",
                        (reply, identity),
                    )
                    db.execute("UPDATE inbox SET delivered=1 WHERE id=?", (identity,))
                processed += 1
        finally:
            self._processing.release()
        return processed

    # ---- dialogue lane (chat-concurrency) -------------------------------
    # process_pending() stays the single-at-a-time path used by the daemon's
    # scheduler for streaming turns. The dialogue lane needs to claim a BURST of
    # plain chat rows with one atomic claim so that (a) three quick messages cost
    # one model call and (b) a claim is still never executed twice: every row is
    # moved to delivered=2/dispatched_unknown inside the same BEGIN IMMEDIATE
    # before any model work starts, exactly like process_pending().

    def claim_dialogue_batch(
        self, *, merge_seconds: float = 0.0, max_items: int = 8
    ) -> list[tuple[str, dict[str, Any]]]:
        """Claim pending non-streaming chat rows as one ordered dialogue turn.

        Returns [] when the lane is busy, nothing is pending, or chat is off.
        The caller MUST answer the claim through complete_dialogue() or
        fail_dialogue(); leaving it unanswered keeps those rows
        'dispatched_unknown' (an honest uncertain outcome), never re-executed.
        """
        if self.chat_handler is None or max_items < 1:
            return []
        if not self._dialogue_claim_lock.acquire(timeout=5.0):
            return []
        try:
            if self._stop.is_set():
                return []
            with self._inbox() as db:
                db.execute("BEGIN IMMEDIATE")
                # CROSS JOIN fixes the loop order: socket_replies is the small
                # side (dozens of rows), so this claim touches only the rows it
                # is about instead of scanning the shared inbox's ~30k pending
                # sensor rows while holding a write lock.
                rows = db.execute(
                    "SELECT i.id,i.payload FROM socket_replies r CROSS JOIN inbox i "
                    "ON i.id=r.request_id WHERE r.state='pending' AND i.delivered=0 "
                    "AND json_extract(i.payload,'$.streaming') IS NOT 1 "
                    "ORDER BY i.rowid"
                ).fetchall()
                claimed: list[tuple[str, dict[str, Any]]] = []
                if rows:
                    first_stamp = self._payload_stamp(rows[0][1])
                    for identity, payload in rows:
                        if len(claimed) >= max_items:
                            break
                        try:
                            request = json.loads(payload)
                        except (TypeError, ValueError):
                            continue
                        stamp = self._payload_stamp(payload)
                        if (
                            claimed
                            and merge_seconds > 0
                            and first_stamp is not None
                            and (stamp is None or stamp - first_stamp > merge_seconds)
                        ):
                            break  # Burst ended; the rest belongs to a later turn.
                        db.execute("UPDATE inbox SET delivered=2 WHERE id=?", (identity,))
                        db.execute(
                            "UPDATE socket_replies SET state='dispatched_unknown' "
                            "WHERE request_id=?",
                            (identity,),
                        )
                        claimed.append((identity, request))
            return claimed
        finally:
            self._dialogue_claim_lock.release()

    @staticmethod
    def _payload_stamp(payload: str) -> float | None:
        try:
            return datetime.fromisoformat(json.loads(payload)["timestamp"]).timestamp()
        except (KeyError, TypeError, ValueError):
            return None

    def supersede_dialogue(self, identities: Sequence[str], latest: str) -> None:
        """Retire correction predecessors without publishing duplicate answers."""
        with self._inbox() as db:
            for identity in identities:
                db.execute("UPDATE socket_replies SET state='superseded',reply=NULL,error=? "
                           "WHERE request_id=? AND state='dispatched_unknown'", (latest, identity))
                db.execute("UPDATE inbox SET delivered=1 WHERE id=?", (identity,))

    def complete_dialogue(self, identities: Sequence[str], reply: str) -> None:
        """Mark one merged turn done for every claimed request id at once."""
        if not identities:
            return
        with self._inbox() as db:
            for identity in identities:
                db.execute(
                    "UPDATE socket_replies SET state='completed',reply=?,error=NULL "
                    "WHERE request_id=?",
                    (reply, identity),
                )
                db.execute("UPDATE inbox SET delivered=1 WHERE id=?", (identity,))
        if self.notify:
            self.notify()

    def fail_dialogue(self, identities: Sequence[str], error: str) -> None:
        """Known failure: the rows become 'unknown' so no client waits forever."""
        if not identities:
            return
        with self._inbox() as db:
            for identity in identities:
                db.execute(
                    "UPDATE socket_replies SET state='unknown',error=? WHERE request_id=?",
                    (error, identity),
                )
        if self.notify:
            self.notify()

    def dialogue_pending_count(self) -> int:
        """Pending plain-chat rows (used by think()'s yield check).

        Called every 50 ms while idle, so it must never scan the shared
        ``inbox``: that table also holds tens of thousands of undelivered sensor
        rows. Measured on the production 800 MB daemon.db, the old inbox-driven
        join took 61 ms per call, held a read lock for that whole time and
        starved the daemon's writers ("database is locked"). CROSS JOIN pins
        ``socket_replies`` (dozens of rows) as the outer loop: 0.02 ms.
        """
        with self._inbox() as db:
            row = db.execute(DIALOGUE_PENDING_SQL).fetchone()
        return int(row[0]) if row else 0


def self_evaluate():
    """Probe the configured protocol bounds without opening sockets or databases."""
    from datetime import datetime

    checks = {
        "request_budget_positive": type(MAX_REQUEST_BYTES) is int and MAX_REQUEST_BYTES > 0,
        "chat_budget_within_request": type(MAX_CHAT_BYTES) is int
        and 0 < MAX_CHAT_BYTES <= MAX_REQUEST_BYTES,
        "server_lifecycle": "explicit_start_stop"
        if callable(getattr(JarvisSocketServer, "start", None))
        and callable(getattr(JarvisSocketServer, "stop", None))
        else "incomplete",
    }
    return {
        "module": "jarvis_socket",
        "domain": "local Unix socket chat and query transport",
        "current_version": "bounded NDJSON requests with explicit server lifecycle and uncertain-outcome persistence",
        "known_limitations": [
            "Requires daemon-owned scheduler processing for chat work.",
            "Evaluation checks public configuration and methods; it does not start or connect to the daemon.",
        ],
        "improvement_directions": [
            "Add a read-only readiness endpoint reflecting active server lifecycle and handler availability."
        ],
        "last_evaluated_at": datetime.now(UTC).isoformat(),
        "checks": checks,
        "ok": all(v is True for v in checks.values()),
    }
