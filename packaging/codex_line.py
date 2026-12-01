"""Codex 线路的可用性判定与执行。

判定只看 **CLI 的结构化事件流**（``codex exec --json``，stdout 一行一个 JSON），
既不看官方给的恢复时刻，也不单看退出码：

* ``exhausted``：只有 ``type=error`` 或 ``turn.failed`` 的 message 里出现
  ``usage limit``（不分大小写）。任务正文、工具输出、``agent_message`` 与
  stderr 里提到 ``usage limit`` 都**不算** —— 那可能只是任务在讨论额度。
* ``available``：``rc=0`` + 有 ``turn.completed`` + 没有任何 ``error`` /
  ``turn.failed`` + 有非空 ``agent_message``。探测另外要求回复去空白后
  等于 ``ok``。
* 其余（空输出、rc≠0、起不来、超时、事件流读不懂）一律 ``unknown``。

``try again at <时刻>`` 只原样记进 ``reported_reset`` 备查，不参与任何判断 ——
Sir 明确说过那个时刻不可信，额度随时可能被更新。退出码同样不单独作数。

状态文件 ``<data_root>/codex-line.json``（原子写、0600）：
``state`` / ``checked_at`` / ``next_probe_at`` / ``reported_reset``。
exhausted、unknown 时按 ``JARVIS_CODEX_PROBE_MINUTES``（默认 30，下限 5）排下一次；
available 时 ``next_probe_at`` 为空、不再探测。文件缺失或损坏时 :func:`available`
一律返回假（fail closed）。

执行侧（:func:`run_step`）还有四条硬约束：

* 只在 bwrap「空根 + 白名单」牢笼里跑：只挂工作区、CLI 安装根、系统只读目录与
  ``JARVIS_CODEX_HOME``；``/etc/jarvis``、``/var/lib/jarvis``、``/opt/jarvis``、
  ``/root``、``/home`` 一律不进笼子。bwrap 不可用就拒绝运行（换线），绝不裸跑。
* 输出先脱敏再进任务结果与账本（沿用 :mod:`subprocess_env` 的脱敏函数）。
* 每小时调用次数上限 ``JARVIS_CODEX_MAX_RUNS_PER_HOUR``（默认 20），计数与锁都在
  状态文件同目录；超限按不可用处理，探测不计入。
* prompt 前面加 ``--``，以 ``-`` 开头的 prompt 不会被当成选项。

Codex 不是默认线路，只是 CEO 可选的一条；这里不替任何人切回默认。
"""

from __future__ import annotations
import redact_util  # noqa: E402 - 同目录模块（脱敏单一来源）

try:
    from site_paths import site_path as _site_path
except ImportError:
    from packaging.site_paths import site_path as _site_path

import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid

import sandbox_backend
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

try:  # 同目录兄弟模块；导入失败时脱敏按 fail closed 处理（见 redact_output）。
    from subprocess_env import known_credential_values, redact_text
except Exception:  # pragma: no cover - 只在极简环境里发生
    known_credential_values = None  # type: ignore[assignment]
    redact_text = None  # type: ignore[assignment]

log = logging.getLogger(__name__)

DEFAULT_MODEL = "gpt-6-astra"
DEFAULT_PROBE_MINUTES = 30
MIN_PROBE_MINUTES = 5
PROBE_TIMEOUT_SECONDS = 150
DEFAULT_MAX_RUNS_PER_HOUR = 20
STATE_FILENAME = "codex-line.json"
LOCK_FILENAME = "codex-line.lock"
PENDING_FILENAME = "codex-line-pending-exhaustion"
PROBE_LOCK_FILENAME = "codex-line-probe.lock"
RUNS_FILENAME = "codex-line-runs.json"
RUNS_LOCK_FILENAME = "codex-line-runs.lock"
PROBE_PROMPT = "Reply with the single word ok."

STATES = ("available", "exhausted", "unknown")
EXHAUSTED_MARKER = "usage limit"
TURN_COMPLETED = "turn.completed"
ITEM_COMPLETED = "item.completed"
FAILURE_EVENTS = ("error", "turn.failed")

DEFAULT_PATH = "/usr/local/bin:/opt/codex-cli/bin:/usr/bin:/bin:/usr/sbin:/sbin"

#: 传给 codex 的**全部**环境变量。别的一律不传（等价 ``env -i``）。
#: ``CODEX_HOME`` 由 ``JARVIS_CODEX_HOME`` 提供，代码不认识登录文件本身。
ENV_KEYS = ("PATH", "HOME", "CODEX_HOME", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY")

_RESET_RE = re.compile(
    r"try again at\s*(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:Z|[+-]\d{2}:\d{2})?)(?![A-Za-z0-9:+-])",
    re.IGNORECASE,
)
_RESET_VALUE_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:Z|[+-]\d{2}:\d{2})?"
)


def _valid_reset_timestamp(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not _RESET_VALUE_RE.fullmatch(text):
        return ""
    try:
        datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    except ValueError:
        return ""
    return text


Runner = Callable[[list, dict, float, str | None], Any]


@dataclass(frozen=True)
class RunResult:
    """一次 CLI 调用的结果：stdout 与 stderr 分开，判定只看 stdout 的事件。"""

    returncode: int | None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False


class SandboxUnavailable(RuntimeError):
    """bwrap 牢笼建不起来：调用方必须拒绝运行，不许退回裸跑。"""


# --------------------------------------------------------------------------- 状态


def default_data_root(environ: Mapping[str, str] | None = None) -> Path:
    """状态文件所在的根目录；CEO 与 worker 都走这一个函数，别再各写一份缺省。"""
    src = os.environ if environ is None else environ
    return Path(str(src.get("JARVIS_DATA_ROOT") or _site_path("/var/lib/jarvis/loop-data", src))).expanduser()


def state_path(data_root=None) -> Path:
    root = Path(data_root).expanduser() if data_root is not None else default_data_root()
    return root / STATE_FILENAME


def runs_path(data_root=None) -> Path:
    root = Path(data_root).expanduser() if data_root is not None else default_data_root()
    return root / RUNS_FILENAME


def _parse_time(value: Any) -> float | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    return float(value)


def _iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(epoch))


def _pending_receipt_path(root: Path) -> Path:
    return root / f"{PENDING_FILENAME}-{uuid.uuid4().hex}"


def _write_pending_exhaustion(root: Path, clock: float, src: Mapping[str, str],
                              reported: str) -> None:
    next_probe = _next_probe_at("exhausted", clock, src)
    payload = {
        "state": "exhausted",
        "checked_at": _iso(clock),
        "checked_at_epoch": float(clock),
        "next_probe_at": _iso(next_probe),
        "next_probe_at_epoch": next_probe,
        "reported_reset": _valid_reset_timestamp(reported),
    }
    _atomic_write(_pending_receipt_path(root),
                  json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")


def _pending_receipts(root: Path) -> dict[str, dict]:
    receipts = {}
    for path in root.glob(f"{PENDING_FILENAME}-*"):
        try:
            pending = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (isinstance(pending, dict) and pending.get("state") == "exhausted"
                and _parse_time(pending.get("checked_at_epoch")) is not None):
            receipts[path.name] = pending
    return receipts


def _receipts_through(receipts: Mapping[str, dict], current: dict | None, clock: float) -> list[str]:
    consumed = (current or {}).get("consumed_pending_receipts", [])
    if not isinstance(consumed, list):
        consumed = []
    return [receipt_id for receipt_id, pending in receipts.items()
            if receipt_id in consumed or float(pending["checked_at_epoch"]) <= clock]


def _clear_pending_receipts(root: Path, receipt_ids: list[str]) -> None:
    for receipt_id in receipt_ids:
        try:
            (root / receipt_id).unlink(missing_ok=True)
        except OSError:
            log.warning("codex-line pending exhaustion receipt could not be cleared")


def read_state(data_root=None, *, pending_receipts: Mapping[str, dict] | None = None) -> dict | None:
    """读状态；恢复较新且此前未能写入主状态文件的额度耗尽回执。"""
    root = Path(data_root).expanduser() if data_root is not None else default_data_root()
    path = state_path(root)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = None
    if not isinstance(raw, dict) or raw.get("state") not in STATES:
        raw = None
    if raw is not None:
        raw["reported_reset"] = _valid_reset_timestamp(raw.get("reported_reset"))
    consumed = (raw or {}).get("consumed_pending_receipts", [])
    if not isinstance(consumed, list):
        consumed = []
    newest_pending: dict | None = None
    receipts = _pending_receipts(root) if pending_receipts is None else pending_receipts
    for receipt_id, pending in receipts.items():
        if receipt_id in consumed:
            continue
        pending_at = _parse_time(pending.get("checked_at_epoch"))
        newest_at = _parse_time((newest_pending or {}).get("checked_at_epoch"))
        if pending_at is not None and (newest_at is None or pending_at >= newest_at):
            newest_pending = dict(pending, pending_receipt_id=receipt_id,
                                  reported_reset=_valid_reset_timestamp(pending.get("reported_reset")),
                                  consumed_pending_receipts=consumed)
    state_at = _parse_time((raw or {}).get("checked_at_epoch"))
    pending_at = _parse_time((newest_pending or {}).get("checked_at_epoch"))
    if (newest_pending is not None and pending_at is not None and
            (raw is None or state_at is None or pending_at >= state_at)):
        return newest_pending
    return raw


def _atomic_write(path: Path, body: str) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".codex-line.", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
        try:
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _write_state(data_root, state: str, *, checked_at: float, next_probe_at: float | None,
                 reported_reset: str | None, consumed_pending_receipts: list[str] | None = None) -> dict:
    """原子写状态文件：同目录临时文件 + fsync + os.replace + 0600。"""
    if state not in STATES:
        raise ValueError(f"bad state: {state!r}")
    path = state_path(data_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "state": state,
        "checked_at": _iso(checked_at),
        "next_probe_at": _iso(next_probe_at),
        "reported_reset": _valid_reset_timestamp(reported_reset),
        # 机器可读的时间戳：节奏判定读这个，ISO 文本只给人看。
        "checked_at_epoch": float(checked_at),
        "next_probe_at_epoch": None if next_probe_at is None else float(next_probe_at),
        # Persist consumption with the state so failed cleanup cannot replay equal-time receipts.
        "consumed_pending_receipts": consumed_pending_receipts or [],
    }
    body = json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n"
    _atomic_write(path, body)
    return payload


def available(data_root=None, *, environ: Mapping[str, str] | None = None,
              now: float | None = None) -> bool:
    """只有明确记着 available **且**这一小时还有额度才为真。

    缺失/损坏/未知/超限都是假（fail closed）。
    """
    state = read_state(data_root)
    if not state or state.get("state") != "available":
        return False
    return remaining_runs(data_root, now=now, environ=environ) > 0


# --------------------------------------------------------------------------- 限流


def max_runs_per_hour(environ: Mapping[str, str] | None = None) -> int:
    """每小时最多跑几次真实任务（探测不计入）。非法值回落缺省 20。"""
    src = os.environ if environ is None else environ
    raw = str(src.get("JARVIS_CODEX_MAX_RUNS_PER_HOUR") or "").strip()
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_MAX_RUNS_PER_HOUR
    if value < 1:
        return DEFAULT_MAX_RUNS_PER_HOUR
    return value


def _read_run_stamps(data_root=None) -> list[float]:
    path = runs_path(data_root)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    stamps = raw.get("runs") if isinstance(raw, dict) else raw
    if not isinstance(stamps, list):
        return []
    out: list[float] = []
    for item in stamps:
        value = _parse_time(item)
        if value is not None:
            out.append(value)
    return out


def _recent_runs(stamps: list[float], now: float) -> list[float]:
    return [stamp for stamp in stamps if stamp > now - 3600.0 and stamp <= now + 60.0]


def remaining_runs(data_root=None, *, now: float | None = None,
                   environ: Mapping[str, str] | None = None) -> int:
    clock = time.time() if now is None else float(now)
    used = len(_recent_runs(_read_run_stamps(data_root), clock))
    return max(0, max_runs_per_hour(environ) - used)


def _spend_run(data_root, *, now: float | None = None,
               environ: Mapping[str, str] | None = None) -> bool:
    """原子地占用一次额度；超限返回假。锁拿不到按超限处理（fail closed）。"""
    clock = time.time() if now is None else float(now)
    root = Path(data_root).expanduser()
    root.mkdir(parents=True, exist_ok=True)
    with _file_lock(root / RUNS_LOCK_FILENAME, wait=5.0) as acquired:
        if not acquired:
            log.warning("codex-line runs lock unavailable; treating as rate limited")
            return False
        stamps = _recent_runs(_read_run_stamps(root), clock)
        if len(stamps) >= max_runs_per_hour(environ):
            return False
        stamps.append(clock)
        body = json.dumps({"runs": stamps}, ensure_ascii=False, sort_keys=True) + "\n"
        try:
            _atomic_write(runs_path(root), body)
        except OSError as exc:  # 写不进去就不放行，别把上限变成摆设
            log.warning("codex-line runs file unwritable: %s", exc)
            return False
    return True


# --------------------------------------------------------------------------- 判定


def parse_events(stream: str | None) -> list[dict]:
    """把 ``--json`` 的 stdout 解析成事件列表；非 JSON 行与未知事件一律忽略。"""
    events: list[dict] = []
    for line in str(stream or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and isinstance(item.get("type"), str):
            events.append(item)
    return events


def _event_message(event: dict) -> str:
    kind = event.get("type")
    if kind == "error":
        return str(event.get("message") or "")
    if kind == "turn.failed":
        error = event.get("error")
        if isinstance(error, dict):
            return str(error.get("message") or "")
        return str(error or "")
    return ""


def failure_messages(events: list[dict]) -> list[str]:
    """只有 error / turn.failed 的消息算「失败信息」；agent_message 与工具输出不算。"""
    return [_event_message(event) for event in events
            if event.get("type") in FAILURE_EVENTS and _event_message(event).strip()]


def has_failure_event(events: list[dict]) -> bool:
    return any(event.get("type") in FAILURE_EVENTS for event in events)


def agent_reply(events: list[dict]) -> str:
    """拼出 ``item.completed`` 里的 agent_message 文本；别的 item 一律不算回复。"""
    parts: list[str] = []
    for event in events:
        if event.get("type") != ITEM_COMPLETED:
            continue
        item = event.get("item")
        if not isinstance(item, dict):
            continue
        if item.get("type") != "agent_message":
            continue
        text = item.get("text")
        if isinstance(text, str) and text.strip():
            parts.append(text.strip())
    return "\n".join(parts).strip()


def is_exhausted(events: list[dict]) -> bool:
    return any(EXHAUSTED_MARKER in message.lower() for message in failure_messages(events))


def _verified_event_model(events: list[dict]) -> str:
    """Return only an actual model identifier carried by a structured CLI event."""
    for event in events:
        for key in ("model_id", "model"):
            value = event.get(key)
            if isinstance(value, str) and value.strip() and "\n" not in value and "\r" not in value:
                return value.strip()
        item = event.get("item")
        if isinstance(item, dict):
            for key in ("model_id", "model"):
                value = item.get(key)
                if isinstance(value, str) and value.strip() and "\n" not in value and "\r" not in value:
                    return value.strip()
    return ""


def classify_events(stdout: str | None, returncode: int | None, *,
                    probe: bool = False) -> dict:
    """按事件流判定，返回 ``state`` / ``reply`` / ``events``。

    ``probe=True`` 时还要求回复去空白后等于 ``ok``（探测的回答是固定的）。
    """
    events = parse_events(stdout)
    reply = agent_reply(events)
    state = "unknown"
    if is_exhausted(events):
        state = "exhausted"
    else:
        try:
            code = int(returncode)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            code = None
        completed = any(event.get("type") == TURN_COMPLETED for event in events)
        if code == 0 and completed and not has_failure_event(events) and reply:
            if not probe or reply.strip().lower() == "ok":
                state = "available"
    return {"state": state, "reply": reply, "events": events}


def classify_output(text: str | None, returncode: int | None) -> str:
    """兼容入口：只返回 state。判定逻辑在 :func:`classify_events`。"""
    return str(classify_events(text, returncode)["state"])


def reported_reset(text: str | None) -> str:
    """Extract only a standalone, valid timestamp from the event stream."""
    match = _RESET_RE.search(str(text or ""))
    return _valid_reset_timestamp(match.group(1)) if match else ""


def has_reply(text: str | None) -> bool:
    """人工可读的「有没有内容」：判定不走这里，避免把 stderr 当回复。"""
    return any(line.strip() for line in str(text or "").splitlines())


# --------------------------------------------------------------------------- 节奏


def probe_minutes(environ: Mapping[str, str] | None = None) -> int:
    env = os.environ if environ is None else environ
    raw = str(env.get("JARVIS_CODEX_PROBE_MINUTES") or "").strip()
    try:
        minutes = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_PROBE_MINUTES
    if minutes < 1:
        return DEFAULT_PROBE_MINUTES
    return max(MIN_PROBE_MINUTES, minutes)


def codex_model(environ: Mapping[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    return str(env.get("JARVIS_CODEX_MODEL") or "").strip() or DEFAULT_MODEL


def _next_probe_at(state: str, now: float, environ: Mapping[str, str] | None) -> float | None:
    """available 不排下一次；其余按节奏排。**不看** reported_reset。"""
    if state == "available":
        return None
    return now + probe_minutes(environ) * 60.0


# --------------------------------------------------------------------------- 执行


def cli_env(environ: Mapping[str, str] | None = None) -> dict:
    """白名单环境：等价 ``env -i``，只带 ENV_KEYS 里有的那几个。"""
    src = os.environ if environ is None else environ
    env = {"PATH": str(src.get("PATH") or "").strip() or DEFAULT_PATH}
    for key in ("HOME", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY"):
        value = str(src.get(key) or "").strip()
        if value:
            env[key] = value
    codex_home = str(src.get("JARVIS_CODEX_HOME") or "").strip()
    if codex_home:
        env["CODEX_HOME"] = codex_home
    leaked = set(env) - set(ENV_KEYS)
    if leaked:  # 结构性防线：将来谁往这里加 key 都会被挡住
        raise AssertionError(f"codex env leak: {sorted(leaked)}")
    return env


def codex_home(environ: Mapping[str, str] | None = None) -> Path | None:
    src = os.environ if environ is None else environ
    raw = str(src.get("JARVIS_CODEX_HOME") or "").strip()
    return Path(raw).expanduser() if raw else None


def codex_bin(environ: Mapping[str, str] | None = None) -> str | None:
    src = os.environ if environ is None else environ
    explicit = str(src.get("JARVIS_CODEX_BIN") or "").strip()
    if explicit:
        return explicit if Path(explicit).is_file() else None
    return shutil.which("codex", path=cli_env(src)["PATH"])


def _probe_argv(binary: str, model: str, workdir: str) -> list:
    return [
        binary, "exec",
        "--json",
        "--ignore-user-config",
        "-m", model,
        "-s", "read-only",
        "-c", 'web_search="disabled"',
        "-C", workdir,
        "--skip-git-repo-check",
        "--",
        PROBE_PROMPT,
    ]


def step_argv(binary: str, model: str, workdir: str, prompt: str) -> list:
    return [
        binary, "exec",
        "--json",
        "--ignore-user-config",
        "-m", model,
        "-s", "workspace-write",
        "-c", "sandbox_workspace_write.network_access=false",
        "-c", 'web_search="disabled"',
        "-C", workdir,
        "--skip-git-repo-check",
        "--",
        prompt,
    ]


# --------------------------------------------------------------------------- bwrap 牢笼

#: 空根里允许只读挂进来的系统目录（与 WorkBuddy 池同一套最小集合）。
JAIL_RO_DIRS = (
    "/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32",
    "/etc/ssl", "/etc/pki", "/etc/ca-certificates", "/etc/ca-certificates.conf",
    "/etc/ld.so.conf.d", "/usr/share/zoneinfo",
)
JAIL_RO_FILES = (
    "/etc/resolv.conf", "/etc/hosts", "/etc/host.conf", "/etc/nsswitch.conf",
    "/etc/gai.conf", "/etc/passwd", "/etc/group", "/etc/ld.so.cache",
    "/etc/ld.so.conf", "/etc/localtime",
)
#: 明确不许进笼子的宿主路径（结构性负控用）。
FORBIDDEN_BINDS = (_site_path("/etc/jarvis"), _site_path("/var/lib/jarvis"), _site_path("/opt/jarvis"), "/root", "/home")


def _sandbox_ready() -> bool:
    """本平台的沙箱后端是否就绪；判过一次就缓存。"""
    try:
        import sandbox_backend
    except Exception:  # noqa: BLE001 - 没这个模块就是没沙箱
        return False
    try:
        return bool(sandbox_backend.available())
    except Exception:  # noqa: BLE001
        return False


def _checked_dir(path, *, task_root, label: str) -> Path:
    raw = Path(path).expanduser()
    try:
        real = raw.resolve(strict=True)
    except OSError:
        raise SandboxUnavailable(f"{label}_missing") from None
    if not real.is_dir():
        raise SandboxUnavailable(f"{label}_not_dir")
    if task_root is not None:
        root = Path(task_root).expanduser()
        try:
            root_real = root.resolve(strict=True)
        except OSError:
            raise SandboxUnavailable("task_root_missing") from None
        if real == root_real or not real.is_relative_to(root_real):
            raise SandboxUnavailable(f"{label}_outside_task_root")
    return real


def _is_forbidden(path: Path) -> bool:
    for bad in FORBIDDEN_BINDS:
        target = Path(bad)
        if path == target or path.is_relative_to(target):
            return True
    return False


def sandbox_argv(argv: list, *, workdir, task_root=None, codex_home_dir=None,
                 writable_workdir: bool = True, read_only: tuple = ()) -> list:
    """把 codex 命令包进「空根 + 白名单」的 bwrap 牢笼。

    ``workdir`` 必须在 ``task_root`` 之下；``codex_home_dir`` 是唯一允许的登录目录
    （Codex 只能读自己的登录态，见文档「已接受的残余风险」）。任何越界挂载抛
    :class:`SandboxUnavailable`，调用方据此拒绝运行。
    """
    if not _sandbox_ready():
        raise SandboxUnavailable("sandbox unavailable")
    cwd = _checked_dir(workdir, task_root=task_root, label="workdir")
    writable: list[Path] = [cwd] if writable_workdir else []
    allow_read: list[Path] = []
    if codex_home_dir is not None:
        home = _checked_dir(codex_home_dir, task_root=None, label="codex_home")
        if _is_forbidden(home):
            raise SandboxUnavailable("forbidden_bind")
        # codex 只能读自己的登录态，且登录态通常在家目录下（~/.codex）——
        # 家目录整体被 seatbelt 禁读，所以这里必须把这个子目录显式放行回来。
        writable.append(home)
        allow_read.append(home)
    for path in read_only:
        candidate = Path(path).expanduser()
        if candidate.exists() and _is_forbidden(candidate.resolve()):
            raise SandboxUnavailable("forbidden_bind")
    # macOS 是唯一部署平台：seatbelt 版 = 整机只读 + 只写白名单目录 + 禁读家目录/外接盘 + 允许网络。
    # 它**不等于** bwrap 的空根（整机仍可读），这一点写进文档的「已接受的残余风险」。
    return sandbox_backend.wrap(
        list(argv),
        writable=writable,
        network=True,
        chdir=cwd,
        allow_read=allow_read,
    )


def _cli_roots(binary: str) -> list[Path]:
    """CLI 可执行文件所在目录树：只绑它自己那一棵，不扩大到整个 /opt。"""
    path = Path(binary)
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        return []
    for root in (Path("/opt/codex-cli"), Path("/usr/local")):
        if resolved == root or resolved.is_relative_to(root):
            return [root]
    parent = resolved.parent
    return [] if parent == Path("/") else [parent]


def _coerce_run(value: Any) -> RunResult:
    """兼容旧的三元组 runner：``(rc, text, timed_out)``。"""
    if isinstance(value, RunResult):
        return value
    seq = list(value)
    if len(seq) >= 4:
        return RunResult(seq[0], str(seq[1] or ""), str(seq[2] or ""), bool(seq[3]))
    if len(seq) == 3:
        return RunResult(seq[0], str(seq[1] or ""), "", bool(seq[2]))
    raise TypeError("runner must return RunResult or a 3/4-tuple")


def _kill_group(proc: subprocess.Popen) -> None:
    """SIGTERM 再 SIGKILL 整个进程组：假 CLI 拉起的子进程也不能活着烧钱。"""
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.terminate()
        except OSError:
            pass
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        time.sleep(0.05)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass


def _default_runner(argv: list, env: dict, timeout: float, cwd: str | None) -> RunResult:
    """跑一次 CLI，stdin 一律 /dev/null；超时杀整个进程组。"""
    try:
        proc = subprocess.Popen(
            list(argv), env=env, cwd=cwd, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, errors="replace", start_new_session=True,
        )
    except OSError as exc:
        return RunResult(127, "", f"spawn failed: {exc}", False)
    try:
        out, err = proc.communicate(timeout=max(1.0, float(timeout)))
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        try:
            out, err = proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            out, err = "", ""
        return RunResult(124, out or "", err or "", True)
    return RunResult(proc.returncode, out or "", err or "", False)


# --------------------------------------------------------------------------- 锁


@contextmanager
def _file_lock(path: Path, *, wait: float = 0.0) -> Iterator[bool]:
    """非阻塞优先的文件锁；``wait`` 秒内拿不到就返回假。

    打开失败（例如文件被 root 建过、jarvis 打不开）只记日志并返回假，绝不抛异常
    崩掉整个探针/任务。
    """
    import fcntl

    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        handle = open(path, "a+", encoding="utf-8")
    except OSError as exc:
        log.warning("codex-line lock open failed (%s): %s", path.name, exc)
        yield False
        return
    acquired = False
    try:
        deadline = time.monotonic() + max(0.0, float(wait))
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
        yield acquired
    finally:
        if acquired:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()


def _state_lock(data_root, *, wait: float = 0.0):
    root = Path(data_root).expanduser()
    return _file_lock(root / LOCK_FILENAME, wait=wait)


def _probe_lock(data_root, *, wait: float = 0.0):
    root = Path(data_root).expanduser()
    return _file_lock(root / PROBE_LOCK_FILENAME, wait=wait)


@contextmanager
def _locked_state(data_root):
    """拿状态锁；拿不到必须跳过写入，避免并发状态互相覆盖。"""
    with _state_lock(data_root, wait=5.0) as acquired:
        if not acquired:
            log.warning("codex-line state lock unavailable; state update skipped")
        yield acquired


# --------------------------------------------------------------------------- 探测


def probe(data_root=None, *, runner: Runner | None = None, now: float | None = None,
          environ: Mapping[str, str] | None = None) -> dict:
    """Probe with a dedicated mutex; hold the state lock only for short state I/O."""
    src = os.environ if environ is None else environ
    root = Path(data_root).expanduser() if data_root is not None else default_data_root(src)
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        log.warning("codex-line data root unusable: %s", exc)
        return {"state": "unknown", "skipped": "unwritable", "checked": False}
    clock = time.time() if now is None else float(now)
    with _probe_lock(root) as probe_acquired:
        if not probe_acquired:
            current = read_state(root)
            return {"state": (current or {}).get("state", "unknown"),
                    "skipped": "locked", "checked": False}
        with _state_lock(root) as state_acquired:
            if not state_acquired:
                current = read_state(root)
                return {"state": (current or {}).get("state", "unknown"),
                        "skipped": "locked", "checked": False}
            current = read_state(root)
            if current and current.get("state") == "available":
                return dict(current, skipped="available", checked=False)
            due = _parse_time((current or {}).get("next_probe_at_epoch"))
            if due is not None and clock < due:
                return dict(current or {"state": "unknown"},
                            skipped="not_due", checked=False)
        binary = codex_bin(src)
        if not binary:
            return _finish_probe(root, "unknown", clock, src, current,
                                 skipped="no_cli", reported="")
        model = codex_model(src)
        env = cli_env(src)
        workdir = tempfile.mkdtemp(prefix="codex-probe-", dir=str(root))
        argv = _probe_argv(binary, model, workdir)
        run = runner or _default_runner
        try:
            wrapped = sandbox_argv(argv, workdir=workdir, task_root=root,
                                   codex_home_dir=codex_home(src), writable_workdir=False)
        except SandboxUnavailable as exc:
            shutil.rmtree(workdir, ignore_errors=True)
            log.warning("codex-line probe sandbox unavailable: %s", exc)
            return _finish_probe(root, "unknown", clock, src, current,
                                 skipped="no_sandbox", reported="")
        try:
            result = _coerce_run(run(wrapped, env, float(PROBE_TIMEOUT_SECONDS), workdir))
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
        verdict = classify_events(result.stdout, result.returncode, probe=True)
        return _finish_probe(root, verdict["state"], clock, src, current,
                             skipped=None, reported=reported_reset(result.stdout))


def _state_fingerprint(state: dict | None) -> str:
    return json.dumps(state or {}, sort_keys=True, separators=(",", ":"))


def _finish_probe(root: Path, state: str, clock: float, src: Mapping[str, str],
                  current: dict | None, *, skipped: str | None, reported: str) -> dict:
    with _state_lock(root, wait=5.0) as acquired:
        receipts = _pending_receipts(root)
        latest = read_state(root, pending_receipts=receipts)
        if not acquired:
            log.warning("codex-line state lock unavailable; probe result not committed")
            if state == "exhausted":
                try:
                    _write_pending_exhaustion(root, clock, src, reported)
                except OSError as exc:
                    log.error("codex-line exhausted probe receipt could not be persisted: %s", exc)
            return dict(latest or {"state": "unknown"}, skipped="locked", checked=False)
        if _state_fingerprint(latest) != _state_fingerprint(current):
            log.info("codex-line probe result superseded by a newer state update")
            return dict(latest or {"state": "unknown"}, skipped="superseded", checked=False)
        consumed = _receipts_through(receipts, latest, clock)
        try:
            payload = _write_state(
                root, state, checked_at=clock,
                next_probe_at=_next_probe_at(state, clock, src),
                reported_reset=reported or str((current or {}).get("reported_reset") or ""),
                consumed_pending_receipts=consumed)
        except OSError as exc:
            log.warning("codex-line state unwritable: %s", exc)
            return {"state": (current or {}).get("state", "unknown"),
                    "skipped": "unwritable", "checked": False}
        _clear_pending_receipts(root, consumed)
        return dict(payload, skipped=skipped, checked=True)


# --------------------------------------------------------------------------- 结果落地


def note_result(data_root, text: str | None, returncode: int | None, *,
                started_at: float | None = None, now: float | None = None,
                environ: Mapping[str, str] | None = None) -> dict:
    """真实任务结束时更新状态（中途用尽立刻生效）。

    只有 ``exhausted`` 与 ``available`` 能改状态：普通失败、超时、读不懂的事件流
    一律不动 —— 一次失败不足以宣布额度用尽，也不足以证明线路可用。

    带 ``started_at`` 时，开始时间早于最近一次 ``checked_at`` 的「成功」不能把
    ``exhausted`` 翻回 available（那是旧任务跑完的滞后结论）。
    """
    src = os.environ if environ is None else environ
    clock = time.time() if now is None else float(now)
    root = Path(data_root).expanduser()
    verdict = classify_events(text, returncode)
    state = str(verdict["state"])
    if state == "unknown":
        current = read_state(root)
        return current or {"state": "unknown", "checked_at": None, "next_probe_at": None,
                           "reported_reset": ""}
    with _locked_state(root) as acquired:
        if not acquired:
            current = read_state(root) or {}
            checked = _parse_time(current.get("checked_at_epoch"))
            if (checked is not None and started_at is not None
                    and float(started_at) < checked):
                log.info("codex-line stale exhausted result ignored after lock contention")
                return current
            if state == "exhausted":
                try:
                    _write_pending_exhaustion(root, clock, src, reported_reset(text))
                except OSError as exc:
                    log.error("codex-line exhausted task receipt could not be persisted: %s", exc)
                    return current or {"state": "unknown", "checked_at": None,
                                       "next_probe_at": None, "reported_reset": ""}
                log.warning("codex-line exhausted task result preserved in pending receipt")
                return {"state": "exhausted", "checked_at": _iso(clock),
                        "checked_at_epoch": clock, "reported_reset": reported_reset(text),
                        "pending_receipt": True}
            return current or {"state": "unknown", "checked_at": None, "next_probe_at": None,
                               "reported_reset": ""}
        receipts = _pending_receipts(root)
        previous = read_state(root, pending_receipts=receipts) or {}
        checked = _parse_time(previous.get("checked_at_epoch"))
        if (checked is not None and started_at is not None
                and float(started_at) < checked):
            log.info("codex-line stale result ignored (started before last check)")
            return previous
        consumed = _receipts_through(receipts, previous, clock)
        reset = reported_reset(text) or str(previous.get("reported_reset") or "")
        payload = _write_state(root, state, checked_at=clock,
                               next_probe_at=_next_probe_at(state, clock, src),
                               reported_reset=reset, consumed_pending_receipts=consumed)
        _clear_pending_receipts(root, consumed)
        return payload


# --------------------------------------------------------------------------- 脱敏与目录


def redact_output(text: str | None) -> str:
    """进任务结果/账本前的脱敏；脱敏函数不可用时 fail closed（返回统一记号）。"""
    if text is None:
        return ""
    try:
        # 真值判断也放进保护块：str 子类的 __bool__/__len__ 可能抛（红队 r33 medium）
        if not text:
            return ""
        cleaned = redact_util.scrub(text)
    except Exception as exc:  # noqa: BLE001 - 脱敏失败同样不许把原文放出去
        # 记录异常**类型**即可：异常消息/traceback 可能含待脱敏原文，写日志等于绕过唯一脱敏入口
        log.warning("redact_output failed: %s", type(exc).__name__)
        # 统一约定：脱敏不可用返回同一个记号（不要混成空串，调用方要能识别这个状态）
        return redact_util.REDACTION_UNAVAILABLE
    if cleaned == redact_util.REDACTION_UNAVAILABLE:  # pragma: no cover - fail closed
        log.error("codex-line redaction unavailable; dropping output")
        return redact_util.REDACTION_UNAVAILABLE
    return cleaned


def project_context_file(workdir) -> Path | None:
    """从工作目录到根逐层找 Codex 项目指令文件，悬空符号链接也算。"""
    try:
        current = Path(workdir).expanduser().resolve(strict=True)
    except OSError:
        current = Path(workdir).expanduser()
    # ``~/.codex`` is the user's global codex config, not a project instruction
    # file. Walking up into $HOME made every job whose cwd lives under the home
    # directory (temp workspaces, ~/work/...) refuse with codex_dir_refused even
    # though there was no project context at all.
    try:
        home = Path.home().resolve()
    except OSError:  # pragma: no cover - unresolvable HOME
        home = None
    for parent in (current, *current.parents):
        if home is not None and parent == home:
            break
        for name in (".codex", "AGENTS.md"):
            candidate = parent / name
            try:
                os.lstat(candidate)
            except FileNotFoundError:
                continue
            except OSError:
                return candidate
            return candidate
    return None


def project_codex_dir(workdir) -> Path | None:
    """兼容入口：从工作目录到根查找项目级 ``.codex``。"""
    current = Path(workdir).expanduser()
    for parent in (current, *current.parents):
        candidate = parent / ".codex"
        try:
            os.lstat(candidate)
        except FileNotFoundError:
            continue
        except OSError:
            return candidate
        return candidate
    return None


# --------------------------------------------------------------------------- 执行一步


def run_step(prompt: str, *, workdir, model: str | None = None, timeout: float = 1800.0,
             data_root=None, runner: Runner | None = None,
             environ: Mapping[str, str] | None = None,
             started_at: float | None = None) -> dict:
    """在任务自己的隔离目录里跑一步（bwrap 牢笼内）。

    从工作目录到根逐级查找 ``.codex`` 与 ``AGENTS.md``，命中时拒绝运行。bwrap 不可用也拒绝。
    结束后无论成败都 :func:`note_result`，中途用尽立刻反映到状态文件。
    """
    src = os.environ if environ is None else environ
    target = Path(workdir).expanduser()
    if not target.is_dir():
        return {"ok": False, "error": "workdir_missing", "text": ""}
    context_file = project_context_file(target)
    if context_file is not None:
        error = "codex_dir_refused" if context_file.name == ".codex" else "project_context_refused"
        return {"ok": False, "error": error, "text": ""}
    binary = codex_bin(src)
    if not binary:
        return {"ok": False, "error": "codex_cli_missing", "text": ""}
    root = Path(data_root).expanduser() if data_root is not None else default_data_root(src)
    if not available(root, environ=src):
        return {"ok": False, "error": "codex_line_unavailable", "text": ""}
    started = time.time() if started_at is None else float(started_at)
    if not _spend_run(root, environ=src):
        return {"ok": False, "error": "codex_rate_limited", "text": ""}
    name = str(model or "").strip() or codex_model(src)
    env = cli_env(src)
    argv = step_argv(binary, name, str(target), prompt)
    try:
        wrapped = sandbox_argv(argv, workdir=target, task_root=root,
                               codex_home_dir=codex_home(src))
    except SandboxUnavailable as exc:
        log.warning("codex-line sandbox unavailable: %s", exc)
        note_result(root, "", 127, started_at=started, environ=src)
        return {"ok": False, "error": "bwrap_unavailable", "text": str(exc)}
    run = runner or _default_runner
    try:
        result = _coerce_run(run(wrapped, env, float(timeout), str(target)))
    except Exception as exc:  # noqa: BLE001 - 起不来就是没结果，不伪造
        note_result(root, f"spawn failed: {exc}", 127, started_at=started, environ=src)
        return {"ok": False, "error": "codex_spawn_failed", "text": str(exc)}
    note_result(root, result.stdout, result.returncode, started_at=started, environ=src)
    verdict = classify_events(result.stdout, result.returncode)
    state = str(verdict["state"])
    text = redact_output(str(verdict["reply"]))
    if state == "exhausted":
        return {"ok": False, "error": "codex_exhausted", "text": text, "state": state,
                "reported_reset": reported_reset(result.stdout)}
    if state != "available":
        return {"ok": False, "error": "codex_unknown", "text": text, "state": state,
                "timed_out": bool(result.timed_out)}
    model_id = _verified_event_model(verdict["events"])
    return {"ok": True, "text": text, "state": state,
            "model_id": model_id or "", "requested_model_id": name,
            "model_verified": bool(model_id),
            "model_source": "codex-cli-event" if model_id else "codex-cli-unverified"}


def status(data_root=None) -> dict:
    """给探针脚本/面板看的一行状态。"""
    current = read_state(data_root)
    if current is None:
        return {"state": "unknown", "available": False, "checked_at": None,
                "next_probe_at": None, "reported_reset": "", "note": "missing_or_corrupt"}
    return {
        "state": current.get("state"),
        "available": current.get("state") == "available" and remaining_runs(data_root) > 0,
        "checked_at": current.get("checked_at"),
        "next_probe_at": current.get("next_probe_at"),
        "reported_reset": current.get("reported_reset") or "",
        "note": "",
    }


def self_evaluate() -> dict[str, object]:
    """Describe implemented Codex-line behavior and its verification gaps."""
    return {
        "module": "codex_line",
        "domain": "Codex CLI availability tracking, guarded execution and output handling",
        "current_version": "Structured event classification, atomic locked state, bounded probing and sandboxed task execution",
        "known_limitations": [
            "The module does not call company_runner or task_workers; those components consume it.",
            "systemd probe units are repository artifacts and have not been installed here.",
            "Actual quota recovery behavior has not been verified against a real Codex service.",
            "CLI behavior is covered with fake runners; no real CLI or model call is performed by this evaluation.",
        ],
        "improvement_directions": [
            "Verify the scheduled probe lifecycle after deployment using controlled service-side evidence.",
            "Keep classification and state recovery covered by deterministic fake-runner tests.",
        ],
        "last_evaluated_at": datetime.now().astimezone().isoformat(),
    }
