"""模型花名册（model roster）：谁家、哪个中转站、什么价、能干什么。

CEO 要「按市面评测 + 实际使用数据 + 性价比」动态换模型，前提是先有一张
可机读的名单：每个模型属于哪个中转站、key 在哪个文件（只存路径，绝不存
key 本体）、支持哪些能力、单价与上下文长度、来源链接。换模型本身也走
``propose_swap -> canary -> promote/rollback``，每一步都写审计日志。

数据布局（``root`` 是 loop-data 数据根，由调用方给）：

* ``<root>/company/roster.json``       花名册（relays / models / active_roles / swaps）
* ``<root>/company/roster-audit.jsonl`` 只追加审计（中转站/模型增改、换模型三态）

实际表现统计 ``stats(root, days=7)``：

* 调用数 / 成功率 / 平均耗时：读 ``<root>/turn-traces/*.jsonl``（当前文件
  与轮转文件），按 turn_trace 记录的 ``model`` / ``result_state`` /
  ``elapsed_ms`` / ``ts`` 汇总；
* 花费：复用 ``cost_ledger``（同一份 turn-trace + 子代理 + 回执账本、同一张
  价格表），按模型求和；未知价格沿用它的保守默认价而不是当 0 计。成本与
  调用统计用**同一个** ``[now-days, now]`` 精确时间窗口，不按北京「天」整日计入。

安全约束：

* 花名册里只有 ``key_file`` 路径；任何疑似密钥本体（``sk-...``、``Bearer ...``、
  AWS/JWT/私钥块、``scheme://user:password@host`` 这类 URL 内嵌凭据等）的字符串都会
  被拒绝，并在落盘前再扫一遍，宁可报错也不写进文件。
* ``key_file`` 还受**代码常量**约束（红队 high #2）：必须直接位于 ``KEY_DIRS``
  （生产 ``/etc/jarvis``）下、文件名命中 ``KEY_FILE_HOSTS``（``api.key`` 与
  ``77api-*.key`` 只去 77api.top，``dashscope*.key`` 只去 dashscope.aliyuncs.com，
  ``deepseek-*.key`` 只去 api.deepseek.com），``base_url`` 必须是 https 且主机
  与绑定一致。读取时再验 realpath、符号链接、属主与 0600 权限、单行单 token。
  花名册能改的只有「用哪个已登记文件」，改不了「这个文件能去哪个主机」。
* ``base_url`` 必须是无凭据、无 fragment 的 http(s) 地址：带 userinfo 的
  ``https://user:secret@host/v1`` 直接拒绝（否则「只存路径不存 key」的承诺会被一条
  endpoint 绕过）。
* 文件 0600、目录 0700，只允许当前用户；写盘用临时文件 + ``os.replace``
  原子替换，读改写期间持有 ``company/.roster.lock`` 排他锁。已存在的审计/锁
  文件在打开后重验所有者与权限，宽了就收紧。
* **没有公开的无审计写入口**：``save()`` 已收成私有的 ``_save()``，只用于「文件不存在
  时创建默认花名册」；所有修改一律走 ``_locked()`` + ``_commit()`` 的两阶段审计
  （红队第 4 轮 high）。
* 首次初始化也在同一把锁内：临时文件 ``O_CREAT|O_EXCL`` 写全并 fsync，再用
  ``os.link`` 发布——目标已存在就重读，绝不覆盖并发期间出现的花名册（红队第 5 轮
  medium）。
* 每次写都两阶段落审计：先 ``phase="pending"``（含前后 sha256），再替换
  花名册，最后 ``phase="committed"``；审计写不进去就不改文件。进程在中间死掉
  时，下一次写（或 ``recover_pending_updates``）按摘要补记 committed/aborted。
  替换已经生效、只是随后的收尾（关闭 fd、删临时名、目录 ``fsync``）失败不算失败：
  审计记 committed 并附 ``fsync_warning``（只影响掉电持久性），绝不记 aborted；
  恢复逻辑会把「记了 aborted 但花名册摘要等于 after」的旧账补成 committed。
* 换模型（``propose_swap`` / ``promote``）在**写入前**读一次 ``company_policy``：
  ``redteam_differs_from_executor`` 开着时，拒绝把执行岗位换到红队模型（含红队
  fallback），也拒绝把红队岗位换到某个执行岗位的模型；策略读不出来按拒绝处理
  （fail closed）。底线被 CEO 显式放松（见 ``company_policy`` 的设计说明）时才放行。
* 统计只读 turn-trace：不跟随软链、只认当前用户所有的普通文件，并限制单文件
  与单次读取总量。

本模块是纯库：没有常驻轮询、不改任何现有模型路由；什么时候让秘书/CEO 真
正读它由后续接线决定（``integration_registry`` 里如实标为 pending）。
"""

from __future__ import annotations

try:
    from site_paths import site_path as _site_path
except ImportError:
    from packaging.site_paths import site_path as _site_path

import argparse
import contextlib
import copy
import datetime as dt
import fcntl
import fnmatch
import hashlib
import json
import logging
import math
import os
import re
import stat
import uuid
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import anthropic_relay
import company_policy
from company_policy import ROLES

__all__ = [
    "SCHEMA_VERSION",
    "CAPABILITIES",
    "KNOWN_API_MODES",
    "SUCCESS_STATES",
    "RosterError",
    "Relay",
    "ModelEntry",
    "Roster",
    "default_data_root",
    "roster_path",
    "audit_path",
    "default_roster",
    "load",
    "add_relay",
    "add_model",
    "available_model_ids",
    "load_existing",
    "model_route",
    "model_routes",
    "relay_injection_tokens",
    "key_file_injection_tokens",
    "drop_disabled",
    "key_file_host",
    "key_file_problem",
    "validate_key_binding",
    "read_key_file",
    "read_route_key",
    "KEY_DIR",
    "KEY_DIRS",
    "KEY_FILE_HOSTS",
    "stats",
    "propose_swap",
    "promote",
    "rollback",
    "role_model",
    "active_canary",
    "changes",
    "recover_pending_updates",
    "main",
    "self_evaluate",
]

_LOG = logging.getLogger(__name__)

SCHEMA_VERSION = 1
COMPANY_DIRNAME = "company"
ROSTER_NAME = "roster.json"
AUDIT_NAME = "roster-audit.jsonl"
TRACE_DIRNAME = "turn-traces"
MAX_FILE_BYTES = 2 * 1024 * 1024
#: 审计只读尾部做事务恢复；超过这个大小不再回看（越老的 pending 早已被后续写覆盖判断）。
AUDIT_TAIL_BYTES = 4 * 1024 * 1024
#: 单个 turn-trace 文件 / 一次统计读取的上限：统计不因一个巨型文件吃满内存。
MAX_TRACE_FILE_BYTES = 64 * 1024 * 1024
MAX_TRACE_TOTAL_BYTES = 512 * 1024 * 1024
MAX_TRACE_FILES = 256
LOCK_NAME = ".roster.lock"
#: 自由文本字段的落盘格式闸：单行、无控制字符、限长。密钥扫描是启发式，长度上限
#: 不能保证不含密钥，但能挡住「把整份凭据文件/多行配置粘进 notes/source/reason」。
MAX_NOTES_CHARS = 500
MAX_SOURCE_CHARS = 300
MAX_ACTOR_CHARS = 80
MAX_REASON_CHARS = 500
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

#: ``enabled: false`` 条目的停用原因（登记在册、不可派）。
REGISTERED_NOT_ENABLED = "registered_not_enabled"
CAPABILITIES = ("chat", "reasoning", "vision", "image", "video", "embedding", "code", "speech")
KNOWN_API_MODES = (
    "chat_completions",
    "responses",
    "anthropic_messages",
    "messages",
    "embeddings",
)
#: turn_trace 里算「成功」的结果态；其余（child_failed/provider_rejected/...）都算失败。
SUCCESS_STATES = frozenset({"response_received", "ok", "success", "completed"})

#: 与 company_policy 共用同一份启发式扫描器（单一定义，避免两边漂移）。
#: 它只拦已知形态，不是「绝不含密钥」的保证；落盘前的最后一道仍是 0600/0700 权限。
_SECRET_PATTERNS = company_policy.SECRET_PATTERNS
# 2026-11-26：aicoming 的档位名是「deepseek-v4.1-flash-稳定 / -官渠高缓」这类中文后缀，
# 原来只允许 ASCII 会把它们挡在花名册外（先例：id 里本来已有冒号/斜杠，同样非文件名）。
_MODEL_ID_PATTERN = re.compile(r"^[A-Za-z0-9][\w.:+/-]{0,95}$")
_RELAY_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,40}$")
_SWAP_STATUSES = ("canary", "promoted", "rolled_back", "superseded")

#: 密钥文件只允许放在这些目录下（部署常量）。第一个是生产目录；测试可以在同一
#: 进程里把临时目录追加进来，但**花名册/策略/调用方都不能扩展这份清单**。
KEY_DIRS: tuple[Path, ...] = (Path(_site_path("/etc/jarvis")),)
#: 生产密钥目录（文档/报错用；等价于 ``KEY_DIRS[0]``）。
KEY_DIR = KEY_DIRS[0]

#: 「密钥文件 → 允许主机」的固定绑定表：**代码常量**，花名册、策略和调用方都不能扩展它。
#: 名字是文件名 glob（``fnmatch``），值是该文件唯一允许被发往的主机。表里没有的名字
#: 一律拒绝，所以 ``/etc/jarvis/api.key``（77api 的 OpenAI 线）、``thought.key``、
#: 备份口令之类不会被登记成别的中转的密钥。新增线路必须先改这里再过评审。
KEY_FILE_HOSTS: dict[str, str] = {
    "api.key": "77api.top",
    "77api-*.key": "77api.top",
    "dashscope*.key": "dashscope.aliyuncs.com",
    "deepseek-*.key": "api.deepseek.com",
    # 2026-11-26 Sir 令：aicoming（gptcoming.cn）的 deepseek 三档主线。
    "gptcoming-*.key": "api.gptcoming.cn",
}



class RosterError(RuntimeError):
    """花名册校验/读写失败；调用方必须显式处理，不静默吞掉。"""


# --------------------------------------------------------------------------- #
# 路径与私有文件
# --------------------------------------------------------------------------- #
def default_data_root() -> Path:
    """与 cost_ledger 同口径：环境变量 > JARVIS_HOME > ~/.jarvis。"""
    env = (os.environ.get("JARVIS_DATA_ROOT") or os.environ.get("JARVIS_LOOP_DATA") or "").strip()
    if env:
        return Path(env).expanduser()
    home = (os.environ.get("JARVIS_HOME") or "").strip()
    if home:
        return Path(home).expanduser() / "loop-data"
    return Path.home() / ".jarvis" / "loop-data"


def roster_path(root: Path | str) -> Path:
    return Path(root).expanduser() / COMPANY_DIRNAME / ROSTER_NAME


def audit_path(root: Path | str) -> Path:
    return Path(root).expanduser() / COMPANY_DIRNAME / AUDIT_NAME


def _company_dir(root: Path | str) -> Path:
    base = Path(root).expanduser()
    if not base.is_absolute():
        raise RosterError("data root must be an absolute path")
    folder = base / COMPANY_DIRNAME
    try:
        os.makedirs(folder, mode=0o700, exist_ok=True)
    except OSError as exc:
        raise RosterError("company directory is not creatable") from exc
    info = os.lstat(folder)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        raise RosterError("company directory must be owned by the current user")
    if stat.S_IMODE(info.st_mode) & 0o077:
        os.chmod(folder, 0o700)
    return folder


def _read_json(path: Path) -> Any:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise RosterError(f"{path.name} is not readable") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise RosterError(f"{path.name} must be a regular file owned by this user")
        if stat.S_IMODE(info.st_mode) & 0o077:
            raise RosterError(f"{path.name} must not be group/other accessible")
        if info.st_size > MAX_FILE_BYTES:
            raise RosterError(f"{path.name} exceeds the size limit")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(MAX_FILE_BYTES + 1)
    finally:
        os.close(fd)
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise RosterError(f"{path.name} is not valid JSON") from exc


def _assert_no_secrets(text: str, *, where: str) -> None:
    for pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            raise RosterError(f"refusing to persist key material in {where}")


def _secure_fd(fd: int, name: str, *, fix_mode: bool = True) -> None:
    """打开后重验：普通文件、当前用户所有、0600（宽了就地收紧）。"""
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise RosterError(f"{name} must be a regular file")
    if info.st_uid != os.geteuid():
        raise RosterError(f"{name} must be owned by the current user")
    if stat.S_IMODE(info.st_mode) & 0o077:
        if not fix_mode:
            raise RosterError(f"{name} must not be group/other accessible")
        try:
            os.fchmod(fd, 0o600)
        except OSError as exc:
            raise RosterError(f"{name} has unsafe permissions") from exc


def _write_all(fd: int, payload: bytes, *, name: str) -> None:
    """把整行写进 fd：``os.write`` 允许短写，不循环就会留下半行 JSON。"""
    view = memoryview(payload)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError(f"{name} write made no progress")
        view = view[written:]


@dataclass(frozen=True)
class WriteOutcome:
    """一次原子替换的结果：``replaced`` 表示 ``os.replace`` 是否已经生效。

    ``_write_bytes`` 只在替换生效后返回本对象；替换前的失败一律抛异常。收尾阶段的
    问题（关闭 fd / 删临时名 / 目录 fsync）收在 ``warnings`` 里，由提交路径写进
    committed 审计的 ``fsync_warning``，不再变成 aborted。
    """

    replaced: bool
    warnings: tuple[str, ...] = ()

    @property
    def warning(self) -> str:
        return "; ".join(self.warnings)


def _write_bytes(path: Path, body: bytes) -> WriteOutcome:
    """原子替换；返回值带「替换已生效」与收尾告警。

    **不变量**（事务审计依赖它）：有返回值 ⇒ ``os.replace`` 已生效；抛异常 ⇒ 替换
    没发生、文件一字节未动。``os.replace`` 之后的收尾（关闭 fd、删临时名、目录
    ``fsync``）任何失败都只记进 ``warnings``——否则文件是新的、审计却记
    aborted/replaced=false，永久不一致（红队第 4 轮 medium）。
    """
    _assert_no_secrets(body.decode("utf-8", "replace"), where=path.name)
    temporary = path.with_name("." + path.name + "." + uuid.uuid4().hex)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb", closefd=False) as stream:
            stream.write(body)
            stream.flush()
            os.fsync(fd)
        os.replace(temporary, path)
    except BaseException:
        # 只有替换之前的失败会到这里：文件一字节未动，调用方记 aborted/replaced=false。
        with contextlib.suppress(Exception):
            os.close(fd)
        with contextlib.suppress(Exception):
            os.unlink(temporary)
        raise
    # ---- 以下全部发生在 os.replace 之后：文件已是新内容，只能告警不能抛 ----
    warnings: list[str] = []
    try:
        os.close(fd)
    except Exception as exc:  # noqa: BLE001 - 替换已生效，收尾异常只告警
        warnings.append(f"close failed after replace: {type(exc).__name__}: {exc}")
    try:
        os.unlink(temporary)  # rename 之后这个名字通常已不存在
    except FileNotFoundError:
        pass
    except Exception as exc:  # noqa: BLE001
        warnings.append(
            f"temporary file cleanup failed after replace: {type(exc).__name__}: {exc}"
        )
    try:
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError as exc:
        warnings.append(f"directory fsync failed after replace: {type(exc).__name__}: {exc}")
    for item in warnings:
        _LOG.warning("%s: %s", path.name, item)
    return WriteOutcome(replaced=True, warnings=tuple(warnings))


def _ends_at_record_boundary(fd: int, name: str) -> bool:
    """文件尾是不是完整的记录边界（空文件或最后一个字节是换行）。

    红队第 6 轮 medium：``_write_all`` 只能尽力写完，进程被杀/磁盘满会留下半行
    JSON；下一次追加必须从有效记录边界开始，否则残行与新记录拼成一行，两条记录
    一起变成不可解析的垃圾。
    """
    try:
        size = os.fstat(fd).st_size
        if size == 0:
            return True
        return os.pread(fd, 1, size - 1) == b"\n"
    except OSError as exc:
        raise RosterError(f"{name} tail is not readable: {exc}") from exc


def _append_jsonl(path: Path, record: Mapping[str, Any]) -> None:
    line = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
    _assert_no_secrets(line, where=path.name)
    try:
        fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        raise RosterError(f"{path.name} is not appendable") from exc
    try:
        _secure_fd(fd, path.name)
        if not _ends_at_record_boundary(fd, path.name):
            # 残行先隔离：补一个换行让它独占一行（仍是坏行，但不会污染新记录）。
            _write_all(fd, b"\n", name=path.name)
            _LOG.warning(
                "%s: previous append left a partial line; isolating it before the next record",
                path.name,
            )
        _write_all(fd, line.encode("utf-8"), name=path.name)
        os.fsync(fd)
    except OSError as exc:
        raise RosterError(f"{path.name} append failed: {exc}") from exc
    finally:
        os.close(fd)


def _read_audit(path: Path) -> list[dict[str, Any]]:
    """读审计尾部（最多 AUDIT_TAIL_BYTES）；坏行跳过，只用于事务恢复。"""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise RosterError(f"{path.name} is not readable") from exc
    try:
        _secure_fd(fd, path.name)
        info = os.fstat(fd)
        size = min(info.st_size, AUDIT_TAIL_BYTES)
        os.lseek(fd, info.st_size - size, os.SEEK_SET)
        raw = os.read(fd, size)
    finally:
        os.close(fd)
    lines = raw.decode("utf-8", "replace").splitlines()
    if size < info.st_size and lines:
        lines = lines[1:]
    records: list[dict[str, Any]] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            records.append(item)
    return records


@contextlib.contextmanager
def _locked(root: Path | str) -> Iterator[None]:
    folder = _company_dir(root)
    try:
        fd = os.open(folder / LOCK_NAME, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        raise RosterError("roster lock is not openable") from exc
    try:
        _secure_fd(fd, LOCK_NAME)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


# --------------------------------------------------------------------------- #
# 时间与标量
# --------------------------------------------------------------------------- #
def _parse_ts(value: Any) -> dt.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed.astimezone(dt.UTC)


def _utc_like(value: dt.datetime) -> dt.datetime:
    """把任意 datetime 归一到 UTC（naive 按 UTC 解释）；统计窗口边界共用。"""
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.UTC)
    return value.astimezone(dt.UTC)


def _iso(moment: Any | None = None) -> str:
    if isinstance(moment, dt.datetime):
        value = moment
    elif isinstance(moment, str):
        value = _parse_ts(moment)
    else:
        value = None
    if value is None:
        value = dt.datetime.now(dt.UTC)
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.UTC)
    return value.astimezone(dt.UTC).isoformat(timespec="seconds")


def _clean_text(
    value: Any,
    field_name: str,
    *,
    required: bool = False,
    max_length: int | None = None,
    single_line: bool = False,
) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise RosterError(f"{field_name} must be a string")
    text = value.strip()
    if required and not text:
        raise RosterError(f"{field_name} is required")
    if max_length is not None and len(text) > max_length:
        raise RosterError(f"{field_name} must be at most {max_length} characters")
    if single_line and ("\n" in text or "\r" in text or _CONTROL_CHARS.search(text)):
        raise RosterError(f"{field_name} must be a single line without control characters")
    return text


def _validate_url(value: Any) -> str:
    """http(s) 地址校验：不许带凭据、不许带 fragment。

    红队第 4 轮 medium：旧实现只看前缀和白空格，``https://user:secret@host/v1``
    会被原样持久化进花名册——「只存 key 路径不存密钥」的承诺被一条 endpoint 绕过。
    这里用 URL 解析器判 userinfo，另外拒 query 里出现 token/key/secret 之类参数名。
    """
    text = _clean_text(value, "base_url", required=True)
    if not text.startswith(("https://", "http://")) or any(ch.isspace() for ch in text):
        raise RosterError("base_url must be an http(s) URL")
    if any(pattern.search(text) for pattern in _SECRET_PATTERNS):
        raise RosterError("base_url must not embed credentials")
    try:
        parts = urlsplit(text)
        host = parts.hostname
    except ValueError as exc:
        raise RosterError("base_url is not a parseable URL") from exc
    if parts.scheme not in ("http", "https") or not host:
        raise RosterError("base_url must be an http(s) URL with a host")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise RosterError("base_url must not embed credentials (user:password@ is refused)")
    if parts.fragment:
        raise RosterError("base_url must not carry a fragment")
    for name, _value in parse_qsl(parts.query, keep_blank_values=True):
        if re.search(r"(?i)(token|key|secret|passw|sig|auth)", name):
            raise RosterError("base_url must not carry credentials in the query string")
    return text.rstrip("/")


def _validate_key_file(value: Any, base_url: Any) -> str:
    """校验 key_file 的形态与「密钥文件 ↔ 主机」绑定；**不读文件内容**。"""
    return validate_key_binding(value, base_url)[0]


def _unbound_key_file_error(exc: RosterError) -> bool:
    """是不是「key_file 名字不在绑定表」这一类（迁移兼容唯一放宽的错）。"""
    return "not in the key-file/host binding table" in str(exc)


def _validate_key_file_shape(value: Any) -> str:
    """只验 key_file 的形态（绝对路径、单行、不是密钥本体），不验主机绑定。

    仅用于 ``lenient`` 加载旧花名册：表外名字的线路会被标成 disabled，永远不会
    被调用；但路径本身仍必须是合法形状，避免把任意字符串当路径留着。
    """
    text = _clean_text(
        str(value) if isinstance(value, os.PathLike) else value,
        "key_file",
        required=True,
    )
    if any(pattern.search(text) for pattern in _SECRET_PATTERNS):
        raise RosterError("key_file must be a path, never key material")
    if "\n" in text or "\r" in text:
        raise RosterError("key_file must be a single-line path")
    path = Path(text).expanduser()
    if not path.is_absolute():
        raise RosterError("key_file must be an absolute path")
    return str(path)


def key_file_host(key_file: Any) -> str:
    """查这个密钥文件唯一允许被发往的主机；表里没有就拒绝。"""
    name = Path(str(key_file or "")).name
    for pattern, host in KEY_FILE_HOSTS.items():
        if fnmatch.fnmatchcase(name, pattern):
            return host
    raise RosterError(
        f"key_file {name!r} is not in the key-file/host binding table; "
        "a new relay needs a reviewed code constant first"
    )


def _url_host(base_url: Any) -> str:
    try:
        return (urlsplit(str(base_url or "").strip()).hostname or "").lower()
    except ValueError:
        return ""


def validate_key_binding(key_file: Any, base_url: Any) -> tuple[str, str]:
    """校验「密钥文件 → 主机」的固定绑定，返回 ``(绝对路径, 允许主机)``。

    规则（红队 high #2）：

    * 文件必须直接位于 :data:`KEY_DIR` 下（不允许子目录，也不允许 ``../`` 绕路）；
    * 文件名必须命中 :data:`KEY_FILE_HOSTS`；表是代码常量，花名册扩展不了；
    * ``base_url`` 必须是 https，且主机等于该文件绑定的主机。

    这里只做静态校验，不打开文件；真正读取走 :func:`read_key_file`（会再验
    realpath、符号链接、属主与权限）。
    """
    text = _clean_text(
        str(key_file) if isinstance(key_file, os.PathLike) else key_file,
        "key_file",
        required=True,
    )
    if any(pattern.search(text) for pattern in _SECRET_PATTERNS):
        raise RosterError("key_file must be a path, never key material")
    if "\n" in text or "\r" in text:
        raise RosterError("key_file must be a single-line path")
    path = Path(text).expanduser()
    if not path.is_absolute():
        raise RosterError("key_file must be an absolute path")
    host = key_file_host(path)
    if path.parent not in KEY_DIRS:
        raise RosterError(
            f"key_file must live directly in " + " or ".join(str(d) for d in KEY_DIRS)
        )
    scheme = urlsplit(str(base_url or "").strip()).scheme.lower()
    if scheme != "https":
        raise RosterError("base_url must be https on a relay that carries a key")
    actual = _url_host(base_url)
    if not actual:
        raise RosterError("base_url must have a host")
    if actual != host:
        raise RosterError(
            f"key_file {path.name} is bound to {host}; refusing to pair it with {actual}"
        )
    return str(path), host


def key_file_problem(key_file: Any, base_url: Any) -> str:
    """不读内容的可用性检查：空串 = 可用，否则返回一个不含密钥的原因码。

    依次验绑定、非符号链接、realpath 仍在 :data:`KEY_DIR`、普通文件、
    属主（root 或本进程用户）、权限（组/其他无任何位）与可读。
    """
    try:
        raw, _host = validate_key_binding(key_file, base_url)
    except RosterError as exc:
        return _reason(exc)
    path = Path(raw)
    try:
        link = path.lstat()
    except OSError as exc:
        return "unreadable_" + type(exc).__name__
    if stat.S_ISLNK(link.st_mode):
        return "symlink"
    try:
        real = path.resolve(strict=True)
        bases = {d.resolve() for d in KEY_DIRS}
    except OSError as exc:
        return "unresolved_" + type(exc).__name__
    if real.parent not in bases:
        return "outside_key_dir"
    st = real.stat()
    if not stat.S_ISREG(st.st_mode):
        return "not_regular_file"
    if st.st_uid not in {os.geteuid(), 0}:
        return "bad_owner"
    if stat.S_IMODE(st.st_mode) & 0o077:
        return "permissions_too_broad"
    if not os.access(real, os.R_OK):
        return "not_readable"
    return ""


def read_key_file(key_file: Any, base_url: Any) -> str:
    """读取线路密钥，先把「绑定 + 文件安全」全部验一遍。

    红队 high #2：花名册里的 ``key_file`` 以前会被直接 ``read_text`` 后当作
    ``x-api-key`` 发往同一条目的 ``base_url``——能改花名册的一方就能把任意
    root 可读文件（别的线路密钥、备份口令、系统文件）外传。现在读取前强制
    走 :func:`key_file_problem`（绑定表、目录、符号链接、属主、权限），密钥
    必须是单行、无内嵌空白、长度有限；错误消息只带原因码，绝不含文件内容。
    """
    problem = key_file_problem(key_file, base_url)
    if problem:
        raise RosterError(f"key_file refused: {problem}")
    real = Path(str(key_file)).resolve()
    # 读取用 O_NOFOLLOW 打开，再对 fd 复核一次身份/权限：把「检查完到读之间被换成
    # 符号链接/换了文件」的窗口也关掉。
    try:
        fd = os.open(real, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise RosterError("key_file refused: unreadable_" + type(exc).__name__) from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise RosterError("key_file refused: not_regular_file")
        if info.st_uid not in {os.geteuid(), 0}:
            raise RosterError("key_file refused: bad_owner")
        if stat.S_IMODE(info.st_mode) & 0o077:
            raise RosterError("key_file refused: permissions_too_broad")
        with os.fdopen(fd, "r", encoding="utf-8", closefd=False) as handle:
            text = handle.read(4097)
    except UnicodeDecodeError:
        raise RosterError("key_file refused: not_utf8") from None
    except OSError as exc:
        raise RosterError("key_file refused: unreadable_" + type(exc).__name__) from None
    finally:
        os.close(fd)
    key = text.strip()
    if not key:
        raise RosterError("key_file refused: empty")
    if any(ch.isspace() for ch in key) or _CONTROL_CHARS.search(key):
        raise RosterError("key_file refused: not_a_single_token")
    if len(key) > 4096:
        raise RosterError("key_file refused: too_long")
    return key


def read_route_key(route: Mapping[str, Any]) -> str:
    """按花名册线路读密钥（``key_file`` + ``base_url`` 一起验）。"""
    if not isinstance(route, Mapping):
        raise RosterError("route must be an object")
    return read_key_file(route.get("key_file"), route.get("base_url"))


def _reason(exc: BaseException) -> str:
    """把 RosterError 折成机器可读原因码（不外带路径以外的自由文本）。"""
    text = str(exc).strip().split(";")[0]
    text = re.sub(r"[^A-Za-z0-9_ ./:-]", "", text)[:120]
    return text or type(exc).__name__


def _validate_api_mode(value: Any) -> str:
    text = _clean_text(value or "chat_completions", "api_mode", required=True)
    if text != text.lower() or not re.fullmatch(r"[a-z0-9_]{1,40}", text):
        raise RosterError("api_mode must be a lowercase token like chat_completions")
    return text


def _validate_headers(value: Any) -> dict[str, str]:
    """客户端标识头白名单（类型/长度/控制字符由 anthropic_relay 统一校验）。"""
    try:
        return anthropic_relay.validate_headers(value)
    except anthropic_relay.HeaderNotAllowed as exc:
        raise RosterError(str(exc)) from None


def _validate_injection_tokens(value: Any) -> int:
    if value in (None, ""):
        return 0
    if type(value) is not int or not 0 <= value <= 200_000:
        raise RosterError("injection_tokens must be an integer between 0 and 200000")
    return value


def _validate_fallback_relay(value: Any) -> str:
    text = _clean_text(value, "fallback_relay", max_length=40, single_line=True)
    if text and not _RELAY_PATTERN.fullmatch(text):
        raise RosterError("fallback_relay must be a relay name")
    return text


def _validate_capabilities(values: Any) -> tuple[str, ...]:
    if isinstance(values, str):
        values = (values,)
    if not isinstance(values, Sequence) or not values:
        raise RosterError("capabilities must be a non-empty sequence")
    cleaned: list[str] = []
    for value in values:
        text = _clean_text(value, "capability", required=True)
        if text not in CAPABILITIES:
            raise RosterError(f"unknown capability: {text}")
        if text not in cleaned:
            cleaned.append(text)
    return tuple(cleaned)


def _validate_price(value: Any) -> dict[str, float] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise RosterError("price must be an object or null")
    input_value = value.get("input_cny_per_mtok", value.get("input"))
    output_value = value.get("output_cny_per_mtok", value.get("output"))
    if input_value is None or output_value is None:
        raise RosterError("price needs both input and output CNY per million tokens")
    try:
        input_price = float(input_value)
        output_price = float(output_value)
    except (TypeError, ValueError) as exc:
        raise RosterError("price must be numeric") from exc
    if not math.isfinite(input_price) or not math.isfinite(output_price):
        raise RosterError("price must be finite")
    if input_price < 0 or output_price < 0:
        raise RosterError("price must not be negative")
    return {"input_cny_per_mtok": round(input_price, 6), "output_cny_per_mtok": round(output_price, 6)}


def _validate_context(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if type(value) is not int or value <= 0:
        raise RosterError("context_length must be a positive integer or null")
    return value


# --------------------------------------------------------------------------- #
# 数据模型
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Relay:
    name: str
    base_url: str
    key_file: str
    api_mode: str = "chat_completions"
    #: 客户端标识头（只允许 user-agent / x-app / anthropic-*；见 anthropic_relay）。
    headers: dict[str, str] = field(default_factory=dict)
    #: 该线路在请求里注入的固定 token 数（0.95 倍率线约 570）；红队不得走此类线路。
    injection_tokens: int = 0
    #: 本条线路失败时改走的备用线路名（例如 1 倍率 → 0.95 倍率）。
    fallback_relay: str = ""
    #: 加载时判定停用的原因（空 = 可用）。旧花名册里 key_file 不在绑定表时启用：
    #: 整份花名册不再 load 失败，这条线路被跳过并写审计（红队 rc2 medium）。
    disabled: str = ""

    def to_dict(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "base_url": self.base_url,
            "key_file": self.key_file,
            "api_mode": self.api_mode,
        }
        if self.headers:
            body["headers"] = dict(sorted(self.headers.items()))
        if self.injection_tokens:
            body["injection_tokens"] = self.injection_tokens
        if self.fallback_relay:
            body["fallback_relay"] = self.fallback_relay
        return body


@dataclass(frozen=True)
class ModelEntry:
    id: str
    relay: str
    base_url: str
    api_mode: str
    key_file: str
    model: str
    capabilities: tuple[str, ...]
    price: dict[str, float] | None = None
    context_length: int | None = None
    notes: str = ""
    source: str = ""
    added_at: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    injection_tokens: int = 0
    #: 加载时判定停用的原因（空 = 可用）；与 Relay.disabled 同口径。
    disabled: str = ""
    #: 登记但不启用（候选 13：例如号池 503 的模型）。与 ``disabled`` 不同，这个会落盘：
    #: ``False`` 时写 ``"enabled": false``，读回仍是停用，不会被默认值或重载悄悄打开。
    enabled: bool = True

    def to_dict(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "id": self.id,
            "relay": self.relay,
            "base_url": self.base_url,
            "api_mode": self.api_mode,
            "key_file": self.key_file,
            "model": self.model,
            "capabilities": list(self.capabilities),
            "price_cny_per_mtok": dict(self.price) if self.price else None,
            "context_length": self.context_length,
            "notes": self.notes,
            "source": self.source,
            "added_at": self.added_at,
        }
        if self.headers:
            body["headers"] = dict(sorted(self.headers.items()))
        if self.injection_tokens:
            body["injection_tokens"] = self.injection_tokens
        if not self.enabled:
            body["enabled"] = False
        return body

    @classmethod
    def from_dict(cls, model_id: str, raw: Any, *, lenient: bool = False) -> ModelEntry:
        if not isinstance(raw, Mapping):
            raise RosterError(f"model {model_id} must be an object")
        relay = _clean_text(raw.get("relay"), "relay", required=True)
        disabled = ""
        enabled_flag = raw.get("enabled", True)
        if not isinstance(enabled_flag, bool):
            raise RosterError(f"model {model_id} enabled must be a boolean")
        try:
            key_file = _validate_key_file(raw.get("key_file"), raw.get("base_url"))
        except RosterError as exc:
            # 旧花名册里允许任意绝对路径；只有「名字不在绑定表」这一类放宽，
            # 表内名字却配错主机（篡改特征）仍然整份拒绝。
            if not (lenient and _unbound_key_file_error(exc)):
                raise
            key_file = _validate_key_file_shape(raw.get("key_file"))
            disabled = "key_file_not_in_binding_table"
        return cls(
            id=model_id,
            relay=relay,
            base_url=_validate_url(raw.get("base_url")),
            api_mode=_validate_api_mode(raw.get("api_mode")),
            key_file=key_file,
            model=_clean_text(raw.get("model") or model_id, "model", required=True),
            capabilities=_validate_capabilities(raw.get("capabilities")),
            price=_validate_price(raw.get("price_cny_per_mtok")),
            context_length=_validate_context(raw.get("context_length")),
            notes=_clean_text(raw.get("notes"), "notes", max_length=MAX_NOTES_CHARS, single_line=True),
            source=_clean_text(raw.get("source"), "source", max_length=MAX_SOURCE_CHARS, single_line=True),
            added_at=_clean_text(raw.get("added_at"), "added_at", max_length=64, single_line=True),
            headers=_validate_headers(raw.get("headers")),
            injection_tokens=_validate_injection_tokens(raw.get("injection_tokens")),
            disabled=disabled or ("" if enabled_flag else REGISTERED_NOT_ENABLED),
            enabled=enabled_flag,
        )


@dataclass
class Roster:
    relays: dict[str, Relay] = field(default_factory=dict)
    models: dict[str, ModelEntry] = field(default_factory=dict)
    active_roles: dict[str, str] = field(default_factory=dict)
    swaps: list[dict[str, Any]] = field(default_factory=list)
    schema_version: int = SCHEMA_VERSION
    updated_at: str | None = None
    #: 加载时被停用的条目 ``{"relay:<name>"|"model:<id>"|"role:<role>": 原因}``。
    #: 不写回磁盘（``to_dict`` 不含）；``load`` / ``load_existing`` 会把它写进审计。
    disabled: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "updated_at": self.updated_at,
            "relays": {name: relay.to_dict() for name, relay in sorted(self.relays.items())},
            "models": {key: entry.to_dict() for key, entry in sorted(self.models.items())},
            "active_roles": dict(sorted(self.active_roles.items())),
            "swaps": copy.deepcopy(self.swaps),
        }

    @classmethod
    def from_dict(cls, raw: Any, *, lenient: bool = False) -> Roster:
        """解析花名册。``lenient=True`` 只放宽旧 key_file 的绑定表迁移。

        红队 rc2 medium：升级前允许任意绝对路径 key_file，现在整份加载失败会让
        生产机丢掉所有线路。``lenient`` 下「名字不在绑定表」的 relay/model 被标成
        停用并跳过（``disabled`` 记录原因，加载方写审计）；表内名字配错主机等
        篡改特征仍然抛错，整份拒绝。
        """
        if not isinstance(raw, Mapping):
            raise RosterError("roster root must be an object")
        version = raw.get("schema_version")
        if version != SCHEMA_VERSION:
            raise RosterError(f"unsupported roster schema_version: {version!r}")
        relays_raw = raw.get("relays")
        if not isinstance(relays_raw, Mapping):
            raise RosterError("roster relays must be an object")
        disabled: dict[str, str] = {}
        relays: dict[str, Relay] = {}
        for name, entry in relays_raw.items():
            if not isinstance(name, str) or not _RELAY_PATTERN.fullmatch(name):
                raise RosterError(f"invalid relay name: {name!r}")
            if not isinstance(entry, Mapping):
                raise RosterError(f"relay {name} must be an object")
            reason = ""
            try:
                key_file = _validate_key_file(entry.get("key_file"), entry.get("base_url"))
            except RosterError as exc:
                if not (lenient and _unbound_key_file_error(exc)):
                    raise
                key_file = _validate_key_file_shape(entry.get("key_file"))
                reason = "key_file_not_in_binding_table"
            relays[name] = Relay(
                name=name,
                base_url=_validate_url(entry.get("base_url")),
                key_file=key_file,
                api_mode=_validate_api_mode(entry.get("api_mode")),
                headers=_validate_headers(entry.get("headers")),
                injection_tokens=_validate_injection_tokens(entry.get("injection_tokens")),
                fallback_relay=_validate_fallback_relay(entry.get("fallback_relay")),
                disabled=reason,
            )
            if reason:
                disabled[f"relay:{name}"] = reason
        models_raw = raw.get("models") or {}
        if not isinstance(models_raw, Mapping):
            raise RosterError("roster models must be an object")
        models: dict[str, ModelEntry] = {}
        for model_id, entry in models_raw.items():
            if not isinstance(model_id, str) or not _MODEL_ID_PATTERN.fullmatch(model_id):
                raise RosterError(f"invalid model id: {model_id!r}")
            parsed = ModelEntry.from_dict(model_id, entry, lenient=lenient)
            if parsed.relay not in relays:
                raise RosterError(f"model {model_id} references unknown relay {parsed.relay}")
            relay_disabled = relays[parsed.relay].disabled
            if not parsed.disabled and relay_disabled:
                # 线路停用，名下条目跟着停用（否则 available/model_routes 还会选它）。
                parsed = replace(parsed, disabled=f"relay_disabled:{parsed.relay}")
            models[model_id] = parsed
            if parsed.disabled and parsed.enabled:
                disabled[f"model:{model_id}"] = parsed.disabled
        active_raw = raw.get("active_roles") or {}
        if not isinstance(active_raw, Mapping):
            raise RosterError("active_roles must be an object")
        active_roles: dict[str, str] = {}
        for role, model_id in active_raw.items():
            if role not in ROLES or not isinstance(model_id, str) or model_id not in models:
                raise RosterError(f"invalid active role assignment: {role!r}")
            if models[model_id].disabled:
                if not lenient:
                    raise RosterError(
                        f"active role {role} points at disabled model {model_id}"
                    )
                disabled[f"role:{role}"] = "model_disabled"
                continue
            active_roles[role] = model_id
        swaps_raw = raw.get("swaps") or []
        if not isinstance(swaps_raw, list):
            raise RosterError("swaps must be a list")
        swaps = []
        for record in swaps_raw:
            if not isinstance(record, Mapping):
                raise RosterError("swap records must be objects")
            if record.get("status") not in _SWAP_STATUSES:
                raise RosterError("swap record has an unknown status")
            swaps.append(copy.deepcopy(dict(record)))
        return cls(
            relays=relays,
            models=models,
            active_roles=active_roles,
            swaps=swaps,
            schema_version=SCHEMA_VERSION,
            updated_at=_clean_text(raw.get("updated_at"), "updated_at") or None,
            disabled=disabled,
        )


# --------------------------------------------------------------------------- #
# 预置：当前三站（只读生产配置核对过）
# --------------------------------------------------------------------------- #
PRICING_DEEPSEEK = "https://api-docs.deepseek.com/zh-cn/quick_start/pricing"
PRICING_DASHSCOPE = "https://help.aliyun.com/zh/model-studio/model-pricing"

_QWEN_UNVERIFIED = "价格/上下文长度未在官方页核实，先留空。"
_MEDIA_NOTE = "按张/秒/向量计价，不用 token 单价；具体价目见 deploy/model-prices.yaml 与官方页。"


def default_roster(now: Any | None = None) -> Roster:
    stamp = _iso(now)
    relays = {
        "deepseek": Relay(
            "deepseek", "https://api.deepseek.com", _site_path("/etc/jarvis/deepseek-official.key")
        ),
        "77api": Relay("77api", "https://77api.top/v1", _site_path("/etc/jarvis/api.key")),
        # 候选 13：77api 的 GPT / Gemini 分组各有自己的 key 文件（线路倍率见推荐表数据），
        # 线路名即 key 分组名；endpoint 与 77api 相同，引擎 provider 由 endpoint 推导为 jarvis-77api，
        # 实际密钥取条目自己的 key_file（step_engine_route 的 _route_entry）。
        "77api-gpt": Relay("77api-gpt", "https://77api.top/v1", _site_path("/etc/jarvis/77api-gpt.key")),
        "77api-gemini": Relay("77api-gemini", "https://77api.top/v1", _site_path("/etc/jarvis/77api-gemini.key")),
        "77api-claude": Relay(
            "77api-claude",
            "https://77api.top",
            _site_path("/etc/jarvis/77api-claude.key"),
            api_mode="anthropic_messages",
            headers=dict(anthropic_relay.CLAUDE_CODE_HEADERS),
            fallback_relay="77api-claude-095",
        ),
        "77api-claude-095": Relay(
            "77api-claude-095",
            "https://77api.top",
            _site_path("/etc/jarvis/77api-claude-095.key"),
            api_mode="anthropic_messages",
            headers=dict(anthropic_relay.CLAUDE_CODE_HEADERS),
            injection_tokens=570,
        ),
        "dashscope": Relay(
            "dashscope",
            "https://dashscope.aliyuncs.com/compatible-mode/v1",
            _site_path("/etc/jarvis/dashscope.key"),
        ),
    }

    def add(
        model_id: str,
        relay_name: str,
        capabilities: tuple[str, ...],
        *,
        price: dict[str, float] | None = None,
        context: int | None = None,
        notes: str = "",
        source: str = "",
        model: str | None = None,
        enabled: bool = True,
    ) -> None:
        base = relays[relay_name]
        models[model_id] = ModelEntry(
            id=model_id,
            relay=relay_name,
            base_url=base.base_url,
            api_mode=base.api_mode,
            key_file=base.key_file,
            model=model or model_id,
            capabilities=capabilities,
            price=price,
            context_length=context,
            notes=notes,
            source=source,
            added_at=stamp,
            headers=dict(base.headers),
            injection_tokens=base.injection_tokens,
            disabled="" if enabled else REGISTERED_NOT_ENABLED,
            enabled=enabled,
        )

    models: dict[str, ModelEntry] = {}
    add(
        "deepseek-flash",
        "deepseek",
        ("chat", "reasoning", "code"),
        price={"input_cny_per_mtok": 2.0, "output_cny_per_mtok": 8.0},
        context=65536,
        notes="当前主模型/秘书候选；价格为官方牌价基准（缓存未命中）。",
        source=PRICING_DEEPSEEK,
    )
    add(
        "deepseek-v4.1-flash",
        "77api",
        ("chat", "reasoning", "code"),
        context=65536,
        notes="中转站快模型；单价未经官方核实，留空由 cost_ledger 保守默认价计。",
        source="https://77api.top/",
    )
    add(
        "qwen-flash",
        "dashscope",
        ("chat", "code"),
        price={"input_cny_per_mtok": 0.15, "output_cny_per_mtok": 1.5},
        notes="便宜快模型；北京站 0<Token<=128K 档价。",
        source=PRICING_DASHSCOPE,
    )
    add("qwen3.8-max", "dashscope", ("chat", "reasoning"), notes="旗舰候选（红队/研究）。" + _QWEN_UNVERIFIED, source=PRICING_DASHSCOPE)
    add("qwen3.8-flash", "dashscope", ("chat", "reasoning", "vision"), notes="便宜视觉/压缩候选。" + _QWEN_UNVERIFIED, source=PRICING_DASHSCOPE)
    add("qwen3-vl-plus", "dashscope", ("chat", "vision"), notes="视觉理解主力。" + _QWEN_UNVERIFIED, source=PRICING_DASHSCOPE)
    add("glm-5.3", "dashscope", ("chat", "reasoning"), notes="MoA 参考模型之一。" + _QWEN_UNVERIFIED, source=PRICING_DASHSCOPE)
    add(
        "deepseek-v4-pro",
        "77api",
        ("chat", "reasoning", "code"),
        price={"input_cny_per_mtok": 9.0, "output_cny_per_mtok": 27.0},
        notes="同一模型只登记这一条启用线路。价格为官方牌价×线路倍率的基准价；工作日 9-12/14-18 实收 ×2。",
        source=PRICING_DEEPSEEK,
    )
    add(
        "gpt-6.1-sol",
        "77api-gpt",
        ("chat", "reasoning", "code"),
        notes="红队固定模型，同时可作执行；走 77api GPT 组。",
        source="packaging/redteam_pin.py",
    )
    add(
        "gemini-3.8-flash",
        "77api-gemini",
        ("chat", "reasoning", "code", "vision"),
        notes="中文写作/视觉候选；走 77api Gemini 组。",
        source="https://77api.top/",
    )
    add(
        "gemini-3.1-pro-preview",
        "77api-gemini",
        ("chat", "reasoning", "code", "vision"),
        notes="中文写作修订升档；走已授权的 77api Gemini 组，HTTP 200 实测。",
        source="https://77api.top/",
    )
    add(
        "gemini-4-argon",
        "77api-gemini",
        ("chat", "reasoning"),
        notes="登记但不启用：号池无可用账号，实测 503；恢复后把 enabled 改回 true。",
        source="https://77api.top/",
        enabled=False,
    )
    add(
        "claude-opus-5-5",
        "77api-claude",
        ("chat", "reasoning", "code"),
        context=200000,
        notes="CEO 主模型；77api Claude 分组只走 Anthropic Messages + Claude Code 头部。"
        "价格未核实，留空由 cost_ledger 保守计。",
        source="https://77api.top/",
    )
    add(
        "claude-sonnet-5-5",
        "77api-claude",
        ("chat", "reasoning", "code"),
        context=200000,
        notes="Claude 快档；同一中转/同一协议。",
        source="https://77api.top/",
    )
    add(
        "claude-haiku-5-5",
        "77api-claude",
        ("chat", "reasoning", "code"),
        context=200000,
        notes="Claude 低价档；同一中转/同一协议，仅 1 倍率线（不登记 0.95 备份）。",
        source="https://77api.top/",
    )
    add(
        "claude-opus-5-5-095",
        "77api-claude-095",
        ("chat", "reasoning", "code"),
        model="claude-opus-5-5",
        context=200000,
        notes="0.95 倍率备份线：请求约注入 570 token，仅作 1 倍率失败后的降级；红队禁用。",
        source="https://77api.top/",
    )
    add(
        "claude-sonnet-5-5-095",
        "77api-claude-095",
        ("chat", "reasoning", "code"),
        model="claude-sonnet-5-5",
        context=200000,
        notes="0.95 倍率备份线：请求约注入 570 token，仅作降级；红队禁用。",
        source="https://77api.top/",
    )
    # 百炼媒体/语音/向量：Sir 已充值并确认可调通，按主脑指示直接登记启用（不逐个实测，额度少）。
    # 能力里没有 chat/reasoning/code，所以不会进文本候选，不派给纯文本步骤。
    add("qwen-image-3.0", "dashscope", ("image",), notes="出图。" + _MEDIA_NOTE, source=PRICING_DASHSCOPE)
    add("z-image-turbo", "dashscope", ("image",), notes="低价出图。" + _MEDIA_NOTE, source=PRICING_DASHSCOPE)
    add("wan2.7-t2v", "dashscope", ("video",), notes="文生视频。" + _MEDIA_NOTE, source=PRICING_DASHSCOPE)
    add("wan2.2-i2v-flash", "dashscope", ("video",), notes="图生视频（便宜档）。" + _MEDIA_NOTE, source=PRICING_DASHSCOPE)
    add("cosyvoice-v3.5-flash", "dashscope", ("speech",), notes="语音合成。" + _MEDIA_NOTE, source=PRICING_DASHSCOPE)
    add("qwen3-tts-flash", "dashscope", ("speech",), notes="语音合成（备选）。" + _MEDIA_NOTE, source=PRICING_DASHSCOPE)
    add("paraformer-v2", "dashscope", ("speech",), notes="语音识别。" + _MEDIA_NOTE, source=PRICING_DASHSCOPE)
    add("text-embedding-v4", "dashscope", ("embedding",), notes="向量化。" + _QWEN_UNVERIFIED, source=PRICING_DASHSCOPE)
    add("qwen3.7-text-embedding", "dashscope", ("embedding",), notes="向量化（备选）。" + _QWEN_UNVERIFIED, source=PRICING_DASHSCOPE)
    add(
        "qwen3.7-text-embedding-flash", "dashscope", ("embedding",),
        notes="向量化（低价）。" + _QWEN_UNVERIFIED, source=PRICING_DASHSCOPE,
    )

    # Inventory seeds are not appointments. Only an explicit CEO decision assigns roles.
    return Roster(relays=relays, models=models, active_roles={}, updated_at=stamp)


# --------------------------------------------------------------------------- #
# 读写
# --------------------------------------------------------------------------- #
def _encode_roster(roster: Roster) -> bytes:
    return json.dumps(roster.to_dict(), ensure_ascii=False, sort_keys=True, indent=1).encode()


def _save_reporting(root: Path | str, roster: Roster) -> WriteOutcome:
    """落盘并带回「替换已生效 + 收尾告警」（提交路径写进 committed 审计）。"""
    path = roster_path(root)
    _company_dir(root)
    return _write_bytes(path, _encode_roster(roster))


def _create_initial_locked(root: Path | str, roster: Roster) -> bool:
    """锁内原子创建：目标不存在才发布，已存在返回 False（调用方必须重读）。

    红队第 5 轮 medium：旧 ``_save()`` 先 ``path.exists()`` 再 ``os.replace``，检查与
    替换之间并发完成的花名册会被默认值覆盖。这里把发布改成 ``os.link``：目标已存在
    就 ``EEXIST``，绝不覆盖；正文先写进 ``O_CREAT|O_EXCL`` 独占创建的临时文件并
    fsync，所以并发读者只会看到「没有文件」或「完整 JSON」，不会读到半截花名册。
    调用方必须持有 ``_locked()`` 的排他锁。
    """
    path = roster_path(root)
    _company_dir(root)
    body = _encode_roster(roster)
    _assert_no_secrets(body.decode("utf-8", "replace"), where=path.name)
    temporary = path.with_name("." + path.name + "." + uuid.uuid4().hex)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb", closefd=False) as stream:
            stream.write(body)
            stream.flush()
            os.fsync(fd)
    except BaseException:
        with contextlib.suppress(Exception):
            os.close(fd)
        with contextlib.suppress(Exception):
            os.unlink(temporary)
        raise
    try:
        os.link(temporary, path)
    except FileExistsError:
        return False
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(temporary)
    try:
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError as exc:
        # link 已经生效；目录 fsync 只影响掉电持久性，不能把初始化判成失败。
        _LOG.warning("%s: directory fsync failed after initial create: %s", path.name, exc)
    return True


def _save(root: Path | str, roster: Roster) -> Path:
    """**初始化专用**：锁内 O_EXCL 创建；文件已在就抛错，绝不覆盖。

    红队第 4 轮 high：公开的 ``save()`` 不进锁、不写 pending/committed 审计，任何
    调用方改完 ``Roster`` 就能静默替换配置。红队第 5 轮 medium：初始化本身也必须
    在同一把锁内用「仅当不存在才创建」的方式落盘。现在 ``_save()`` 只用于初始化，
    已存在一律拒绝；所有修改走 ``_locked()`` + ``_commit()``。
    """
    path = roster_path(root)
    with _locked(root):
        if not _create_initial_locked(root, roster):
            raise RosterError(
                "refusing to overwrite an existing roster: changes must go through the audited commit path"
            )
    return path


def _load_locked(root: Path | str) -> Roster:
    """调用方已持有花名册锁：存在就重读，不存在才原子建默认值（绝不覆盖）。"""
    path = roster_path(root)
    try:
        return _parsed_roster(root, _read_json(path))
    except FileNotFoundError:
        pass
    roster = default_roster()
    if _create_initial_locked(root, roster):
        _LOG.info("created default model roster at %s", path)
        return roster
    # 检查之后目标被别的进程建好了：重读，不替换。
    return _parsed_roster(root, _read_json(path))


#: 本进程**已写过审计**的停用摘要：每个花名册只保留最近 2 条。
#: 旧实现是个只增不删的集合（红队 rc3 low），花名册频繁变化就无限增长。
_DISABLED_AUDITED: dict[str, tuple[str, ...]] = {}
#: 只读入口（``audit=False``）**已打过日志**的停用摘要，同样是每册最近 2 条。
#: 红队 rc4 medium：只读入口和审计入口曾共用 ``_DISABLED_AUDITED``，先查一次花名册
#: （``model_route`` / ``key_line_digests`` / …）就把摘要标成「见过」，之后初始化或
#: 提交路径用 ``audit=True`` 加载同一份花名册直接 return，``roster.entry_disabled``
#: 审计永远不会写 —— 篡改迹象的审计记录会丢。两张表分开，谁也不能占谁的去重位。
_DISABLED_LOGGED: dict[str, tuple[str, ...]] = {}
_DISABLED_KEEP = 2


def _note_disabled(root: Path | str, roster: Roster, *, audit: bool = True) -> Roster:
    """把停用条目记进审计（同一花名册的同一摘要只记一次）；读失败不影响调用方。

    ``audit=False`` 时只打日志，**只占日志去重位**，不写审计文件、也不占审计去重位
    （红队 rc4 medium：否则随后 audit=True 的加载会以为已经审计过而跳过）。
    去重结构按花名册路径只保留最近 ``_DISABLED_KEEP`` 个摘要，不再只增不删
    （红队 rc3 low）。
    """
    if not roster.disabled:
        return roster
    try:
        digest = _roster_digest(roster)
    except Exception:  # noqa: BLE001 - 摘要算不出来也照样告警
        digest = ""
    path_key = str(roster_path(root))
    if not audit:
        seen = _DISABLED_LOGGED.get(path_key, ())
        if digest in seen:
            return roster
        _DISABLED_LOGGED[path_key] = (digest, *seen)[:_DISABLED_KEEP]
        _LOG.warning("roster entries disabled at load: %s", sorted(roster.disabled))
        return roster
    seen = _DISABLED_AUDITED.get(path_key, ())
    if digest in seen:
        return roster
    _DISABLED_AUDITED[path_key] = (digest, *seen)[:_DISABLED_KEEP]
    _LOG.warning("roster entries disabled at load: %s", sorted(roster.disabled))
    try:
        _audit(root, {
            "action": "roster.entry_disabled",
            "entries": dict(sorted(roster.disabled.items())),
            "reason": "legacy key_file not in binding table; entry skipped, not whole roster",
            "roster_sha256": digest or None,
        })
    except Exception as exc:  # noqa: BLE001 - 审计写不进去不能挡住读
        _LOG.warning("roster disabled-entry audit write failed: %s", type(exc).__name__)
    return roster


def _parsed_roster(root: Path | str, raw: Any, *, audit: bool = True) -> Roster:
    """``lenient`` 解析 + 停用条目审计（所有加载入口共用同一口径）。

    ``audit=False`` 给只读入口（:func:`load_existing` 及其上层 ``model_route`` /
    ``relay_injection_tokens`` / ``available_model_ids``）：这些调用方只查事实，
    不应该因为读一次花名册就给 company 审计追加记录（红队 rc3 low）。
    """
    return _note_disabled(root, Roster.from_dict(raw, lenient=True), audit=audit)


def load(root: Path | str) -> Roster:
    """读花名册；不存在则在锁内落默认三站并返回。

    首次初始化与所有读改写共用 ``company/.roster.lock``：并发初始化不会互相覆盖，
    后来者重读先到的文件（红队第 5 轮 medium）。文件损坏时抛 :class:`RosterError`
    而不是悄悄重置——花名册是配置事实，静默覆盖会丢掉 CEO 已经加过的中转站。

    旧花名册里 ``key_file`` 名字不在绑定表时**不再整份失败**：该线路/条目被标成
    disabled 并跳过，告警写审计（红队 rc2 medium）；表内名字配错主机等篡改仍拒绝。
    """
    path = roster_path(root)
    if path.exists():
        return _parsed_roster(root, _read_json(path))
    with _locked(root):
        return _load_locked(root)


def _audit(root: Path | str, record: dict[str, Any]) -> None:
    _company_dir(root)
    _append_jsonl(audit_path(root), record)


def _roster_digest(roster: Roster) -> str:
    return hashlib.sha256(_encode_roster(roster)).hexdigest()


def _current_roster_digest(root: Path | str) -> str | None:
    path = roster_path(root)
    try:
        raw = _read_json(path)
    except (FileNotFoundError, RosterError):
        return None
    try:
        # 与读路径同口径（lenient）：旧花名册能解析才有正确的 before 摘要。
        return _roster_digest(Roster.from_dict(raw, lenient=True))
    except (RosterError, TypeError, ValueError):
        return None


def _mislabelled_aborts(records: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """被错记成 aborted、但替换其实已经发生的旧账（旧版本的目录 fsync bug）。

    只有显式 ``replaced=false`` 才是可信的作废：新代码只在 ``os.replace`` 之前的
    失败里写 aborted 并带该字段。没有该字段（旧版本写的）或 ``replaced=true`` 的
    记录交给摘要判定——花名册摘要等于 ``after_sha256`` 就说明替换已生效。
    """
    committed = {
        str(item.get("txn_id") or "")
        for item in records
        if item.get("phase") == "committed"
    }
    suspects: list[dict[str, Any]] = []
    for item in records:
        if item.get("phase") != "aborted":
            continue
        txn_id = str(item.get("txn_id") or "")
        if not txn_id or txn_id in committed:
            continue
        if item.get("replaced") is False:
            continue
        suspects.append(dict(item))
    return suspects


def _recover_pending_locked(root: Path | str) -> list[dict[str, Any]]:
    """补齐 crashed 写入的终态审计：花名册摘要 == after 视为已提交，否则作废。

    另外修两类历史错账：替换后目录 fsync 失败被旧版本记成 aborted 的事务，以及
    写盘成功但 committed 审计没写进去的 pending 事务——都按当前花名册摘要判定。
    """
    path = audit_path(root)
    records = _read_audit(path)
    if not records:
        return []
    terminal = {
        str(item.get("txn_id") or "")
        for item in records
        if item.get("phase") in ("committed", "aborted")
    }
    pending = [
        item
        for item in records
        if item.get("phase") == "pending"
        and str(item.get("txn_id") or "")
        and str(item.get("txn_id")) not in terminal
    ]
    suspects = _mislabelled_aborts(records)
    if not pending and not suspects:
        return []
    current = _current_roster_digest(root)
    recovered: list[dict[str, Any]] = []
    for item in pending:
        after = str(item.get("after_sha256") or "")
        committed = bool(current) and current == after
        marker = {
            "ts": _iso(),
            "action": str(item.get("action") or "roster.update"),
            "phase": "committed" if committed else "aborted",
            "txn_id": str(item.get("txn_id") or ""),
            "before_sha256": str(item.get("before_sha256") or ""),
            "after_sha256": after,
            "replaced": committed,
            "recovered": True,
            "recovery_detail": "digest matches" if committed else "roster digest does not match after_sha256",
        }
        _audit(root, marker)
        recovered.append(marker)
        _LOG.warning(
            "recovered unfinished roster audit transaction %s as %s",
            marker["txn_id"],
            marker["phase"],
        )
    for item in suspects:
        after = str(item.get("after_sha256") or "")
        if not current or current != after:
            continue  # 摘要对不上：原来的 aborted 是对的
        marker = {
            "ts": _iso(),
            "action": str(item.get("action") or "roster.update"),
            "phase": "committed",
            "txn_id": str(item.get("txn_id") or ""),
            "before_sha256": str(item.get("before_sha256") or ""),
            "after_sha256": after,
            "replaced": True,
            "recovered": True,
            "recovery_detail": "digest matches; the abort had been recorded after the replace landed",
        }
        warning = str(item.get("fsync_warning") or "")
        if warning:
            marker["fsync_warning"] = warning
        _audit(root, marker)
        recovered.append(marker)
        _LOG.warning(
            "corrected roster audit transaction %s: aborted -> committed (replace had landed)",
            marker["txn_id"],
        )
    return recovered


def recover_pending_updates(root: Path | str) -> list[dict[str, Any]]:
    """公开入口：补记未完成事务（每次写操作也会在锁内先跑一次）。"""
    with _locked(root):
        return _recover_pending_locked(root)


def _commit(
    root: Path | str,
    roster: Roster,
    record: dict[str, Any],
    *,
    now: Any | None = None,
) -> None:
    """两阶段提交：先 pending 审计、再原子替换花名册、最后 committed。

    审计写不进去就抛错且花名册一字节不动；``os.replace`` 之前的失败补 aborted
    （带 ``replaced=false``），替换已生效只是目录 fsync 失败则记 committed +
    ``fsync_warning``；进程在中途死掉时，下一次写/恢复按摘要补记终态。
    """
    before = _current_roster_digest(root)
    after = _roster_digest(roster)
    txn_id = uuid.uuid4().hex
    base = {
        "ts": _iso(now),
        "action": str(record.get("action") or "roster.update"),
        "txn_id": txn_id,
        "before_sha256": before,
        "after_sha256": after,
    }
    _audit(root, {**record, **base, "phase": "pending"})
    try:
        outcome = _save_reporting(root, roster)
    except BaseException:
        with contextlib.suppress(Exception):
            _audit(root, {**base, "phase": "aborted", "replaced": False})
        raise
    committed = {**base, "phase": "committed", "replaced": True}
    if outcome.warnings:
        committed["fsync_warning"] = outcome.warning
    _audit(root, committed)


# --------------------------------------------------------------------------- #
# 增改中转站 / 模型
# --------------------------------------------------------------------------- #
def _model_entry(
    relay: Relay,
    model_id: Any,
    *,
    model: Any = None,
    capabilities: Any = ("chat",),
    price: Any = None,
    context_length: Any = None,
    notes: Any = "",
    source: Any = "",
    added_at: str | None = None,
    base_url: Any = None,
    api_mode: Any = None,
    key_file: Any = None,
    headers: Any = None,
    injection_tokens: Any = None,
) -> ModelEntry:
    if not isinstance(model_id, str) or not _MODEL_ID_PATTERN.fullmatch(model_id.strip()):
        raise RosterError("model_id must match [A-Za-z0-9][A-Za-z0-9._:+/-]*")
    model_id = model_id.strip()
    resolved_base = _validate_url(base_url) if base_url else relay.base_url
    resolved_key = _validate_key_file(
        key_file if key_file else relay.key_file, resolved_base
    )
    return ModelEntry(
        id=model_id,
        relay=relay.name,
        base_url=resolved_base,
        api_mode=_validate_api_mode(api_mode) if api_mode else relay.api_mode,
        key_file=resolved_key,
        model=_clean_text(model or model_id, "model", required=True, max_length=96, single_line=True),
        capabilities=_validate_capabilities(capabilities),
        price=_validate_price(price),
        context_length=_validate_context(context_length),
        notes=_clean_text(notes, "notes", max_length=MAX_NOTES_CHARS, single_line=True),
        source=_clean_text(source, "source", max_length=MAX_SOURCE_CHARS, single_line=True),
        added_at=added_at or _iso(),
        headers=_validate_headers(headers) if headers is not None else dict(relay.headers),
        injection_tokens=(
            _validate_injection_tokens(injection_tokens)
            if injection_tokens is not None
            else relay.injection_tokens
        ),
    )


def add_relay(
    root: Path | str,
    name: str,
    base_url: str,
    key_file: str,
    *,
    api_mode: str = "chat_completions",
    headers: Mapping[str, Any] | None = None,
    injection_tokens: int = 0,
    fallback_relay: str = "",
    models: Sequence[Mapping[str, Any]] = (),
    actor: str = "ceo",
    reason: str = "",
    now: Any | None = None,
) -> Roster:
    """添加/更新一个中转站，可同时登记它名下的模型。

    ``key_file`` 只接受路径；任何像密钥本体的字符串直接拒绝，花名册里永远
    不会出现 key。``headers`` 只允许客户端标识头白名单（见 anthropic_relay）。
    """
    if not isinstance(name, str) or not _RELAY_PATTERN.fullmatch(name):
        raise RosterError("relay name must be lowercase letters/digits/._- (max 41)")
    relay = Relay(
        name=name,
        base_url=_validate_url(base_url),
        key_file=_validate_key_file(key_file, base_url),
        api_mode=_validate_api_mode(api_mode),
        headers=_validate_headers(headers),
        injection_tokens=_validate_injection_tokens(injection_tokens),
        fallback_relay=_validate_fallback_relay(fallback_relay),
    )
    allowed = {
        "id",
        "model",
        "capabilities",
        "price",
        "context_length",
        "notes",
        "source",
        "base_url",
        "api_mode",
        "key_file",
        "injection_tokens",
    }
    entries = []
    for spec in models:
        if not isinstance(spec, Mapping):
            raise RosterError("each model spec must be an object")
        unknown = set(spec) - allowed
        if unknown:
            raise RosterError(f"unknown model spec keys: {sorted(unknown)}")
        if "id" not in spec:
            raise RosterError("each model spec needs an id")
        entries.append(
            _model_entry(
                relay, spec.get("id"), **{k: v for k, v in spec.items() if k != "id"}
            )
        )
    with _locked(root):
        _recover_pending_locked(root)
        roster = _load_locked(root)
        action = "relay.update" if name in roster.relays else "relay.add"
        roster.relays[name] = relay
        # 中转站是 base_url/key_file/api_mode 的权威来源：换站或轮换 key 后，
        # 名下已登记的模型跟着更新，避免花名册里留下指向旧 key 的僵尸条目。
        for key, existing in list(roster.models.items()):
            if existing.relay == name:
                roster.models[key] = replace(
                    existing,
                    base_url=relay.base_url,
                    api_mode=relay.api_mode,
                    key_file=relay.key_file,
                    headers=dict(relay.headers),
                    injection_tokens=relay.injection_tokens,
                )
        for entry in entries:
            roster.models[entry.id] = entry
        roster.updated_at = _iso(now)
        _commit(
            root,
            roster,
            {
                "action": action,
                "actor": _clean_text(actor, "actor", required=True, max_length=MAX_ACTOR_CHARS, single_line=True),
                "reason": _clean_text(reason, "reason", max_length=MAX_REASON_CHARS, single_line=True),
                "relay": name,
                "base_url": relay.base_url,
                "key_file": relay.key_file,
                "models": [entry.id for entry in entries],
            },
            now=now,
        )
    return roster


def drop_disabled(
    root: Path | str,
    *,
    actor: str = "migration",
    reason: str = "remove entries disabled by the key_file binding migration",
    now: Any | None = None,
) -> dict[str, list[str]]:
    """把加载时停用的 relay/model/role 从花名册里删掉（走审计提交）。

    迁移脚本用它收拾旧花名册：停用条目读得到但不可用，留着只会在每次加载时告警。
    返回 ``{"relays": [...], "models": [...], "roles": [...]}``；没有停用条目时
    返回空的那个结构，不写盘。
    """
    with _locked(root):
        _recover_pending_locked(root)
        roster = _load_locked(root)
        if not roster.disabled:
            return {"relays": [], "models": [], "roles": []}
        dropped: dict[str, list[str]] = {"relays": [], "models": [], "roles": []}
        for key in sorted(roster.disabled):
            kind, _, name = key.partition(":")
            bucket = {"relay": "relays", "model": "models", "role": "roles"}.get(kind)
            if bucket and name:
                dropped[bucket].append(name)
        roster.relays = {name: relay for name, relay in roster.relays.items() if not relay.disabled}
        roster.models = {key: entry for key, entry in roster.models.items() if not entry.disabled}
        roster.active_roles = {
            role: model_id for role, model_id in roster.active_roles.items()
            if model_id in roster.models
        }
        roster.disabled = {}
        roster.updated_at = _iso(now)
        _commit(
            root,
            roster,
            {
                "action": "roster.drop_disabled",
                "actor": _clean_text(actor, "actor", required=True, max_length=MAX_ACTOR_CHARS, single_line=True),
                "reason": _clean_text(reason, "reason", max_length=MAX_REASON_CHARS, single_line=True),
                "dropped": dropped,
            },
            now=now,
        )
    return dropped


def add_model(
    root: Path | str,
    model_id: str,
    relay: str,
    *,
    model: str | None = None,
    capabilities: Any = ("chat",),
    price: Any = None,
    context_length: Any = None,
    notes: str = "",
    source: str = "",
    actor: str = "ceo",
    reason: str = "",
    now: Any | None = None,
) -> Roster:
    """在已有中转站下添加/更新一个模型条目。"""
    with _locked(root):
        _recover_pending_locked(root)
        roster = _load_locked(root)
        if relay not in roster.relays:
            raise RosterError(f"unknown relay: {relay}")
        entry = _model_entry(
            roster.relays[relay],
            model_id,
            model=model,
            capabilities=capabilities,
            price=price,
            context_length=context_length,
            notes=notes,
            source=source,
            added_at=_iso(now),
        )
        action = "model.update" if entry.id in roster.models else "model.add"
        roster.models[entry.id] = entry
        if entry.id in set(roster.active_roles.values()):
            # 红队第 6 轮 high #2：改条目的 ``model`` 字段等于改「这个岗位实际请求哪个
            # 模型」，被岗位引用的条目必须重新过一次独立性检查（旧值可能已经是红队
            # 模型，或新值会撞上红队）。
            _refuse_independence(
                roster,
                _policy_for_swap(root),
                action=f"update model entry {entry.id} to {entry.model}",
            )
        roster.updated_at = _iso(now)
        _commit(
            root,
            roster,
            {
                "action": action,
                "actor": _clean_text(actor, "actor", required=True, max_length=MAX_ACTOR_CHARS, single_line=True),
                "reason": _clean_text(reason, "reason", max_length=MAX_REASON_CHARS, single_line=True),
                "model_id": entry.id,
                "relay": entry.relay,
                "key_file": entry.key_file,
                "capabilities": list(entry.capabilities),
            },
            now=now,
        )
    return roster


def _effective_injection(roster: Roster, entry: ModelEntry) -> int:
    """条目实际会注入的 token 数：**条目与中转取最大值**。

    红队 low：以前 ``_refuse_redteam_collision`` 只看中转、``available_model_ids``
    只看条目，在 0 注入中转下登记 injection>0 的条目（或反过来）就能绕过其中一处。
    """
    relay = roster.relays.get(entry.relay)
    relay_tokens = relay.injection_tokens if relay is not None else 0
    return max(int(entry.injection_tokens or 0), int(relay_tokens or 0))


def _entry_disabled(roster: Roster, entry: ModelEntry) -> str:
    """条目不可用的原因（条目自身停用优先，其次所属线路停用）；空串 = 可用。"""
    if entry.disabled:
        return entry.disabled
    relay = roster.relays.get(entry.relay)
    return relay.disabled if relay is not None else ""


def key_file_injection_tokens(root: Path | str, key_file: str) -> int:
    """这个 key 文件在花名册里登记的最大注入量（未登记/读不出 = 0）。

    CEO 侧用它判断环境端点的 ``JARVIS_COMPANY_KEY_FILE`` 是不是 0.95 注入线的
    密钥（红队 rc2 medium：两条 Claude 线同主机同协议，只能按 key 区分线路）。

    路径比较走 ``realpath``（红队 rc3 medium）：符号链接到 095 的 key 之前用
    ``normpath`` 比不出同一文件，等于给「软链改名」留了旁路。
    """
    roster = load_existing(root)
    if roster is None:
        return 0
    target = _real_key_path(key_file)
    if not target:
        return 0
    best = 0
    for relay in roster.relays.values():
        if relay.disabled:
            continue
        if _real_key_path(relay.key_file) == target:
            best = max(best, int(relay.injection_tokens or 0))
    return best


def _real_key_path(key_file: Any) -> str:
    """key 文件的真实路径（解析符号链接）；空路径返回空串。"""
    text = str(key_file or "").strip()
    if not text:
        return ""
    return os.path.realpath(os.path.expanduser(text))


def key_digest(text: Any) -> bytes:
    """key 内容的指纹（sha256）：只用来比较，不落盘、不进日志。"""
    return hashlib.sha256(str(text or "").strip().encode("utf-8")).digest()


def _safe_key_text(path: Path) -> str:
    """读一个 key 文件的内容用于算指纹；不安全/读不出返回空串。

    这里只做「内容指纹」用途，不参与鉴权：仍按 ``read_key_file`` 的口径拒掉
    非普通文件、属主异常、权限过宽的文件，避免顺着 095 的路径读到不该读的东西。
    """
    try:
        if path.is_symlink():
            path = path.resolve()
        if not path.is_file():
            return ""
        info = path.stat()
        if info.st_uid not in {os.geteuid(), 0}:
            return ""
        if stat.S_IMODE(info.st_mode) & 0o077:
            return ""
        return path.read_text(encoding="utf-8", errors="strict").strip()
    except (OSError, UnicodeDecodeError):
        return ""


def safe_key_text(path: Any) -> str:
    """公开只读入口：读 key 文件内容用于算指纹（不安全/读不出返回空串）。

    调用方（CEO 的线路判定）只需要「这把 key 是不是某条线的 key」，不参与鉴权；
    仍走 :func:`_safe_key_text` 的属主/权限/普通文件检查，避免顺着任何路径读到
    不该读的东西。内容不进日志、不落盘。
    """
    text = str(path or "").strip()
    if not text:
        return ""
    try:
        return _safe_key_text(Path(text))
    except (OSError, TypeError, ValueError):
        return ""


def key_line_digests(root: Path | str) -> tuple[frozenset[bytes], frozenset[bytes]] | None:
    """花名册登记的所有线路 key 指纹：``(注入线, 直连线)``；花名册不存在返回 ``None``。

    红队 rc3 medium：线路要按**实际用的那把 key 的内容**判。key 复制/改名成
    ``/etc/jarvis/claude.key`` 后名字里没有 095，只看文件名就会把 0.95 的 key
    标成直连；内容指纹改不了名。``None`` = 没有任何可核对的事实，调用方必须
    fail closed（不能当作「都是直连」）。

    红队 rc4 medium：**停用线路的 key 也计入注入集合**。线路被停用（``disabled``）
    只说明它现在不可用，不说明它曾经是 1.0 线；把它的 key 留在直连集合外、又不
    进注入集合，会让「0.95 线停用后 key 内容核不上」的情形落到直连兜底。
    """
    roster = load_existing(root)
    if roster is None:
        return None
    injected: set[bytes] = set()
    direct: set[bytes] = set()
    for relay in roster.relays.values():
        try:
            key = read_key_file(relay.key_file, relay.base_url)
        except Exception:  # noqa: BLE001 - 单条线路读不出不影响其它线路
            continue
        bucket = (
            injected
            if relay.disabled or int(relay.injection_tokens or 0) > 0
            else direct
        )
        bucket.add(key_digest(key))
    return frozenset(injected), frozenset(direct)


def named_injected_key_digests() -> frozenset[bytes]:
    """``KEY_DIRS`` 里名字带 095 的 key 文件内容指纹（未登记进花名册的也要认）。

    覆盖「花名册里没登记、但 095 的 key 文件还在」的情形：把它的内容复制一份
    改名成 ``claude.key``，按内容仍然认得出是注入线的 key。
    """
    digests: set[bytes] = set()
    for directory in KEY_DIRS:
        try:
            candidates = sorted(Path(directory).glob("*095*"))
        except OSError:
            continue
        for path in candidates:
            text = _safe_key_text(path)
            if text:
                digests.add(key_digest(text))
    return frozenset(digests)


def available_model_ids(root: Path | str, *, redteam_safe: bool = False) -> tuple[str, ...]:
    """key 文件真实可用的模型（CEO 判断 claude 之类「key 到没到」的依据）。

    ``redteam_safe=True`` 时排除带固定 token 注入的线路（0.95 倍率线）：红队评审
    读的是被审材料，注入内容会污染判断，这类线路只能用于执行/降级。注入量按
    条目与中转的最大值判定，两处登记只要有一处非零就排除。

    加载时被停用的条目（旧 key_file 不在绑定表）一律不算可用。
    """
    roster = load(root)
    return tuple(
        sorted(
            model_id
            for model_id, entry in roster.models.items()
            if not _entry_disabled(roster, entry)
            and not key_file_problem(entry.key_file, entry.base_url)
            and (not redteam_safe or _effective_injection(roster, entry) == 0)
        )
    )


def load_existing(root: Path | str) -> Roster | None:
    """只读花名册；文件不存在返回 ``None``（绝不为了「查一下」而创建默认值）。

    与 :func:`load` 同一口径：旧 key_file 表外名字的条目停用并写审计，不让整份
    花名册失败。
    """
    path = roster_path(root)
    if not path.is_file():
        return None
    # 只读入口：停用条目只打日志，不往 company 审计里写（红队 rc3 low）。
    return _parsed_roster(root, _read_json(path), audit=False)


def _entry_route(roster: Roster, entry: ModelEntry) -> dict[str, Any]:
    relay = roster.relays.get(entry.relay)
    headers = entry.headers or (relay.headers if relay is not None else {})
    return {
        "model_id": entry.id,
        "model": entry.model,
        "relay": entry.relay,
        "base_url": entry.base_url,
        "key_file": entry.key_file,
        "api_mode": entry.api_mode,
        "headers": dict(headers),
        "injection_tokens": _effective_injection(roster, entry),
    }


def relay_injection_tokens(root: Path | str, name: str) -> int | None:
    """按中转/供应商名查该线路会注入的 token 数；未登记返回 ``None``。

    调用方（CEO 计划校验）用它判断某个 ``provider`` 是不是 0.95 注入线，不需要
    在 ceo.py 里复制一份线路名单——花名册改了名字也仍然问得到同一个事实来源。
    """
    roster = load_existing(root)
    if roster is None:
        return None
    key = str(name or "").strip()
    candidates = [key]
    if key.startswith("jarvis-"):
        candidates.append(key[len("jarvis-") :])
    else:
        candidates.append("jarvis-" + key)
    for candidate in candidates:
        if candidate in roster.relays:
            relay = roster.relays[candidate]
            if relay.disabled:
                return None
            return int(relay.injection_tokens or 0)
    return None


def model_route(root: Path | str, model_id: str) -> dict[str, Any] | None:
    """单个花名册模型的实际线路（base_url/key_file/api_mode/headers）。"""
    roster = load_existing(root)
    if roster is None:
        return None
    entry = roster.models.get(model_id)
    if entry is None or _entry_disabled(roster, entry):
        return None
    return _entry_route(roster, entry)


def model_routes(root: Path | str, model_id: str) -> list[dict[str, Any]]:
    """按「1 倍率优先、失败转 0.95」返回同一模型的线路链。

    主线路之后，若它所属中转登记了 ``fallback_relay``，把备用中转下 **同一真实
    model 名** 的条目追加进来（条目 ID 可以不同，例如 ``claude-opus-5-5-095``）。
    返回顺序即尝试顺序；没有备用线路时只有一个元素。
    """
    roster = load_existing(root)
    if roster is None:
        return []
    entry = roster.models.get(model_id)
    if entry is None or _entry_disabled(roster, entry):
        return []
    routes = [_entry_route(roster, entry)]
    relay = roster.relays.get(entry.relay)
    fallback_name = relay.fallback_relay if relay is not None else ""
    if fallback_name:
        for candidate in roster.models.values():
            if candidate.relay != fallback_name:
                continue
            if candidate.model != entry.model:
                continue
            if _entry_disabled(roster, candidate):
                continue
            route = _entry_route(roster, candidate)
            if all(
                (route["base_url"], route["key_file"], route["api_mode"])
                != (seen["base_url"], seen["key_file"], seen["api_mode"])
                for seen in routes
            ):
                routes.append(route)
    return routes


# --------------------------------------------------------------------------- #
# 实际表现统计
# --------------------------------------------------------------------------- #
def _trace_files(root: Path | str) -> list[Path]:
    directory = Path(root) / TRACE_DIRNAME
    files: list[Path] = []
    try:
        files.extend(
            sorted(
                p
                for p in directory.glob("trace-*.jsonl")
                if p.is_file() and not p.is_symlink()
            )
        )
    except OSError:
        pass
    current = directory / "current.jsonl"
    if current.is_file() and not current.is_symlink():
        files.append(current)
    return files[:MAX_TRACE_FILES]


def _open_trace(path: Path) -> tuple[Any, int] | None:
    """安全打开 trace：不跟随软链、必须是当前用户所有的普通文件、有大小上限。"""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            os.close(fd)
            _LOG.warning("skipping untrusted trace file %s", path.name)
            return None
        if info.st_size > MAX_TRACE_FILE_BYTES:
            os.close(fd)
            _LOG.warning("skipping oversized trace file %s", path.name)
            return None
        return os.fdopen(fd, "r", encoding="utf-8", errors="replace"), int(info.st_size)
    except OSError:
        os.close(fd)
        return None


def _iter_trace_records(root: Path | str) -> Iterator[dict[str, Any]]:
    budget = MAX_TRACE_TOTAL_BYTES
    for path in _trace_files(root):
        opened = _open_trace(path)
        if opened is None:
            continue
        handle, size = opened
        if size > budget:
            handle.close()
            _LOG.warning("trace read budget exhausted at %s", path.name)
            return
        budget -= size
        with handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict):
                    yield record


def _new_bucket() -> dict[str, Any]:
    return {
        "calls": 0,
        "successes": 0,
        "unknown_state_calls": 0,
        "elapsed_total_ms": 0.0,
        "elapsed_samples": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cost_cny": 0.0,
        "price_unknown": False,
    }


def _finish_bucket(bucket: dict[str, Any]) -> dict[str, Any]:
    calls = bucket["calls"]
    samples = bucket["elapsed_samples"]
    return {
        "calls": calls,
        "successes": bucket["successes"],
        "success_rate": round(bucket["successes"] / calls, 4) if calls else None,
        "avg_elapsed_ms": round(bucket["elapsed_total_ms"] / samples, 1) if samples else None,
        "input_tokens": bucket["input_tokens"],
        "output_tokens": bucket["output_tokens"],
        "cost_cny": round(bucket["cost_cny"], 6),
        "price_unknown": bucket["price_unknown"],
        "unknown_state_calls": bucket["unknown_state_calls"],
    }


def stats(
    root: Path | str,
    days: int = 7,
    now: Any | None = None,
    *,
    since: Any | None = None,
    until: Any | None = None,
    models: Any | None = None,
) -> dict[str, Any]:
    """近 ``days`` 天按模型汇总：调用数、成功率、平均耗时、花费（人民币）。

    调用/成功率/耗时来自 turn-trace；花费复用 ``cost_ledger`` 的同一份账本
    与价格表（未知价按保守默认价计并标 ``price_unknown``）。

    可选的显式窗口（红队 r9 high #2）：``since``/``until`` 直接给边界，覆盖
    ``days`` 推算的 cutoff（``since`` 一般传某次灰度变更的 ``created_at``）。
    不传时行为与旧版完全一致：闭区间 ``[now-days, now]``。``models`` 只保留
    给定模型名（大小写/空白不敏感），用于把一个模型在别处产生的历史调用挡在
    统计之外。turn-trace 没有岗位字段，所以这里只能按模型过滤；岗位级归因由
    调用方（model_intel）用花名册绑定关系自己判定。
    """
    if type(days) is not int or days <= 0:
        raise RosterError("days must be a positive integer")
    import cost_ledger  # 延迟导入：只在真正统计时碰价格表/账本

    moment = _parse_ts(now) if isinstance(now, str) else now
    if not isinstance(moment, dt.datetime):
        moment = dt.datetime.now(dt.UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.UTC)
    moment = moment.astimezone(dt.UTC)
    lower = _parse_ts(since) if isinstance(since, str) else since
    if since is not None and not isinstance(lower, dt.datetime):
        raise RosterError("since must be a datetime or ISO timestamp")
    upper = _parse_ts(until) if isinstance(until, str) else until
    if until is not None and not isinstance(upper, dt.datetime):
        raise RosterError("until must be a datetime or ISO timestamp")
    cutoff = _utc_like(lower) if isinstance(lower, dt.datetime) else moment - dt.timedelta(days=days)
    end = _utc_like(upper) if isinstance(upper, dt.datetime) else moment
    if cutoff > end:
        raise RosterError("since must not be after until")
    wanted: set[str] | None = None
    if models is not None:
        if isinstance(models, str):
            models = [models]
        try:
            wanted = {str(item).strip().lower() for item in models if str(item).strip()}
        except TypeError as exc:
            raise RosterError("models must be a list of model names") from exc

    buckets: dict[str, dict[str, Any]] = {}
    for record in _iter_trace_records(root):
        if record.get("record_kind") == "judge_backfill":
            continue  # 迟到的评审回填不是一次模型调用
        model = record.get("model") or record.get("requested_model")
        if not isinstance(model, str) or not model.strip() or model == "unknown":
            continue
        if wanted is not None and model.strip().lower() not in wanted:
            continue
        ts = _parse_ts(record.get("ts"))
        if ts is None or ts < cutoff or ts > end:
            # 红队第 6 轮 medium：窗口是闭区间 [cutoff, end]，上界必须真的
            # 生效——指定历史 now 时，之后的调用不能混进「近 N 天」的统计。
            continue
        bucket = buckets.setdefault(model.strip(), _new_bucket())
        bucket["calls"] += 1
        state = record.get("result_state")
        if isinstance(state, str) and state.strip():
            if state in SUCCESS_STATES:
                bucket["successes"] += 1
        else:
            bucket["unknown_state_calls"] += 1
        elapsed = record.get("elapsed_ms")
        if isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool) and elapsed >= 0:
            bucket["elapsed_total_ms"] += float(elapsed)
            bucket["elapsed_samples"] += 1
        usage = record.get("usage")
        if isinstance(usage, Mapping):
            for keys, target in (
                (("prompt_tokens", "input_tokens"), "input_tokens"),
                (("completion_tokens", "output_tokens"), "output_tokens"),
            ):
                amount = 0
                for key in keys:
                    if key in usage:
                        try:
                            amount = int(usage.get(key) or 0)
                        except (TypeError, ValueError):
                            amount = 0
                        break
                bucket[target] += max(0, amount)

    book = cost_ledger.PriceBook.from_file(cost_ledger.default_price_path())
    # 成本与调用用同一个闭区间 [cutoff, end]：按每条记录的精确时间过滤，
    # 不再按北京「天」整日计入（否则 cutoff 当天 cutoff 之前的花费会混进来）。
    for split in cost_ledger.collect_splits(root, since=cutoff, until=end).values():
        if split.model in ("", "unknown"):
            continue
        if wanted is not None and split.model.strip().lower() not in wanted:
            continue
        cost, unknown, _source = cost_ledger.price_split(split, book)
        bucket = buckets.setdefault(split.model, _new_bucket())
        bucket["cost_cny"] += float(cost)
        bucket["price_unknown"] = bucket["price_unknown"] or bool(unknown)

    rows = {name: _finish_bucket(bucket) for name, bucket in sorted(buckets.items())}
    totals = {
        "calls": sum(item["calls"] for item in rows.values()),
        "successes": sum(item["successes"] for item in rows.values()),
        "cost_cny": round(sum(item["cost_cny"] for item in rows.values()), 6),
        "price_unknown_models": sorted(
            name for name, item in rows.items() if item["price_unknown"]
        ),
    }
    return {
        "root": str(root),
        "days": days,
        "since": cutoff.isoformat(timespec="seconds"),
        "until": end.isoformat(timespec="seconds"),
        "models_filter": sorted(wanted) if wanted is not None else None,
        "generated_at": _iso(moment),
        "models": rows,
        "totals": totals,
    }


# --------------------------------------------------------------------------- #
# 换模型：canary -> promote / rollback
# --------------------------------------------------------------------------- #
def _find_swap(roster: Roster, change_id: str) -> dict[str, Any]:
    if not isinstance(change_id, str) or not change_id.strip():
        raise RosterError("change_id is required")
    for record in roster.swaps:
        if record.get("change_id") == change_id:
            return record
    raise RosterError(f"unknown change_id: {change_id}")


def _append_history(record: dict[str, Any], status: str, actor: str, reason: str, at: str) -> None:
    record.setdefault("history", []).append(
        {"status": status, "actor": actor, "reason": reason, "at": at}
    )


#: 策略读不干净的几种状态：换模型门禁见到就拒绝（fail closed）。
_POLICY_READ_FAILURES = frozenset({"unreadable", "invalid_root", "schema_version"})


def _policy_for_swap(root: Path | str) -> company_policy.Policy:
    """换模型前读一次公司策略；读不出来按拒绝处理（fail closed）。

    ``company_policy.load`` 自己不会崩（坏文件回退默认并 WARNING），但对换模型来说
    「不知道当前红队是谁」就等于「可能把执行岗位切到红队模型」。所以只认两种状态：
    干净读成功，或者 ``missing``（还没写过策略 → 用文档化的默认值，默认值本身就把
    ``redteam_differs_from_executor`` 开着）。``unreadable`` / ``invalid_root`` /
    ``schema_version`` 一律抛 :class:`RosterError`；任何意外异常同样拒绝。
    """
    try:
        loaded = company_policy.load(root)
    except Exception as exc:  # noqa: BLE001 - fail closed：读不到策略就不换模型
        raise RosterError(f"company policy is unreadable; refusing the model swap: {exc}") from exc
    fatal = sorted(set(loaded.fallbacks) & _POLICY_READ_FAILURES)
    if fatal:
        raise RosterError(
            "company policy could not be read cleanly ("
            + ", ".join(fatal)
            + "); refusing the model swap (fail closed)"
        )
    return loaded


def _resolved_role_models(
    roster: Roster, active_roles: Mapping[str, str] | None = None
) -> dict[str, str]:
    """把 ``active_roles`` 的**条目 ID** 解析成真实请求的 ``model`` 字段。

    红队第 6 轮 high #2：独立性比较不能拿条目 ID 比——两个条目 ID 不同但 ``model``
    相同（同型号挂两个中转、或给条目起别名）时，按 ID 比会误判为「红队独立」。
    解析不到条目、或条目没有 model 名，一律按冲突处理（:class:`RosterError`）。
    """
    mapping = dict(roster.active_roles if active_roles is None else active_roles)
    resolved: dict[str, str] = {}
    for role, model_id in mapping.items():
        entry = roster.models.get(model_id)
        if entry is None:
            raise RosterError(
                f"roster role {role} points at unknown model entry {model_id!r}; "
                "refusing to judge red-team independence (fail closed)"
            )
        model = str(entry.model or "").strip()
        if not model:
            raise RosterError(
                f"roster model entry {model_id!r} has no model name; "
                "refusing to judge red-team independence (fail closed)"
            )
        resolved[str(role)] = model
    return resolved


def _refuse_independence(
    roster: Roster,
    loaded: company_policy.Policy,
    *,
    active_roles: Mapping[str, str] | None = None,
    proposed: Mapping[str, str] | None = None,
    action: str = "change the model assignment",
) -> None:
    """统一的红队独立性门禁：propose_swap / promote / rollback / add_model 共用。

    * ``active_roles``：**变更之后**的岗位分配（条目 ID）；默认取花名册当前值。
    * ``proposed``：本次变更要写进去的 ``{岗位: 条目 ID}``。
    * 两者都先解析成真实 ``model`` 字段再交给
      ``company_policy.independence_conflicts``，与策略声明、红队 fallback 做全组合比较。

    底线被 CEO 显式放松时不拦——见 ``company_policy`` 模块文档里「底线 CEO 可改，
    改动本身要先过红队」的说明，那条可见性由 policy 侧的 WARNING 与
    ``redteam_independent=False`` 承担。策略读不出来由 :func:`_policy_for_swap`
    fail closed，这里不再兜底。
    """
    import redteam_pin
    if proposed and "redteam" in proposed:
        actual = _resolved_role_models(roster, proposed).get("redteam", "")
        if actual != redteam_pin.MODEL:
            raise RosterError("red-team independence: reviewer is owner-pinned")
    guardrails = loaded.data.get("guardrails") or {}
    if not bool(guardrails.get("redteam_differs_from_executor", True)):
        return
    active_models = _resolved_role_models(roster, active_roles)
    proposed_models = {
        str(role): model
        for role, model in _resolved_role_models(roster, proposed).items()
    } if proposed else {}
    conflicts = company_policy.independence_conflicts(
        loaded.data, active_models=active_models, proposed=proposed_models
    )
    if not conflicts:
        return
    detail = "; ".join(
        f"{other} would share {', '.join(ids)}" for other, ids in sorted(conflicts.items())
    )
    raise RosterError(
        f"refusing to {action}: red-team independence guardrail is on ({detail})"
    )


def _refuse_redteam_collision(
    target: Roster, loaded: company_policy.Policy, *, role: str, model_id: str
) -> None:
    """执行岗位不得切到红队模型；红队岗位也不得切到执行岗位的模型。

    0.95 倍率线在请求里注入约 570 token，评审材料会被污染：红队岗位不得落在
    ``injection_tokens > 0`` 的中转上（执行/降级岗位可以）。
    """
    if role == "redteam":
        entry = target.models.get(model_id)
        tokens = _effective_injection(target, entry) if entry is not None else 0
        if tokens > 0:
            relay_name = entry.relay if entry is not None else "?"
            raise RosterError(
                f"refusing to put redteam on {model_id}: relay {relay_name} injects "
                f"{tokens} tokens into every request"
            )
    _refuse_independence(
        target, loaded, proposed={role: model_id}, action=f"put {role} on {model_id}"
    )


def propose_swap(
    root: Path | str,
    role: str,
    model_id: str,
    reason: str,
    *,
    traffic_pct: int = 10,
    actor: str = "ceo",
    now: Any | None = None,
) -> dict[str, Any]:
    """让某岗位先按 ``traffic_pct`` 比例试用新模型（canary），不立即全量。"""
    if role not in ROLES:
        raise RosterError(f"unknown role: {role}")
    if type(traffic_pct) is not int or not 1 <= traffic_pct <= 50:
        raise RosterError("traffic_pct must be an integer between 1 and 50")
    reason_text = _clean_text(reason, "reason", required=True, max_length=MAX_REASON_CHARS, single_line=True)
    actor_text = _clean_text(actor, "actor", required=True, max_length=MAX_ACTOR_CHARS, single_line=True)
    if not isinstance(model_id, str) or not model_id.strip():
        raise RosterError("model_id is required")
    at = _iso(now)
    with _locked(root):
        _recover_pending_locked(root)
        roster = _load_locked(root)
        if model_id not in roster.models:
            raise RosterError(f"unknown model: {model_id}")
        _refuse_redteam_collision(roster, _policy_for_swap(root), role=role, model_id=model_id)
        for record in roster.swaps:
            if record.get("role") == role and record.get("status") == "canary":
                record["status"] = "superseded"
                record["updated_at"] = at
                _append_history(record, "superseded", actor_text, "被新的 canary 替换", at)
        change_id = uuid.uuid4().hex
        record = {
            "change_id": change_id,
            "role": role,
            "from_model_id": roster.active_roles.get(role),
            "to_model_id": model_id,
            "reason": reason_text,
            "traffic_pct": traffic_pct,
            "status": "canary",
            "actor": actor_text,
            "created_at": at,
            "updated_at": at,
            "history": [{"status": "canary", "actor": actor_text, "reason": reason_text, "at": at}],
        }
        roster.swaps.append(record)
        roster.updated_at = at
        _commit(
            root,
            roster,
            {
                "action": "swap.propose",
                "actor": actor_text,
                "reason": reason_text,
                "change_id": change_id,
                "role": role,
                "from_model_id": record["from_model_id"],
                "to_model_id": model_id,
                "traffic_pct": traffic_pct,
            },
            now=now,
        )
    return copy.deepcopy(record)


def promote(
    root: Path | str,
    change_id: str,
    *,
    actor: str = "ceo",
    reason: str = "",
    now: Any | None = None,
) -> dict[str, Any]:
    """canary 通过后全量生效：该岗位的 active model 切到新模型。"""
    actor_text = _clean_text(actor, "actor", required=True, max_length=MAX_ACTOR_CHARS, single_line=True)
    reason_text = _clean_text(reason, "reason", max_length=MAX_REASON_CHARS, single_line=True)
    at = _iso(now)
    with _locked(root):
        _recover_pending_locked(root)
        roster = _load_locked(root)
        record = _find_swap(roster, change_id)
        if record.get("status") != "canary":
            raise RosterError(f"only a canary change can be promoted (status={record.get('status')})")
        # 转正前再查一次：propose 之后策略可能变了（例如红队换成了这个 canary 模型）。
        _refuse_redteam_collision(
            roster,
            _policy_for_swap(root),
            role=str(record["role"]),
            model_id=str(record["to_model_id"]),
        )
        record["status"] = "promoted"
        record["updated_at"] = at
        _append_history(record, "promoted", actor_text, reason_text, at)
        roster.active_roles[record["role"]] = record["to_model_id"]
        roster.updated_at = at
        _commit(
            root,
            roster,
            {
                "action": "swap.promote",
                "actor": actor_text,
                "reason": reason_text,
                "change_id": change_id,
                "role": record["role"],
                "model_id": record["to_model_id"],
            },
            now=now,
        )
    return copy.deepcopy(record)


def rollback(
    root: Path | str,
    change_id: str,
    *,
    actor: str = "ceo",
    reason: str = "",
    now: Any | None = None,
) -> dict[str, Any]:
    """回滚：canary 直接作废；已 promote 的恢复 propose 时的旧模型。"""
    actor_text = _clean_text(actor, "actor", required=True, max_length=MAX_ACTOR_CHARS, single_line=True)
    reason_text = _clean_text(reason, "reason", max_length=MAX_REASON_CHARS, single_line=True)
    at = _iso(now)
    with _locked(root):
        _recover_pending_locked(root)
        roster = _load_locked(root)
        record = _find_swap(roster, change_id)
        if record.get("status") not in ("canary", "promoted"):
            raise RosterError(f"cannot roll back a {record.get('status')} change")
        role = record["role"]
        # 红队第 6 轮 high #3：回滚同样改变真实岗位分配（可能删掉覆盖项、落回策略声明
        # 的模型），所以必须和 propose/promote 走同一个独立性检查。先算出「回滚之后」
        # 的分配，再读当前策略；校验通过才改记录状态并提交。
        restored = dict(roster.active_roles)
        if roster.active_roles.get(role) == record["to_model_id"]:
            previous = record.get("from_model_id")
            if previous:
                restored[role] = previous
            else:
                restored.pop(role, None)
        _refuse_independence(
            roster,
            _policy_for_swap(root),
            active_roles=restored,
            action=(
                f"roll back {role} to "
                f"{restored.get(role) or 'the policy-declared model'}"
            ),
        )
        record["status"] = "rolled_back"
        record["updated_at"] = at
        _append_history(record, "rolled_back", actor_text, reason_text, at)
        roster.active_roles = restored
        roster.updated_at = at
        _commit(
            root,
            roster,
            {
                "action": "swap.rollback",
                "actor": actor_text,
                "reason": reason_text,
                "change_id": change_id,
                "role": role,
                "restored_model_id": roster.active_roles.get(role),
            },
            now=now,
        )
    return copy.deepcopy(record)


def role_model(root: Path | str, role: str) -> str | None:
    if role not in ROLES:
        raise RosterError(f"unknown role: {role}")
    return load(root).active_roles.get(role)


def active_canary(root: Path | str, role: str) -> dict[str, Any] | None:
    if role not in ROLES:
        raise RosterError(f"unknown role: {role}")
    for record in load(root).swaps:
        if record.get("role") == role and record.get("status") == "canary":
            return copy.deepcopy(record)
    return None


def changes(root: Path | str, *, limit: int = 50) -> list[dict[str, Any]]:
    if type(limit) is not int or limit <= 0:
        raise RosterError("limit must be a positive integer")
    return copy.deepcopy(load(root).swaps[-limit:])


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _print(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="JARVIS 模型花名册（只存 key 路径）")
    parser.add_argument(
        "--root", dest="global_root", default=str(default_data_root()), help="loop-data 数据根"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="打印中转站、模型与当前岗位绑定")

    relay_parser = sub.add_parser("add-relay", help="添加/更新中转站")
    relay_parser.add_argument("--name", required=True)
    relay_parser.add_argument("--base-url", required=True)
    relay_parser.add_argument("--key-file", required=True)
    relay_parser.add_argument("--api-mode", default="chat_completions")
    relay_parser.add_argument("--actor", default="ceo")
    relay_parser.add_argument("--reason", default="")

    model_parser = sub.add_parser("add-model", help="在已有中转站下添加模型")
    model_parser.add_argument("--id", required=True)
    model_parser.add_argument("--relay", required=True)
    model_parser.add_argument("--model", default=None)
    model_parser.add_argument("--capabilities", default="chat", help="逗号分隔，如 chat,reasoning")
    model_parser.add_argument("--input-price", type=float, default=None, help="元/百万 token")
    model_parser.add_argument("--output-price", type=float, default=None, help="元/百万 token")
    model_parser.add_argument("--context-length", type=int, default=None)
    model_parser.add_argument("--notes", default="")
    model_parser.add_argument("--source", default="")
    model_parser.add_argument("--actor", default="ceo")
    model_parser.add_argument("--reason", default="")

    stats_parser = sub.add_parser("stats", help="近 N 天按模型汇总")
    stats_parser.add_argument("--days", type=int, default=7)

    swap_parser = sub.add_parser("propose-swap", help="进入 canary")
    swap_parser.add_argument("--role", required=True)
    swap_parser.add_argument("--model", required=True)
    swap_parser.add_argument("--reason", required=True)
    swap_parser.add_argument("--traffic-pct", type=int, default=10)
    swap_parser.add_argument("--actor", default="ceo")

    promote_parser = sub.add_parser("promote", help="canary 转正")
    promote_parser.add_argument("--change-id", required=True)
    promote_parser.add_argument("--reason", default="")
    promote_parser.add_argument("--actor", default="ceo")

    rollback_parser = sub.add_parser("rollback", help="回滚换模型")
    rollback_parser.add_argument("--change-id", required=True)
    rollback_parser.add_argument("--reason", default="")
    rollback_parser.add_argument("--actor", default="ceo")

    # --root 既接受写在子命令前，也接受写在子命令后（两种都常见）。
    for subparser in sub.choices.values():
        subparser.add_argument("--root", default=None, help="loop-data 数据根")

    args = parser.parse_args(argv)
    root = args.root or args.global_root
    try:
        if args.command == "list":
            roster = load(root)
            _print(
                {
                    "relays": {name: relay.to_dict() for name, relay in roster.relays.items()},
                    "models": {key: entry.to_dict() for key, entry in roster.models.items()},
                    "active_roles": roster.active_roles,
                    "available": list(available_model_ids(root)),
                }
            )
        elif args.command == "add-relay":
            roster = add_relay(
                root,
                args.name,
                args.base_url,
                args.key_file,
                api_mode=args.api_mode,
                actor=args.actor,
                reason=args.reason,
            )
            _print({"relay": roster.relays[args.name].to_dict()})
        elif args.command == "add-model":
            price = None
            if args.input_price is not None or args.output_price is not None:
                if args.input_price is None or args.output_price is None:
                    parser.error("--input-price and --output-price must be given together")
                price = {"input": args.input_price, "output": args.output_price}
            roster = add_model(
                root,
                args.id,
                args.relay,
                model=args.model,
                capabilities=[part.strip() for part in args.capabilities.split(",") if part.strip()],
                price=price,
                context_length=args.context_length,
                notes=args.notes,
                source=args.source,
                actor=args.actor,
                reason=args.reason,
            )
            _print({"model": roster.models[args.id].to_dict()})
        elif args.command == "stats":
            _print(stats(root, days=args.days))
        elif args.command == "propose-swap":
            _print(
                propose_swap(
                    root,
                    args.role,
                    args.model,
                    args.reason,
                    traffic_pct=args.traffic_pct,
                    actor=args.actor,
                )
            )
        elif args.command == "promote":
            _print(promote(root, args.change_id, actor=args.actor, reason=args.reason))
        elif args.command == "rollback":
            _print(rollback(root, args.change_id, actor=args.actor, reason=args.reason))
        else:  # pragma: no cover - argparse enforces the choices
            parser.error("unknown command")
    except RosterError as exc:
        parser.exit(2, f"model_roster: {exc}\n")
    return 0


def self_evaluate() -> dict[str, Any]:
    """静态自述：做了什么、缺什么；不读运行数据，不算验收。"""
    return {
        "module": "model_roster",
        "domain": "model roster (relay/key path/capabilities/price) + per-model 7-day performance stats + canary model swaps",
        "current_version": (
            "Persists relays and models under <data-root>/company/roster.json with key_file paths "
            "only (secret-shaped strings and URLs with embedded userinfo refused before write), "
            "aggregates turn-trace calls/success/elapsed plus cost_ledger CNY cost per model over a "
            "window, and runs propose_swap -> canary -> promote/rollback with an append-only "
            "roster-audit.jsonl using pending/committed transactions (fsync_warning recorded when "
            "the replace landed but a post-replace cleanup step failed; aborted records carry "
            "replaced=false and recovery corrects mislabelled aborts by digest). There is no public "
            "write path outside the audited commit: the old save() is now the private, "
            "initialization-only _save() and refuses to overwrite an existing roster; first "
            "initialization also runs under the same roster lock, publishes a fully written "
            "O_CREAT|O_EXCL temp file with os.link, and re-reads (never replaces) a roster that "
            "appeared concurrently. Swaps read "
            "company_policy first and refuse to put an executor role on the red-team model (or the "
            "red-team role on an executor model) while redteam_differs_from_executor is on, failing "
            "closed when the policy cannot be read. Independence is judged on the resolved model "
            "NAME of each entry (never the entry id) against both fact sources -- the policy "
            "declarations/fallback and the roster's active_roles -- and the same gate runs on "
            "propose_swap, promote, rollback and on add_model updates to entries a role references; "
            "an entry that cannot be resolved is treated as a conflict."
        ),
        "known_limitations": [
            "尚未接入秘书/CEO 的真实路由：当前换模型只改花名册里的 active_roles，"
            "不改变任何运行中的 chat_launcher/lane 配置；接线在后续任务。",
            "canary 只是记录的比例与状态；没有按比例真实分流流量的执行器。",
            "stats 只读本机 loop-data 的 turn-trace 与 cost_ledger 账本，不拉中转站账单；"
            "价格未核实的模型按 cost_ledger 保守默认价计并标 price_unknown。",
            "默认三站的模型清单按 2026-10 生产配置抄录，新增模型仍需 CEO/CLI 显式登记。",
            "多进程并发只靠公司目录下的 flock 串行化读改写；跨主机不共享状态。",
            "换模型的红队独立性门禁在 propose/promote/rollback 写入前以及「改被岗位引用的模型"
            "条目」时生效，比较口径是条目解析后的真实 model 名，并以 company_policy 的当前"
            "策略 + 花名册 active_roles 两个来源为准；底线被 CEO 显式放松（Sir 10-29 定：底线可改，"
            "改动须过红队）时不拦，可见性由 policy 侧 WARNING 与 role_plan 的 redteam_independent=False 承担。"
            "这条放松口子按《红队已接受残余风险》#2（2026-10-30 裁决）接受。",
            "密钥不落盘是启发式（固定厂商格式 + 敏感键值 + URL userinfo）+ 自由文本字段"
            "限长限单行，不是完整保证；短于阈值或自定义格式的凭据仍可能写进 notes/source/reason。"
            "真正的边界是 0600/0700 文件权限与不把 key 传给本模块。",
            "company_policy.load 读坏文件时会回退默认值而不是抛错；换模型门禁因此额外拒绝"
            "unreadable/invalid_root/schema_version 三种状态（fail closed），其它字段级回退仍按默认值"
            "继续——即「策略文件缺失」被当作「用文档化默认值」，不是失败。",
        ],
        "improvement_directions": [
            "接线到真实路由后，用 canary 比例做真实分流并按 stats 成功率/花费自动提议 promote/rollback。",
            "接入中转站账单或官方价格 API，定期校对 roster 单价与 deploy/model-prices.yaml。",
            "为视频/图片/向量模型补按张、按秒、按 token 的独立计价口径，而不是复用 token 默认价。",
        ],
        "last_evaluated_at": dt.datetime.now(dt.UTC).isoformat(),
    }


if __name__ == "__main__":  # pragma: no cover - CLI entry
    raise SystemExit(main())
