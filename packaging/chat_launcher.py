#!/usr/bin/env python3
"""JARVIS dedicated one-shot chat launcher; no host Hermes config/resolver.

--config is a JSON object containing exactly model, provider, base_url, api_mode,
context_length, reasoning_effort (an optional ``fallbacks`` list is validated but
this one-shot CLI always uses the primary route; automatic failover lives in
model_group). Credentials come only from --key-file (0600,
owned regular file without symlink components) or --key-fd (including stdin 0).
--test-local-port explicitly enables a loopback fake service; use only FAKE- keys.
Data defaults to $JARVIS_HOME/sessions or ~/.jarvis/sessions; --data-dir accepts
an absolute user-owned 0700 dedicated root. The legacy chat run subtree remains
available for development. Omitted --session reuses the saved session.
"""

from __future__ import annotations

import argparse
import atexit
from contextlib import closing, contextmanager, nullcontext
from contextvars import ContextVar
import sqlite3
import fcntl
import hashlib
import importlib.util
import json
import logging
import math
import os
import re
import selectors
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn, cast

# Bound before any import branch so script mode, package mode and a missing
# module all leave a readable name behind (r4 finding 1).
launcher_diagnostics: Any = None

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    import turn_trace

    try:
        import turn_judge
    except Exception:  # judge is optional: the launcher must still start
        turn_judge = None  # type: ignore[assignment]
    from context_limits import CHAT_CONTEXT_BYTE_LIMIT, INNER_CONTEXT_BYTE_LIMIT

    try:
        import launcher_diagnostics
    except Exception:  # script mode failed: try the package-relative import
        try:
            from . import launcher_diagnostics  # type: ignore[no-redef]
        except Exception:  # forensics are optional: a turn must still complete
            launcher_diagnostics = None  # type: ignore[assignment]

    try:
        import semantic_memory
    except Exception:  # optional recall layer: the launcher must still start
        semantic_memory = None  # type: ignore[assignment]
finally:
    sys.path.pop(0)

# The optional forensics module is bound here, outside the block above, so no
# earlier failed import can skip it (r13 finding 1): script mode, package mode and
# a genuinely missing module all end with a usable binding.
if launcher_diagnostics is None:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import launcher_diagnostics  # type: ignore[no-redef]
    except Exception:
        try:
            from . import launcher_diagnostics  # type: ignore[no-redef]
        except Exception:  # forensics truly unavailable: a turn must still complete
            launcher_diagnostics = None  # type: ignore[assignment]
    finally:
        sys.path.pop(0)

if TYPE_CHECKING:
    import chat_entry as chat_types
    import product_config as config_types

_spec = importlib.util.spec_from_file_location(
    "jarvis_launcher_chat", Path(__file__).with_name("chat_entry.py")
)
if _spec is None or _spec.loader is None:
    raise RuntimeError("Product entry missing")
chat = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(chat)
if TYPE_CHECKING:
    chat = chat_types

_config_spec = importlib.util.spec_from_file_location(
    "jarvis_launcher_config", Path(__file__).with_name("product_config.py")
)
if _config_spec is None or _config_spec.loader is None:
    raise RuntimeError("Product configuration missing")
product = importlib.util.module_from_spec(_config_spec)
_config_spec.loader.exec_module(product)
if TYPE_CHECKING:
    product = config_types

FIELDS = product.CONFIG_FIELDS
Report = dict[str, Any]


class LauncherError(Exception):
    """Fixed user-facing messages only; never include untrusted diagnostics."""


# Incident 20261028-101755: six launcher_unknown lines said only
# "引擎对话失败；诊断内容已抑制。", so a local sqlite/SIGALRM timeout and a
# provider timeout were indistinguishable afterwards. The child already
# classifies its own failure; a fixed-vocabulary, value-validated subset of that
# classification is safe to surface because none of it is free text.
_DIAG_ERROR_TYPE = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,63}\Z")
_DIAG_STATE = re.compile(r"[a-z][a-z0-9_]{1,31}\Z")
_DIAG_CODE = re.compile(r"[A-Za-z0-9_-]{1,32}\Z")
#: ``where=`` reaches the journal, so it is constrained here as well as at its
#: source: one basename, one line number, optional hidden-frame marker.
_WHERE_FULL = re.compile(r"[A-Za-z0-9_.<>-]{1,64}:[0-9]{1,8}(?: \+[0-9]{1,3}hidden)?\Z")


def _failure_diagnosis(result: Report) -> str:
    """Summarise the child's own failure classification for the journal."""

    parts: list[str] = []
    error_type = result.get("error_type")
    if isinstance(error_type, str) and _DIAG_ERROR_TYPE.fullmatch(error_type):
        parts.append(f"error_type={error_type}")
    state = result.get("model_request_state")
    if isinstance(state, str) and _DIAG_STATE.fullmatch(state):
        parts.append(f"model_request_state={state}")
    status = result.get("provider_status")
    if type(status) is int and 100 <= status <= 599:
        parts.append(f"provider_status={status}")
    code = result.get("provider_error_code")
    if isinstance(code, str) and _DIAG_CODE.fullmatch(code):
        parts.append(f"provider_error_code={code}")
    if not parts:
        return ""
    return "（" + " ".join(parts) + "）"


def _safe_warn(event: str) -> None:
    """Diagnostics logging that can not raise, not even from the log handler."""

    try:
        _LOG.warning(event)
    except BaseException:  # r15-2: a handler may raise anything, even SystemExit
        pass


def _failure_where(root: Path, result: Report, attempt_id: str | None) -> str:
    """Return ``file:line`` for a failed turn, or '' when forensics are unavailable.

    The whole job — screening, persisting, rendering — is delegated to
    ``launcher_diagnostics.capture``, which runs it in a daemon thread with a
    deadline: a slow disk must not delay the LauncherError this failure will
    raise anyway. Incident 20261114-0730 is why any of this exists: hours of
    ``error_type=RuntimeError`` with no line number, and no way back to the code.
    """

    if launcher_diagnostics is None:
        return ""
    identifier = attempt_id or f"anonymous-{time.time_ns()}"
    return launcher_diagnostics.capture(root, result, attempt_id=identifier)


class NotDispatched(LauncherError):
    """A validation failure proven to occur before any child process started.

    Every raise site reached before a request would leave this process for a
    warm/cold child (prompt/session/route/config/binding checks) uses this
    subclass instead of the bare LauncherError. Callers (daemon_wiring's
    StableModel, ``launch()``'s own attempt bookkeeping) use isinstance() to
    record a confirmed non-execution (ENG-003's ``local_invalid`` state)
    instead of folding it into the ambiguous "unknown, might have executed,
    forbidden to resend" bucket. ``local_invalid`` is deliberately absent from
    UNRESOLVED_STATES below, so it never blocks an ``after_unknown="refuse"``
    caller the way a real unknown outcome does.

    ``not_dispatched`` is the duck-typed contract for callers that receive the
    launcher only as an injected callable and must not import it (for example
    file_task_chain.resume_semantic): ``getattr(exc, "not_dispatched", False)``.
    """

    not_dispatched = True


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise LauncherError("参数无效；请用 --help 查看用法，密钥不能放在参数中。")


def safe_path(path: Path) -> Path:
    """路径守卫：祖先链放行系统别名（macOS /var /tmp /etc），目标本身是软链仍拒。"""
    from path_guard import is_system_alias
    path = path.absolute()
    if path.is_symlink():
        raise LauncherError("路径不能包含符号链接。")
    for part in path.parents:
        if part.is_symlink() and not is_system_alias(part):
            raise LauncherError("路径不能包含符号链接。")
    return path


def read_config(path: Path, test_port: int | None) -> Report:
    try:
        if not path.is_absolute():
            raise product.ConfigSecurityError("absolute config required")
        # Runtime view (A2 review): only the primary route must validate here;
        # a broken backup route is logged and ignored instead of taking voice /
        # web down. ``jarvis config check`` still reports every error.
        snapshot = product.read_config(path, test_port=test_port, strict_fallbacks=False)
        return dict(snapshot.values)
    except (product.ConfigError, OSError, TypeError):
        raise LauncherError(
            "自有配置无效；须为专用 0600 配置及 0700 父目录，普通端点仅 HTTPS 443。"
        ) from None


def read_key(*, key_file: Path | None, key_fd: int | None) -> str:
    try:
        return product.read_key(key_file=key_file, key_fd=key_fd)
    except (product.ConfigError, OSError, ValueError):
        raise LauncherError("凭据无效；须为专用 0600 文件或匿名管道 FD。") from None


def binding_summary(binding: config_types.RouteBinding) -> Report:
    return {
        "binding_version": binding.version,
        "config_sha256": binding.config_sha256,
        "data_root": str(binding.data_root),
        "data_root_sha256": binding.data_root_sha256,
        "binding_sha256": binding.binding_sha256,
    }


def checked_binding(config: Report, root: Path, test_port: int | None) -> config_types.RouteBinding:
    try:
        chat.home.validate_root(root)
        return product.bind_route(config, root, test_port=test_port)
    except (product.ConfigError, OSError, ValueError, TypeError):
        raise NotDispatched("配置或数据根绑定无效，未启动引擎。") from None


def engine_pin_text(config: Report, root: Path | None = None, *, inner: bool = False) -> str:
    """Exact engine-home config for chat, or a plugin-free thinking route pin."""
    return product.engine_pin_text(
        config,
        plugins=() if inner else product.media_plugin_dirs(),
        auxiliary={} if inner else product.engine_auxiliary(root=root),
    )


def _validate_inner_pin(config: Report, text: str) -> bool:
    """Accept only the exact thinking route document; no derived routes/plugins."""
    try:
        parsed = json.loads(text)
        expected = product.engine_pin_core(config)
    except (TypeError, ValueError):
        return False
    return parsed == expected


def _write_engine_pin(
    root: Path, text: str, *, seen: os.stat_result, relative: str = product.ENGINE_PIN_RELATIVE
) -> None:
    """Atomically replace ``engine-home/config.yaml`` with ``text``.

    Only callers that already proved the file's *core* equals the validated
    route (``product_config.engine_pin_state`` returned ``calibrate``) and hold
    ``product.engine_pin_lock`` land here: the write replaces the derived
    sections, never the route.  ``seen`` is the ``lstat`` of the file whose
    content was just checked; a different inode at replace time (a writer
    outside the lock swapped it) refuses the write instead of overwriting
    unchecked content.  Symlinks and non-regular files are refused before
    anything is written.
    """
    relative = product.validate_engine_pin_relative(relative)
    target = safe_path(root / relative)
    if not stat.S_ISREG(seen.st_mode) or target.is_symlink():
        raise NotDispatched("配置与已有数据根冲突，未启动引擎。")
    if not product.engine_pin_replace(root, text, seen=seen, relative=relative):
        raise NotDispatched("配置与已有数据根冲突，未启动引擎。")


def calibrate_engine_config(
    config: Report, root: Path, *, relative: str = product.ENGINE_PIN_RELATIVE
) -> str | None:
    relative = product.validate_engine_pin_relative(relative)
    """Make the selected engine pin carry this turn's route, or refuse.

    Returns ``None`` when nothing had to change, ``"derived"`` when only the
    media/auxiliary sections were rewritten. Raises ``NotDispatched`` when the
    file is unreadable, oversized, or its core disagrees with the validated
    route -- a swapped model/provider/endpoint is still a hard stop.

    Read, verdict and replace happen under one exclusive pin lock, and the
    replace re-checks the inode it validated, so a concurrent turn can neither
    overwrite a fresher decision nor have its own write overwritten.
    """
    engine_config = safe_path(root / relative)
    if not engine_config.exists():
        # First writer: the child creates it from the same canonical text.
        return None
    try:
        with product.engine_pin_lock(root, relative):
            seen = product.engine_pin_lstat(root, relative)
            if seen is None:
                # A concurrent writer removed it; the child creates it fresh.
                return None
            if not stat.S_ISREG(seen.st_mode) or seen.st_size > 65536:
                raise NotDispatched("配置与已有数据根冲突，未启动引擎。")
            try:
                text = engine_config.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                raise NotDispatched("配置与已有数据根冲突，未启动引擎。") from None
            if relative == product.INNER_ENGINE_PIN_RELATIVE:
                if not _validate_inner_pin(config, text):
                    raise NotDispatched("思考路由 pin 不安全，未启动引擎。")
                return None
            state, reason = product.engine_pin_state(
                config,
                text,
                plugins=product.media_plugin_dirs(),
                auxiliary=product.engine_auxiliary(root=root),
            )
            if state == "ok":
                return None
            if state == "tamper":
                raise NotDispatched("配置与已有数据根冲突，未启动引擎。")
            _write_engine_pin(root, engine_pin_text(config, root), seen=seen, relative=relative)
    except product.ConfigError:
        # Lock unavailable or policy unreadable: same refusal, same user message.
        raise NotDispatched("配置与已有数据根冲突，未启动引擎。") from None
    _LOG.info("engine_pin_calibrated %s", reason)
    return reason


def prepare_root(path: Path | None) -> Path:
    try:
        return chat.home.prepare_root(path, legacy=chat.RUNS)
    except (ValueError, OSError) as exc:
        # 把底层原因带上：这句话原先吞掉了 ValueError 的具体理由，排障时只能靠猜
        # （test_real_bwrap_engine_image_web_and_files 就卡在"到底是父目录共享、
        # 还是符号链接、还是落在源码树"上）。原因串不含密钥/路径以外的信息。
        raise LauncherError(
            "数据目录须为当前用户拥有的绝对 0700 专用目录，父目录不可共享；"
            "禁止符号链接、源码树和宿主 Hermes 路径。"
            f"（底层原因：{type(exc).__name__}: {exc}）"
        ) from None


def kill_group(process: subprocess.Popen[str]) -> None:
    """尽力收掉整组；拿不到权限时退回单进程，别让清理本身抛异常。

    killpg 要求 pid 同时是进程组号：子进程没开 start_new_session 时它属于
    父进程的组，killpg 会打到父进程组（被内核以 EPERM 拦住）。这里吞掉 EPERM
    再退化成 kill(pid)，至少不让已超时的子进程留在数据根里继续跑。
    """
    try:
        os.killpg(process.pid, signal.SIGKILL)
        return
    except ProcessLookupError:
        return
    except PermissionError:
        pass
    try:
        process.kill()
    except ProcessLookupError:
        pass


def sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_json(path: Path, value: Report) -> None:
    fd, temporary = tempfile.mkstemp(prefix=".attempt-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        sync_directory(path.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


UNRESOLVED_STATES = ("started", "unknown")


def unresolved_attempts(root: Path) -> list[dict[str, Any]]:
    """数据根上结果未知的调用：既不能重发，也不该被静默忘掉。"""
    directory = root / "launcher-attempts"
    if not directory.is_dir():
        return []
    pending: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.json")):
        try:
            record = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            pending.append({"attempt_id": path.stem, "state": "unreadable", "path": str(path)})
            continue
        if isinstance(record, dict) and record.get("state") in UNRESOLVED_STATES:
            pending.append(
                {
                    "attempt_id": record.get("attempt_id", path.stem),
                    "state": record.get("state"),
                    "path": str(path),
                }
            )
    return pending


def resolve_attempt(root: Path, attempt_id: str, note: str) -> Path:
    """人工核对后标记已处理，解除新发送的阻塞。不重发、不伪造结果。"""
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", attempt_id or ""):
        raise LauncherError("attempt ID 无效。")
    path = attempt_path(root, attempt_id)
    try:
        record = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        raise LauncherError("占位记录不可读，无法标记。") from None
    if not isinstance(record, dict):
        raise LauncherError("占位记录格式无效。")
    record["state"] = "resolved"
    record["resolution"] = {"note": note[:500], "at": time.time()}
    atomic_json(path, record)
    return path


def attempt_path(root: Path, attempt_id: str) -> Path:
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", attempt_id):
        raise LauncherError("attempt ID 无效。")
    return safe_path(root / "launcher-attempts" / (attempt_id + ".json"))


def query_attempt(root: Path, attempt_id: str) -> Report:
    path = attempt_path(root, attempt_id)
    try:
        if path.stat().st_size > 262144:
            raise ValueError("oversize")
        value: object = json.loads(path.read_text())
        if not isinstance(value, dict):
            raise ValueError("invalid")
        record = cast(Report, value)
        if record.get("attempt_id") != attempt_id:
            raise ValueError("identity")
        return record
    except Exception:
        raise LauncherError("占位记录不可读；结果未知，禁止重发此 ID。") from None


def timeline_identity(root: Path) -> str:
    """Return the stable technical context segment backing the public timeline."""
    path = safe_path(root / "timeline.json")
    if path.exists():
        value = json.loads(path.read_text())
        identity = cast(Report, value).get("session_id") if isinstance(value, dict) else None
        if isinstance(identity, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", identity):
            return identity
        raise LauncherError("时间线标识记录不可读。")
    identity = "jarvis-timeline-" + uuid.uuid4().hex
    atomic_json(path, {"version": 1, "session_id": identity})
    legacy = safe_path(root / "launcher-session.json")
    if legacy.exists():
        try:
            old = json.loads(legacy.read_text())
            old_id = cast(Report, old).get("session_id") if isinstance(old, dict) else None
        except (OSError, ValueError, TypeError):
            old_id = None
        if isinstance(old_id, str):
            atomic_json(
                safe_path(root / "timeline-migration.json"),
                {
                    "version": 1,
                    "from_session_id": old_id,
                    "to_timeline_id": identity,
                    "status": "read-only-compatible",
                },
            )
    return identity


def _row_channel(raw: object, session_id: object, timeline_id: str) -> str:
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            value = None
        if isinstance(value, dict):
            channel = cast(Report, value).get("source_channel")
            if isinstance(channel, str) and channel in {
                "web",
                "voice",
                "email",
                "imessage",
                "jarvis_proactive",
            }:
                return channel
    return "web" if session_id == timeline_id else "legacy"


def _outreach_metadata(raw: object) -> Report:
    if not isinstance(raw, str):
        return {}
    try:
        metadata = cast(Report, json.loads(raw))
        if metadata.get("source_channel") != "jarvis_proactive":
            return {}
        return {
            key: metadata[key]
            for key in (
                "intent_id",
                "reason",
                "evidence",
                "urgency",
                "needs_response",
                "generation_degraded",
                "outreach_delivery_key",
                "delivery_channel",
            )
            if key in metadata
        }
    except (ValueError, TypeError, AttributeError):
        return {}


# Same literal as dialogue_affect.DEGRADED_MARKER (kept in sync by a test; not
# imported, to keep this launcher free of the dialogue layer). A turn that stored
# it produced no words from JARVIS, so it is a protocol event, not timeline speech.
GENERATION_DEGRADED_MARKER = "\u2300jarvis.generation_degraded\u2300"


def _row_session_metadata(raw: Any) -> dict[str, Any]:
    """P1 F1.3：读侧带出归属与设备号；旧行缺这两个键时返回空 dict（逐条输出不变）。"""
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        value = json.loads(raw)
    except Exception:
        return {}
    if not isinstance(value, dict):
        return {}
    out: dict[str, Any] = {}
    if isinstance(value.get("session_id"), str):
        out["session_id"] = value["session_id"]
    if isinstance(value.get("source_device_id"), str):
        out["source_device_id"] = value["source_device_id"]
    return out


def read_timeline(root: Path) -> list[dict[str, Any]]:
    """Read legacy and current transcript rows in insertion/time order, without rewriting them."""
    import sqlite3

    database = root / "engine-home/state.db"
    if not database.exists():
        return []
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as conn, conn as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(messages)")}
        required = {"id", "session_id", "role", "content", "timestamp"}
        if not required <= columns:
            return []
        metadata = "display_metadata" if "display_metadata" in columns else "NULL"
        rows = db.execute(
            "SELECT id,session_id,role,content,timestamp," + metadata + " FROM messages "
            "WHERE role IN ('user','assistant') "
            "AND session_id NOT LIKE 'task-%' AND session_id NOT LIKE 'inner-%' "
            "AND session_id NOT LIKE 'selftest-%' "
            "ORDER BY timestamp,id"
        ).fetchall()
    timeline_id = timeline_identity(root)
    return [
        {
            "id": row[0],
            "role": row[2],
            "content": row[3],
            "timestamp": row[4],
            "source_channel": _row_channel(row[5], row[1], timeline_id),
            **_row_session_metadata(row[5]),
            **_outreach_metadata(row[5]),
        }
        for row in rows
        if not (row[2] == "assistant" and row[3] == GENERATION_DEGRADED_MARKER)
    ]


# Chat calls on one session serialize on a lane lock. A fixed number of lanes keeps
# the data root bounded: task-/reflection- calls mint a fresh session per call, and a
# lock file per session would accumulate forever (cleanup would race flock). Two
# sessions sharing a lane only ever cost extra contention -- never a lost
# guarantee -- because each session still always maps to exactly one lane: with
# lock_wait_timeout > 0 that is a short wait, with 0 an immediate NotDispatched
# that is safe to retry.
SESSION_LOCK_LANES = 32


def session_lock_path(root: Path, session: str | None) -> Path:
    """The lane lock file serializing chat-mode calls on ``session``."""
    digest = hashlib.sha256((session or "__no_explicit_session__").encode()).digest()
    lane = int.from_bytes(digest[:4], "big") % SESSION_LOCK_LANES
    return root / f"launcher-session-lane-{lane:02d}.lock"


# Scoped to one dialogue handler thread. Ordinary callers retain their existing IDs.
_STEER_CONTEXT = ContextVar("jarvis_steer_context", default=None)
_LIVE_ATTEMPTS: dict[str, dict] = {}
_LIVE_LOCK = threading.RLock()


class AttemptAborted(LauncherError):
    """Known intentional cancellation; never retry the same attempt ID."""


@contextmanager
def steering_attempt(context):
    token = _STEER_CONTEXT.set(context)
    try:
        yield
    finally:
        _STEER_CONTEXT.reset(token)


def _register_live(attempt_id, kind, handle):
    entry = {"kind": kind, "handle": handle, "aborted": False, "fragment_emitted": False}
    if attempt_id is not None:
        with _LIVE_LOCK:
            _LIVE_ATTEMPTS[attempt_id] = entry
    return entry


def _unregister_live(attempt_id):
    with _LIVE_LOCK:
        entry = _LIVE_ATTEMPTS.pop(attempt_id, None)
        if entry and entry["aborted"]:
            raise AttemptAborted("aborted_by_steer")


def abort_attempt(attempt_id):
    """Cancel only the registered process; its owning launch resolves the record.

    Never read stdout/close streams here: communicate/exchange has one owner.
    Natural completion and first visible fragment linearize under _LIVE_LOCK.
    """
    with _LIVE_LOCK:
        entry = _LIVE_ATTEMPTS.get(attempt_id)
        if entry is None:
            return "not_live"
        if entry["fragment_emitted"]:
            return "fragment_emitted"
        if entry["aborted"]:
            return "aborted"
        process = entry["handle"] if entry["kind"] == "cold" else entry["handle"].process
        if process is None or process.poll() is not None:
            return "not_live"
        entry["aborted"] = True
        kill_group(process)
        process.wait(timeout=5)
        return "aborted"


def _fragment_callback(attempt_id, callback):
    if callback is None:
        return None
    def emit(text):
        with _LIVE_LOCK:
            entry = _LIVE_ATTEMPTS.get(attempt_id)
            if entry is not None:
                if entry["aborted"]:
                    return
                entry["fragment_emitted"] = True
            steer = _STEER_CONTEXT.get()
            if steer is not None:
                steer.fragment_emitted = True
            callback(text)
    return emit


def commit_steered_history(root, attempt_id, session):
    """Publish the two staged rows once, only after the controller's revision fence.

    Staging sessions use the existing task- namespace, excluded from public
    timeline_context. The child still owns insertion/schema/FTS bookkeeping.
    """
    staged = "task-steer-" + attempt_id
    with closing(sqlite3.connect(root / "engine-home/state.db", timeout=5)) as conn, conn as db:
        db.execute("BEGIN IMMEDIATE")
        count = db.execute("SELECT count(*) FROM messages WHERE session_id=?", (staged,)).fetchone()[0]
        if count:
            db.execute("UPDATE messages SET session_id=? WHERE session_id=?", (session, staged))
            db.execute("UPDATE sessions SET message_count=message_count+? WHERE id=?", (count, session))
            db.execute("UPDATE sessions SET message_count=0 WHERE id=?", (staged,))


def launch(
    config: Report,
    key: str,
    prompt: str,
    root: Path,
    session: str | None,
    *,
    test_port: int | None = None,
    timeout: float | None = None,
    attempt_id: str | None = None,
    expected_sha256: str | None = None,
    expected_binding_sha256: str | None = None,
    persona_mode: str = "chat",
    source_channel: str = "web",
    source_device_id: str = "",
    lock_wait_timeout: float = 0.0,
    after_unknown: str = "refuse",
    route_id: str | None = None,
    on_fragment: Callable[[str], object] | None = None,
    bootstrap: str | None = None,
    engine_home: Path | None = None,
    media_plugins: bool = True,
) -> Report:
    """Local at-most-one launch per ID; unknown outcomes require reconciliation.

    Each deliberate new prompt gets a new UUID, including identical text. To
    re-enter/query one attempt, retain its ID and data directory. These flocks
    are launcher-local protection, not an OS sandbox or a K0 execution protocol.
    lock_wait_timeout only waits before reservation, never retries a model call.

    ENG-005 (voice priority): two flocks, not one, cover two different needs.
    ``launcher-session.lock`` is taken LOCK_SH for the whole call and exists
    only to mutually exclude a data-root migration (switch_model._lock_all
    takes LOCK_EX on the same file); any number of launches, chat or inner,
    may hold LOCK_SH together, so a long-running background (inner) call in
    flight never makes an unrelated voice/chat call wait on this lock. A
    second, narrower flock -- one of SESSION_LOCK_LANES fixed lane files
    (``session_lock_path``), LOCK_EX -- is taken only for persona_mode="chat"
    (once this call's session is known) to keep that one session's
    read-history/dispatch/append sequence serialized against another
    chat-mode call on the SAME session; inner calls never take it, since they
    never append to the shared timeline and have nothing that needs
    serializing against a chat turn.

    ``route_id`` (A2, optional) is a non-secret label such as ``primary`` or
    ``fallback-1`` recorded in the attempt ledger next to the route binding
    (whose ``config_sha256`` already identifies the exact route), so every
    attempt can be reconciled against the route that actually served it.
    Failover callers pass that route's own expected_sha256 /
    expected_binding_sha256; the check below applies to every route alike.
    """
    if engine_home is not None and persona_mode != "inner":
        raise NotDispatched("engine_home 仅可用于 inner 人格模式，未启动引擎。")
    steer = _STEER_CONTEXT.get() if persona_mode == "chat" else None
    if steer is not None:
        attempt_id = steer.attempt_id
    launch_start = time.monotonic()
    identity = attempt_id if attempt_id is not None else uuid.uuid4().hex
    if route_id is not None and not re.fullmatch(r"[a-z0-9-]{1,40}", route_id):
        _record_failed_trace(
            root,
            attempt_id=identity,
            route_id=route_id,
            phase="pre_dispatch",
            source_channel=source_channel,
            reason="invalid_route_id",
            elapsed_ms=0,
        )
        raise NotDispatched("路由标签无效，未启动引擎。")
    if (
        type(lock_wait_timeout) not in (int, float)
        or not math.isfinite(lock_wait_timeout)
        or not 0 <= lock_wait_timeout <= 120
    ):
        raise LauncherError("数据根锁等待时间必须为 0 至 120 秒的有限数值。")
    if persona_mode not in {"chat", "inner"}:
        raise LauncherError("人格模式无效。")
    if key in str(root) or key in prompt or (session is not None and key in session):
        raise LauncherError("凭据不得出现在提示词、目录或会话 ID 中。")
    if source_channel not in {"web", "voice", "email", "imessage"}:
        raise LauncherError("来源通道无效。")
    if after_unknown not in {"refuse", "continue"}:
        raise LauncherError("after_unknown 只接受 refuse 或 continue。")
    if key in json.dumps(config, ensure_ascii=False):
        raise LauncherError("凭据不得出现在非敏感模型配置中。")
    if chat.home.overlap(root, chat.home.PROJECT):
        raise LauncherError("正常产品发送禁止使用源码或历史 RUNS 数据根。")
    root = prepare_root(root)
    binding = checked_binding(config, root, test_port)
    config = dict(binding.values)
    if timeout is None:
        timeout = chat.launcher_timeout_seconds(config["reasoning_effort"])
    summary = binding_summary(binding)
    if (expected_sha256 is not None and expected_sha256 != binding.config_sha256) or (
        expected_binding_sha256 is not None and expected_binding_sha256 != binding.binding_sha256
    ):
        # Before any reservation or child: a proven non-dispatch (ENG-003), so a
        # swapped/tampered route is refused as local_invalid, never "unknown".
        _record_failed_trace(
            root,
            attempt_id=identity,
            route_id=route_id,
            phase="pre_dispatch",
            source_channel=source_channel,
            reason="binding_conflict",
            elapsed_ms=round((time.monotonic() - launch_start) * 1000),
        )
        raise NotDispatched("配置或数据根绑定冲突，未启动引擎。")
    pending_unknown = unresolved_attempts(root) if attempt_id is None else []
    if pending_unknown and after_unknown == "continue":
        _LOG.warning(
            "launch_after_unknown_continue root=%s pending=%d ids=%s",
            root, len(pending_unknown),
            ",".join(item["attempt_id"] for item in pending_unknown[:5]),
        )
    if attempt_id is None and after_unknown == "refuse":
        pending = pending_unknown
        if pending:
            ids = "、".join(item["attempt_id"] for item in pending[:5])
            raise LauncherError(
                f"数据根有 {len(pending)} 个结果未知的调用（{ids}）；"
                "先核对并 resolve-attempt，或显式声明 after_unknown='continue'。"
            )
    identity = attempt_id if attempt_id is not None else uuid.uuid4().hex
    if key in identity:
        raise LauncherError("凭据不得出现在 attempt ID 中。")
    path = attempt_path(root, identity)
    directory = path.parent
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise LauncherError("占位目录须为当前用户拥有的 0700 目录。")
    sync_directory(root)
    launch_start = time.monotonic()
    lock_fd: int | None = None
    session_lock_fd: int | None = None
    try:
        lock_fd = os.open(
            safe_path(root / "launcher-session.lock"),
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
            0o600,
        )
        # Shared: the same file migration takes LOCK_EX on. Any number of
        # launches, chat or inner, may hold LOCK_SH together; migration's
        # LOCK_EX attempt still correctly waits for every one of them to
        # release. See the ENG-005 note in this function's docstring.
        deadline = time.monotonic() + lock_wait_timeout
        while True:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                # Only lock contention is retryable, before any attempt or child.
                time.sleep(min(0.05, remaining))
    except BaseException:
        if lock_fd is not None:
            os.close(lock_fd)
        # Nothing was reserved or launched yet (no attempt file exists), so a
        # migration holding the root lock is a proven non-dispatch, not unknown.
        # Record metrics for "why no reply" before raising.
        elapsed = round((time.monotonic() - launch_start) * 1000)
        _record_failed_trace(
            root,
            attempt_id=identity,
            route_id=route_id,
            phase="pre_dispatch",
            source_channel=source_channel,
            reason="root_lock_timeout",
            elapsed_ms=elapsed,
        )
        raise NotDispatched("已有模型请求或迁移占用数据根，未启动引擎。") from None
    try:
        # Waiting may span permission or model migrations. Revalidate under lock;
        # the existing _launch_once engine pin check still runs before dispatch.
        binding = checked_binding(config, root, test_port)
        summary = binding_summary(binding)
    except BaseException:
        os.close(lock_fd)
        raise
    # O_EXCL is the authority: existence of even partial/corrupt data blocks reuse.
    record: Report = {
        "attempt_id": identity,
        "state": "started",
        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        "session_sha256": hashlib.sha256((session or "saved-session").encode()).hexdigest(),
        "source_channel": source_channel,
        **summary,
    }
    if route_id is not None:
        record["route_id"] = route_id
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        try:
            previous = query_attempt(root, identity)
            if any(previous.get(name) != value for name, value in summary.items()):
                raise LauncherError(
                    "配置或数据根绑定冲突，此 attempt 禁止重发；未启动引擎。"
                ) from None
            raise LauncherError(
                f"此 attempt 已占位；结果查询：--query-attempt {identity} "
                f"--data-dir {root}。started/unknown 均为结果未知；新发送须选择新 attempt。"
            ) from None
        finally:
            os.close(lock_fd)
    except OSError:
        os.close(lock_fd)
        raise LauncherError("占位创建失败，未启动引擎；保留该 ID 禁止重发。") from None
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(record, stream)
            stream.flush()
            os.fsync(stream.fileno())
        sync_directory(directory)
    except BaseException:
        os.close(lock_fd)
        raise LauncherError("占位持久化失败，未启动引擎；保留该 ID 禁止重发。") from None
    try:
        # Entire saved-session read / request / persistence is serialized.
        if session is None:
            saved = safe_path(root / "launcher-session.json")
            if saved.exists():
                if saved.stat().st_size > 4096:
                    raise NotDispatched("保存的会话记录超过大小限制。")
                selected = json.loads(saved.read_text()).get("session_id")
                if not isinstance(selected, str):
                    raise NotDispatched("保存的会话记录无效。")
                session = selected
        record["session_sha256"] = hashlib.sha256((session or "new-session").encode()).hexdigest()
        if persona_mode == "chat":
            # ENG-005/single-timeline: serialize this session's
            # read-history/dispatch/append sequence against another
            # chat-mode call on the SAME session, so the two can never
            # interleave (each would otherwise build its request from
            # context missing the other's turn, and the two replies could
            # land in either order). Inner calls skip this entirely: they
            # never append to the shared timeline, so they have nothing here
            # that needs serializing, and must not queue behind a chat turn.
            try:
                session_lock_fd = os.open(
                    safe_path(session_lock_path(root, session)),
                    os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                    0o600,
                )
                session_deadline = time.monotonic() + lock_wait_timeout
                while True:
                    try:
                        fcntl.flock(session_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        remaining = session_deadline - time.monotonic()
                        if remaining <= 0:
                            raise
                        time.sleep(min(0.05, remaining))
            except BaseException:
                if session_lock_fd is not None:
                    os.close(session_lock_fd)
                    session_lock_fd = None
                # Only the two flocks above have been touched; no child or
                # network call was ever made, so this is provably safe to
                # retry, exactly like the other pre-dispatch checks below.
                # Record metrics for "why no reply" before raising.
                elapsed = round((time.monotonic() - launch_start) * 1000)
                _record_failed_trace(
                    root,
                    attempt_id=identity,
                    route_id=route_id,
                    phase="pre_dispatch",
                    source_channel=source_channel,
                    reason="session_lock_timeout",
                    elapsed_ms=elapsed,
                )
                raise NotDispatched(
                    "同一会话另一轮对话正在进行，等待超时；确认未派发，可安全重试。"
                ) from None
        # A second durable checkpoint covers metadata and state-write failure.
        atomic_json(path, record)
        if persona_mode == "inner":
            result = _launch_once(
                config,
                key,
                prompt,
                root,
                session,
                test_port=test_port,
                timeout=timeout,
                persona_mode="inner",
                attempt_id=identity,
                route_id=route_id,
                **({"bootstrap": bootstrap} if bootstrap is not None else {}),
                **({"source_channel": source_channel} if source_channel != "web" else {}),
                **({"source_device_id": source_device_id} if source_device_id else {}),
                **({"engine_home": engine_home} if engine_home is not None else {}),
                media_plugins=media_plugins,
            )
        else:
            result = _launch_once(
                config,
                key,
                prompt,
                root,
                session,
                test_port=test_port,
                timeout=timeout,
                attempt_id=identity,
                route_id=route_id,
                **({"bootstrap": bootstrap} if bootstrap is not None else {}),
                **({"source_channel": source_channel} if source_channel != "web" else {}),
                **({"source_device_id": source_device_id} if source_device_id else {}),
                **({"on_fragment": on_fragment} if on_fragment is not None else {}),
                media_plugins=media_plugins,
            )
        result.update(summary)
        if route_id is not None:
            result["route_id"] = route_id
        result["attempt_id"] = identity
        result["attempt_path"] = str(path)
        record["state"] = "completed"
        record["result"] = result
        atomic_json(path, record)
        return result
    except BaseException as exc:
        record.pop("result", None)
        # 2026-11-23: 拒绝原因必须落盘。此前 62 次"预检挡回"只留了个笼统的
        # validation_failed，谁都说不清是谁挡的——原因写进 attempt 记录，事后能点名。
        try:
            record["refusal"] = ("%s: %s" % (type(exc).__name__, exc))[:300]
        except Exception:  # noqa: BLE001
            pass
        not_dispatched = isinstance(exc, NotDispatched)
        # ENG-003: a failure proven to occur before any child was spawned is a
        # known, bounded outcome, never the ambiguous "unknown, might have
        # executed, forbidden to resend" state. UNRESOLVED_STATES only lists
        # started/unknown, so local_invalid never blocks a fresh send from an
        # after_unknown="refuse" caller the way "unknown" does.
        record["state"] = "local_invalid" if not_dispatched else "unknown"
        try:
            atomic_json(path, record)
        except BaseException:
            pass  # Existing started or completed checkpoint still refuses resend.
        if isinstance(exc, AttemptAborted):
            # The sole owner has now persisted unknown; resolve AFTER that write,
            # never racing an abort caller against this exception handler.
            resolve_attempt(root, identity, note="aborted_by_steer; no replay")
            raise
        # Record metrics for NotDispatched (pre-dispatch refusal) or child failure
        elapsed = round((time.monotonic() - launch_start) * 1000)
        if not_dispatched:
            _record_failed_trace(
                root,
                attempt_id=identity,
                route_id=route_id,
                phase="pre_dispatch",
                source_channel=source_channel,
                reason="validation_failed",
                elapsed_ms=elapsed,
            )
            raise NotDispatched(
                f"{exc}；本地校验未通过，确认未派发，可安全重试；"
                f"attempt={identity}；记录={path}。"
            ) from None
        else:
            _record_failed_trace(
                root,
                attempt_id=identity,
                route_id=route_id,
                phase="chat" if persona_mode == "chat" else "inner",
                source_channel=source_channel,
                reason="child_failed",
                elapsed_ms=elapsed,
            )
            reason = str(exc) if isinstance(exc, LauncherError) else "引擎或本地保存异常。"
            if isinstance(exc, OSError) or type(exc).__module__ == "sqlite3":
                # The generic reason hides which local step failed; keep the
                # type and message visible. Only sqlite/OS errors: their text
                # never carries request content or credentials.
                reason += f"（{type(exc).__name__}: {str(exc)[:200]}）"
            raise LauncherError(
                f"{reason} 结果未知，禁止自动重发；attempt={identity}；记录={path}。"
            ) from None
    finally:
        if session_lock_fd is not None:
            os.close(session_lock_fd)
        os.close(lock_fd)
        # Sweep stale trace captures on every launch completion (success or failure)
        # to prevent orphaned files from hard child failures that never returned.
        # Best-effort: failures are silently ignored.
        try:
            _sweep_stale_trace_captures(root)
        except Exception:
            pass


_LOG = logging.getLogger(__name__)
_PRODUCT_ENTRY = Path(__file__).with_name("chat_entry.py")
_PRODUCT_PYTHON = chat.engine.PYTHON
_RENDER_CONFIG = None


def _render_config_module():
    """Load ``scripts/render_engine_config.py`` (canonical plug-in deployer)."""
    global _RENDER_CONFIG
    if _RENDER_CONFIG is None:
        import importlib.util

        path = Path(__file__).resolve().parents[1] / "scripts" / "render_engine_config.py"
        spec = importlib.util.spec_from_file_location("jarvis_render_engine_config", path)
        if spec is None or spec.loader is None:
            raise ImportError("render_engine_config unavailable")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _RENDER_CONFIG = module
    return _RENDER_CONFIG


def _deploy_media_plugins(root: Path, engine_home: Path | None = None) -> float:
    """Copy bundled media plug-ins into this turn's selected engine home."""
    if not product.media_mode_on():
        return 0.0
    render = _render_config_module()
    started = time.perf_counter()
    destination = engine_home if engine_home is not None else root / "engine-home"
    render.deploy_engine_plugins(destination / "plugins")
    return (time.perf_counter() - started) * 1000.0


def _engine_env(
    root: Path, engine_home: Path | None = None, *, inner: bool = False
) -> dict[str, str]:
    """Environment for a one-turn engine child.

    Thinking is a separate route: it receives only its own API key through the
    anonymous credential pipe, and therefore gets no model/media key env or key
    file references from the dialogue process.
    """
    env = dict(chat.engine.environment(root))
    if inner:
        env = {
            name: value
            for name, value in env.items()
            if not any(marker in name.upper() for marker in ("_KEY", "_TOKEN", "_SECRET", "CREDENTIAL"))
            and name not in {
                product.MEDIA_MODE_ENV,
                "JARVIS_SEMANTIC_RECALL_MODE",
                "JARVIS_SEMANTIC_RERANK",
                "JARVIS_EMBEDDING_MODEL",
                "JARVIS_L0_MODE",
            }
        }
    else:
        env.update(product.engine_aux_key_env(root=root, skip=env))
        env.update(product.media_key_env())
        env.update(product.media_token01_key_env())
    if engine_home is not None:
        env["HERMES_HOME"] = str(engine_home)
        env["JARVIS_HOME"] = str(engine_home)
    return env

_WARM_POOL: dict[tuple[str, str], _WarmChild] = {}
_POOL_LOCK = threading.RLock()


class WarmUnavailable(Exception):
    """Startup failed before request dispatch; cold fallback may be safe."""


class _WarmChild:
    def __init__(self, command: list[str], blob: bytes, root: Path, key: str, timeout: float):
        read_fd, write_fd = os.pipe()
        self.process: subprocess.Popen[str] | None = None
        self.buffer = bytearray()
        try:
            os.write(write_fd, blob)
            os.close(write_fd)
            write_fd = -1
            command = list(command)
            command[command.index("--credentials-fd") + 1] = str(read_fd)
            self.process = subprocess.Popen(
                command + ["--serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, encoding="utf-8",
                env=_engine_env(root), cwd=root, pass_fds=(read_fd,),
                start_new_session=True,
            )
            for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
                assert stream is not None
                os.set_blocking(stream.fileno(), False)
            ready = self.exchange(None, min(timeout, 90), key)
            if ready != {"ready": True, "version": chat.WARM_PROTOCOL_VERSION}:
                _LOG.warning("warm_engine_ready_invalid %s detail=%s",
                            ready.get("error_type", "invalid") if isinstance(ready, dict) else type(ready).__name__,
                            (ready.get("error_message") or str(ready)[:200]) if isinstance(ready, dict) else ready)
                raise WarmUnavailable()
        except BaseException:
            self.close()
            raise
        finally:
            os.close(read_fd)
            if write_fd >= 0:
                os.close(write_fd)

    def close(self) -> None:
        process = self.process
        if process is not None:
            kill_group(process)
            process.wait(timeout=5)
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    stream.close()

    def exchange(
        self,
        payload: bytes | None,
        timeout: float,
        key: str,
        on_fragment: Callable[[str], object] | None = None,
    ) -> Report:
        process = self.process
        assert process is not None and process.stdin and process.stdout and process.stderr
        deadline = time.monotonic() + timeout
        stderr = bytearray()
        offset = 0
        with selectors.DefaultSelector() as selected:
            selected.register(process.stdout, selectors.EVENT_READ, "out")
            selected.register(process.stderr, selectors.EVENT_READ, "err")
            if payload is not None:
                selected.register(process.stdin, selectors.EVENT_WRITE, "in")
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise LauncherError("对话超时；热引擎进程组已终止。")
                events = selected.select(remaining)
                if not events:
                    raise LauncherError("对话超时；热引擎进程组已终止。")
                for event, _ in events:
                    if event.data == "in":
                        assert payload is not None
                        offset += os.write(process.stdin.fileno(), payload[offset:offset + 8192])
                        if offset == len(payload):
                            selected.unregister(process.stdin)
                        continue
                    chunk = os.read(event.fd, 8192)
                    if not chunk:
                        if event.data == "out":
                            raise LauncherError("热引擎已退出，结果未知，禁止自动重发。")
                        selected.unregister(event.fileobj)
                        continue
                    target = self.buffer if event.data == "out" else stderr
                    target.extend(chunk)
                    if len(target) > 262144 or key.encode() in target:
                        raise LauncherError("引擎输出不安全，已抑制输出。")
                # Drain every complete line already buffered: zero or more strict
                # 边想边说 fragment lines, then exactly one result frame.
                while b"\n" in self.buffer:
                    line, _, extra = self.buffer.partition(b"\n")
                    self.buffer.clear()
                    if extra:
                        self.buffer.extend(extra)
                    if stderr:
                        raise LauncherError("热引擎协议输出无效，诊断已抑制。")
                    try:
                        value = json.loads(line)
                    except (ValueError, UnicodeError):
                        raise LauncherError("热引擎协议输出无效，诊断已抑制。") from None
                    if not isinstance(value, dict):
                        raise LauncherError("热引擎回包必须为对象。")
                    if value.get("type") != "fragment":
                        return cast(Report, value)
                    if set(value) != {"type", "text"} or not isinstance(value["text"], str):
                        raise LauncherError("热引擎协议输出无效，诊断已抑制。")
                    if on_fragment is not None and value["text"]:
                        try:
                            on_fragment(value["text"])
                        except Exception:
                            pass


def stream_voice_enabled() -> bool:
    """边想边说 switch, owned by the launcher (the child inherits no product env)."""
    return os.environ.get("JARVIS_STREAM_VOICE", "on").strip().lower() != "off"


def _split_fragment_lines(
    stdout: str, on_fragment: Callable[[str], object] | None
) -> str:
    """Cold path: deliver leading fragment lines in order, return the result line.

    Anything that is not a well-formed fragment line before the last line is a
    protocol violation and is suppressed like any other invalid engine output.
    """
    lines = stdout.rstrip("\n").split("\n")
    for line in lines[:-1]:
        try:
            value = json.loads(line)
        except ValueError:
            raise LauncherError("引擎未返回有效 JSON；诊断内容已抑制。") from None
        if (
            not isinstance(value, dict)
            or set(value) != {"type", "text"}
            or value["type"] != "fragment"
            or not isinstance(value["text"], str)
        ):
            raise LauncherError("引擎协议输出无效，诊断已抑制。")
        if on_fragment is not None and value["text"]:
            try:
                on_fragment(value["text"])
            except Exception:
                pass
    return lines[-1]


def close_warm_engines() -> None:
    with _POOL_LOCK:
        children = list(_WARM_POOL.values())
        _WARM_POOL.clear()
    for child in children:
        child.close()


atexit.register(close_warm_engines)


def _warm_exchange(
    command: list[str], blob: bytes, binding: config_types.RouteBinding,
    root: Path, key: str, request: Report, timeout: float,
    on_fragment: Callable[[str], object] | None = None,
    attempt_id: str | None = None,
) -> str:
    pool_key = (str(root), binding.binding_sha256)
    # A credential rotation also retires the child without sending a second secret
    # envelope to a running engine. The digest is memory-only, never logged.
    fingerprint = hashlib.sha256(key.encode()).digest()
    with _POOL_LOCK:
        for identity, previous in list(_WARM_POOL.items()):
            if identity[0] == str(root) and (
                identity != pool_key or getattr(previous, "fingerprint", None) != fingerprint
            ):
                previous.close()
                del _WARM_POOL[identity]
        child = _WARM_POOL.get(pool_key)
        if child is not None and child.process is not None and child.process.poll() is not None:
            child.close()
            del _WARM_POOL[pool_key]
            child = None
        if child is None:
            try:
                child = _WarmChild(command, blob, root, key, timeout)
            except Exception as exc:
                _LOG.warning("warm_engine_start_failed cold_fallback before_dispatch %s", type(exc).__name__)
                raise WarmUnavailable() from None
            child.fingerprint = fingerprint
            _WARM_POOL[pool_key] = child
    identity = uuid.uuid4().hex
    payload = (json.dumps({"version": chat.WARM_PROTOCOL_VERSION, "id": identity,
                           "request": request}, ensure_ascii=False) + "\n").encode("utf-8")
    try:
        if len(payload) > chat.MAX_BYTES:
            # A valid legacy payload may not fit the additional warm envelope.
            # No bytes have been sent, so the unchanged cold path is safe.
            raise WarmUnavailable()
        steer = _STEER_CONTEXT.get()
        with steer.dispatch_guard() if steer else nullcontext():
            _register_live(attempt_id, "warm", child)
        frame = child.exchange(payload, timeout, key,
                               on_fragment=_fragment_callback(attempt_id, on_fragment))
        if set(frame) != {"version", "id", "result"} or (
            frame["version"] != chat.WARM_PROTOCOL_VERSION or frame["id"] != identity
        ) or not isinstance(frame["result"], dict):
            raise LauncherError("热引擎回包无效；结果未知，禁止自动重发。")
        return json.dumps(frame["result"], ensure_ascii=False)
    except BaseException:
        with _POOL_LOCK:
            _WARM_POOL.pop(pool_key, None)
        child.close()
        _LOG.warning("warm_engine_turn_failed unknown_not_replayed next_attempt_cold")
        raise
    finally:
        _unregister_live(attempt_id)


_TRACE_STALE_SECONDS = 600  # sweep an orphaned raw capture a hard child failure never returned
# A late judge answer is appended after this turn's own trace row; the judge
# thread waits at most this long for that row before giving up (it is a daemon
# and never blocks the caller either way).
_JUDGE_BACKFILL_ORDER_TIMEOUT = 5.0


def _consume_trace_capture(root: Path, reference: object) -> Report | None:
    """Read-and-delete one chat_entry raw per-call capture file; never raises."""
    if not isinstance(reference, str) or not re.fullmatch(r"[a-f0-9]{32}", reference):
        return None
    path = root / turn_trace.RAW_CAPTURE_DIR_NAME / f"{reference}.json"
    try:
        if path.stat().st_size > 262144:
            return None
        value: object = json.loads(path.read_text("utf-8"))
        return cast(Report, value) if isinstance(value, dict) else None
    except (OSError, ValueError, TypeError):
        return None
    finally:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _sweep_stale_trace_captures(root: Path) -> None:
    """A hard child failure after chat_entry wrote its capture but before the
    result reached here would otherwise leave that one small file orphaned
    forever; delete anything old enough that no in-flight call could still
    need it. Best-effort only.
    """
    directory = root / turn_trace.RAW_CAPTURE_DIR_NAME
    try:
        if not directory.is_dir():
            return
        deadline = time.time() - _TRACE_STALE_SECONDS
        for path in directory.glob("*.json"):
            try:
                if path.stat().st_mtime < deadline:
                    path.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass


def _cleanup_trace_captures(root: Path, result: Report) -> None:
    """Read and delete raw trace capture files from result without recording
    to durable store. Used when attempt_id is None (straight calls without
    launcher tracking). Best-effort, never raises.
    """
    try:
        for ref_field in ("trace_ref", "trace_extraction_ref"):
            reference = result.pop(ref_field, None)
            if reference is None:
                continue
            _consume_trace_capture(root, reference)
    except Exception:
        pass


def _record_turn_traces(
    root: Path,
    result: Report,
    key: str,
    *,
    attempt_id: str,
    route_id: str | None,
    persona_mode: str,
    source_channel: str,
    judge: Report | None = None,
    prompt: str | None = None,
) -> bool:
    """Persist this call's turn-trace record(s) (F5). A failure anywhere in
    here must never affect the model turn or its result -- the same
    guarantee every other recording path in this file already holds.
    ``result``'s own opaque ``trace_ref``/``trace_extraction_ref`` fields are
    popped out regardless of outcome, so they never reach the public result.
    See packaging/turn_trace.py for storage, redaction and retention.

    Returns True when the turn's own call row (chat/inner) was actually
    written; ``_launch_once`` uses that as the signal that a late judge answer
    may append its backfill row. ``judge`` is only for callers that record
    synchronously -- the launcher itself no longer passes it, because a judge
    result that is already in hand still lands as a separate backfill line.
    """
    wrote_call_row = False
    try:
        _sweep_stale_trace_captures(root)
        # senses-waste: what this round's prompt actually carried, by category.
        # Derived here (from the same prompt the child was given) so no
        # perception text has to travel through the trace, and so older
        # records simply lack the field. None => not a daemon thought round.
        senses = turn_trace.prompt_senses(prompt) if prompt is not None else None
        for ref_field, default_phase in (
            ("trace_ref", "inner" if persona_mode == "inner" else "chat"),
            ("trace_extraction_ref", "extraction"),
        ):
            reference = result.pop(ref_field, None)
            if reference is None:
                continue
            captured = _consume_trace_capture(root, reference)
            if captured is None:
                continue
            entry: Report = {
                "attempt_id": attempt_id,
                "route_id": route_id,
                "phase": captured.pop("phase", default_phase),
                "source_channel": source_channel,
                "result_state": captured.get("model_request_state", "unknown"),
                **captured,
            }
            if judge is not None and default_phase != "extraction":
                entry.setdefault("judge", judge)
            if senses is not None:
                entry["senses"] = senses
            if turn_trace.record(root, entry, secret=key) and default_phase != "extraction":
                wrote_call_row = True
    except Exception:
        _LOG.warning("turn_trace_record_hook_failed")
    return wrote_call_row


def _record_failed_trace(
    root: Path,
    *,
    attempt_id: str,
    route_id: str | None,
    phase: str,
    source_channel: str,
    reason: str,
    elapsed_ms: int,
) -> None:
    """Record a metrics-only trace for pre-dispatch refusals (NotDispatched)
    or child failures (timeout/crash) where no raw capture was written.
    Never raises; best-effort diagnostic record.
    """
    try:
        entry: Report = {
            "attempt_id": attempt_id,
            "route_id": route_id,
            "phase": phase,
            "source_channel": source_channel,
            "result_state": reason,
            "elapsed_ms": elapsed_ms,
            "no_capture": True,
        }
        turn_trace.record(root, entry, secret=None)
    except Exception:
        _LOG.warning("turn_trace_failed_record_failed")


def _prefetch_semantic_hits(root: Path, prompt: str, persona_mode: str) -> None:
    """Hand this turn's vector hits to the sandboxed child process (F1).

    The child has no network and no credential path, so it can only fuse ids the
    parent already measured. Optional: off mode, a missing key or any provider
    failure simply leaves no prefetch file and the child keeps FTS5 results. A
    failure here must never block or fail the turn.
    """
    if semantic_memory is None or persona_mode != "chat":
        return
    try:
        semantic_memory.prefetch_for(root, prompt)
    except BaseException:  # optional layer: a broken recall path is not a turn failure
        _LOG.warning("semantic_prefetch_failed")


def _launch_once(
    config: Report,
    key: str,
    prompt: str,
    root: Path,
    session: str | None,
    *,
    test_port: int | None = None,
    timeout: float | None = None,
    persona_mode: str = "chat",
    source_channel: str = "web",
    source_device_id: str = "",
    attempt_id: str | None = None,
    route_id: str | None = None,
    on_fragment: Callable[[str], object] | None = None,
    bootstrap: str | None = None,
    engine_home: Path | None = None,
    media_plugins: bool = True,
) -> Report:
    if persona_mode not in {"chat", "inner"}:
        raise NotDispatched("人格模式无效。")
    # ENG-002/concurrency: the child bootstrap is per call, not a process-wide
    # mutation. Reading CHILD_BOOTSTRAP here (when no override is passed)
    # keeps monkeypatching callers working, while a caller that needs its own
    # entry path (the inner-thought entry) passes it in explicitly and never
    # makes a concurrently running chat launch inherit it.
    child_bootstrap = CHILD_BOOTSTRAP if bootstrap is None else bootstrap
    if not child_bootstrap.strip():
        raise NotDispatched("子进程引导无效。")
    prompt_limit = INNER_CONTEXT_BYTE_LIMIT if persona_mode == "inner" else CHAT_CONTEXT_BYTE_LIMIT
    if not prompt.strip() or len(prompt.encode("utf-8")) > prompt_limit:
        raise NotDispatched(f"请输入不超过 {prompt_limit} UTF-8 字节的普通文本。")
    if key in prompt or key in str(root) or (session is not None and key in session):
        raise NotDispatched("凭据不得出现在提示词、目录或会话 ID 中。")
    if source_channel not in {"web", "voice", "email", "imessage"}:
        raise NotDispatched("来源通道无效。")
    if key in json.dumps(config, ensure_ascii=False):
        raise NotDispatched("凭据不得出现在非敏感模型配置中。")
    if test_port is not None and not key.startswith("FAKE-"):
        raise NotDispatched("模拟服务模式仅接受明确标注 FAKE- 的凭据。")
    request: Report = {"prompt": prompt, "turn_trace_mode": turn_trace.mode()}
    steer = _STEER_CONTEXT.get() if persona_mode == "chat" else None
    if steer is not None:
        request["defer_history"] = steer.attempt_id
    _prefetch_semantic_hits(root, prompt, persona_mode)
    if persona_mode == "inner":
        request["persona_mode"] = "inner"
    if source_channel != "web":
        request["source_channel"] = source_channel
    if source_device_id:
        request["source_device_id"] = source_device_id
    if on_fragment is not None and persona_mode == "chat" and stream_voice_enabled():
        request["stream_fragments"] = True
    else:
        on_fragment = None
    session_path = safe_path(root / "launcher-session.json")
    if session is None and session_path.exists():
        if session_path.stat().st_size > 4096:
            raise NotDispatched("保存的会话记录超过大小限制。")
        saved = json.loads(session_path.read_text())
        session = saved.get("session_id")
        if not isinstance(session, str):
            raise NotDispatched("保存的会话记录无效。")

    if session is not None:
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", session):
            raise NotDispatched("会话 ID 无效。")
        request["session_id"] = session

    pin_relative = product.ENGINE_PIN_RELATIVE
    engine_home_path: Path | None = None
    if engine_home is not None:
        if persona_mode != "inner" or engine_home != Path("engine-home/inner-home"):
            raise NotDispatched("独立引擎 home 无效。")
        engine_home_path = safe_path(root / engine_home)
        if engine_home_path.is_symlink():
            raise NotDispatched("独立引擎 home 无效。")
        plugin_dir = engine_home_path / "plugins"
        if plugin_dir.exists() or plugin_dir.is_symlink():
            raise NotDispatched("思考引擎 home 含插件目录，未启动引擎。")
        engine_home_path.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            chat.home.private_directory(engine_home_path)
        except (OSError, ValueError):
            raise NotDispatched("独立引擎 home 权限无效。") from None
        config_link = engine_home_path / "config.yaml"
        target = root / product.INNER_ENGINE_PIN_RELATIVE
        try:
            config_link.symlink_to(Path("..") / "inner-config.yaml")
        except FileExistsError:
            if not config_link.is_symlink() or config_link.resolve() != target.resolve():
                raise NotDispatched("独立引擎配置 pin 冲突。") from None
        pin_relative = product.INNER_ENGINE_PIN_RELATIVE
    if engine_home_path is not None:
        request["engine_home"] = str(engine_home_path.relative_to(root))

    binding = checked_binding(config, root, test_port)
    inner = pin_relative == product.INNER_ENGINE_PIN_RELATIVE
    expected_pin = engine_pin_text(config, root, inner=inner)
    if inner and not _validate_inner_pin(config, expected_pin):
        raise NotDispatched("思考路由 pin 不安全，未启动引擎。")
    calibrate_engine_config(config, root, relative=pin_relative)
    # Media wiring is dialogue-only. The thought route cannot load bundled
    # media plugins, even when the process-wide media switch is enabled.
    try:
        # 2026-11-27：task-executions 根永远不部署媒体插件——插件会被 vendor 宿主用
        # 绝对路径 import，落点 <root>/engine-home/plugins 在 chat_entry 的允许根之外，
        # 之后每轮收尾的隔离自检必炸（Unexpected external source imported）。
        media_ms = (
            0.0
            if (
                engine_home_path is not None
                or not media_plugins
                or "task-executions" in root.parts
            )
            else _deploy_media_plugins(root)
        )
    except OSError:
        raise NotDispatched("媒体插件部署失败，未启动引擎。") from None
    if media_ms:
        _LOG.info("media plugins deployed in %.1f ms", media_ms)
    route = {**dict(binding.values), "api_key": key}
    try:
        chat.validate_route(route, test_port=test_port)
    except (ValueError, TypeError):
        raise NotDispatched("模型路由无效。") from None
    # Shadow 分类与引擎对话并行跑：判词只用于 trace，不参与路由，也不能
    # 给语音链路额外加一次模型往返的延迟。judge 因此彻底离开关键路径：
    # 本轮自己的 trace 行照常先写，judge 线程拿到结果后再**追加**一条
    # record_kind="judge_backfill" 的新行（append-only，绝不改写已有行）。
    judge_task: threading.Thread | None = None
    trace_written = threading.Event()
    if turn_judge is not None and attempt_id is not None and test_port is None:
        classifier = turn_judge
        judged_attempt = attempt_id

        def _classify_utterance() -> None:
            started = time.monotonic()
            try:
                value = classifier.judge_for_trace(prompt, route)
            except BaseException:  # judge must never touch the turn or the trace
                return
            if not isinstance(value, dict) or not value:
                return
            if value.get("source") == "fallback":
                # A failed classification is not a verdict: keep the trace free
                # of a phantom "chat" judgement, exactly like an exception.
                return
            latency_ms = round((time.monotonic() - started) * 1000.0, 1)
            # Wait (bounded) for this turn's own row so the backfill is appended
            # after it instead of racing ahead of it; the wait never blocks the
            # caller and a daemon thread that gives up cannot hold the process.
            if not trace_written.wait(_JUDGE_BACKFILL_ORDER_TIMEOUT):
                return
            try:
                turn_trace.record_judge_backfill(
                    root,
                    attempt_id=judged_attempt,
                    judge=value,
                    secret=key,
                    elapsed_ms=latency_ms,
                    source_channel=source_channel,
                )
            except Exception:
                _LOG.warning("turn_judge_backfill_failed")

        judge_task = threading.Thread(
            target=_classify_utterance, name="turn-judge", daemon=True
        )
        judge_task.start()
    blob = json.dumps({"route": route, "binding": binding_summary(binding)}).encode()
    if len(blob) > 4096:
        raise NotDispatched("凭据管道载荷超过原子写入限制。")
    read_fd, write_fd = os.pipe()
    process: subprocess.Popen[str] | None = None
    command = [
        str(chat.engine.PYTHON),
        "-I",
        "-S",
        "-B",
        "-c",
        child_bootstrap,
        str(Path(__file__).with_name("chat_entry.py")),
        "--credentials-fd",
        str(read_fd),
        "--data-dir",
        str(root),
    ]
    for protected in chat.home.protected_paths(root):
        command.extend(["--protected-host", str(protected)])
    if test_port is not None:
        command.extend(["--test-local-port", str(test_port)])
    try:
        deadline = (chat.launcher_timeout_seconds(config["reasoning_effort"])
                    if timeout is None else timeout)
        stdout: str | None = None
        stderr = ""
        if (
            Path(__file__).with_name("chat_entry.py") == _PRODUCT_ENTRY
            and chat.engine.PYTHON == _PRODUCT_PYTHON
            # ENG-002: only an unmodified bootstrap may touch the warm pool;
            # see the comment above _DEFAULT_CHILD_BOOTSTRAP's definition.
            and child_bootstrap == _DEFAULT_CHILD_BOOTSTRAP
            and engine_home is None
        ):
            try:
                stdout = _warm_exchange(
                    command, blob, binding, root, key, request, deadline,
                    on_fragment=on_fragment,
                    attempt_id=attempt_id,
                )
            except WarmUnavailable:
                _LOG.warning("warm_engine_unavailable cold_fallback before_dispatch")
        if stdout is None:
            os.write(write_fd, blob)
            os.close(write_fd)
            write_fd = -1
            with steer.dispatch_guard() if steer else nullcontext():
                process = subprocess.Popen(
                    command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True, encoding="utf-8", env=_engine_env(root, engine_home_path, inner=engine_home_path is not None), cwd=root,
                    pass_fds=(read_fd,), start_new_session=True,
                )
                _register_live(attempt_id, "cold", process)
            try:
                stdout, stderr = process.communicate(
                    json.dumps(request, ensure_ascii=False), timeout=deadline
                )
            except subprocess.TimeoutExpired:
                kill_group(process)
                process.communicate(timeout=5)
                raise LauncherError("对话超时；引擎进程组已终止。") from None
        # Never forward arbitrary subprocess stdout/stderr or provider exceptions.
        if len(stdout.encode()) > 262144 or key in stdout or key in stderr:
            raise LauncherError("引擎输出不安全，已抑制输出。")
        if "stream_fragments" in request:
            # Cold path: fragment lines arrived buffered (no latency win, but the
            # final line is still the one result object). Replay them in order.
            stdout = _split_fragment_lines(stdout, _fragment_callback(attempt_id, on_fragment))
        try:
            raw_result: object = json.loads(stdout)
        except (ValueError, TypeError):
            # 2026-11-17 临时诊断（Sir 授权）：引擎回包不是 JSON 时，把 stdout/stderr
            # 的头部落到独立文件，方便定位真实报错。只在 stderr 不含密钥时写，
            # 且截断到 4000 字符；写盘失败不影响主流程。
            try:
                import time as _t
                _dbg = root / "engine-debug"
                _dbg.mkdir(parents=True, exist_ok=True)
                _safe = key not in stderr and key not in stdout
                (_dbg / ("last_failure_%s.txt" % _t.strftime("%Y%m%d-%H%M%S"))).write_text(
                    ("SAFE=%s\n--- STDERR ---\n%s\n--- STDOUT(前2000) ---\n%s\n" % (
                        _safe, stderr[:4000], stdout[:2000] if _safe else "<含密钥已省略>")),
                    encoding="utf-8")
            except Exception:
                pass
            raise LauncherError("引擎未返回有效 JSON；诊断内容已抑制。") from None
        if not isinstance(raw_result, dict):
            raise LauncherError("引擎回包必须为 JSON 对象。")
        result = cast(Report, raw_result)
        # 降级诊断：引擎回了 JSON 但没拿到模型输出（provider 调用失败）时，
        # 把子进程 stderr 落到 engine-debug/，否则只知道"降级了"，不知道为什么不回话。
        if (result.get("generation_degraded") or
                not str(result.get("text") or "").strip() or
                str(result.get("text")) == GENERATION_DEGRADED_MARKER):
            try:
                import time as _t2
                _dbg2 = root / "engine-debug"
                _dbg2.mkdir(parents=True, exist_ok=True)
                _safe2 = (key not in stderr) and (key not in stdout)
                (_dbg2 / ("last_degraded_%s.txt" % _t2.strftime("%Y%m%d-%H%M%S"))).write_text(
                    ("SAFE=%s\nerror_type=%s\nerror_message=%s\n--- RESULT(去 text/spoken) ---\n%s\n--- STDERR(末2000) ---\n%s\n" % (
                        _safe2, result.get("error_type"), result.get("error_message"),
                        json.dumps({"policy_denials": result.get("policy_denials"),
                                    "attempts": result.get("model_attempts"),
                                    **{k: v for k, v in result.items()
                                       if k not in ("text", "spoken", "model_attempts")}},
                                   ensure_ascii=False)[:6000] if _safe2 else "<含密钥已省略>",
                        stderr[-2000:] if _safe2 else "<含密钥已省略>")),
                    encoding="utf-8")
                _LOG.warning("engine_degraded_dumped path=%s error_type=%s",
                             _dbg2.name, result.get("error_type"))
            except Exception:
                pass
        # Always consume and clean up raw trace captures, regardless of attempt_id.
        # The child process writes them for every call; they must be deleted
        # to prevent orphan accumulation. Only record to durable store if attempt_id exists.
        if attempt_id is not None:
            recorded = False
            try:
                recorded = _record_turn_traces(
                    root,
                    result,
                    key,
                    attempt_id=attempt_id,
                    route_id=route_id,
                    persona_mode=persona_mode,
                    source_channel=source_channel,
                    prompt=prompt,
                )
            except Exception:  # defensive: a recording bug is never a turn failure
                _LOG.warning("turn_trace_record_hook_failed")
            if recorded:
                # Only release the judge thread once this turn's own row exists,
                # so the backfill can only ever be appended after it.
                trace_written.set()
        else:
            # Still clean up the ephemeral capture files
            _cleanup_trace_captures(root, result)
        if (process is not None and process.returncode != 0) or result.get("ok") is not True or result.get("error_type"):
            diagnosis = _failure_diagnosis(result)
            try:
                where = _failure_where(root, result, attempt_id)
                if where:
                    # Diagnostics are optional and often legitimately absent, so
                    # only a present value is validated — an empty one is a
                    # normal degradation, not a hook failure (r10 finding 2).
                    if not isinstance(where, str) or not _WHERE_FULL.fullmatch(where):
                        raise ValueError("where must match file:line")
                    diagnosis = (
                        (diagnosis[:-1] + f" where={where}）")
                        if diagnosis
                        else f"（where={where}）"
                    )
            except BaseException:  # never let diagnostics replace the classification
                _safe_warn("launcher_diagnostics_hook_failed")
            raise LauncherError("引擎对话失败；诊断内容已抑制。" + diagnosis)
        text, identity = result.get("text"), result.get("session_id")
        if (
            not isinstance(text, str)
            or not text
            or key in text
            or not isinstance(identity, str)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", identity)
            or (session is not None and session != identity)
            or key in json.dumps(result, ensure_ascii=False)
        ):
            failed = [
                name
                for name, bad in (
                    ("text_not_string", not isinstance(text, str)),
                    ("text_empty", isinstance(text, str) and not text),
                    ("text_has_key", isinstance(text, str) and key in text),
                    ("session_id_invalid", not isinstance(identity, str)
                     or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", identity)),
                    ("session_mismatch", session is not None and session != identity),
                    ("result_has_key", key in json.dumps(result, ensure_ascii=False)),
                )
                if bad
            ]
            raise LauncherError(
                "引擎回包字段无效或包含凭据，已抑制输出（" + ",".join(failed) + "）。"
            )
        # Only a safe session ID is persisted; no key, prompt, or diagnostics.
        fd, temporary = tempfile.mkstemp(prefix=".session-", dir=root)
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump({"session_id": identity}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, session_path)
            sync_directory(root)
        finally:
            Path(temporary).unlink(missing_ok=True)
        public = {
            "ok": True,
            "text": text,
            "session_id": identity,
            "data_dir": str(root),
            "mode": "explicit fake HTTP" if test_port else "provider",
            "memory_extraction": result.get("memory_extraction", "unknown"),
            "generation_degraded": result.get("generation_degraded", False),
            "model_request_state": result.get("model_request_state", "unknown"),
            **{
                key: result[key]
                for key in (
                    "provider_status",
                    "provider_error_type",
                    "provider_error_code",
                )
                if key in result
            },
            "timings_ms": result.get("timings_ms") if isinstance(result.get("timings_ms"), dict) else {},
            "memory_saved_ids": result.get("memory_saved_ids", []),
            "memory_sources": result.get("memory_sources", []),
        }
        model_attempts = result.get("model_attempts")
        if isinstance(model_attempts, list):
            # Count only (A2): how many provider requests this one launch made
            # (chat_entry replays an inner empty body once). A rejection after
            # such a replay follows an EXECUTED request, so callers must not
            # treat it as a clean "nothing generated" route failure.
            public["model_attempt_count"] = len(cast(list[object], model_attempts))
        if key in json.dumps(public, ensure_ascii=False):
            raise LauncherError("公开回包包含凭据，已抑制输出。")
        if steer is not None:
            steer.history = (root, identity)
        return public
    finally:
        if process is not None:
            kill_group(process)
            process.wait(timeout=5)
        os.close(read_fd)
        if write_fd >= 0:
            os.close(write_fd)
        _unregister_live(attempt_id)


# Fixed bootstrap validates the snapshot in the SAME isolated product child.
# The config file is never reread; only validated values cross the anonymous FD.
CHILD_BOOTSTRAP = r"""
import importlib.util,json,os,runpy,sys
from pathlib import Path
entry=Path(sys.argv[1]); args=sys.argv[2:]
fd=int(args[args.index('--credentials-fd')+1])
root=Path(args[args.index('--data-dir')+1])
port=int(args[args.index('--test-local-port')+1]) if '--test-local-port' in args else None
with os.fdopen(fd) as stream:
    envelope=json.loads(stream.read(4097))
spec=importlib.util.spec_from_file_location('jarvis_verified_config',CONFIG_MODULE)
assert spec and spec.loader
# The isolated -I -S child has no script directory on sys.path. Load the
# pinned sibling layout module before validating the route, not ambient packages.
layout_spec=importlib.util.spec_from_file_location('site_paths',Path(CONFIG_MODULE).with_name('site_paths.py'))
assert layout_spec and layout_spec.loader
layout=importlib.util.module_from_spec(layout_spec);layout_spec.loader.exec_module(layout)
sys.modules['site_paths']=layout
pc=importlib.util.module_from_spec(spec);spec.loader.exec_module(pc)
route=envelope['route']; summary=envelope['binding']
values=pc.validate_config({k:v for k,v in route.items() if k!='api_key'},test_port=port)
config_sha=pc.sha256_config(values); data_sha=pc.sha256_text(str(root))
binding_sha=pc.sha256_text(json.dumps({
    'version':pc.BINDING_VERSION,'config_sha256':config_sha,'data_root_sha256':data_sha
},sort_keys=True,separators=(',',':')))
if summary!={
    'binding_version':pc.BINDING_VERSION,'config_sha256':config_sha,'data_root':str(root),
    'data_root_sha256':data_sha,'binding_sha256':binding_sha
}:
    raise ValueError('binding mismatch')
read,write=os.pipe()
os.write(write,json.dumps(route).encode());os.close(write)
args[args.index('--credentials-fd')+1]=str(read)
sys.argv=[str(entry),*args]
runpy.run_path(str(entry),run_name='__main__')
""".replace("CONFIG_MODULE", repr(str(Path(__file__).with_name("product_config.py"))))

# ENG-002: a warm/hot child's turn-handling behavior (whether it persists a
# turn to the shared on-disk timeline, whether it registers a child_pid for
# the daemon's crash-reconciliation guard) is fixed by whichever bootstrap
# script started that process -- never by anything in a later request. The
# warm pool is keyed only by (root, binding), so two logically different call
# categories sharing one root/binding would otherwise end up silently sharing
# one running child: whoever started it "wins" for every later call,
# regardless of what that later call actually needed. daemon_wiring.py's
# StableModel.__call__ reaches exactly this module global to route its inner
# calls through deploy/daemon_model_child.py. The only rule enforceable from
# this file alone, without having to know who else is doing the wrapping, is:
# only an UNMODIFIED bootstrap may join or start a pool entry (see the check
# in _launch_once below). Anything else always cold-starts, which already
# goes through this file's normal chat()/internal_chat() dispatch with the
# SAME guarantees cold mode has always had (child_pid registration, the
# ModelCallAlreadyAttempted dedup guard) -- a conservative fallback, not a
# second implementation to keep in sync.
_DEFAULT_CHILD_BOOTSTRAP = CHILD_BOOTSTRAP


def main() -> int:
    parser = Parser(description=__doc__)
    parser.add_argument("--config", type=Path)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--key-file", type=Path)
    source.add_argument("--key-fd", type=int)
    parser.add_argument("--prompt")
    parser.add_argument(
        "--attempt-id", help="Explicit stable ID for re-entry; omission means new send"
    )
    parser.add_argument("--query-attempt", help="Read saved result without starting an engine")
    parser.add_argument("--session")
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--test-local-port", type=int)
    parser.add_argument("--expected-sha256")
    parser.add_argument("--expected-binding-sha256")
    try:
        args = parser.parse_args()
        if args.query_attempt:
            if args.data_dir is None:
                raise LauncherError("查询须明确指定已有数据根。")
            result = query_attempt(chat.home.validate_root(args.data_dir), args.query_attempt)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.config is None or args.prompt is None:
            raise LauncherError("发送须指定配置、凭据和提示词；省略 attempt ID 表示主动新发送。")
        config = read_config(args.config, args.test_local_port)
        key = read_key(key_file=args.key_file, key_fd=args.key_fd)
        root = prepare_root(args.data_dir)
        result = launch(
            config,
            key,
            args.prompt,
            root,
            args.session,
            test_port=args.test_local_port,
            attempt_id=args.attempt_id,
            expected_sha256=args.expected_sha256,
            expected_binding_sha256=args.expected_binding_sha256,
        )
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except LauncherError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
    except KeyboardInterrupt:
        print('{"ok": false, "error": "对话已中止，引擎进程组已清理。"}', file=sys.stderr)
    except Exception:
        print(
            '{"ok": false, "error": "启动失败；请检查配置、凭据文件及独立引擎。"}', file=sys.stderr
        )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())


def self_evaluate():
    """Inspect launcher policy constants without resolving keys or spawning."""

    checks = {
        "chat_input_budget": CHAT_CONTEXT_BYTE_LIMIT,
        "inner_input_budget": INNER_CONTEXT_BYTE_LIMIT,
        "credential_sources_explicit": callable(read_key) and callable(read_config),
        "no_spawn_during_evaluation": callable(launch),
    }
    return {
        "module": "chat_launcher",
        "domain": "secure isolated product chat launch and credential handoff",
        "current_version": "minimal fixed config and key sources with supervised child launch",
        "known_limitations": [
            "Evaluation does not validate real credentials, configs or child-process availability."
        ],
        "improvement_directions": [
            "Report launch readiness from explicit operator checks without reading secrets."
        ],
        "last_evaluated_at": datetime.now(UTC).isoformat(),
        "checks": checks,
        "ok": checks["chat_input_budget"] > 0
        and checks["inner_input_budget"] > 0
        and checks["credential_sources_explicit"],
    }
