"""WorkBuddy（腾讯 CodeBuddy）账号池执行器：把 Sir 的四个号当成一个可派活的工人。

为什么是 CLI 而不是 HTTP：WorkBuddy 的模型请求只能走官方独立 CLI
(``codebuddy -p --model ... --output-format json``)，账号只体现为
``CODEBUDDY_AUTH_TOKEN="Bearer <access_token>"`` 这一个环境变量。因此本模块
每个进程都新起一个 CLI 子进程，注入一个号的令牌，跑完即销毁。

五条硬规矩（踩过的坑）：
1. 成败只看 ``rc == 0`` 且产物非空 —— 坏令牌的 401 只写 stderr、stdout 为空、rc 仍是 0。
2. 额度耗尽是业务码（14018 最常见），不是 HTTP 状态；三种已知形状都要能认出来。
   429 与 14003 是限流，不是耗尽，只短暂避让。
3. 令牌绝不进日志、状态文件或返回值：任何对外返回/落盘的文本都过 ``redact``，
   且用的是**池里所有号**的 access/refresh 字面值（含被截断后的长前缀片段），
   再套 ``Bearer <token>``、长随机串与长小写 hex 的通用规则。
4. 提示词走 stdin 而不是 argv —— 同机任何进程都能读进程列表里的 argv。没有 argv 口子：
   ``JARVIS_WB_PROMPT_VIA`` 已删除，``run(prompt_via="argv")`` 会被拒绝并告警。
5. 一个号同一时刻只跑一个 CLI：每号一把 flock（非阻塞），占用就换号；全都
   被占用才排队等待（有上限），超时返回 ``busy``。占用不是耗尽，绝不写冷却。
6. CLI 一律关进 bwrap（``wb_sandbox``）：空根 + 白名单，看不到 ``/etc/jarvis``、
   ``/var/lib/jarvis``、``/opt/jarvis``、``/root``、``/home``；``allow_write=False``
   时任务目录是只读挂载。沙箱不可用就 fail closed，绝不退回宿主机直跑。
7. 工作目录必须落在配置的任务根之下（默认 ``/var/lib/jarvis/loop-data/tasks``），
   无符号链接、属主是运行用户；否则 ``error_class="workdir_refused"``，一次 CLI
   都不跑 —— 否则「传个 /etc/jarvis 当 workdir」就能让空根牢笼把账号库挂进来。
8. 代理环境变量默认全部剔除；只认显式 ``JARVIS_WB_PROXY``，且带凭据的 URL 一律拒绝。

状态文件只记「第几个号、什么时候能再用、上次是怎么失败的」，键是账号 id 的
sha256 摘要（不是 id 本身、不是昵称、不是令牌）。冷却在**持锁时**写，写完才放锁。
"""


from __future__ import annotations

try:
    from site_paths import site_path as _site_path
except ImportError:
    from packaging.site_paths import site_path as _site_path

import fcntl
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import signal
import subprocess
import tempfile
import time
import urllib.parse
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Iterator
from contextlib import contextmanager

import wb_sandbox

LOGGER = logging.getLogger("jarvis.wb_pool")
LOGGER.addHandler(logging.NullHandler())

DEFAULT_ACCOUNTS = Path(os.environ.get("JARVIS_WB_ACCOUNTS", _site_path("/etc/jarvis/wb-accounts.json")))
DEFAULT_STATE = Path(
    os.environ.get("JARVIS_WB_POOL_STATE", _site_path("/var/lib/jarvis/loop-data/company/wb-pool-state.json"))
)
DEFAULT_BIN = os.environ.get("JARVIS_WB_BIN", _site_path("/opt/jarvis-cbc/bin/codebuddy"))
DEFAULT_NODE_BIN_DIR = os.environ.get("JARVIS_WB_NODE_BIN_DIR", _site_path("/opt/jarvis-cbc/node/bin"))
DEFAULT_MODEL = "deepseek-v4.1-flash"
DEFAULT_TIMEOUT = 900
VALID_EFFORTS = ("low", "medium", "high", "max")

#: **实测**的服务端别名解析：请求名 → 它可能被解析成的具体模型。
#:
#: 只登记量过的，猜的宁可不写：写错一条等于给独立性判定一个假的「证不冲突」。
#: ``fast-model`` 是实测（``--model fast-model`` 回报 ``glm-5.3-flash``）。
ALIAS_MODELS: dict[str, tuple[str, ...]] = {
    "fast-model": ("glm-5.3-flash",),
}
#: 已知是别名、但没有实测映射的名字：按「未知」处理，不能拿别名当模型名判家族。
ALIAS_UNRESOLVED = frozenset({"default-model"})


def probable_models(model: object) -> tuple[str, ...]:
    """一个**请求**模型名可能对应哪些具体模型（只用于执行前的风险评估）。

    * 能解析（实测别名的映射、或本来就是具体型号名）→ 返回非空元组；
    * 已知别名但没实测映射 → 空元组（= 未知，调用方必须按「证明不了」处理）。

    ``fast-model`` 这类名字本身没有模型家族含义：拿它直接跟红队模型比家族，
    永远比不出冲突 —— 这正是「计划请求名与红队同族却跑完了才发现」的入口。
    """
    text = str(model or "").strip()
    if text.lower().startswith("wb:"):
        text = text[3:].strip()
    key = text.lower()
    if not key:
        return ()
    if key in ALIAS_MODELS:
        return ALIAS_MODELS[key]
    if key in ALIAS_UNRESOLVED:
        return ()
    return (text,)

# 额度耗尽（业务码）→ 换号 + 冷却 6 小时。
QUOTA_CODES = frozenset({14018, 14001, 14019, 14012, 14013, 14014})
# 限流（业务码）+ HTTP 429 → 不算耗尽，只短暂避让。
RATE_LIMIT_CODES = frozenset({14003})
QUOTA_COOLDOWN_SECONDS = 6 * 3600
RATE_LIMIT_COOLDOWN_SECONDS = 30
AUTH_COOLDOWN_SECONDS = 30 * 60
DEFAULT_ACCOUNT_GAP_SECONDS = float(os.environ.get("JARVIS_WB_ACCOUNT_GAP", "2.0"))
MAX_OUTPUT_CHARS = 200_000
# 全部号都被别的进程占着时的排队上限；0 = 立刻返回 busy。
DEFAULT_BUSY_WAIT_SECONDS = float(os.environ.get("JARVIS_WB_BUSY_WAIT", "60"))
BUSY_POLL_SECONDS = float(os.environ.get("JARVIS_WB_BUSY_POLL", "0.5"))
# 提示词只从 stdin 进 CLI：argv 同机任何进程都能从进程列表里读到任务正文。
# 旧版本留了 JARVIS_WB_PROMPT_VIA=argv 的排障口子，红队 r5 指出它就是个可配置的
# 泄露旁路 —— 已删除，run() 收到任何非 stdin 的值都拒绝并告警。
PROMPT_VIA = "stdin"
# JSON 输出是唯一能拿到「服务端确认的实际模型」的格式。
OUTPUT_FORMAT = "json"
REDACTED = "[REDACTED]"

# 归一化时要抓的业务码字段名（三种已知形状 + 常见变体）。
_CODE_KEYS = ("code", "errorcode", "error_code", "bizcode", "biz_code", "errCode".lower())
# 只换号的错误；其余（超时/CLI 崩）换号也无意义，直接失败更快。
_SWITCH_CLASSES = frozenset({"quota_exhausted", "rate_limited", "auth", "empty_output"})


class AccountPoolError(RuntimeError):
    """账号库/状态不可用；调用方应显式失败，不要假装跑了任务。"""


def _now() -> float:
    return time.time()


def _iso(ts: float | None) -> str | None:
    if not ts:
        return None
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds")


def _log_path() -> Path | None:
    raw = os.environ.get("JARVIS_WB_LOG")
    return Path(raw) if raw else None


def _emit(level: int, message: str, *args: Any, secrets: list[str] | None = None) -> None:
    """日志同时进 logging 与可选文件；调用方只传索引/类名，不传令牌。

    即便调用方守规矩，落地前仍统一再过一遍 ``redact``：日志是「对外落盘」的一种。
    """
    text = (message % args) if args else message
    text = redact(text, secrets or [])
    LOGGER.log(level, "%s", text)
    path = _log_path()
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        line = "%s %s\n" % (datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), text)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        LOGGER.debug("wb_pool log write failed", exc_info=True)


def load_accounts(path: Path | str | None = None) -> list[dict[str, Any]]:
    source = Path(path or DEFAULT_ACCOUNTS)
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AccountPoolError("账号库不可读：%s" % type(exc).__name__) from exc
    if not isinstance(data, list) or not data:
        raise AccountPoolError("账号库为空或不是数组")
    accounts = []
    for item in data:
        if not isinstance(item, dict) or not item.get("access_token"):
            raise AccountPoolError("账号项缺 access_token")
        accounts.append(item)
    return accounts


def account_key(account: dict[str, Any], index: int) -> str:
    """稳定、不可逆的账号键：写状态文件用，永远不含 id/昵称/令牌原文。"""
    material = str(account.get("id") or account.get("uid") or "index:%d" % index)
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def _walk_codes(value: Any, found: set[int], depth: int = 0) -> None:
    if depth > 8:
        return
    if isinstance(value, dict):
        for key, item in value.items():
            name = str(key).strip().lower()
            if name in _CODE_KEYS:
                try:
                    found.add(int(str(item).strip()))
                except (TypeError, ValueError):
                    pass
            _walk_codes(item, found, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _walk_codes(item, found, depth + 1)


def _json_blobs(text: str) -> Iterator[Any]:
    """从混合文本里挑出能解析的 JSON 片段（整段、或逐行）。"""
    stripped = text.strip()
    if not stripped:
        return
    for candidate in (stripped, *stripped.splitlines()):
        candidate = candidate.strip().strip(",")
        if not candidate or candidate[0] not in "{[":
            continue
        try:
            yield json.loads(candidate)
        except ValueError:
            continue


def business_codes(text: str) -> set[int]:
    """递归归一化业务码：{"code":14018} / {"error":{"code":"14018"}} / {"error":{"data":{"code":14018}}}。"""
    found: set[int] = set()
    if not text:
        return found
    for blob in _json_blobs(text):
        _walk_codes(blob, found)
    # JSON 被日志前缀/后缀切断时兜底：只认「键名 : 数字」这种形状。
    for match in re.finditer(
        r'["\']?(?:code|errorCode|error_code|bizCode|biz_code)["\']?\s*[:=]\s*["\']?(\d{3,6})',
        text,
        re.IGNORECASE,
    ):
        found.add(int(match.group(1)))
    return found


def _rate_limited(text: str) -> bool:
    if not text:
        return False
    if re.search(r"(?:\bHTTP\b[^\n]{0,20})?\b429\b", text):
        return True
    return "频率限制" in text or "rate limit" in text.lower()


def _auth_failed(text: str) -> bool:
    if not text:
        return False
    lowered = text.lower()
    if re.search(r"\b(401|403)\b", text):
        return True
    return any(hint in lowered for hint in ("unauthorized", "invalid token", "token expired"))


def _quota_words(text: str) -> bool:
    return any(word in text for word in ("额度已用尽", "加量包", "积分不足", "积分已用尽", "余额不足"))


_MODEL_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:+/-]{0,79}")
# ``--help`` 里 CLI 自报的支持列表：``Currently supported: (a, b, c)``。
_SUPPORTED_RE = re.compile(r"Currently supported(?:\s+models[^:]*)?:\s*\(([^)]*)\)")
_SUPPORTED_CACHE: dict[str, tuple[float, frozenset[str], float]] = {}
#: 失败（空列表）只缓存一小会儿：避免每次没有 providerData 的成功调用都重拉一个
#: CLI 进程，又不至于让一次瞬时失败永久关掉 requested_trusted（ri3 low）。
_SUPPORTED_FAILURE_TTL = 30.0


def _model_token(value: object) -> str:
    """把外部回报的模型名收敛成可当证据的短 token；不合格回空串。"""
    if not isinstance(value, str):
        return ""
    text = value.strip()
    return text if _MODEL_ID_RE.fullmatch(text) else ""


def parse_cli_output(stdout: str) -> dict[str, Any] | None:
    """解析 ``--output-format json`` 的 stdout。

    2.161.4 的形状是一个消息数组：assistant 消息的 ``providerData.model`` 是**服务端
    解析后**的模型（实测请求别名 ``fast-model`` 时它回报 ``glm-5.3-flash``，而
    ``requestModelId`` 仍回显 ``fast-model``），``type=result`` 消息的 ``result``
    才是最终正文。不是合法 JSON 就回 ``None`` —— 调用方按「拿不到产物」处理，绝不
    把整段 JSON 当答案。

    返回 ``{text, model, models, is_error, subtype}``；模型字段缺失时 ``model`` 为空。
    """
    try:
        data = json.loads(stdout)
    except (TypeError, ValueError):
        return None
    messages = data if isinstance(data, list) else [data]
    text = ""
    is_error = False
    subtype = ""
    models: list[str] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        kind = str(message.get("type") or "")
        if kind == "result":
            subtype = str(message.get("subtype") or "")
            is_error = bool(message.get("is_error")) or (subtype not in ("", "success"))
            if isinstance(message.get("result"), str):
                text = message["result"]
        if kind == "message" and str(message.get("role") or "") == "assistant":
            provider = message.get("providerData")
            if isinstance(provider, dict):
                model = _model_token(provider.get("model"))
                if model and model not in models:
                    models.append(model)
    if not text:
        # 兜底：最后一条 assistant 的文本块（有的版本不写 result 字段）。
        for message in reversed(messages):
            if not isinstance(message, dict) or str(message.get("type") or "") != "message":
                continue
            if str(message.get("role") or "") != "assistant":
                continue
            blocks = message.get("content")
            if isinstance(blocks, list):
                chunks = [
                    block.get("text")
                    for block in blocks
                    if isinstance(block, dict)
                    and block.get("type") in {"text", "output_text"}
                    and isinstance(block.get("text"), str)
                ]
                if chunks:
                    text = "".join(chunks)
                    break
    return {
        "text": text,
        "model": models[-1] if models else "",
        "models": models,
        "is_error": is_error,
        "subtype": subtype,
    }


def _remember_supported(path: str, mtime: float, models: frozenset[str]) -> frozenset[str]:
    """记下 ``--help`` 结果；空结果只缓存短期，成功结果跟 mtime 走。"""
    expires = float("inf") if models else _now() + _SUPPORTED_FAILURE_TTL
    _SUPPORTED_CACHE[path] = (mtime, models, expires)
    return models


def supported_models(
    bin_path: str | None = None,
    node_bin_dir: str | None = None,
    *,
    sandbox: bool = False,
    workdir: str | os.PathLike[str] | None = None,
    task_root: str | os.PathLike[str] | None = None,
) -> frozenset[str]:
    """CLI 自报的支持模型列表（``--help`` 的 ``Currently supported: (...)``）。

    只用于「请求即实际」路径的准入：CLI 列不出来（或格式变了）就回空集合，调用方
    必须按未知处理 —— 不猜、不硬编码。按可执行文件 mtime 缓存，升级后自动失效。

    ``sandbox=True`` 时 ``--help`` 也在 ``wb_sandbox`` 的空根牢笼里执行：模块其余
    部分都要求 CLI 只在牢笼里跑，单把 ``--help`` 放出来等于给同一条可执行文件留了
    一条读宿主文件的入口（ri3 low）。失败结果短期缓存（30s），不反复拉起进程。
    """
    path = bin_path or DEFAULT_BIN
    node_dir = DEFAULT_NODE_BIN_DIR if node_bin_dir is None else node_bin_dir
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return frozenset()
    cache_key = ("sandbox:" if sandbox else "host:") + path
    cached = _SUPPORTED_CACHE.get(cache_key)
    if cached and cached[0] == mtime:
        models, expires = cached[1], cached[2]
        if models or _now() < expires:
            return models
    argv = [path, "--help"]
    if sandbox:
        if workdir is None:
            return _remember_supported(cache_key, mtime, frozenset())
        try:
            ok, _reason = wb_sandbox.probe()
            if not ok:
                return _remember_supported(cache_key, mtime, frozenset())
            argv = wb_sandbox.wrap(
                argv,
                workdir=workdir,
                read_only=wb_sandbox.install_roots(path, node_dir),
                task_root=task_root,
            )
        except (OSError, ValueError):
            # 牢笼不可用 / 目录越界：拿不到可信列表，按未知处理。
            return _remember_supported(cache_key, mtime, frozenset())
    env = {
        "PATH": os.pathsep.join(
            [str(Path(path).parent)]
            + ([node_dir] if node_dir else [])
            + [os.environ.get("PATH", "/usr/bin:/bin")]
        ),
        "HOME": tempfile.gettempdir(),
        "NO_COLOR": "1",
        "CI": "1",
    }
    try:
        completed = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=20,
            env=env,
            cwd=tempfile.gettempdir(),
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return _remember_supported(cache_key, mtime, frozenset())
    match = _SUPPORTED_RE.search(completed.stdout or "")
    models = (
        frozenset(
            item.strip()
            for item in match.group(1).split(",")
            if item.strip() and _model_token(item)
        )
        if match
        else frozenset()
    )
    return _remember_supported(cache_key, mtime, models)


def classify(
    rc: int | None,
    stdout: str,
    stderr: str,
    *,
    timed_out: bool = False,
    parsed: dict[str, Any] | None = None,
) -> str:
    """把一次 CLI 运行归到唯一的错误类：ok / empty_output / quota_exhausted /
    rate_limited / auth / timeout / bin_missing / child_error。

    顺序很讲究：先看业务码与错误文案，再看 rc —— 因为坏令牌的 rc 也是 0；
    而成功时 stdout 里的数字（比如答案恰好是 429）绝不能被当成限流。
    ``parsed`` 是 ``--output-format json`` 的解析结果：CLI 用 ``is_error`` 表示
    失败时 rc 仍可能是 0，必须按失败收尾。
    """
    if timed_out:
        return "timeout"
    if rc == 127 or ("No such file or directory" in stderr and "node" in stderr):
        return "bin_missing"
    # rc != 0 时两边都可能是错误体；rc == 0 时只信 stderr（stdout 是产物）。
    code_text = "\n".join(part for part in (stderr, stdout) if part) if rc != 0 else (stderr or "")
    if parsed is not None and parsed.get("is_error"):
        code_text = "\n".join(
            part for part in (code_text, str(parsed.get("text") or "")) if part
        )
    codes = business_codes(code_text)
    if codes & QUOTA_CODES:
        return "quota_exhausted"
    if codes & RATE_LIMIT_CODES:
        return "rate_limited"
    if _quota_words(code_text):
        return "quota_exhausted"
    if _auth_failed(code_text):
        return "auth"
    if rc == 0 and parsed is not None:
        if parsed.get("is_error"):
            return "rate_limited" if _rate_limited(code_text) else "child_error"
        return "ok" if str(parsed.get("text") or "").strip() else "empty_output"
    if rc == 0 and stdout.strip():
        return "ok"
    if rc == 0:
        return "empty_output"
    if _rate_limited(stderr) or _rate_limited(stdout):
        return "rate_limited"
    return "child_error"


def account_secrets(accounts: list[dict[str, Any]]) -> list[str]:
    """池里所有号的 access/refresh 字面值 —— 脱敏要用全池，不能只用当前号。

    短于 4 个字符的值不当令牌（真实令牌远长于此，太短的替换会误伤正常文本）。
    """
    found: list[str] = []
    for account in accounts:
        if not isinstance(account, dict):
            continue
        for key in ("access_token", "refresh_token"):
            value = str(account.get(key) or "")
            if len(value) >= 4 and value not in found:
                found.append(value)
    return found


# 通用形态一：``Bearer xxx``（大小写不敏感），连前缀一起换掉。
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=\-]{8,}")
# 通用形态二：40 字符以上的不透明串，但只有「大小写+数字混排」才算令牌 ——
# 普通长单词放过，免得把模型答案本身改坏。小写 hex 单独用下面的长串规则处理。
_OPAQUE_RE = re.compile(r"[A-Za-z0-9+/=_\-]{40,}")
# 通用形态三：48 字符以上的纯小写 hex。40 字符的 sha1/md5 仍放过（git 版本号、
# 内容摘要要能原样出现在答案里），但更长的 hex 串几乎只可能是令牌。
_HEX_LOWER_RE = re.compile(r"(?<![0-9a-f])[0-9a-f]{48,}(?![0-9a-f])")
# 池中令牌被截断、只回显一截时，任意 ≥12 字符的片段同样是令牌。
FRAGMENT_MIN_CHARS = 12


def _opaque_or_keep(match: re.Match[str]) -> str:
    value = match.group(0)
    has_upper = any(char.isupper() for char in value)
    has_lower = any(char.islower() for char in value)
    has_digit = any(char.isdigit() for char in value)
    return REDACTED if (has_upper and has_lower and has_digit) else value


def _redact_fragments(text: str, secret: str) -> str:
    """抹掉令牌的任意长片段（≥12 字符），不只前缀。

    报错正文被截断、或服务端只回显令牌中段（``…abcdef…``）时，完整字面值对不上，
    通用规则也未必命中 —— 这时只剩一截令牌在正文里。

    两步：先用令牌的 12 字符窗口集合做一次廉价探测（``str.find`` 是 C 实现，正文
    没有碎片时几毫秒就返回，这是常态）；真有碎片才逐位置扫描，把「每个 12 窗口都在
    令牌里」的连续区段整段换成 ``[REDACTED]``（宁可多抹，也不留半截）。
    """
    if len(secret) < FRAGMENT_MIN_CHARS or len(text) < FRAGMENT_MIN_CHARS:
        return text
    windows = {secret[i:i + FRAGMENT_MIN_CHARS] for i in range(len(secret) - FRAGMENT_MIN_CHARS + 1)}
    if not any(window in text for window in windows):
        return text
    spans: list[tuple[int, int]] = []
    index = 0
    limit = len(text) - FRAGMENT_MIN_CHARS
    while index <= limit:
        if text[index:index + FRAGMENT_MIN_CHARS] not in windows:
            index += 1
            continue
        end = index + FRAGMENT_MIN_CHARS
        while end < len(text) and text[end - FRAGMENT_MIN_CHARS + 1:end + 1] in windows:
            end += 1
        spans.append((index, end))
        index = end
    for start, end in reversed(spans):
        text = text[:start] + REDACTED + text[end:]
    return text


def redact(text: str, secrets: list[str], *, generic: bool = True) -> str:
    """把令牌从任何要落地/返回的文本里抹掉。

    三步，缺一不可：
    1. 池中每个号 access/refresh 的字面值（含 ``Bearer `` 前缀形态与 URL 编码形态）；
    2. 每个令牌 ≥12 字符的前缀片段（正文被截断后只剩半截令牌的情况）；
    3. ``Bearer <...>``、长随机串与长小写 hex 的通用规则（池外的令牌也能兜住）。
    """
    if not text:
        return text
    for secret in secrets:
        if not secret:
            continue
        variants = [secret, "Bearer " + secret]
        encoded = urllib.parse.quote(secret, safe="")
        if encoded != secret:
            variants.append(encoded)
        for variant in variants:
            text = text.replace(variant, REDACTED)
        text = _redact_fragments(text, secret)
    if generic:
        text = _BEARER_RE.sub("Bearer " + REDACTED, text)
        text = _OPAQUE_RE.sub(_opaque_or_keep, text)
        text = _HEX_LOWER_RE.sub(REDACTED, text)
    return text


def scrub(value: Any, secrets: list[str]) -> Any:
    """递归脱敏一个可 JSON 化结构（返回值的最后一道闸）。"""
    if isinstance(value, str):
        return redact(value, secrets)
    if isinstance(value, dict):
        return {key: scrub(item, secrets) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub(item, secrets) for item in value]
    return value


def _workdir_refused(reason: str, detail: str, *, started: float, model: str) -> dict[str, Any]:
    """工作目录越界：一次 CLI 都不跑，返回稳定短码（路径只进日志）。"""
    _emit(logging.ERROR, "wb_pool 拒绝工作目录（%s）：%s", reason, detail)
    return {
        "ok": False,
        "account_index": None,
        "model": model,
        "rc": None,
        "output": "",
        "error_class": "workdir_refused",
        "refusal": reason,
        "elapsed": round(time.monotonic() - started, 2),
        "attempts": [],
    }


@contextmanager
def _state_lock(path: Path) -> Iterator[None]:
    lock_path = Path(str(path) + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(lock_path, "a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def account_lock_path(state_path: Path | str | None, key: str) -> Path:
    """每号一把锁，放在状态文件旁边：同号并发派活靠它互斥。"""
    target = Path(state_path or DEFAULT_STATE)
    return Path(str(target) + ".acct-" + key + ".lock")


def acquire_account_lock(path: Path) -> Any:
    """非阻塞拿号锁：拿到返回文件句柄，被别的进程/线程占着返回 None。"""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        handle = open(path, "a+", encoding="utf-8")
    except OSError:
        return None
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return handle


def release_account_lock(handle: Any) -> None:
    if handle is None:
        return
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        handle.close()


def read_state(path: Path | str | None = None) -> dict[str, Any]:
    target = Path(path or DEFAULT_STATE)
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": 1, "cursor": 0, "accounts": {}}
    if not isinstance(data, dict):
        return {"version": 1, "cursor": 0, "accounts": {}}
    data.setdefault("version", 1)
    data.setdefault("cursor", 0)
    if not isinstance(data.get("accounts"), dict):
        data["accounts"] = {}
    return data


def fsync_dir(path: Path | str, *, strict: bool = False) -> None:
    """把目录项刷到盘上：``os.replace`` 只保证原子，不保证新目录项已落盘。

    ``strict=True`` 时失败向上抛（账号库这种丢了就不可恢复的文件用它）。
    """
    try:
        handle = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        if strict:
            raise
        return
    try:
        os.fsync(handle)
    except OSError:
        if strict:
            raise
    finally:
        os.close(handle)


def _write_state(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    data["updated_at"] = _iso(_now())
    payload = json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True)
    handle, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        fsync_dir(path.parent)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def update_state(path: Path | str | None, mutate: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    """在文件锁里读-改-写状态；并发调用安全。"""
    target = Path(path or DEFAULT_STATE)
    with _state_lock(target):
        data = read_state(target)
        mutate(data)
        _write_state(target, data)
        return data


def _cooldown_for(error_class: str) -> float:
    if error_class == "quota_exhausted":
        return QUOTA_COOLDOWN_SECONDS
    if error_class == "rate_limited":
        return RATE_LIMIT_COOLDOWN_SECONDS
    if error_class == "auth":
        return AUTH_COOLDOWN_SECONDS
    if error_class == "empty_output":
        return AUTH_COOLDOWN_SECONDS
    return 0.0


def _record_attempt(
    state_path: Path,
    index: int,
    key: str,
    error_class: str,
    rc: int | None,
    elapsed: float,
    count: int,
) -> None:
    now = _now()

    def mutate(data: dict[str, Any]) -> None:
        entry = data["accounts"].setdefault(key, {})
        entry["index"] = index
        entry["last_try_at"] = _iso(now)
        entry["last_error_class"] = error_class
        entry["last_rc"] = rc
        entry["last_elapsed"] = round(elapsed, 2)
        cooldown = _cooldown_for(error_class)
        if cooldown:
            entry["cooldown_until"] = _iso(now + cooldown)
            entry["cooldown_reason"] = error_class
        else:
            entry.pop("cooldown_until", None)
            entry.pop("cooldown_reason", None)
        if error_class == "ok":
            entry["last_ok_at"] = _iso(now)
            data["cursor"] = (index + 1) % max(1, count)

    try:
        update_state(state_path, mutate)
    except OSError:
        _emit(logging.WARNING, "wb_pool 状态写入失败（不影响本次结果）")


def cooling_indices(state_path: Path | str | None, accounts: list[dict[str, Any]], now: float | None = None) -> tuple[set[int], int]:
    """返回（本次仍在冷却的账号序号, 轮换起点）。"""
    state = read_state(state_path)
    now = _now() if now is None else now
    cooling: set[int] = set()
    for index, account in enumerate(accounts):
        entry = state["accounts"].get(account_key(account, index)) or {}
        until = entry.get("cooldown_until")
        if not until:
            continue
        try:
            deadline = datetime.fromisoformat(until).timestamp()
        except (TypeError, ValueError):
            continue
        if deadline > now:
            cooling.add(index)
    cursor = int(state.get("cursor") or 0)
    return cooling, cursor


def attempt_order(
    accounts: list[dict[str, Any]],
    state_path: Path | str | None,
    now: float | None = None,
) -> list[int]:
    """从上次成功号的下一号开始环绕，跳过冷却中的号。

    全部在冷却 → 返回空列表（调用方快速失败，别拿四个号各撞一次墙）。
    """
    cooling, cursor = cooling_indices(state_path, accounts, now)
    count = len(accounts)
    order = [(cursor + step) % count for step in range(count)]
    return [index for index in order if index not in cooling]


# 传给第三方 CLI 的环境变量白名单：只给运行必需的，绝不把 JARVIS 的其它密钥
# （77api/dashscope 等）顺带暴露给腾讯的二进制。CODEBUDDY_API_KEY 也不在名单里。
#
# 代理变量**不**在白名单里（红队 r5 medium）：HTTP_PROXY 之类常见形态带用户名密码，
# 原样透传等于把别的基础设施凭据交给第三方二进制。真要代理就显式设
# ``JARVIS_WB_PROXY=（不含凭据的 URL）``，带凭据的一律拒绝。
_ENV_PASSTHROUGH = (
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "TZ",
    "TERM",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "NODE_EXTRA_CA_CERTS",
)
# 永远不传的代理变量（继承来的一律剔除，连大小写变体一起）。
_PROXY_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)
# CA 相关变量只放行「看起来真的是证书」的文件：指向私钥/任意机密就别传。
_CA_VARS = ("SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS")


def _url_has_credentials(value: str) -> bool:
    """``scheme://user:pass@host`` 形态 —— 任何环境值出现这种 URL 都当凭据处理。"""
    if "://" not in value or "@" not in value:
        return False
    try:
        parts = urllib.parse.urlsplit(value.strip())
    except ValueError:
        return True
    return bool(parts.username or parts.password)


def _safe_ca_path(value: str) -> bool:
    """只放行存在且确实是 PEM 证书的文件；私钥、乱指路径一律不传给 CLI。"""
    path = Path(value.strip())
    try:
        if not path.is_file():
            return False
        head = path.read_text(encoding="utf-8", errors="replace")[:4096]
    except OSError:
        return False
    if "PRIVATE KEY" in head:
        return False
    return "BEGIN CERTIFICATE" in head


def _proxy_env() -> tuple[dict[str, str], str]:
    """显式代理：只有 ``JARVIS_WB_PROXY`` 有效，且拒绝带凭据的 URL。"""
    raw = (os.environ.get("JARVIS_WB_PROXY") or "").strip()
    if not raw:
        return {}, ""
    if _url_has_credentials(raw):
        return {}, "proxy_credentials_refused"
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return {}, "proxy_invalid"
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return {}, "proxy_invalid"
    return (
        {
            "HTTP_PROXY": raw,
            "HTTPS_PROXY": raw,
            "http_proxy": raw,
            "https_proxy": raw,
        },
        "",
    )


def _build_env(
    account: dict[str, Any],
    config_dir: Path,
    home_dir: Path,
    bin_path: str,
    node_bin_dir: str | None,
    *,
    sandboxed: bool = False,
) -> dict[str, str]:
    env = {key: os.environ[key] for key in _ENV_PASSTHROUGH if key in os.environ}
    env.pop("CODEBUDDY_API_KEY", None)
    for key in list(env):
        if key in _PROXY_VARS:
            env.pop(key, None)
            continue
        if _url_has_credentials(env[key]):
            env.pop(key, None)
            continue
        if key in _CA_VARS and not _safe_ca_path(env[key]):
            env.pop(key, None)
    proxy, refusal = _proxy_env()
    if refusal:
        _emit(logging.WARNING, "wb_pool 拒绝 JARVIS_WB_PROXY（%s），本次不带代理", refusal)
    else:
        env.update(proxy)
    env["CODEBUDDY_AUTH_TOKEN"] = "Bearer " + str(account["access_token"])
    env["CODEBUDDY_CONFIG_DIR"] = str(config_dir)
    env["HOME"] = str(home_dir)
    env["XDG_CONFIG_HOME"] = str(home_dir / ".config")
    env["XDG_CACHE_HOME"] = str(home_dir / ".cache")
    env["NO_COLOR"] = "1"
    env["CI"] = "1"
    if sandboxed:
        # 沙箱里的 /tmp 是本次尝试私有的 tmpfs；宿主 TMPDIR 在笼子里根本不存在，
        # 透传过去会让 CLI 把临时文件写到 EROFS 上。
        env["TMPDIR"] = "/tmp"
    path_parts = [str(Path(bin_path).parent)]
    if node_bin_dir:
        path_parts.append(node_bin_dir)
    existing = env.get("PATH")
    if existing:
        path_parts.append(existing)
    env["PATH"] = os.pathsep.join(path_parts)
    return env


def _run_cli(
    argv: list[str],
    *,
    env: dict[str, str],
    cwd: Path,
    timeout: float,
    stdin_text: str = "",
) -> tuple[int | None, str, str, bool, float]:
    """跑一次 CLI。提示词从 stdin 喂（``stdin_text``），argv 里不带任务正文。"""
    started = time.monotonic()
    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
    except FileNotFoundError:
        return 127, "", "codebuddy: No such file or directory", False, time.monotonic() - started
    timed_out = False
    try:
        stdout, stderr = proc.communicate(input=stdin_text, timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            pass
        try:
            stdout, stderr = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            stdout, stderr = proc.communicate()
    elapsed = time.monotonic() - started
    return proc.returncode, stdout or "", stderr or "", timed_out, elapsed


def _attempt(
    account: dict[str, Any],
    *,
    task: str,
    model: str,
    effort: str,
    workdir: Path,
    timeout: float,
    allow_write: bool,
    bin_path: str,
    node_bin_dir: str | None,
    config_root: Path | None,
    prompt_via: str = "stdin",
    secret_pool: list[str] | None = None,
    sandbox: bool = False,
    task_root: Path | None = None,
) -> dict[str, Any]:
    """跑一次 CLI。``prompt_via`` 只留给测试做「argv 真的会泄露」的负控 —— 生产入口
    ``run()`` 永远只传 ``stdin``（``argv`` 通道已按红队 r5 关闭）。"""
    base = config_root or Path(tempfile.gettempdir())
    base.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="wb-run-", dir=str(base)))
    config_dir = run_dir / "config"
    home_dir = run_dir / "home"
    config_dir.mkdir(mode=0o700)
    home_dir.mkdir(mode=0o700)
    # 提示词默认走 stdin：argv 同机任何进程都能从进程列表里读到。
    argv = [bin_path, "-p"]
    if prompt_via != "stdin":
        argv.append(task)
    # 输出用 JSON：2.161.4 的 ``providerData.model`` 是服务端解析后的模型（实测
    # ``--model fast-model`` 回报 ``glm-5.3-flash``），正文在 ``type=result.result``。
    # 纯 text 格式没有任何「实际模型」字段，只能把下发值当答案。
    argv.extend(["--model", model, "--output-format", OUTPUT_FORMAT, "--autocompact", "auto"])
    if allow_write:
        argv.append("-y")
    if effort:
        argv.extend(["--effort", effort])
    env = _build_env(account, config_dir, home_dir, bin_path, node_bin_dir, sandboxed=sandbox)
    if secret_pool is None:
        secret_pool = account_secrets([account])
    launch, cwd = argv, workdir
    if sandbox:
        # 空根 + 白名单：CLI 只看得见自己需要的运行库、安装根、任务目录与私有 HOME。
        # allow_write=False 时任务目录是只读挂载 —— 不给 -y 只是「请别写」，只读挂载
        # 才是「写不了」。
        cwd = Path(workdir).resolve()
        launch = wb_sandbox.wrap(
            argv,
            workdir=cwd,
            writable=[run_dir] + ([cwd] if allow_write else []),
            read_only=wb_sandbox.install_roots(bin_path, node_bin_dir),
            task_root=task_root,
        )
    try:
        rc, stdout, stderr, timed_out, elapsed = _run_cli(
            launch,
            env=env,
            cwd=cwd,
            timeout=timeout,
            stdin_text=task if prompt_via == "stdin" else "",
        )
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)

    raw_stdout = stdout
    # 先解析再截断：JSON 是一个大数组，先截断会把末尾的 result 消息切掉。
    parsed = parse_cli_output(raw_stdout) if OUTPUT_FORMAT == "json" else None
    stdout = redact(raw_stdout, secret_pool)[:MAX_OUTPUT_CHARS]
    stderr = redact(stderr, secret_pool)[:MAX_OUTPUT_CHARS]
    error_class = classify(rc, stdout, stderr, timed_out=timed_out, parsed=parsed)
    if OUTPUT_FORMAT == "json" and parsed is None and stdout.strip() and error_class == "ok":
        # 期望 JSON 却拿到别的东西：绝不把半截 JSON/未知格式当答案交付（会被当成
        # 模型正文发出去）。格式不对是账号无关的问题，不换号，直接失败。
        error_class = "bad_output_format"
    if error_class == "ok":
        output = str(parsed.get("text") or "").strip() if parsed is not None else stdout.strip()
        reported_model = str(parsed.get("model") or "") if parsed is not None else ""
        models_seen = list(parsed.get("models") or []) if parsed is not None else []
    else:
        output = ""
        reported_model = ""
        models_seen = []
    return {
        "rc": rc,
        "stdout": stdout,
        "stderr": stderr,
        "output": output,
        "error_class": error_class,
        "elapsed": elapsed,
        "reported_model": reported_model,
        "models_seen": models_seen,
    }


def sandbox_enabled(explicit: bool | None = None) -> bool:
    """是否把 CLI 关进 bwrap。默认开；``JARVIS_WB_SANDBOX=0`` 只在排障时用。"""
    if explicit is not None:
        return bool(explicit)
    raw = (os.environ.get("JARVIS_WB_SANDBOX") or "1").strip().lower()
    return raw not in {"0", "off", "false", "no"}


def run(
    task: str,
    *,
    model: str = DEFAULT_MODEL,
    effort: str = "",
    workdir: Path | str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    allow_write: bool = False,
    accounts_path: Path | str | None = None,
    state_path: Path | str | None = None,
    bin_path: str | None = None,
    node_bin_dir: str | None = None,
    config_root: Path | str | None = None,
    gap_seconds: float | None = None,
    prompt_via: str | None = None,
    busy_wait: float | None = None,
    busy_poll: float | None = None,
    sandbox: bool | None = None,
    task_root: Path | str | None = None,
) -> dict[str, Any]:
    """一个任务在账号池里跑：逐号尝试，额度耗尽换号，返回结构化结果。

    每号一把 flock：占用就换下一个号；全被占用才排队（``busy_wait`` 上限），
    超时返回 ``error_class="busy"``。占用不是耗尽，不写冷却。

    CLI 默认关进 bwrap（``wb_sandbox``）：空根 + 白名单，``allow_write=False``
    时任务目录只读挂载。沙箱不可用时 **绝不** 退回宿主机直跑，直接返回
    ``error_class="sandbox_unavailable"``。

    ``workdir`` 必须是 ``task_root``（默认 ``/var/lib/jarvis/loop-data/tasks``，
    可用 ``JARVIS_WB_TASK_ROOT`` 或参数覆盖）下、无符号链接、属主是运行用户的目录；
    否则返回 ``error_class="workdir_refused"`` 且一次 CLI 都不跑 —— 否则调用方传个
    ``/etc/jarvis`` 就能让空根牢笼把账号库原样挂进去。

    返回 ``{ok, account_index, model, rc, output, error_class, elapsed, attempts}``。
    ``attempts`` 是每号一行 {account_index, rc, error_class, elapsed}，不含令牌。
    """
    if not isinstance(task, str) or not task.strip():
        raise ValueError("wb_pool.run 需要非空任务文本")
    model = (model or DEFAULT_MODEL).strip() or DEFAULT_MODEL
    if model.lower().startswith("wb:"):
        model = model[3:].strip() or DEFAULT_MODEL
    effort = (effort or "").strip().lower()
    if effort not in VALID_EFFORTS:
        effort = ""
    bin_path = bin_path or DEFAULT_BIN
    node_bin_dir = node_bin_dir if node_bin_dir is not None else DEFAULT_NODE_BIN_DIR
    gap = DEFAULT_ACCOUNT_GAP_SECONDS if gap_seconds is None else max(0.0, gap_seconds)
    via = (prompt_via or PROMPT_VIA).strip().lower()
    if via != PROMPT_VIA:
        # 红队 r5：JARVIS_WB_PROMPT_VIA=argv 这类「排障开关」就是可配置的泄露旁路。
        # 生产入口只认 stdin，别的值一律拒绝并告警（不是静默忽略）。
        _emit(
            logging.WARNING,
            "wb_pool 拒绝 prompt_via=%s（只允许 %s），任务正文仍走 stdin",
            via,
            PROMPT_VIA,
        )
        via = PROMPT_VIA
    wait = DEFAULT_BUSY_WAIT_SECONDS if busy_wait is None else max(0.0, busy_wait)
    poll = BUSY_POLL_SECONDS if busy_poll is None else max(0.01, busy_poll)
    use_sandbox = sandbox_enabled(sandbox)
    resolved_root = wb_sandbox.task_root_path(task_root)
    auto_workdir = workdir is None
    if auto_workdir:
        try:
            target_dir = Path(tempfile.mkdtemp(prefix="wb-task-", dir=str(resolved_root)))
        except OSError as exc:
            return _workdir_refused(
                "task_root_unusable", str(exc), started=time.monotonic(), model=model
            )
    else:
        target_dir = Path(workdir)
    try:
        task_dir = wb_sandbox.check_workdir(target_dir, resolved_root)
    except wb_sandbox.WorkdirRefused as exc:
        if auto_workdir:
            shutil.rmtree(target_dir, ignore_errors=True)
        # 只把短码带回结果，路径只进日志（日志本身也过 redact）。
        return _workdir_refused(
            exc.reason, exc.path, started=time.monotonic(), model=model
        )

    accounts = load_accounts(accounts_path)
    state_path = Path(state_path or DEFAULT_STATE)
    pool_secrets = account_secrets(accounts)
    started = time.monotonic()
    if use_sandbox:
        ok, reason = wb_sandbox.probe()
        if not ok:
            # fail closed：宁可这一步派不出去，也不让第三方 CLI 在宿主机上以 worker
            # 身份跑（它读得到 jarvis 读得到的账号库与别的凭据）。
            _emit(
                logging.ERROR,
                "wb_pool 沙箱不可用（%s），拒绝在宿主机直跑 CLI",
                reason,
            )
            if auto_workdir:
                shutil.rmtree(target_dir, ignore_errors=True)
            return scrub(
                {
                    "ok": False,
                    "account_index": None,
                    "model": model,
                    "rc": None,
                    "output": "",
                    "error_class": "sandbox_unavailable",
                    "elapsed": round(time.monotonic() - started, 2),
                    "attempts": [],
                },
                pool_secrets,
            )
    if not attempt_order(accounts, state_path):
        _emit(
            logging.WARNING,
            "wb_pool 全部号在冷却中，快速失败（%d 个号）",
            len(accounts),
            secrets=pool_secrets,
        )
        return scrub(
            {
                "ok": False,
                "account_index": None,
                "model": model,
                "rc": None,
                "output": "",
                "error_class": "all_cooling",
                "elapsed": round(time.monotonic() - started, 2),
                "attempts": [],
            },
            pool_secrets,
        )

    attempts: list[dict[str, Any]] = []
    done: set[int] = set()
    busy_seen = False
    stopped = False
    deadline = time.monotonic() + wait
    while True:
        pending = [index for index in attempt_order(accounts, state_path) if index not in done]
        if not pending:
            break
        for index in pending:
            if index in done:
                continue
            account = accounts[index]
            lock = acquire_account_lock(account_lock_path(state_path, account_key(account, index)))
            if lock is None:
                # 同号已被别的进程占着：换下一个号，不算失败、不写冷却。
                busy_seen = True
                _emit(
                    logging.INFO,
                    "wb_pool account=%d busy（另一进程在用），换下一个号",
                    index,
                    secrets=pool_secrets,
                )
                continue
            try:
                # 持锁后重查冷却：等锁期间别的进程可能刚把这个号打进冷却。
                if index in cooling_indices(state_path, accounts)[0]:
                    done.add(index)
                    _emit(
                        logging.INFO,
                        "wb_pool account=%d 持锁后发现已在冷却，跳过",
                        index,
                        secrets=pool_secrets,
                    )
                    continue
                if attempts and gap:
                    # 换号之间留一点间隔并抖动：别让几个号在同一秒里连着撞，降封号风险。
                    time.sleep(gap + secrets.randbelow(500) / 1000.0)
                result = _attempt(
                    account,
                    task=task,
                    model=model,
                    effort=effort,
                    workdir=task_dir,
                    timeout=timeout,
                    allow_write=allow_write,
                    bin_path=bin_path,
                    node_bin_dir=node_bin_dir,
                    config_root=Path(config_root) if config_root else None,
                    prompt_via=via,
                    secret_pool=pool_secrets,
                    sandbox=use_sandbox,
                    task_root=resolved_root,
                )
                # 冷却必须在**持锁**时写：锁一放就落状态，下一个拿到锁的 worker 才会
                # 在重查时看到刚记下的冷却。否则它读到旧状态，会拿同一个已耗尽的号
                # 再撞一次；旧的成功记录也可能覆盖新写下的失败。
                _record_attempt(
                    state_path,
                    index,
                    account_key(account, index),
                    result["error_class"],
                    result["rc"],
                    result["elapsed"],
                    len(accounts),
                )
            finally:
                release_account_lock(lock)
            done.add(index)
            attempts.append(
                {
                    "account_index": index,
                    "rc": result["rc"],
                    "error_class": result["error_class"],
                    "elapsed": round(result["elapsed"], 2),
                }
            )
            _emit(
                logging.INFO,
                "wb_pool account=%d model=%s rc=%s class=%s elapsed=%.1fs",
                index,
                model,
                result["rc"],
                result["error_class"],
                result["elapsed"],
                secrets=pool_secrets,
            )
            if result["error_class"] == "ok":
                reported = _model_token(result.get("reported_model"))
                models_seen = [str(item) for item in (result.get("models_seen") or [])]
                if reported and len({item.lower() for item in models_seen}) > 1:
                    # 一次调用里出现多个不同模型（例如子代理换了模型）：单个 model_id
                    # 盖不住全部执行者，独立性就没法证明 —— 标成模糊，按未知 fail closed。
                    actual_model = reported
                    model_source = "reported_ambiguous"
                    _emit(
                        logging.WARNING,
                        "wb_pool 一次调用回报了多个模型 %s，执行者集合不唯一",
                        ",".join(models_seen)[:200],
                        secrets=pool_secrets,
                    )
                elif reported:
                    # 服务端确认的模型：即使与请求不同也按实际记账（换号/别名解析）。
                    model_source = "reported"
                    actual_model = reported
                    if reported.lower() != model.lower():
                        _emit(
                            logging.WARNING,
                            "wb_pool 请求 model=%s，CLI 回报实际=%s，按实际记账",
                            model,
                            reported,
                            secrets=pool_secrets,
                        )
                else:
                    # 没有服务端模型字段：只有「显式 --model + rc=0 + CLI 自报支持列表
                    # 里确有这个名字 + 这个名字本身是具体型号（不是服务端别名）」才按
                    # 请求即实际采信。CLI 实测会静默替换别名（fast-model → glm-5.3-flash），
                    # 别名进了 --help 列表也不代表请求名就是真跑的模型（红队 ri3 medium）。
                    actual_model = model
                    model_source = (
                        "requested_trusted"
                        if probable_models(model) == (model,)
                        and model in supported_models(
                            bin_path, node_bin_dir, sandbox=use_sandbox,
                            workdir=str(task_dir), task_root=str(resolved_root))
                        else "unknown"
                    )
                return scrub(
                    {
                        "ok": True,
                        "account_index": index,
                        "model": actual_model,
                        "model_source": model_source,
                        "model_requested": model,
                        "model_mismatch": bool(actual_model and actual_model.lower() != model.lower()),
                        "models_seen": list(result.get("models_seen") or []),
                        "rc": result["rc"],
                        "output": result["output"],
                        "error_class": "ok",
                        "elapsed": round(time.monotonic() - started, 2),
                        "attempts": attempts,
                    },
                    pool_secrets,
                )
            if result["error_class"] not in _SWITCH_CLASSES:
                stopped = True
                break
        if stopped or not busy_seen or time.monotonic() >= deadline:
            break
        # 还有号被别人占着 → 排队等一会儿再看（有上限，绝不无限等）。
        time.sleep(poll)

    if stopped:
        error_class = attempts[-1]["error_class"] if attempts else "child_error"
    elif busy_seen:
        # 占用不是耗尽：对外报 busy，让调用方稍后重试，而不是谎称额度用尽。
        error_class = "busy"
    elif attempts and all(item["error_class"] == "quota_exhausted" for item in attempts):
        # 全部号都撞过额度墙 → 对外仍报 quota_exhausted，便于调用方一眼看出该走别的通道。
        error_class = "quota_exhausted"
    elif attempts:
        error_class = attempts[-1]["error_class"]
    else:
        error_class = "all_cooling"
    return scrub(
        {
            "ok": False,
            "account_index": None,
            "model": model,
            "rc": attempts[-1]["rc"] if attempts else None,
            "output": "",
            "error_class": error_class,
            "elapsed": round(time.monotonic() - started, 2),
            "attempts": attempts,
        },
        pool_secrets,
    )


def status(accounts_path: Path | str | None = None, state_path: Path | str | None = None) -> dict[str, Any]:
    """给面板/排障用：每个号是否在冷却、冷却原因、上次结果。不含任何令牌。"""
    accounts = load_accounts(accounts_path)
    state = read_state(state_path)
    now = _now()
    rows = []
    for index, account in enumerate(accounts):
        entry = state["accounts"].get(account_key(account, index)) or {}
        until = entry.get("cooldown_until")
        cooling = False
        if until:
            try:
                cooling = datetime.fromisoformat(until).timestamp() > now
            except (TypeError, ValueError):
                cooling = False
        rows.append(
            {
                "account_index": index,
                "cooling": cooling,
                "cooldown_until": until,
                "cooldown_reason": entry.get("cooldown_reason"),
                "last_error_class": entry.get("last_error_class"),
                "last_ok_at": entry.get("last_ok_at"),
            }
        )
    return {"accounts": rows, "cursor": state.get("cursor"), "updated_at": state.get("updated_at")}


def self_evaluate() -> dict[str, Any]:
    return {
        "module": "wb_pool",
        "domain": "WorkBuddy/CodeBuddy account pool CLI execution quota cooldown rotation",
        "current_version": "Per-account CLI subprocess inside a bubblewrap empty-root jail (empty root, whitelisted RO /usr /lib* /etc files and /opt/jarvis-cbc, task dir only under the configured task root with no symlinks and run-user ownership, private writable HOME, shared net, PID namespace), prompt over stdin only (argv mode removed), per-account flock with the cooldown written while the lock is held, proxy env stripped and credential-bearing proxy/CA values refused, business-code normalisation and pool-wide token redaction including truncated prefixes; model attribution from the CLI's JSON providerData with a labelled requested_trusted fallback",
        "known_limitations": [
            "The task text travels over stdin; the CLI's own model/effort flags and the working directory stay visible in argv.",
            "Cooldown state is advisory: it is only updated by this module, not by the WorkBuddy service or other clients using the same accounts.",
            "No token refresh here (see wb_refresh); expired access tokens surface as auth/empty_output until the timer refreshes them.",
            "The per-account flock only excludes other callers that also go through this module; a hand-run CLI on the same account is invisible to it.",
            "ACCEPTED RESIDUAL RISK #3: the CLI must receive CODEBUDDY_AUTH_TOKEN because that is the only auth channel it accepts, and it needs --share-net to reach the cloud model. So the CLI (or a tool process it spawns) can read this account's token and send it to any endpoint. The jail still hides host files and other processes (PID namespace). Mitigations: tokens are rotatable and a refresh failure alerts Sir; a different-UID credential broker is not supported by this CLI. Judged 2026-10-30; not treated as a new high finding unless a new entry point appears.",
            "Every task directory must sit under the configured task root (default /var/lib/jarvis/loop-data/tasks); anything else is refused with error_class=workdir_refused instead of being mounted.",
            "The jail's read-only whitelist is curated; a CLI release that needs another host path fails closed until wb_sandbox is updated.",
            "The CLI is known to resolve a requested model alias to a different concrete model (measured: --model fast-model answered as glm-5.3-flash). Model attribution therefore uses the providerData.model reported by --output-format json. Only when that field is absent does wb_pool fall back to model_source=requested_trusted (explicit --model + rc=0 + the name is a concrete model, not a service alias, and appears in the CLI's own --help list); aliases (fast-model/default-model) are always model_source=unknown because the service silently substitutes them. The fallback can still be silently substituted and is labelled as such to callers.",
        ],
        "improvement_directions": [
            "Stream CLI output so long tasks can be stopped or partially delivered.",
            "Rotate the pool lease into an atomic counter once several hosts share the same accounts.",
        ],
        "last_evaluated_at": datetime.now(UTC).isoformat(),
    }
