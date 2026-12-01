import approval_view  # 只读待批视图（无写接口，见 approval_view 模块文档）
# Append-only snippet for packaging/secretary.py; no product module installation.
# Web search is intentionally absent: search.py can start threads/network and read
# credentials. These helpers expose fixed local sources, not arbitrary paths/SQL.
import datetime as _sr_datetime
import json as _sr_json
from pathlib import Path as _SRPath
import re as _sr_re
import sqlite3 as _sr_sqlite
import stat as _sr_stat
import time as _sr_time
import unicodedata as _sr_unicode
from zoneinfo import ZoneInfo as _SRZoneInfo
from sir_profile import context_memory as _sr_context_memory

# Pure metadata; behavior is exercised against temporary stores by gate tests.
def self_evaluate():
    return {"ok": True, "read_only": True, "queries": 5,
            "sqlite_mode": "ro", "statement_seconds": _SR_SECONDS,
            "output_bytes": _SR_BYTES, "runtime_verified": False}


_SR_BYTES = 4096
_SR_SECONDS = 0.25
_SR_ROWS = 6
_SR_TEXT = 240


def _sr_argument(argument):
    # Never stringify arbitrary objects supplied by a model/tool caller.
    return argument[:512] if isinstance(argument, str) else ""


def _drop_credential_like(items):
    """Credential-like memories are refused (dropped), not merely masked."""
    kept = []
    for item in items or []:
        text = _sr_json.dumps(item, ensure_ascii=False, default=str) if isinstance(item, dict) else str(item)
        if not _content_credential_like(text.encode("utf-8", "replace"), include_short=True):
            kept.append(item)
    return kept


def _read_approvals_view(root):
    """显式传根：秘书读的永远是配置好的 data root。"""
    return approval_view.approval_view(root)


def _sr_result(value):
    """Bound the entire envelope, including Unicode JSON escaping overhead."""
    if isinstance(value.get("items"), list):
        # Every fixed query (timeline, tasks, memory…): credential-like rows are dropped.
        value["items"] = _drop_credential_like(value["items"])
    value = _sanitize(value)
    value.setdefault("truncated", False)
    while len(_sr_json.dumps(value, ensure_ascii=True, allow_nan=False).encode("utf-8")) > _SR_BYTES:
        value["truncated"] = True
        if value.get("items"):
            value["items"].pop()
        else:
            return {"ok": False, "error": "output_limit", "truncated": True}
    return value


def _sr_path(root, relative, *, optional=False):
    """Only fixed caller-owned paths; reject symlinks, FIFOs and devices."""
    path = _SRPath(_safe_path(str(root), directory=True))
    # Do not resolve(): a dangling source must not redirect into another tree.
    for part in _SRPath(relative).parts:
        path = path / part
        try:
            info = path.lstat()
        except FileNotFoundError:
            if optional:
                return None
            raise
        if _sr_stat.S_ISLNK(info.st_mode):
            raise ValueError("unsafe_source")
        if part != _SRPath(relative).parts[-1]:
            if not _sr_stat.S_ISDIR(info.st_mode):
                raise ValueError("unsafe_source")
        elif not _sr_stat.S_ISREG(info.st_mode):
            raise ValueError("unsafe_source")
    _safe_path(str(path))
    return path


def _sr_authorize(action, first, second, database, trigger):
    # Strict SELECT allowlist: no PRAGMA, ATTACH, temp schema, DDL or DML.
    if action == _sr_sqlite.SQLITE_SELECT:
        return _sr_sqlite.SQLITE_OK
    if action == _sr_sqlite.SQLITE_READ and database in {"main", None}:
        return _sr_sqlite.SQLITE_OK
    if action == _sr_sqlite.SQLITE_FUNCTION and (second or "").casefold() in {
        "count", "sum", "avg", "min", "max", "length", "lower", "upper", "instr",
        "date", "datetime", "strftime", "julianday", "coalesce", "ifnull", "abs", "round", "json_extract"
    }:
        return _sr_sqlite.SQLITE_OK
    return _sr_sqlite.SQLITE_DENY


def _sr_select(root, relative, sql, parameters=(), *, deadline=None):
    """Private fixed-SQL reader, never a model-selected SQL tool.

    mode=ro reads current committed WAL; the authorizer refuses all mutation.
    This runs as the owning jarvis user, without immutable snapshot staleness.
    """
    started = _sr_time.monotonic()
    deadline = min(deadline if deadline is not None else started + _SR_SECONDS,
                   started + _SR_SECONDS)
    path = _sr_path(root, relative)
    identity = path.lstat()
    for suffix in ("-wal", "-shm", "-journal"):
        # Validation only: an existing sidecar must be a regular non-link file
        # inside the root (raises otherwise); SQLite opens it by name itself.
        _sr_path(root, relative + suffix, optional=True)
    if not sql.lstrip().upper().startswith("SELECT "):
        raise ValueError("select_only")
    if _sr_time.monotonic() >= deadline:
        raise TimeoutError("read_timeout")
    connection = _sr_sqlite.connect(
        path.as_uri() + "?mode=ro", uri=True, timeout=0.05,
        isolation_level=None,
    )
    try:
        after = path.lstat()
        if (after.st_dev, after.st_ino) != (identity.st_dev, identity.st_ino) or _sr_stat.S_ISLNK(after.st_mode):
            raise ValueError("unsafe_source")
        connection.set_authorizer(_sr_authorize)
        connection.set_progress_handler(lambda: int(_sr_time.monotonic() >= deadline), 100)
        connection.row_factory = _sr_sqlite.Row
        cursor = connection.execute(sql, parameters)
        rows = []
        for row in cursor.fetchmany(_SR_ROWS):
            item = {}
            for key, value in dict(row).items():
                if isinstance(value, bytes):
                    value = value[:960].decode("utf-8", errors="replace")[:_SR_TEXT]
                elif isinstance(value, str):
                    value = value[:_SR_TEXT]
                elif isinstance(value, float) and not float("-inf") < value < float("inf"):
                    value = None
                item[key] = value
            rows.append(item)
        if _sr_time.monotonic() >= deadline:
            raise TimeoutError("read_timeout")
        return rows
    finally:
        connection.close()


def _sr_failure(error):
    if isinstance(error, FileNotFoundError):
        return "missing_source"
    if isinstance(error, TimeoutError) or (
        isinstance(error, _sr_sqlite.OperationalError) and "interrupt" in str(error).lower()
    ):
        return "read_timeout"
    if isinstance(error, ValueError) and str(error) in {
        "unsafe_source", "live_journal_unavailable", "oversize_source", "invalid_heartbeat"
    }:
        return str(error)
    return "source_unavailable"


def read_task_progress(root, argument=""):
    """Latest ledger records, optionally matching an exact opaque task id."""
    identity = _sr_argument(argument).strip()
    deadline = _sr_time.monotonic() + _SR_SECONDS
    items, errors = [], []
    # Task facts come only from the two real ledgers under the configured data
    # root (task ledger and CEO company ledger), never a same-named file elsewhere.
    statements = (
        ("task-ledger.db", "SELECT task_id, state, title, updated_at "
         "FROM tasks WHERE (?='' OR task_id=?) ORDER BY updated_at DESC LIMIT 6"),
        ("company.db", "SELECT id AS task_id, status AS state, summary AS title, "
         "result_summary, created_at FROM tasks WHERE (?='' OR id=?) ORDER BY created_at DESC LIMIT 6"),
    )
    for source, sql in statements:
        try:
            for row in _sr_select(root, source, sql, (identity, identity), deadline=deadline):
                items.append({"source": source, **row})
        except (OSError, ValueError, _sr_sqlite.Error, TimeoutError) as error:
            errors.append({"source": source, "error": _sr_failure(error)})
    return _sr_result({"ok": bool(items), "empty": not items and not errors, "items": items,
                       "errors": errors, "limit_per_source": _SR_ROWS})


def read_recent_timeline(root, argument=""):
    """Newest public conversation messages, returned in chronological order."""
    source = "engine-home/state.db"
    # argument is deliberately ignored: it cannot select sessions or files.
    try:
        rows = _sr_select(root, source,
            "SELECT id, session_id, role, content, timestamp FROM messages "
            "WHERE role IN ('user','assistant') ORDER BY timestamp DESC,id DESC LIMIT 6")
        rows = [row for row in rows if not any(
            str(row.get("session_id", "")).casefold().startswith(prefix)
            for prefix in ("task-", "inner-", "selftest-")
        )]
        return _sr_result({"ok": bool(rows), "source": source, "items": list(reversed(rows)),
                           "limit": _SR_ROWS, "content_limit_chars": _SR_TEXT})
    except (OSError, ValueError, _sr_sqlite.Error, TimeoutError) as error:
        return _sr_result({"ok": False, "source": source, "items": [],
                           "error": _sr_failure(error)})


class _ReadProfile:
    """Duck-typed read adapter: never construct the writable SirProfile store."""
    def __init__(self, root, deadline=None):
        self.root = root
        self.deadline = deadline

    def get_high_confidence(self, threshold, *, limit, timeout):
        return _sr_select(self.root, "sir_profile.db",
            "SELECT id, category, key, value, source, confidence FROM facts "
            "WHERE confidence>=? ORDER BY confidence DESC LIMIT 6", (threshold,), deadline=self.deadline)


def read_memory(root, argument=""):
    """Read active facts without constructing the write-capable MemoryStore.

    Safe facts-SQL fallback: normalized literal substring, not vector recall or
    the product lexical_search trigram/bigram ranking. Preserve source columns.
    """
    deadline = _sr_time.monotonic() + _SR_SECONDS
    query = _sr_re.sub(r"[\W_]+", "", _sr_unicode.normalize(
        "NFKC", _sr_argument(argument))).casefold()
    source = "memory.db"
    try:
        # Filter in SQL first so older matching facts are found (not only the newest 6).
        if query:
            rows = _sr_select(root, source,
                "SELECT id, content, normalized, source_session, source_message, created_at FROM facts "
                "WHERE status='active' AND instr(lower(normalized), ?) > 0 "
                "ORDER BY created_at DESC LIMIT 6", (query,), deadline=deadline)
        else:
            rows = _sr_select(root, source,
                "SELECT id, content, normalized, source_session, source_message, created_at FROM facts "
                "WHERE status='active' ORDER BY created_at DESC LIMIT 6", (), deadline=deadline)
        rows = [{key: value for key, value in row.items() if key != "normalized"} for row in rows]
        # Credential-like memories are refused, not merely masked downstream.
        rows = _drop_credential_like(rows)
        profile_items = _sr_context_memory(_ReadProfile(root, deadline), None,
            _sr_argument(argument), byte_budget=1800, backfill_byte_cap=0)
        profile_items = _drop_credential_like(profile_items)
        return _sr_result({"ok": True, "source": source, "items": (rows + profile_items)[:_SR_ROWS],
                           "retrieval": "normalized_literal_substring+profile_context_memory", "vector": False,
                           "limit": _SR_ROWS, "content_limit_chars": _SR_TEXT})
    except (OSError, ValueError, _sr_sqlite.Error, TimeoutError) as error:
        try:
            profile_items = _sr_context_memory(_ReadProfile(root, deadline), None,
                _sr_argument(argument), byte_budget=1800, backfill_byte_cap=0)
        except (OSError, ValueError, _sr_sqlite.Error, TimeoutError, RecursionError):
            profile_items = []
        profile_items = _drop_credential_like(profile_items)
        if profile_items:
            return _sr_result({"ok": True, "source": "sir_profile.db", "items": profile_items,
                               "retrieval": "profile_context_memory", "vector": False})
        return _sr_result({"ok": False, "source": source, "items": [],
                           "error": _sr_failure(error), "vector": False})


def read_self_status(root, argument=""):
    """Report bounded heartbeat evidence, not an assertion that a process lives."""
    source = "daemon.heartbeat"
    deadline = _sr_time.monotonic() + _SR_SECONDS
    try:
        path = _sr_path(root, source)
        if _sr_time.monotonic() >= deadline:
            raise TimeoutError("read_timeout")
        # O_NOFOLLOW component-wise open: a swap after _sr_path cannot redirect us.
        with _open_file(str(path)) as stream:
            if os.fstat(stream.fileno()).st_size > 8192:
                raise ValueError("oversize_source")
            raw = stream.read(8193)
        if _sr_time.monotonic() >= deadline:
            raise TimeoutError("read_timeout")
        if _content_credential_like(raw, include_short=True):
            raise ValueError("credential_like_content")
        if len(raw) > 8192:
            raise ValueError("oversize_source")
        heartbeat = _sr_json.loads(raw)
        if not isinstance(heartbeat, dict):
            raise ValueError("invalid_heartbeat")
        item = {}
        for key in ("status", "phase", "pid", "wall_time", "logical_time", "ticks", "timeline_id"):
            value = heartbeat.get(key)
            if isinstance(value, str):
                item[key] = value[:160].encode("utf-8", errors="replace").decode("utf-8")
            elif value is None or isinstance(value, (bool, int)):
                # A giant JSON integer must not bypass the overall output cap.
                item[key] = value if value is None or len(str(value)) <= 40 else None
            elif isinstance(value, float) and float("-inf") < value < float("inf"):
                item[key] = value
        return _sr_result({"ok": True, "source": source, "items": [item],
                           "liveness_verified": False})
    except (OSError, ValueError, RecursionError, TimeoutError) as error:
        return _sr_result({"ok": False, "source": source, "items": [],
                           "error": _sr_failure(error)})


def read_approvals(root, argument=""):
    """待批项只读视图：谁在等 Sir 点头、等多久（审批闸合并 S1 的消费口）。

    只调 :mod:`approval_view`（它自己不写、不过期、逐源隔离、永不抛），这里只负责把它塞进秘书的
    统一信封并受输出上限约束。``argument`` 被忽略：不能借参数去选别的存储。

    **整段都在保护范围内**：视图返回 None/非映射、取 items 出问题、甚至信封处理本身抛异常，
    都收敛成结构化失败 —— 秘书链路绝不因为这条路断掉（reviewer r1 medium）。
    """
    try:
        view = _read_approvals_view(root)
        if not isinstance(view, dict):
            raise ValueError("approval_view_returned_" + type(view).__name__)
        items = [item for item in (view.get("items") or []) if isinstance(item, dict)]
        envelope = {
            "ok": bool(items) or not view.get("errors"),
            "empty": not items and not view.get("errors"),
            "items": items[:_SR_ROWS],
            "counts": view.get("counts") or {},
            "errors": view.get("errors") or {},
            "warnings": view.get("warnings") or {},
            "read_only": True,
            "limit": _SR_ROWS,
        }
        return _sr_result(envelope)
    except BaseException as error:  # noqa: BLE001 - 连信封失败也要可用
        try:
            return _sr_result({"ok": False, "error": _sr_failure(error), "items": []})
        except BaseException:  # noqa: BLE001 - _sr_result 自己坏了也不能抛
            return {"ok": False, "error": type(error).__name__, "items": [], "truncated": True}


def read_current_time(root, argument=""):
    """No file access; report the clock with an explicit Asia/Shanghai offset."""
    now = _sr_datetime.datetime.now(_SRZoneInfo("Asia/Shanghai"))
    return _sr_result({"ok": True, "source": "system_clock", "timezone": "Asia/Shanghai",
                       "iso8601": now.isoformat(timespec="seconds")})


# v3 generic tools live here to retain the existing registered module boundary.
"""Secretary v3: bounded local reads, credential exclusion, no model execution.

Generic v3 tools return {ok, source, data, truncated, pagination}; the v2 fixed
queries (task progress, timeline, memory, self status, time) keep their v2 shapes
(items / iso8601) that their callers read. File line
numbers are one-based; directory/scan/SQL row offsets are zero-based. Scan cursors
are best-effort offsets over a fresh bounded walk, not durable snapshot tokens.
Patterns are literal substrings; filename globs do not match path separators.
"""
import contextlib
import contextvars
import fnmatch
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import time


MAX_OUTPUT_BYTES = 16384
MAX_SCAN_ENTRIES = 1200
MAX_SCAN_BYTES = 2 * 1024 * 1024
MAX_FILE_BYTES = 256 * 1024
MAX_LINE_BYTES = 8192
MAX_CELL_CHARS = 1024
# A readable file is scanned whole; larger files are refused (rsec4k).
_MAX_SECRET_SCAN_BYTES = 8 * 1024 * 1024

MAX_ROWS = 80
SCAN_SECONDS = 0.5
SQL_SECONDS = 0.25
_REDACTED = "[REDACTED]"
# 2026-11-16 自查修正：这里原来把裸词 `private` 也算凭据词，而 **macOS 的临时目录
# 真实路径就是 `/private/var/...`** —— 于是所有放在临时目录下的数据源全被判成
# "凭据路径"（secretary 读取链路 26 次 ValueError: credential_source，24 项断言崩）。
# 改为：`private` 只在**文件名**形态下算凭据（private.key / id_rsa / *.pem …），
# 目录层级里的 `private` 不再误判。
_CREDENTIAL_WORD = re.compile(r"(?:^|[._\-\s])(?:cookies?|tokens?|credentials?|secrets?|passwords?|passwd|pwd|auth|keys?|api[_-]?keys?)(?:$|[._\-\s])", re.I)
_ENGINE_HOME_SEGMENTS = frozenset({
    ".hermes", "engine-home", "hermes-home", "lane-home", "plus-home",
    "inner-home",
})
_ENGINE_CONFIG_NAMES = frozenset({"config.yaml", "inner-config.yaml"})
_CONTENT_CREDENTIALS = (
    re.compile(rb"\bsk-[A-Za-z0-9][A-Za-z0-9_-]{8,}\b", re.I),
    re.compile(rb"\bBearer[ \t]+[A-Za-z0-9._~+/=-]{8,}", re.I),
    re.compile(rb"-----BEGIN(?: [A-Z][A-Z0-9 ]+)?-----"),
)
_SHORT_SECRET_CHARS = re.compile(r"^[A-Za-z0-9_+./=:-]+$")
_SECRET_SCAN_CHUNK = 64 * 1024

_REDACTIONS = (
    re.compile(r"\bsk-[A-Za-z0-9_\-]+", re.I),
    re.compile(r"\bBearer[ \t]+[^\s\"'<>;,]+", re.I),
    re.compile(r"-----BEGIN(?: [A-Z]+)? PRIVATE KEY-----|-----END(?: [A-Z]+)? PRIVATE KEY-----"),
    re.compile(r"\b(?:auth(?:entication|orization)?|verification|security|login|one[ -]?time|otp)[ _-]*(?:code)?[\s:=\-]+[A-Za-z0-9-]{4,12}\b", re.I),
    re.compile(r"\b(?:code|验证码|校验码|动态码)[\s:=：-]*[0-9]{4,8}\b", re.I),
    re.compile(r"\b(?:password|passwd|secret|token|api[_-]?key|cookie|authorization)[\s:=]+[^\s\"'<>;,]+", re.I),
    re.compile(r"(?<![A-Za-z0-9_+/-])[A-Za-z0-9_+/-]{32,}={0,2}(?![A-Za-z0-9_+/-])"),
)
# Absolute paths, and relative paths with at least one separator (config/password.txt).
# Bare single-component credential names (".env", "password.txt", "id_rsa", "token"):
# a path matcher needs a separator, so these are masked by name.
_BARE_CREDENTIAL_NAME = re.compile(
    r"(?<![\w/.-])(?:\.env(?:\.[\w-]+)?|\.netrc|\.pgpass|id_(?:rsa|ed25519|ecdsa|dsa)|"
    r"[\w-]*(?:password|passwd|secret|token|credential|api[_-]?key|private[_-]?key)[\w-]*\.(?:txt|key|json|env|pem|conf|ini|ya?ml))"
    r"(?![\w/.-])", re.I)
_PATH_TOKEN = re.compile(r"(?:[A-Za-z]:)?/[^\s\"'<>\[\]{},;]+|(?<![\w/.:-])[\w.-]+(?:/[\w.-]+)+")


def tools_self_evaluate():
    """Pure metadata, not a claim that production behavior was exercised."""
    return {"ok": True, "read_only": True, "queries": 6,
            "sqlite_mode": "ro", "statement_seconds": SQL_SECONDS,
            "output_bytes": MAX_OUTPUT_BYTES, "runtime_verified": False}


def _local_etc_root():
    """Control-plane directory: BASE/etc/jarvis on the local install, else /etc/jarvis.

    Mirrors site_paths without importing it (the read-only boundary audit allows
    only a fixed import set)."""
    base = os.environ.get("JARVIS_BASE", "").strip()
    # Fail closed when JARVIS_BASE is unset: still guard the known local install.
    return os.path.join(base or "/Volumes/扩展硬盘/软件开发/JARVIS", "etc", "jarvis")


def _credential_path(path):
    """Lexical exclusion checked before and after realpath; never read content."""
    if not isinstance(path, str):
        return True
    raw = path.replace("\\", "/")
    parts = [part for part in raw.casefold().split("/") if part]
    lowered = [part.casefold() for part in parts]
    basename = lowered[-1] if lowered else ""
    # Names that are credentials regardless of their parent directory.
    if (basename.startswith("private") or basename.endswith((".pem", ".key", ".p12", ".pfx"))
            or ".ssh" in lowered or any(part.startswith("id_") for part in lowered)
            or any(_CREDENTIAL_WORD.fullmatch(part) or _CREDENTIAL_WORD.search(part) or part in
                   {"cookie", "cookies", "token", "tokens", "credential", "credentials", "password", "passwords"}
                   for part in lowered)
            or basename in {".env", "smtp.env", "wb-accounts.json", "codex-line.json", ".netrc", ".pgpass", ".npmrc", "accounts.json", "auth.json"}
            or basename.startswith(".env.")
            or basename.endswith((".key", ".pem", ".p12", ".p8", ".pfx", ".pass", ".token"))
            or _CREDENTIAL_WORD.search(basename)
            or any(word in basename for word in ("cookie", "token", "credential", "password"))):
        return True
    # Engine/worker homes contain rendered provider configuration and auth state.
    home_indexes = [i for i, part in enumerate(lowered) if part in _ENGINE_HOME_SEGMENTS]
    if home_indexes:
        home = max(home_indexes)
        if (any(basename == name or basename.startswith(name + ".") for name in
                _ENGINE_CONFIG_NAMES | {"auth.json"}) or "backups" in lowered[home:]):
            return True
    normalized = os.path.normpath(raw).replace("\\", "/").casefold()
    if normalized in {"/etc/shadow", "/etc/gshadow"}:
        return True
    # The local install keeps the same control plane at site_paths ETC_ROOT
    # (BASE/etc/jarvis on the Mac): closed to every file, backups included.
    _etc_local = os.path.normpath(os.path.realpath(_local_etc_root())).replace("\\", "/").casefold()
    _real = os.path.normpath(os.path.realpath(raw)).replace("\\", "/").casefold()
    if (normalized == "/etc/jarvis" or normalized.startswith("/etc/jarvis/") or normalized == _etc_local
            or normalized.startswith(_etc_local + "/") or _real == _etc_local
            or _real.startswith(_etc_local + "/")):
        # /etc/jarvis is a credential-bearing control plane. Keep the
        # secretary closed to every regular file in it, including route JSON;
        # route metadata is not needed for ordinary owner queries.
        return True
    if len(parts) >= 2 and parts[0] == "proc" and basename in {"environ", "cmdline"}:
        return True
    return False


def _safe_path(value, directory=False):
    if not isinstance(value, str):
        try:
            value = str(_SRPath(value))
        except (TypeError, ValueError):
            raise ValueError("invalid_path") from None
    if not value or len(value) > 4096 or "\x00" in value:
        raise ValueError("invalid_path")
    if _credential_path(value):
        raise ValueError("credential_source")
    path = os.path.realpath(os.path.abspath(value))
    if _credential_path(path):
        raise ValueError("credential_source")
    info = os.stat(path, follow_symlinks=False)
    if not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)):
        raise ValueError("unsafe_source")
    return path


def _open_directory(path):
    parts = Path(path).parts
    fd = os.open(parts[0], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for component in parts[1:]:
            child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _open_file(path):
    """Open resolved components with O_NOFOLLOW; reject special files before read.

    Ancestor directory descriptors prevent a symlink swap between realpath and
    open from redirecting a read. O_NONBLOCK prevents a swapped FIFO from hanging.
    """
    parts = Path(path).parts
    fd = os.open(parts[0], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for component in parts[1:-1]:
            child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        file_fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        try:
            if not stat.S_ISREG(os.fstat(file_fd).st_mode):
                raise ValueError("unsafe_source")
            return os.fdopen(file_fd, "rb")
        except BaseException:
            os.close(file_fd)
            raise
    finally:
        os.close(fd)


_SENSITIVE_KEY = re.compile(
    r"(?<![A-Za-z])(?:password|passwd|pass|pwd|secret|token|api[_-]?key|key|cookie|authorization|auth|credential|session)(?![A-Za-z])",
    re.I)
_QUOTED_SECRET = re.compile(r"([\"'](?:password|passwd|pass|pwd|secret|token|api[_-]?key|key|cookie|authorization|auth|credential|session)[\"']\s*:\s*)([\"'])(.*?)\2", re.I)


_SECRET_ASSIGNMENT = re.compile(
    r'''(?i)(?<![\w.-])(["']?[\w.-]{0,64}(?:api[_-]?key|password|passwd|pass|pwd|secret|token|authorization|auth|key|credential|cookie|session)[\w.-]{0,64}["']?[ \t]*[:=][ \t]*)(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,}\]<>;]+)''')
# Whole-file refusal for real secret assignments: a credential-named key with a
# non-placeholder value of 8+ chars (password=xxxxxxxx, api_key: "…"). Masking
# alone (_SECRET_ASSIGNMENT) is kept for shorter or generic matches.
_SECRET_VALUE_ASSIGNMENT = re.compile(
    r'''(?im)^[ \t]*(?:export[ \t]+)?["']?[a-z0-9_.-]{0,24}(?:api[_-]?key|password|passwd|pwd|secret|access[_-]?token|auth[_-]?token|private[_-]?key)["']?[ \t]*[:=][ \t]*(["']?)(?=[^\s"',;()\[\]{}]*\d)(?!\$\{|<|\*{3}|x{6}|changeme|your[_-])[A-Za-z0-9+/=_~-]{12,}\1[ \t]*(?:#.*)?$''')
_PEM_BLOCK = re.compile(r"-----BEGIN ([A-Z0-9 ]+)-----.*?(?:-----END \1-----|$)", re.S)


_YAML_SECRET_BLOCK = re.compile(r'(?im)^[ \t]*[\w.-]*(?:api[_-]?key|private[_-]?key|secret|token|password|passwd|pwd|credential|auth|cookie)[\w.-]*[ \t]*:[ \t]*[|>][-+0-9]*[ \t]*(?:#.*)?$')
_SQL_SECRET_READ = contextvars.ContextVar("secretary_sql_secret_read", default=None)


def _content_credential_like(raw: bytes, *, include_short=False, include_assignment=True) -> bool:
    """Return true when bytes contain a key-shaped secret marker."""
    text = raw.decode("utf-8", errors="replace")
    return (any(pattern.search(raw) for pattern in _CONTENT_CREDENTIALS)
            or (include_assignment and bool(_SECRET_VALUE_ASSIGNMENT.search(text)))
            or bool(_YAML_SECRET_BLOCK.search(text))
            or bool(_PEM_BLOCK.search(text))
            or (include_short and _looks_short_secret(text)))


def _looks_short_secret(text: str) -> bool:
    """Reject the small, one-line, no-space high-entropy password-file shape."""
    if not text or len(text.encode("utf-8")) >= 256 or "\n" in text or "\r" in text or any(c.isspace() for c in text):
        return False
    if len(text) < 16 or not _SHORT_SECRET_CHARS.fullmatch(text):
        return False
    classes = sum((any(c.islower() for c in text), any(c.isupper() for c in text), any(c.isdigit() for c in text)))
    frequencies = [text.count(char) / len(text) for char in set(text)]
    entropy = -sum(p * math.log2(p) for p in frequencies)
    # Mixed-class tokens at 3.5 bits; single-class tokens need a higher bar
    # (a long random lowercase token is still a secret).
    return (classes >= 2 and entropy >= 3.5) or (len(text) >= 24 and entropy >= 4.0)


def _hardlink_safe(path, info):
    """Any multiply-linked file is refused (fail-closed); siblings are not enumerated."""
    return info.st_nlink <= 1


def _scan_file_content(stream, *, deadline, maximum=_MAX_SECRET_SCAN_BYTES):

    """Scan the complete bounded file before any page or tail is exposed."""
    info = os.fstat(stream.fileno())
    if not _hardlink_safe(stream.name, info):
        raise ValueError("unsafe_source")
    chunks, remaining = [], maximum
    while remaining:
        if time.monotonic() >= deadline:
            raise TimeoutError("read_timeout")
        chunk = stream.read(min(_SECRET_SCAN_CHUNK, remaining))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    raw = b"".join(chunks)
    blocked = _content_credential_like(raw, include_short=info.st_size < 256)
    if blocked:
        raise ValueError("credential_like_content")
    if info.st_size > maximum or (remaining == 0 and stream.read(1)):
        # rsec4k: an unscanned tail could hold a secret, so a file larger than
        # the scan limit is refused whole instead of returning its scanned prefix.
        raise ValueError("oversize_source")
    return raw, False


def _sanitize_text(value):
    # Redact credential paths embedded in logs/cells as well as source paths.
    if _YAML_SECRET_BLOCK.search(value):
        return _REDACTED
    value = _PEM_BLOCK.sub(_REDACTED, value)
    value = _REDACTIONS[1].sub(_REDACTED, value)
    value = _BARE_CREDENTIAL_NAME.sub(_REDACTED, value)
    value = _SECRET_ASSIGNMENT.sub(lambda m: m.group(1) + _REDACTED, value)
    value = _QUOTED_SECRET.sub(lambda m: m.group(1) + m.group(2) + _REDACTED + m.group(2), value)
    value = _PATH_TOKEN.sub(lambda m: _REDACTED if _credential_path(m.group()) else m.group(), value)
    for expression in _REDACTIONS:
        if expression is _REDACTIONS[-1]:
            # Long filesystem paths and ordinary identifiers are not random
            # secrets. Redact opaque mixed-class/high-entropy tokens instead.
            def opaque(match):
                token = match.group()
                if (token.startswith("/") or any(
                    path.start() <= match.start() and path.end() >= match.end()
                    for path in _PATH_TOKEN.finditer(value)
                )) and not any(
                    # a path component that is itself an opaque secret is still masked
                    len(part) >= 24 and sum((any(c.islower() for c in part), any(c.isupper() for c in part),
                                             any(c.isdigit() for c in part))) >= 3
                    for part in re.split(r"[/\\.]", token)
                ):
                    return token
                if len(token) > 4096:
                    return _REDACTED
                classes = sum((any(c.islower() for c in token), any(c.isupper() for c in token),
                               any(c.isdigit() for c in token)))
                frequencies = [token.count(char) / len(token) for char in set(token)]
                entropy = -sum(p * math.log2(p) for p in frequencies)
                return _REDACTED if classes >= 3 or (classes >= 2 and entropy >= 4.1) or re.fullmatch(r"[0-9a-fA-F]{32,}", token) else token
            value = expression.sub(opaque, value)
        else:
            value = expression.sub(_REDACTED, value)
    return value.encode("utf-8", errors="replace").decode("utf-8")


_SANITIZE_MAX_DEPTH = 64


def _sanitize(value, _depth=0, _seen=None):
    # tuple/set 原来落到末尾"原样返回"，JSON 编码器却能正常序列化 → 里面的秘密
    # 直接进结果（复审 finding 17/29）；自引用结构会撞 RecursionError（finding 30）。
    if _seen is None:
        _seen = set()
    if isinstance(value, str):
        return _sanitize_text(value)
    if isinstance(value, (bytes, bytearray)):
        try:
            return _sanitize_text(bytes(value).decode("utf-8", "surrogateescape"))
        except (UnicodeError, LookupError):
            return _REDACTED
    if _depth > _SANITIZE_MAX_DEPTH:
        return _REDACTED
    if isinstance(value, (list, tuple, set, frozenset)):
        if id(value) in _seen:
            return _REDACTED
        _seen.add(id(value))
        try:
            walked = [_sanitize(item, _depth + 1, _seen) for item in value]
        finally:
            _seen.discard(id(value))
        if isinstance(value, tuple):
            return tuple(walked)
        if isinstance(value, (set, frozenset)):
            try:
                return type(value)(walked)
            except TypeError:
                return _REDACTED
        return walked
    if isinstance(value, dict):
        if id(value) in _seen:
            return _REDACTED
        _seen.add(id(value))

        def clean_item(key, item):
            label = _sanitize_text(str(key))
            # Provenance labels are metadata, not secret-bearing assignments.
            # Actual SQL labels remain blocked by the authorizer below.
            protected_label = str(key).casefold() in {"source_session", "source_session_id"}
            return label, _REDACTED if _SENSITIVE_KEY.search(str(key)) and not protected_label else _sanitize(item)
        try:
            return dict(clean_item(key, item) for key, item in value.items())
        finally:
            _seen.discard(id(value))
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _size(value):
    # ensure_ascii=True also bounds consumers using the JSON default encoder.
    return len(json.dumps(value, ensure_ascii=True, allow_nan=False).encode("utf-8"))


def _result(source, data=None, *, ok=True, error=None, truncated=False,
            offset=0, next_offset=None, has_more=False, page_key=None):
    result = _sanitize({"ok": bool(ok), "source": source, "data": data or {},
                        "truncated": bool(truncated), "pagination": {
                            "offset": offset, "next_offset": next_offset,
                            "has_more": bool(has_more)}})
    if error:
        result["error"] = _sanitize_text(str(error))
    while _size(result) > MAX_OUTPUT_BYTES:
        result["truncated"] = True
        if page_key and result["data"].get(page_key):
            result["data"][page_key].pop()
            result["pagination"]["has_more"] = True
            result["pagination"]["next_offset"] = offset + len(result["data"][page_key])
        else:
            # Never emit an oversized fallback, including enormous source names.
            result = {"ok": False, "source": _sanitize_text(str(source))[:256], "data": {},
                      "error": "output_limit", "truncated": True,
                      "pagination": {"offset": offset, "next_offset": None, "has_more": False}}
            break
    return result


def _failure(source, error):
    if isinstance(error, FileNotFoundError):
        code = "missing_source"
    elif isinstance(error, PermissionError):
        code = "permission_denied"
    elif isinstance(error, TimeoutError) or (isinstance(error, sqlite3.Error) and "interrupt" in str(error).lower()):
        code = "read_timeout"
    elif isinstance(error, ValueError) and str(error) in {
        "invalid_path", "credential_source", "credential_like_content", "unsafe_source", "invalid_arguments", "readonly_sql_required"}:
        code = str(error)
    else:
        code = "source_unavailable"
    # An excluded input should not disclose its full credential pathname.
    if not isinstance(source, str) or _credential_path(source):
        source = "[excluded source]"
    return _result(source, ok=False, error=code)


def _page(offset, limit, maximum=80, minimum=0):
    if (type(offset) is not int or offset < minimum or offset > 1000000
            or type(limit) is not int or not 1 <= limit <= maximum):
        raise ValueError("invalid_arguments")


def read_file(path, offset=1, limit=80):
    """Read at most 80 lines; oversized lines are clipped, not split into pages."""
    try:
        _page(offset, limit, minimum=1)
        source = _safe_path(path)
        deadline = time.monotonic() + SCAN_SECONDS
        lines, consumed, number, clipped = [], 0, 0, False
        more = False
        with _open_file(source) as stream:
            # Scan the entire bounded source before exposing any requested page;
            # this closes the 64 KiB/page and hard-link bypasses.
            scanned, scan_limited = _scan_file_content(stream, deadline=deadline)
            if b"\x00" in scanned:
                return _result(source, ok=False, error="binary_source")
            raw_lines = scanned.splitlines(keepends=True)
            for raw in raw_lines:
                consumed += len(raw)
                number += 1
                long_line = len(raw.rstrip(b"\r\n")) > MAX_LINE_BYTES
                if number < offset:
                    continue
                if len(lines) >= limit:
                    more = True
                    break
                text = _sanitize_text(raw[:MAX_LINE_BYTES].decode("utf-8", errors="replace").rstrip("\r\n"))
                clipped = clipped or long_line or len(text) > MAX_CELL_CHARS
                lines.append({"line": number, "text": text[:MAX_CELL_CHARS]})
            exhausted = scan_limited
        if exhausted and number < offset:
            return _result(source, {"lines": [], "bytes_read": consumed}, ok=False,
                           error="scan_limit_before_offset", truncated=True, offset=offset)
        more = more or exhausted
        return _result(source, {"lines": lines, "bytes_read": consumed, "line_bytes_limit": MAX_LINE_BYTES},
                       truncated=clipped or more, offset=offset,
                       next_offset=offset + len(lines) if more else None,
                       has_more=more, page_key="lines")
    except (OSError, ValueError) as error:
        if isinstance(error, ValueError) and str(error) == "unsafe_source":
            return _result(path, ok=False, error="credential_like_content")
        return _failure(path, error)


def _glob(value):
    if not isinstance(value, str) or not value or len(value) > 256 or "/" in value or "\\" in value:
        raise ValueError("invalid_arguments")
    return value


def _walk(root, state, recursive=True):
    """Do not follow directory symlinks; count EVERY entry, even excluded ones."""
    pending = [root]
    while pending:
        if time.monotonic() >= state["deadline"]:
            state["limited"] = True
            return
        directory = pending.pop()
        try:
            # Revalidate each parent; never scan a credential directory alias.
            directory = _safe_path(directory, directory=True)
            with contextlib.ExitStack() as stack:
                directory_fd = _open_directory(directory)
                stack.callback(os.close, directory_fd)
                entries = stack.enter_context(os.scandir(directory_fd))
                for entry in entries:
                    entry_path = os.path.join(directory, entry.name)
                    if state["entries"] >= MAX_SCAN_ENTRIES or time.monotonic() >= state["deadline"]:
                        state["limited"] = True
                        return
                    state["entries"] += 1
                    if _credential_path(entry_path):
                        state["skipped"] += 1  # hidden on purpose, but the listing is not complete
                        continue
                    try:
                        resolved = os.path.realpath(entry_path)
                        if _credential_path(resolved):
                            state["skipped"] += 1
                            continue
                        info = entry.stat(follow_symlinks=False)
                        if stat.S_ISDIR(info.st_mode):
                            if recursive:
                                pending.append(entry_path)
                            yield entry_path, "directory"
                        elif stat.S_ISREG(info.st_mode):
                            yield entry_path, "file"
                        elif stat.S_ISLNK(info.st_mode):
                            # Safe file aliases are useful; never recurse through aliases.
                            _safe_path(entry_path)
                            yield entry_path, "symlink"
                    except (OSError, ValueError):
                        state["skipped"] += 1  # unreadable entry: listing is not complete
                        continue
        except (OSError, ValueError):
            state["skipped"] += 1


def _scan_state():
    return {"deadline": time.monotonic() + SCAN_SECONDS, "entries": 0,
            "bytes": 0, "limited": False, "skipped": 0}


def list_dir(path, offset=0, limit=80):
    """Page the OS directory order; concurrent changes can invalidate offsets."""
    try:
        _page(offset, limit)
        source = _safe_path(path, directory=True)
        state, items, seen, more = _scan_state(), [], 0, False
        for value, kind in _walk(source, state, recursive=False):
            if seen >= offset:
                if len(items) >= limit:
                    more = True
                    break
                items.append({"name": os.path.basename(value), "path": value, "type": kind})
            seen += 1
        more = more or state["limited"]
        return _result(source, {"entries": items, "order": "filesystem", "scanned_entries": state["entries"],
                                "skipped": state["skipped"], "scan_complete": not more and not state["skipped"]},
                       truncated=more or bool(state["skipped"]), offset=offset, next_offset=offset + len(items) if more else None,
                       has_more=more, page_key="entries")
    except (OSError, ValueError) as error:
        return _failure(path, error)


def find_files(root, name_glob, offset=0, limit=80):
    """Find regular files by basename glob, bounded walk; optional result offset."""
    try:
        _page(offset, limit)
        name_glob = _glob(name_glob)
        source = _safe_path(root, directory=True)
        state, files, seen, more = _scan_state(), [], 0, False
        for value, kind in _walk(source, state):
            if kind != "file" or not fnmatch.fnmatchcase(os.path.basename(value), name_glob):
                continue
            if seen >= offset:
                if len(files) >= limit:
                    more = True
                    break
                files.append(value)
            seen += 1
        more = more or state["limited"]
        return _result(source, {"files": files, "name_glob": name_glob, "scanned_entries": state["entries"],
                               "skipped": state["skipped"],
                               "scan_complete": not more and not state["skipped"], "order": "filesystem"},
                       truncated=more or bool(state["skipped"]), offset=offset,
                       next_offset=offset + len(files) if more else None, has_more=more, page_key="files")
    except (OSError, ValueError) as error:
        return _failure(root, error)


def search_text(root, pattern, glob="*", offset=0, limit=80):
    """Literal, case-sensitive substring search (NOT a user-supplied regex)."""
    try:
        _page(offset, limit)
        glob = _glob(glob)
        if not isinstance(pattern, str) or not pattern or len(pattern) > 512:
            raise ValueError("invalid_arguments")
        source = _safe_path(root, directory=True)
        state, matches, seen, more = _scan_state(), [], 0, False
        for value, kind in _walk(source, state):
            if kind != "file" or not fnmatch.fnmatchcase(os.path.basename(value), glob):
                continue
            try:
                with _open_file(_safe_path(value)) as stream:
                    scanned, scan_limited = _scan_file_content(
                        stream, deadline=state["deadline"], maximum=_MAX_SECRET_SCAN_BYTES)
                    if scan_limited:
                        raise ValueError("oversize_source")  # never parse a partially scanned file
                    state["bytes"] += len(scanned)
                    if b"\x00" in scanned:
                        state["skipped"] += 1
                        continue
                    # Parse precisely the bytes that passed credential scanning;
                    # do not seek and re-read a mutable file.
                    raw_blob = scanned
                    number, file_bytes, partial = 0, 0, False
                    for raw in raw_blob.splitlines(keepends=True):
                        file_bytes += len(raw)
                        if not partial:
                            number += 1
                        text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                        if not partial and "\x00" not in text and pattern in text:
                            if seen >= offset:
                                if len(matches) >= limit:
                                    more = True
                                    break
                                matches.append({"path": value, "line": number,
                                                "text": _sanitize_text(text[:MAX_CELL_CHARS]),
                                                "truncated": len(text) > MAX_CELL_CHARS})
                                if len(text) > MAX_CELL_CHARS:
                                    state["limited"] = True
                            seen += 1
                        partial = not raw.endswith((b"\n", b"\r"))
                    if scan_limited:
                        state["limited"] = True
            except (OSError, ValueError):
                state["skipped"] += 1
            if more or state["bytes"] >= MAX_SCAN_BYTES or time.monotonic() >= state["deadline"]:
                more = True
                break
        more = more or state["limited"]
        return _result(source, {"matches": matches, "match_mode": "literal_substring", "glob": glob,
                               "scanned_entries": state["entries"], "scanned_bytes": state["bytes"],
                               "skipped": state["skipped"], "scan_complete": not more and not state["skipped"],
                               "line_bytes_limit": MAX_LINE_BYTES}, truncated=more, offset=offset,
                       next_offset=offset + len(matches) if more else None, has_more=more, page_key="matches")
    except (OSError, ValueError) as error:
        return _failure(root, error)


# Functions capable of file access, extension loading, allocation bombs or
# environment inspection are intentionally absent, as are virtual-table creators.
_SQL_FUNCTIONS = frozenset({
    "abs", "avg", "count", "sum", "min", "max", "coalesce", "ifnull", "length",
    "lower", "upper", "round", "date", "datetime", "strftime", "julianday",
    "json_extract",
})
_PRAGMA_ARGUMENT = frozenset({"table_info", "table_xinfo", "index_info", "index_xinfo", "index_list", "foreign_key_list"})
_PRAGMA_NO_ARGUMENT = frozenset({"database_list", "table_list", "compile_options", "user_version", "schema_version", "page_count", "freelist_count", "encoding"})


def _authorize(action, first, second, database, trigger):
    """A positive allowlist, including PRAGMA; safe even on a writable connection."""
    if action in {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE}:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ and database in {"main", None}:
        sensitive = _SQL_SECRET_READ.get()
        if sensitive is not None and _SENSITIVE_KEY.search(second or ""):
            sensitive.add((first, second))
            # SQLite substitutes NULL at the source column, before aliases,
            # expressions or numeric casts can conceal its credential label.
            return sqlite3.SQLITE_IGNORE
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_FUNCTION and (second or "").casefold() in _SQL_FUNCTIONS:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_PRAGMA and database in {"main", None}:
        name = (first or "").casefold()
        if name in _PRAGMA_ARGUMENT or (name in _PRAGMA_NO_ARGUMENT and second is None):
            return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _sql_cell(value):
    clipped = False
    raw = value if isinstance(value, bytes) else str(value).encode("utf-8", errors="replace") if isinstance(value, str) else None
    if raw is not None and _content_credential_like(raw, include_short=True):
        return _REDACTED, True
    if isinstance(value, bytes):
        clipped = len(value) > MAX_CELL_CHARS
        value = value[:MAX_CELL_CHARS].decode("utf-8", errors="replace")
        value = _sanitize_text(value)
    elif isinstance(value, str):
        original_length = len(value)
        value = _sanitize_text(value[:MAX_CELL_CHARS * 2])
        clipped = original_length > MAX_CELL_CHARS or len(value) > MAX_CELL_CHARS
        value = value[:MAX_CELL_CHARS]
    elif isinstance(value, float) and not math.isfinite(value):
        value = None
    return value, clipped


def _params(params):
    if not isinstance(params, (tuple, list, dict)) or len(params) > 100:
        raise ValueError("invalid_arguments")
    values = params.values() if isinstance(params, dict) else params
    for value in values:
        if value is not None and type(value) not in {str, int, float, bytes}:
            raise ValueError("invalid_arguments")
        if isinstance(value, (str, bytes)) and len(value) > 8192:
            raise ValueError("invalid_arguments")
        if isinstance(value, int) and not -(2 ** 63) <= value < 2 ** 63:
            raise ValueError("invalid_arguments")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("invalid_arguments")
    if isinstance(params, dict) and any(not isinstance(key, str) or len(key) > 128 for key in params):
        raise ValueError("invalid_arguments")
    return params


def _check_sql_sidecars(source):
    for suffix in ("-wal", "-shm", "-journal"):
        value = source + suffix
        if os.path.lexists(value):
            # A sidecar alias can read unrelated credential bytes before the
            # authorizer runs. Reject ALL sidecar symlinks and special files.
            if os.path.islink(value):
                raise ValueError("unsafe_source")
            _safe_path(value)


def sqlite_query(db_path, sql, params=(), offset=0, limit=80):
    """One SELECT/WITH/read-only PRAGMA, mode=ro with fresh committed WAL data.

    Optional offset/limit page rows without rewriting caller SQL. A caller may
    alternatively use SQL LIMIT/OFFSET for efficient deep pagination.
    """
    connection = None
    sensitive_reads = set()
    context_token = _SQL_SECRET_READ.set(sensitive_reads)
    try:
        _page(offset, limit, MAX_ROWS)
        params = _params(params)
        if not isinstance(sql, str) or not sql or len(sql) > 8192:
            raise ValueError("invalid_arguments")
        if not re.match(r"\s*(?:SELECT|WITH|PRAGMA)\b", sql, re.I):
            raise ValueError("readonly_sql_required")
        source = _safe_path(db_path)
        _check_sql_sidecars(source)
        deadline = time.monotonic() + SQL_SECONDS
        # Descriptor opening verifies that a special-file swap cannot hang us.
        with _open_file(source) as guard:
            identity = os.fstat(guard.fileno())
            current = os.stat(source, follow_symlinks=False)
            if (identity.st_dev, identity.st_ino) != (current.st_dev, current.st_ino):
                raise ValueError("unsafe_source")
            connection = sqlite3.connect(Path(source).as_uri() + "?mode=ro", uri=True,
                                         timeout=0.05, isolation_level=None)
            connection.set_authorizer(_authorize)
            connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 100)
            connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1024 * 1024)
            connection.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 8192)
            connection.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 80)
            connection.setlimit(sqlite3.SQLITE_LIMIT_EXPR_DEPTH, 64)
            connection.setlimit(sqlite3.SQLITE_LIMIT_COMPOUND_SELECT, 20)
            # Discover schema before the caller query. Any sensitive table/column
            # is refused wholesale; aliases and comparison predicates cannot act
            # as an oracle for a hidden credential.
            schema = connection.execute(
                "SELECT name, sql FROM sqlite_master WHERE type IN ('table','view')")
            for table_name, ddl in schema:
                if _SENSITIVE_KEY.search(str(table_name)) or _SENSITIVE_KEY.search(str(ddl)):
                    raise ValueError("credential_source")
            if re.search(r"\b(?:WHERE|ORDER\s+BY|GROUP\s+BY|HAVING)\b", sql, re.I):
                for identifier in re.findall(r"\b[A-Za-z_][A-Za-z0-9_]*\b", sql):
                    if _SENSITIVE_KEY.search(identifier):
                        raise ValueError("credential_source")
            current = os.stat(source, follow_symlinks=False)
            if (identity.st_dev, identity.st_ino) != (current.st_dev, current.st_ino) or os.path.realpath(source) != source:
                raise ValueError("unsafe_source")
            _check_sql_sidecars(source)
            cursor = connection.execute(sql, params)
            descriptions = cursor.description or ()
            # Guarantee at least one wide row fits, even when all text is CJK
            # (six JSON bytes per character). Column names share the same cap.
            per_cell = min(MAX_CELL_CHARS, max(8, 1000 // max(1, len(descriptions))))
            columns = []
            for column in descriptions:
                label = str(column[0])
                if _SENSITIVE_KEY.search(label):
                    label = _REDACTED
                columns.append(_sanitize_text(label[:min(64, per_cell)]))
            rows, seen, clipped, more = [], 0, any(len(str(c[0])) > min(64, per_cell) for c in descriptions), False
            for row in cursor:
                if time.monotonic() >= deadline:
                    raise TimeoutError("read_timeout")
                if seen < offset:
                    seen += 1
                    continue
                if len(rows) >= limit:
                    more = True
                    break
                values = []
                for index, value in enumerate(row):
                    if (_SENSITIVE_KEY.search(str(descriptions[index][0])) or
                            (sensitive_reads and (value is None or isinstance(value, (str, bytes))))):
                        value = _REDACTED
                    value, cut = _sql_cell(value)
                    if isinstance(value, str) and len(value) > per_cell:
                        value, cut = value[:per_cell], True
                    clipped = clipped or cut
                    values.append(value)
                rows.append(values)
            return _result(source, {"columns": columns, "rows": rows, "cell_chars_limit": MAX_CELL_CHARS,
                                   "sqlite_mode": "ro"}, truncated=clipped or more, offset=offset,
                           next_offset=offset + len(rows) if more else None, has_more=more, page_key="rows")
    except (OSError, ValueError, OverflowError, sqlite3.Error, TimeoutError) as error:
        return _failure(db_path, error)
    finally:
        _SQL_SECRET_READ.reset(context_token)
        if connection is not None:
            connection.close()


def _service_status():
    """Use the local fixed-argv controller; systemctl is not a macOS dependency."""
    # Literal argv on purpose: the read-only boundary audit only admits a fixed,
    # literal process call, never an argv assembled from the environment.
    try:
        # Identity check of the fixed controller: a regular file (not a link),
        # owned by us, not writable by group/others. Anything else is not run.
        info = os.stat("/Volumes/扩展硬盘/软件开发/JARVIS/bin/jarvisctl", follow_symlinks=False)
        owner = os.stat("/Volumes/扩展硬盘/软件开发/JARVIS/bin", follow_symlinks=False).st_uid
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner
                or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
            return {"ok": False, "error": "jarvisctl_untrusted",
                    "argv": ["/Volumes/扩展硬盘/软件开发/JARVIS/bin/jarvisctl", "status"]}
        result = subprocess.run(
            ["/Volumes/扩展硬盘/软件开发/JARVIS/bin/jarvisctl", "status"], shell=False, capture_output=True, text=True, errors="replace", timeout=0.75,
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
        return {"ok": result.returncode == 0, "text": _sanitize_text(result.stdout[:2048]),
                "returncode": result.returncode, "argv": ["/Volumes/扩展硬盘/软件开发/JARVIS/bin/jarvisctl", "status"]}
    except (OSError, subprocess.TimeoutExpired):
        return {"ok": False, "error": "jarvisctl_unavailable", "argv": ["/Volumes/扩展硬盘/软件开发/JARVIS/bin/jarvisctl", "status"]}


def _small_text(path, maximum=8192, tail=False):
    source = _safe_path(path)
    with _open_file(source) as stream:
        deadline = time.monotonic() + SCAN_SECONDS
        scanned, scan_limited = _scan_file_content(stream, deadline=deadline)
        if scan_limited or len(scanned) > MAX_FILE_BYTES:
            raise ValueError("oversize_source")
        if _content_credential_like(scanned):
            raise ValueError("credential_like_content")
        if tail:
            return scanned[-maximum:].decode("utf-8", errors="replace")
        return scanned[:maximum].decode("utf-8", errors="replace")


def _proc_status():
    data = {}
    for label, path in (("load", "/proc/loadavg"), ("memory", "/proc/meminfo"), ("uptime", "/proc/uptime")):
        try:
            text = _small_text(path)
            if label == "load":
                data[label] = {"ok": True, "load_1m_5m_15m": [float(v) for v in text.split()[:3]]}
            elif label == "uptime":
                data[label] = {"ok": True, "seconds": float(text.split()[0])}
            else:
                fields = {}
                for line in text.splitlines():
                    key, _, value = line.partition(":")
                    if key in {"MemTotal", "MemFree", "MemAvailable", "Buffers", "Cached", "SwapTotal", "SwapFree"}:
                        fields[key + "_kib"] = int(value.split()[0])
                data[label] = {"ok": True, "values": fields}
        except (OSError, ValueError, IndexError, TimeoutError):
            data[label] = {"ok": False, "error": "proc_unavailable"}
    return data


def _mount_status(root):
    mounts = [root, "/"]
    try:
        for line in _small_text("/proc/mounts", 16384).splitlines():
            fields = line.split()
            if len(fields) >= 2:
                decoded = fields[1].replace("\\040", " ").replace("\\011", "\t")
                if not _credential_path(decoded):
                    mounts.append(decoded)
    except (OSError, ValueError, TimeoutError):
        pass
    disks, seen = [], set()
    deadline = time.monotonic() + SCAN_SECONDS
    for mount in mounts:
        if len(disks) >= 12 or time.monotonic() >= deadline:
            break
        try:
            path = _safe_path(mount, directory=True)
            device = os.stat(path).st_dev
            if device in seen:
                continue
            seen.add(device)
            usage = os.statvfs(path)
            disks.append({"mount": _sanitize_text(path), "total_bytes": usage.f_blocks * usage.f_frsize,
                          "available_bytes": usage.f_bavail * usage.f_frsize,
                          "free_bytes": usage.f_bfree * usage.f_frsize})
        except (OSError, ValueError):
            continue
    return disks


def system_status(root=None):
    """Linux proc/statvfs, fixed unit state, heartbeat and bounded error-log tails.

    Missing proc/unit sources are reported independently (e.g. on macOS). A
    heartbeat is evidence only: its existence does not prove daemon liveness.
    """
    if root is None:
        base = os.environ.get("JARVIS_BASE", "").strip()
        if not base:
            return {"ok": False, "source": "system_status", "error": "jarvis_base_unset"}
        root = os.path.join(base, "data", "loop-data")
    try:
        source = _safe_path(root, directory=True)
        data = _proc_status()
        data["disks"] = _mount_status(source)
        data["services"] = _service_status()
        try:
            text = _small_text(os.path.join(source, "daemon.heartbeat"))
            heartbeat = json.loads(text)
            if not isinstance(heartbeat, dict):
                raise ValueError("invalid_heartbeat")
            data["heartbeat"] = {"ok": True, "values": {
                key: _sanitize_text(value[:256]) if isinstance(value, str) else value
                for key, value in heartbeat.items() if key in {
                    "status", "phase", "pid", "wall_time", "logical_time", "ticks", "timeline_id"}
                and (value is None or type(value) in {str, int, float, bool})}, "liveness_verified": False}
        except (OSError, ValueError, RecursionError, TimeoutError):
            data["heartbeat"] = {"ok": False, "error": "heartbeat_unavailable", "liveness_verified": False}
        errors = []
        for relative in ("errors.log", "error.log", "daemon.log", "logs/error.log"):
            try:
                text = _small_text(os.path.join(source, relative), 4096, tail=True)
                for line in text.splitlines()[-24:]:
                    if "error" in line.casefold() or "exception" in line.casefold() or "traceback" in line.casefold():
                        errors.append({"source": relative, "text": _sanitize_text(line[:512])})
            except (OSError, ValueError, TimeoutError):
                continue
        data["recent_errors"] = errors[-8:]
        data["recent_errors_scope"] = "bounded tails of errors.log/error.log/daemon.log/logs/error.log"
        return _result(source, data)
    except (OSError, ValueError, TimeoutError) as error:
        return _failure(root, error)
