"""模型情报「数据源」层：把公开评测榜/价格页/新闻检索变成统一观测记录。

只负责**取数与解析**：本模块不评分、不排序决策、不选模型，也不写任何生产路径。
评分与决策在 ``model_intel.py``；这里给出的是「某模型在某榜上的一个数」这样的
原子事实，外加每个来源的取数状态。

统一记录字段（:class:`Observation`）
------------------------------------
``source``      来源名（见 :data:`SOURCES`）
``url``         实际请求的地址
``fetched_at``  抓取时间，ISO-8601（UTC 或带时区）
``published_at``来源自己给的发布/测得日期，没有就 ``None``（不猜）
``model_name``  来源原文里的模型名，不做美化
``model_key``   归一化键，口径与 :func:`company_policy._model_key` **完全一致**
                （小写、去 ``provider/`` 或 ``ns:`` 前缀、空白与下划线转连字符）。
                点号**保留**——因为花名册与策略用的是同一函数，另造一套点号折叠会让
                两边对不上；需要宽松匹配时请用同一个函数比对，不要在本模块外重写。
``category``    任务类别元组，取值见 :data:`CATEGORIES`
``metric``      指标名，取值见 :data:`METRICS`
``value``       数值
``unit``        单位（含币种：``USD/Mtok`` / ``CNY/Mtok`` 不能混算）
``rank``        来源给出的名次，没有则 ``None``
``raw_excerpt`` ≤300 字的原文片段，供人工核对

安全边界（抓到的网页/JSON 一律视为不可信输入）
------------------------------------------------
* 只允许 ``https``、主机必须在 :data:`ALLOWED_HOSTS`（精确或子域）、端口只能是 443、
  URL 里不许带用户名密码。
* **不自动跟随跳转**：3xx 一律由 :func:`http_fetch` 接管，对**每一跳**重新跑白名单与目标
  IP 检查，最多 3 跳；3xx 没有 ``Location`` 或超跳数一律失败。
* **按已校验的 IP 建连**：每次请求只解析一次、校验返回的**每一个**地址，然后用自建的
  ``HTTPSConnection`` 子类连到该 IP；TLS 的 SNI/证书校验与 ``Host`` 头仍用原域名。
  DNS 在「校验后、建连前」被切成内网也不影响——建连不再按域名解析第二次。命中私网/回环/
  链路本地/保留/组播/云元数据（含 ``169.254.169.254``、阿里云 ``100.100.100.200``）一律拒。
* **不读环境代理变量**（``HTTPS_PROXY`` 等）：本模块直连固定 IP。代理会让「校验主机名、
  再由代理解析换 IP」重新出现，所以这里没有代理分支；某来源必须经代理就别用它。
* 单次响应体上限 5 MB，**总墙钟期限 20 s**（含跳转与逐块读，每块前按剩余时间收紧 socket
  超时）——慢速逐字节回传拖不过期限；超限/超时即失败，不截断后当成功。
* ``charset`` 只放行已知编码（utf-8/gbk/gb18030/big5/latin-1/…），其余按 utf-8；
  未知编码名不会让 decode 抛 ``LookupError``，``utf-7`` 这类也不会被拿来解。
* 解析只做「抽数字 + 抽模型名」：不执行页面里的任何脚本、不把正文当指令、
  不跟随页面里的链接、也不把页面文本回灌给模型。
* 数字只接受**完整**数值语法（可选千分位、科学记数法、尾部 ``%``）；``1e6`` 就是一百万，
  不会像「删掉所有非数字字符」那样被读成 ``16``。每个指标另有合理区间
  （:data:`_METRIC_BOUNDS`），越界/混杂值跳过，并在 ``source_status`` 里记
  ``dropped_values``/``dropped_examples``。
* **新闻链路只消费结构化检索结果**：``model_news`` 取 ``search.search()`` 的
  （标题/链接/摘要/日期），不抓新闻正文。``search.py`` 自己访问固定搜索引擎域名
  （www.so.com / www.sogou.com，可选 ddgs），那一跳不在本模块的白名单/IP/5MB/20s 边界内，
  也不接受外部 URL。``collect(fetch=...)`` 注入时视为离线：新闻源不会偷偷调用默认搜索，
  必须用 ``news_search=`` 注入结果。
* ``raw_excerpt`` 去掉控制字符并截断。
* 单个来源失败只影响自己：:func:`collect` 返回 ``failed``/``blocked`` 状态，
  绝不把异常抛给上层。

实测可达性（2026-10-30，阿里云服务器，直连/经 127.0.0.1:7890）见
``docs/reports/MODEL_INTEL_SOURCES.md``。
"""

from __future__ import annotations

import contextvars
import csv
import functools
import email.utils
import http.client
import io
import ipaddress
import json
import re
import socket
import ssl
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

# ---------------------------------------------------------------------------
# 常量与安全边界
# ---------------------------------------------------------------------------

MAX_BODY_BYTES = 5 * 1024 * 1024
TIMEOUT_SECONDS = 20.0
MAX_EXCERPT_CHARS = 300
MAX_MODEL_NAME_CHARS = 200
MAX_REDIRECTS = 3
READ_CHUNK = 64 * 1024

#: 响应头读多少就够：慢速/超长响应头不能无限占内存和时间（旧实现交给 http.client 无上限）。
MAX_HEADER_BYTES = 64 * 1024
MAX_HEADER_LINES = 200
#: chunked 编码的一行（块大小 / trailer）上限，防止对端用超长行拖住解析。
MAX_CHUNK_LINE_BYTES = 128

#: HTML 扫描上限：恶意页面可以用海量标签放大 CPU，先按块/行/单元格截断，
#: 配合 :func:`_iter_blocks` 的线性扫描，单个来源的解析耗时有上界。
MAX_TABLE_BLOCKS = 200
MAX_TABLE_ROWS = 400
MAX_TABLE_CELLS = 64
MAX_HTML_ELEMENTS = 2000
MAX_RSC_PARTS = 20000
MAX_NEWS_ROWS = 40
MAX_SOURCE_ROWS = 5_000
MAX_SOURCE_OBSERVATIONS = 10_000
MAX_JSON_OBJECT_FIELDS = 128
MAX_JSON_KEY_LENGTH = 4096
MAX_JSON_VALUES = 20_000
MAX_JSON_DEPTH = 64
MAX_CSV_COLUMNS = 128
MAX_CSV_BODY_BYTES = 1_000_000
_PARSE_OBSERVATION_COUNT: contextvars.ContextVar[list[int] | None] = contextvars.ContextVar(
    "model_intel_source_observation_count", default=None
)

#: ``collect()`` 的总墙钟上限（常量）：8 个来源各 20 s，再留 20 s 余量。
#: 到点时后面的来源直接记为 blocked，不会让一次采集无限期挂着。
COLLECT_DEADLINE_SECONDS = 180.0
#: 工作线程 join 的宽限：让 socket 级期限先正常抛错、线程体面退出，再判「超期弃用」。
THREAD_GRACE_SECONDS = 0.5

#: ``charset`` 只放行这些；其余（含 ``utf-7``）按 utf-8 解，避免 ``LookupError`` 与怪编码。
ALLOWED_CHARSETS = frozenset({
    "utf-8", "utf8", "gbk", "gb2312", "gb18030", "big5",
    "latin-1", "iso-8859-1", "us-ascii", "ascii", "cp1252",
})

#: 云厂商元数据地址：即便哪天被算成「公网」（阿里云 100.64/10 在旧版 ipaddress 里就是），也单独拒。
_METADATA_ADDRESSES = frozenset({"169.254.169.254", "100.100.100.200", "fd00:ec2::254"})

CATEGORIES = (
    "chat",
    "coding",
    "reasoning",
    "vision",
    "image_gen",
    "video_gen",
    "tts",
    "asr",
    "embedding",
    "long_context",
    "chinese",
    "agent",
)
CATEGORY_SET = frozenset(CATEGORIES)

METRICS = (
    "arena_elo",
    "intelligence_index",
    "swe_bench_pct",
    "aider_polyglot_pct",
    "livebench_pct",
    "livebench_overall_pct",
    "price_in_per_mtok",
    "price_out_per_mtok",
    "price_per_image",
    "price_per_video_s",
    "tokens_per_s",
    "context_tokens",
    "news_mention",
)
METRIC_SET = frozenset(METRICS)

#: 每个指标的合理区间（闭区间）。来源给的数字越界就跳过并记 ``dropped_values``——
#: 价格是「每百万 token 的美元/人民币」，上下文是 token 数，百分比 0..100。
_METRIC_BOUNDS: dict[str, tuple[float, float]] = {
    "arena_elo": (0.0, 3000.0),
    "intelligence_index": (0.0, 200.0),
    "swe_bench_pct": (0.0, 100.0),
    "aider_polyglot_pct": (0.0, 100.0),
    "livebench_pct": (0.0, 100.0),
    "livebench_overall_pct": (0.0, 100.0),
    "price_in_per_mtok": (0.0, 100_000.0),
    "price_out_per_mtok": (0.0, 100_000.0),
    "price_per_image": (0.0, 10_000.0),
    "price_per_video_s": (0.0, 100_000.0),
    "tokens_per_s": (0.0, 1_000_000.0),
    "context_tokens": (1.0, 100_000_000.0),
    "news_mention": (0.0, 1000.0),
}
assert set(_METRIC_BOUNDS) == METRIC_SET, "每个指标都必须有区间约束"

#: 允许抓取的主机。新增来源必须同时改这里，否则请求在 :func:`_check_url` 被拒。
ALLOWED_HOSTS = (
    "openrouter.ai",
    "artificialanalysis.ai",
    "www.swebench.com",
    "aider.chat",
    "livebench.ai",
    "cdn.jsdelivr.net",
    "data.jsdelivr.com",
    "api-docs.deepseek.com",
    "platform.minimax.cn",
    "platform.moonshot.cn",
    # 外部项目监控（upstream_watch）只读 GitHub 公开 API；这里放行的是**主机**，
    # 具体路径仍由调用方用校验过的 owner/repo 拼出，不接外部 URL。
    "api.github.com",
)

#: 实测「直连不通、经 7890 也不通」的域名（mihomo 规则把非 OpenAI 域名走直连）。
#: 只作事实登记：加不加出口规则由人决定，本模块不会改出口配置。
EGRESS_REQUIRED_HOSTS = (
    "lmarena.ai",  # 文本/视觉/WebDev/文生图/文生视频五个榜都在这里
    "huggingface.co",  # Open LLM Leaderboard（已归档）与数据集
    "raw.githubusercontent.com",  # Aider 原始 YAML（已用 jsdelivr 镜像替代）
)

_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.0 Safari/605.1.15"
)

_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_WHITESPACE = re.compile(r"\s+")
#: ANSI 转义（网页/日志里夹带的颜色码）：不剥掉会在终端里改色，剥掉 ESC 后还会留 '[31m' 残渣。
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

#: 调用方附加的请求头（条件请求的 ``If-None-Match`` 之类）只允许这些形状：
#: 名字是 RFC 7230 token 的子集，值不带 CTL、长度有限；Host/Connection 等由本模块独占。
MAX_REQUEST_HEADERS = 10
MAX_REQUEST_HEADER_VALUE = 512
_REQUEST_HEADER_NAME = re.compile(r"[A-Za-z0-9-]{1,64}")
_FORBIDDEN_REQUEST_HEADERS = frozenset({
    "host", "connection", "content-length", "transfer-encoding", "accept-encoding",
    "cookie", "cookie2", "authorization", "proxy-authorization", "te", "trailer",
    "upgrade", "expect", "range",
})


def _header_pairs(headers: Mapping[str, Any] | None) -> tuple[tuple[str, str], ...]:
    """校验并规范化调用方附加的请求头；任何一条不合法都整次拒绝（不静默丢弃）。

    这里刻意不允许 ``Authorization``/``Cookie``：上游监控走 GitHub 匿名限额，
    「不配 token」在结构上就成立，而不是靠调用方自觉。
    """
    if not headers:
        return ()
    items = list(headers.items())
    if len(items) > MAX_REQUEST_HEADERS:
        raise FetchError(f"too many request headers (>{MAX_REQUEST_HEADERS})", blocked=True)
    pairs: list[tuple[str, str]] = []
    for name, value in items:
        key = str(name)
        if not _REQUEST_HEADER_NAME.fullmatch(key):
            raise FetchError("request header name is not a valid token", blocked=True)
        if key.lower() in _FORBIDDEN_REQUEST_HEADERS:
            raise FetchError(f"request header not allowed: {key.lower()}", blocked=True)
        text = str(value)
        if len(text) > MAX_REQUEST_HEADER_VALUE:
            raise FetchError("request header value is too long", blocked=True)
        if _CONTROL_CHARS.search(text) or "\r" in text or "\n" in text:
            raise FetchError("request header value has control characters", blocked=True)
        pairs.append((key, text))
    return tuple(pairs)


# ---------------------------------------------------------------------------
# 归一化
# ---------------------------------------------------------------------------

def model_key(value: Any) -> str:
    """模型比较口径：与 :func:`company_policy._model_key` 同一实现，绝不另立一套。

    点号保留（``gpt-5.6`` → ``gpt-5.6``），因为策略/花名册用的是这个函数；
    这里若私自把点折成连字符，两边的键就再也对不上了。
    """
    from company_policy import _model_key  # pyright: ignore[reportPrivateUsage] — 唯一口径来源

    return _model_key(value)


def _excerpt(text: Any, limit: int = MAX_EXCERPT_CHARS) -> str:
    """去 ANSI 转义与控制字符、压空白、截断。网页文本一律过这里。"""
    raw = str(text or "")
    # 不可信来源可能给 5 MB 的「标题」：先按输出长度的 4 倍砍一刀，再做三遍替换。
    # 空白压缩只会变短，所以先砍不影响前 ``limit`` 个字符。
    if len(raw) > limit * 4:
        raw = raw[:limit * 4]
    value = _ANSI_ESCAPE.sub("", raw)
    value = _CONTROL_CHARS.sub(" ", value)
    value = _WHITESPACE.sub(" ", value).strip()
    return value[:limit]


def _clean_token(value: Any, limit: int = MAX_MODEL_NAME_CHARS) -> str:
    """模型名 / 键来源的清洗：控制字符直接删（不是换空格）、再去 ANSI、压空白、截断。

    来源给的名字会原样进 ``model_name`` 与 ``model_key``：带 NUL/ESC 的名字会把下游日志和
    终端搞乱，也会让按键比对失败，所以在 :func:`_obs` 入口就洗掉。
    """
    text = _ANSI_ESCAPE.sub("", str(value or ""))
    text = _CONTROL_CHARS.sub("", text)
    text = _WHITESPACE.sub(" ", text).strip()
    return text[:limit]


#: 一个完整数字：可选千分位、可选科学记数法、可选尾部 ``%``。
#: 关键在 ``fullmatch``——混杂文本（``12abc``、``1.2.3``、``52.4% extra``）整条拒绝，
#: 而不是删字符后硬转（旧实现会把 ``1e6`` 读成 ``16``）。
_NUMBER = re.compile(
    r"[+-]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?[%％]?"
)
_NUMERIC_PLACEHOLDERS = frozenset(
    {"", "-", "--", "—", "–", "n/a", "na", "null", "none", "nan", "unknown", "未知"}
)

_MAX_PARSE_NOTES = 50


@dataclass
class _ParseNotes:
    """一次解析里被丢掉的值的摘要（只记前 N 条，避免脏页把内存撑爆）。"""

    dropped: list[str] = field(default_factory=list)

    def add(self, field_name: str, raw: Any, reason: str) -> None:
        if len(self.dropped) >= _MAX_PARSE_NOTES:
            return
        self.dropped.append(f"{field_name}={_excerpt(raw, 60)!r} ({reason})")


_PARSE_NOTES: contextvars.ContextVar[_ParseNotes | None] = contextvars.ContextVar(
    "model_intel_parse_notes", default=None
)


def _note(field_name: str, raw: Any, reason: str) -> None:
    """记一条解析异常；只有在 :func:`collect` 设了上下文时才生效（测试/单解析调用不受影响）。"""
    notes = _PARSE_NOTES.get()
    if notes is not None:
        notes.add(field_name, raw, reason)


def _float(value: Any, *, field_name: str = "value") -> float | None:
    """严格解析一个数字：整条匹配才算，支持千分位、科学记数法与尾部 ``%``。

    非法值返回 ``None`` 并记一条解析异常，绝不「删掉非数字字符再转」。
    """
    if isinstance(value, bool):
        _note(field_name, value, "boolean")
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        text = str(value if value is not None else "").strip()
        if text.lower() in _NUMERIC_PLACEHOLDERS:
            return None
        if not _NUMBER.fullmatch(text):
            _note(field_name, text, "not a number")
            return None
        cleaned = text.replace(",", "")
        if cleaned.endswith(("%", "％")):
            cleaned = cleaned[:-1]
        try:
            number = float(cleaned)
        except ValueError:  # 正则已挡住，兜底防御
            _note(field_name, text, "not a number")
            return None
    if number != number or number in (float("inf"), float("-inf")):
        _note(field_name, value, "not finite")
        return None
    return number


def _bounded(metric: str, number: float) -> float | None:
    """按指标区间校验；越界视为来源脏数据，跳过并记录。"""
    bounds = _METRIC_BOUNDS.get(metric)
    if bounds is None:
        return None
    low, high = bounds
    if number < low or number > high:
        _note(metric, number, f"out of range {low:g}..{high:g}")
        return None
    return number


def _iso(moment: Any = None) -> str:
    if moment is None:
        moment = datetime.now(UTC)
    if isinstance(moment, datetime):
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        return moment.astimezone(UTC).isoformat(timespec="seconds")
    return str(moment)


_DATE_PATTERNS = (
    re.compile(r"(\d{4})-(\d{2})-(\d{2})"),
    re.compile(r"(\d{4})年(\d{1,2})月(\d{1,2})日"),
    re.compile(r"(\d{4})/(\d{1,2})/(\d{1,2})"),
)


def _date(value: Any) -> str | None:
    """把来源里的日期（epoch / ``20251217`` / 文本）统一成 ``YYYY-MM-DD``。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = int(value)
        if 10_000_000 <= number <= 99_999_999:  # 20251217
            text = str(number)
            return f"{text[:4]}-{text[4:6]}-{text[6:]}"
        if 1_000_000_000 <= number <= 3_000_000_000:  # epoch 秒
            return datetime.fromtimestamp(number, UTC).date().isoformat()
        return None
    text = str(value).strip()
    for pattern in _DATE_PATTERNS:
        match = pattern.search(text)
        if match:
            year, month, day = (int(part) for part in match.groups())
            if 1990 <= year <= 2100 and 1 <= month <= 12 and 1 <= day <= 31:
                return f"{year:04d}-{month:02d}-{day:02d}"
    return None


def _categories(values: Iterable[str]) -> tuple[str, ...]:
    ordered = [name for name in CATEGORIES if name in set(values)]
    return tuple(ordered)


# ---------------------------------------------------------------------------
# 记录
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Observation:
    source: str
    url: str
    fetched_at: str
    published_at: str | None
    model_name: str
    model_key: str
    category: tuple[str, ...]
    metric: str
    value: float
    unit: str
    rank: int | None = None
    raw_excerpt: str = ""

    def __post_init__(self) -> None:
        unknown = set(self.category) - CATEGORY_SET
        if unknown:
            raise ValueError(f"unknown category: {sorted(unknown)}")
        if self.metric not in METRIC_SET:
            raise ValueError(f"unknown metric: {self.metric}")
        if not self.model_name.strip() or not self.model_key:
            raise ValueError("model_name/model_key must not be empty")

    def as_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "url": self.url,
            "fetched_at": self.fetched_at,
            "published_at": self.published_at,
            "model_name": self.model_name,
            "model_key": self.model_key,
            "category": list(self.category),
            "metric": self.metric,
            "value": self.value,
            "unit": self.unit,
            "rank": self.rank,
            "raw_excerpt": self.raw_excerpt,
        }


def _obs(
    source: str,
    url: str,
    fetched_at: str,
    *,
    model_name: Any,
    metric: str,
    value: Any,
    unit: str,
    category: Iterable[str] = ("chat",),
    published_at: str | None = None,
    rank: int | None = None,
    excerpt: Any = "",
    key_hint: Any = None,
) -> Observation | None:
    """构一条观测；数值/名字不合法就返回 None（脏行跳过，不猜）。

    ``model_name`` 保留来源原文，``key_hint`` 给来源里更干净的标识（slug / id /
    ``Model: xxx`` 标签）用来算 ``model_key``——两者分开，是为了既不丢原文、
    又让下游能跟花名册对上。
    """
    name = _clean_token(model_name)
    number = _float(value, field_name=metric)
    cats = _categories(category)
    if not name or number is None or not cats or metric not in METRIC_SET:
        return None
    number = _bounded(metric, number)
    if number is None:
        return None
    hint = _clean_token(key_hint)
    key = model_key(hint) if hint else ""
    if not key:
        key = model_key(name)
    if not key:
        return None
    observation_count = _PARSE_OBSERVATION_COUNT.get()
    if observation_count is not None:
        if observation_count[0] >= MAX_SOURCE_OBSERVATIONS:
            _note("observations", observation_count[0],
                  f"observation limit {MAX_SOURCE_OBSERVATIONS} reached; remaining observations truncated")
            return None
        observation_count[0] += 1
    return Observation(
        source=source,
        url=url,
        fetched_at=fetched_at,
        published_at=_date(published_at),
        model_name=name,
        model_key=key,
        category=cats,
        metric=metric,
        value=number,
        unit=unit,
        rank=rank,
        raw_excerpt=_excerpt(excerpt or name),
    )


def _bounded_parser(parser: Callable[..., list[Observation]]) -> Callable[..., list[Observation]]:
    @functools.wraps(parser)
    def wrapped(*args: Any, **kwargs: Any) -> list[Observation]:
        if _PARSE_OBSERVATION_COUNT.get() is not None:
            return parser(*args, **kwargs)
        token = _PARSE_OBSERVATION_COUNT.set([0])
        try:
            return parser(*args, **kwargs)
        finally:
            _PARSE_OBSERVATION_COUNT.reset(token)
    return wrapped


# ---------------------------------------------------------------------------
# 网络层
# ---------------------------------------------------------------------------

def _retry_after_seconds(headers: Mapping[str, str]) -> float | None:
    """``Retry-After`` 既可以是秒数也可以是 HTTP 日期，两种都认。"""
    raw = str((headers or {}).get("retry-after") or "").strip()
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    delta = (when - datetime.now(UTC)).total_seconds()
    return max(0.0, delta)


class FetchError(RuntimeError):
    """取数失败。``blocked=True`` 表示被策略或网络阻断，不是解析问题。"""

    def __init__(
        self,
        reason: str,
        *,
        url: str = "",
        blocked: bool = False,
        retry_after: float | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.url = url
        self.blocked = blocked
        #: Seconds the provider asked us to wait (``Retry-After`` on 403/429).
        self.retry_after = retry_after
        #: The failure may succeed later (429 / 5xx) — do not drop the source.
        self.retryable = retryable


def _host_allowed(host: str) -> bool:
    host = (host or "").lower().strip(".")
    return any(host == allowed or host.endswith("." + allowed) for allowed in ALLOWED_HOSTS)


def _check_url(url: str) -> str:
    """只放行 https + 白名单主机 + 443 端口 + 无凭据的 URL。每一跳都要过这里。"""
    try:
        parsed = urllib.parse.urlsplit(str(url or ""))
    except ValueError as exc:  # 坏 IPv6 字面量等：按阻断处理，不把 ValueError 抛给上层
        raise FetchError(f"malformed url: {type(exc).__name__}", url=str(url),
                         blocked=True) from None
    if parsed.scheme != "https":
        raise FetchError(f"only https allowed: {parsed.scheme or 'no-scheme'}", url=url, blocked=True)
    if parsed.username or parsed.password:
        raise FetchError("credentials in url are not allowed", url=url, blocked=True)
    try:
        port = parsed.port
    except ValueError:
        raise FetchError("malformed port", url=url, blocked=True) from None
    if port not in (None, 443):
        raise FetchError(f"port not allowed: {port}", url=url, blocked=True)
    if not _host_allowed(parsed.hostname or ""):
        raise FetchError(f"host not allowlisted: {parsed.hostname or '?'}", url=url, blocked=True)
    return url


def _address_blocked(address: str) -> bool:
    """目标 IP 是不是「内网侧」：私网/回环/链路本地/保留/组播/未指定/云元数据 一律 True。

    不用 ``is_private`` 单判：阿里云元数据所在的 ``100.64.0.0/10``（含 ``100.100.100.200``）
    在标准库里既不是 private 也不在保留段，只能靠 ``is_global`` 拦住。解析不出来的地址也拒。
    """
    text = str(address or "").split("%", 1)[0].strip()
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return True
    mapped = getattr(ip, "ipv4_mapped", None)  # ::ffff:127.0.0.1 这类映射要还原再判
    if mapped is not None:
        ip = mapped
    return str(ip) in _METADATA_ADDRESSES or not ip.is_global


def _host_addresses(host: str, port: int) -> tuple[str, ...]:
    """解析目标主机的全部地址（测试替换这里，线上真解析）。"""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise FetchError(f"dns resolution failed: {host}: {type(exc).__name__}",
                         url=host, blocked=True) from exc
    addresses = tuple(dict.fromkeys(str(info[4][0]) for info in infos))
    if not addresses:
        raise FetchError(f"dns resolution empty: {host}", url=host, blocked=True)
    return addresses


@dataclass(frozen=True)
class _Hop:
    """一跳请求：URL 只用于白名单/Host/SNI，真正建连只用 ``addresses`` 里已校验的 IP。"""

    url: str
    host: str
    port: int
    target: str
    addresses: tuple[str, ...]
    #: 调用方附加的请求头（已过 :func:`_header_pairs`）；默认空 = 现有抓取路径逐字节不变。
    headers: tuple[tuple[str, str], ...] = ()


def _resolve_hop(url: str, *, headers: tuple[tuple[str, str], ...] = ()) -> _Hop:
    """白名单 + 解析一次 + 校验**全部**地址；返回的地址就是这一跳唯一允许连的地址集合。"""
    checked = _check_url(url)
    parsed = urllib.parse.urlsplit(checked)
    host = parsed.hostname or ""
    port = parsed.port or 443
    addresses = _host_addresses(host, port)
    for address in addresses:
        if _address_blocked(address):
            raise FetchError(f"target address blocked: {host} -> {address}", url=url, blocked=True)
    target = parsed.path or "/"
    if parsed.query:
        target = f"{target}?{parsed.query}"
    return _Hop(
        url=checked, host=host, port=port, target=target, addresses=addresses, headers=headers
    )


def _charset(content_type: str) -> str:
    """只认白名单里的编码；未知名字按 utf-8（不会抛 LookupError，也不拿 utf-7 解）。"""
    match = re.search(r"charset=([A-Za-z0-9._-]+)", content_type or "")
    if not match:
        return "utf-8"
    name = match.group(1).lower()
    return name if name in ALLOWED_CHARSETS else "utf-8"


#: 默认 TLS 上下文：校验证书链与主机名（``server_hostname`` 传原域名）。
_TLS_CONTEXT = ssl.create_default_context()
_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """TCP 连到**已校验的 IP**，TLS 的 SNI/证书校验与 ``Host`` 头仍用原域名。

    ``urllib`` 的默认路径是「先 getaddrinfo 校验、再按 hostname 建连」：两次解析之间的
    DNS 切换（重绑定）就能把请求送进内网。这里把第一次解析的结果固定进连接生命周期——
    ``connect()`` 只用 ``_pinned_address`` 建 TCP，之后 ``wrap_socket(server_hostname=原域名)``
    让证书校验仍然对得上域名，``http.client`` 按原域名写 ``Host``。
    """

    def __init__(self, host: str, *, address: str, port: int = 443, timeout: float) -> None:
        super().__init__(host, port, timeout=timeout, context=_TLS_CONTEXT)
        self._pinned_address = address

    def _assert_pinned_peer(self, sock: socket.socket) -> None:
        """连上后再核一次 peer：万一底层被改写/劫持，也不接受非校验 IP 的连接。"""
        try:
            peer = str(sock.getpeername()[0]).split("%", 1)[0]
        except OSError as exc:
            raise FetchError("connected socket has no peer address", blocked=True) from exc
        try:
            same = ipaddress.ip_address(peer) == ipaddress.ip_address(self._pinned_address)
        except ValueError as exc:
            raise FetchError("connected peer is not an ip address", blocked=True) from exc
        if not same:
            raise FetchError(
                f"connected peer {peer} != pinned {self._pinned_address}", blocked=True
            )

    def connect(self) -> None:
        if getattr(self, "_tunnel_host", None):
            # 隧道（代理）会让实际落点变成代理转发的地址，固定 IP 就失效了：宁可失败
            raise FetchError("proxy tunnel is not supported on a pinned connection", blocked=True)
        sock = socket.create_connection(
            (self._pinned_address, self.port), self.timeout,
            getattr(self, "source_address", None),
        )
        try:
            self._assert_pinned_peer(sock)
            # SNI 与证书校验都用原域名；TCP 已经落在上面校验过的 IP 上
            context = getattr(self, "_context", _TLS_CONTEXT)
            self.sock = context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            try:
                sock.close()
            except OSError:
                pass
            raise


_STATUS_LINE = re.compile(rb"HTTP/1\.[01] (\d{3})")
_CHUNK_SIZE_LINE = re.compile(rb"[0-9A-Fa-f]{1,16}")


def _is_timeout(exc: BaseException) -> bool:
    """socket 超时（Python ≥3.10 的 ``TimeoutError``）或 TLS 层的「读超时」都算期限到。"""
    if isinstance(exc, TimeoutError):
        return True
    return isinstance(exc, ssl.SSLError) and "timed out" in str(exc).lower()


class _SocketResponse:
    """自己按字节读响应头与正文：每次 ``recv`` 前把 socket 超时压到**剩余总预算**。

    旧实现走 ``http.client.HTTPResponse.read(65536)``：为了填满缓冲它可以在内部反复读，
    只要对端每次都在 socket 超时前滴一个字节，这一次 read 就能把 20 s 总期限拖成任意长；
    ``getresponse()`` 读响应头同理。这里所有等待都是本类发起的单次 ``recv``，超时=剩余
    预算，所以「期限到 → 立刻失败」是结构性的，而不是读完一块再事后检查。
    """

    def __init__(self, url: str, sock: socket.socket, *, deadline: float) -> None:
        self.url = url
        self.status = 0
        self.headers: dict[str, str] = {}
        self._sock = sock
        self._deadline = deadline
        self._buffer = b""
        self._eof = False
        self._chunked = False
        self._remaining_body: int | None = None
        self._chunk_left = 0
        self._chunks_done = False

    # -- 期限与底层读 -----------------------------------------------------
    def _budget(self, stage: str) -> float:
        remaining = self._deadline - _monotonic()
        if remaining <= 0:
            raise FetchError(f"deadline exceeded while {stage}", url=self.url, blocked=True)
        return max(0.001, remaining)

    def _recv(self, stage: str) -> bytes:
        try:
            self._sock.settimeout(self._budget(stage))
        except OSError:  # 已关闭的 socket：真正的错误由下面的 recv 抛
            pass
        try:
            return self._sock.recv(READ_CHUNK)
        except OSError as exc:
            if _is_timeout(exc):
                raise FetchError(f"deadline exceeded while {stage}", url=self.url,
                                 blocked=True) from exc
            raise FetchError(f"network blocked: {type(exc).__name__}: {exc}", url=self.url,
                             blocked=True) from exc

    def _fill(self, stage: str, limit: int) -> bool:
        """再读一块进缓冲；对端关闭返回 False。超过 ``limit`` 视为坏响应，直接失败。"""
        chunk = self._recv(stage)
        if not chunk:
            self._eof = True
            return False
        if len(self._buffer) + len(chunk) > limit:
            raise FetchError(f"response exceeds {limit} bytes while {stage}", url=self.url)
        self._buffer += chunk
        return True

    def _take(self, amount: int, stage: str) -> bytes:
        while not self._buffer:
            if self._eof or not self._fill(stage, MAX_BODY_BYTES):
                return b""
        data = self._buffer[:amount]
        self._buffer = self._buffer[amount:]
        return data

    def _read_line(self, stage: str, limit: int) -> bytes | None:
        """读一行 ``\\r\\n`` 结尾的文本（chunk 头/trailer）；长度有上限、有期限。"""
        while b"\r\n" not in self._buffer:
            if len(self._buffer) > limit:
                raise FetchError(f"line exceeds {limit} bytes while {stage}", url=self.url)
            if self._eof or not self._fill(stage, MAX_HEADER_BYTES):
                return None
        line, _, self._buffer = self._buffer.partition(b"\r\n")
        return line

    def _expect_crlf(self) -> None:
        while len(self._buffer) < 2:
            if self._eof or not self._fill("reading chunk terminator", MAX_BODY_BYTES):
                raise FetchError("truncated chunked body", url=self.url)
        if not self._buffer.startswith(b"\r\n"):
            raise FetchError("malformed chunk terminator", url=self.url)
        self._buffer = self._buffer[2:]

    def _skip_trailers(self) -> None:
        for _ in range(20):
            line = self._read_line("reading trailer", MAX_HEADER_BYTES)
            if not line:
                return
        raise FetchError("too many trailer lines", url=self.url)

    # -- 响应头 -----------------------------------------------------------
    def read_head(self) -> None:
        """读到 ``\\r\\n\\r\\n`` 为止，逐字节有限、逐次核对剩余预算。"""
        while b"\r\n\r\n" not in self._buffer:
            if len(self._buffer) > MAX_HEADER_BYTES:
                raise FetchError(f"response header exceeds {MAX_HEADER_BYTES} bytes", url=self.url)
            if self._eof or not self._fill("reading response header", MAX_HEADER_BYTES):
                raise FetchError("connection closed before response header", url=self.url,
                                 blocked=True)
        head, _, self._buffer = self._buffer.partition(b"\r\n\r\n")
        lines = head.split(b"\r\n")
        if len(lines) > MAX_HEADER_LINES:
            raise FetchError(f"response header has more than {MAX_HEADER_LINES} lines",
                             url=self.url)
        match = _STATUS_LINE.match(lines[0])
        if not match:
            raise FetchError("malformed status line", url=self.url, blocked=True)
        self.status = int(match.group(1))
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if b":" not in line:
                continue
            name, _, value = line.partition(b":")
            key = name.strip().decode("latin-1").lower()
            if key and key not in headers:
                headers[key] = value.strip().decode("latin-1")
        self.headers = headers
        self._chunked = "chunked" in headers.get("transfer-encoding", "").lower()
        if not self._chunked:
            length = headers.get("content-length", "").strip()
            if length:
                if not length.isdigit():
                    raise FetchError("malformed content-length", url=self.url)
                size = int(length)
                if size > MAX_BODY_BYTES:
                    raise FetchError(f"body exceeds {MAX_BODY_BYTES} bytes", url=self.url)
                self._remaining_body = size

    # -- 正文 -------------------------------------------------------------
    def _read_chunked(self, amount: int) -> bytes:
        out = bytearray()
        while len(out) < amount and not self._chunks_done:
            if self._chunk_left == 0:
                line = self._read_line("reading chunk size", MAX_CHUNK_LINE_BYTES)
                if line is None:
                    raise FetchError("truncated chunked body", url=self.url)
                size_text = line.split(b";", 1)[0].strip()
                if not _CHUNK_SIZE_LINE.fullmatch(size_text):
                    raise FetchError("malformed chunk size", url=self.url)
                size = int(size_text, 16)
                if size == 0:
                    self._chunks_done = True
                    self._skip_trailers()
                    break
                if size > MAX_BODY_BYTES:
                    raise FetchError(f"body exceeds {MAX_BODY_BYTES} bytes", url=self.url)
                self._chunk_left = size
            take = min(amount - len(out), self._chunk_left)
            data = self._take(take, "reading chunk body")
            if not data:
                raise FetchError("truncated chunked body", url=self.url)
            out += data
            self._chunk_left -= len(data)
            if self._chunk_left == 0:
                self._expect_crlf()
        return bytes(out)

    def _read_sized(self, amount: int) -> bytes:
        if self._remaining_body is None:  # 没有 Content-Length：读到 EOF 为止
            return self._take(amount, "reading body")
        want = min(amount, self._remaining_body)
        if want <= 0:
            return b""
        filled = bytearray()
        while len(filled) < want:  # 一次 recv 只到几字节也要装满请求量（每次 recv 都有期限）
            piece = self._take(want - len(filled), "reading body")
            if not piece:
                break
            filled += piece
        self._remaining_body -= len(filled)
        if len(filled) < want:
            # 对端在 Content-Length 之前断开：宁可报错，也不把半截页面当完整页面解析
            raise FetchError(f"truncated body: {len(filled)} of {want} bytes", url=self.url)
        return bytes(filled)

    def read(self, amount: int | None = None) -> bytes:
        if amount is None:
            chunks: list[bytes] = []
            total = 0
            while True:
                piece = self.read(READ_CHUNK)
                if not piece:
                    return b"".join(chunks)
                total += len(piece)
                if total > MAX_BODY_BYTES:
                    raise FetchError(f"body exceeds {MAX_BODY_BYTES} bytes", url=self.url)
                chunks.append(piece)
        if amount <= 0:
            return b""
        if self._chunked:
            return self._read_chunked(amount)
        return self._read_sized(amount)

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass

    def __enter__(self) -> _SocketResponse:
        return self

    def __exit__(self, *exc: object) -> bool:
        self.close()
        return False


def _request_bytes(hop: _Hop) -> bytes:
    """写死的 HTTP/1.1 请求：不发 Cookie、不要压缩、连接用完即关（读到 EOF 也能收尾）。

    额外请求头只来自 :attr:`_Hop.headers`（已在 :func:`_header_pairs` 里校验过名字与值），
    位置固定在默认头之后、空行之前；默认路径（无条件请求）与旧字节完全一致。
    """
    lines = [
        f"GET {hop.target} HTTP/1.1",
        f"Host: {hop.host}",
        f"User-Agent: {_USER_AGENT}",
        "Accept: */*",
        "Accept-Encoding: identity",
        "Connection: close",
        *(f"{name}: {value}" for name, value in hop.headers),
        "",
        "",
    ]
    return "\r\n".join(lines).encode("latin-1")


def _open_response(hop: _Hop, *, deadline: float) -> Any:
    """唯一的出网口（测试替换这里，永不外网）：只用已校验 IP 建连，域名仅供 SNI/Host。

    连接、发请求、读响应头都在**同一个绝对期限**下：每个 socket 操作前把超时压到剩余
    预算，慢速回传无法把这一步拖过期限；某地址超期就整体失败，不会再试下一个地址。
    """
    failures: list[str] = []
    for address in hop.addresses:
        remaining = deadline - _monotonic()
        if remaining <= 0:
            raise FetchError("deadline exceeded before connect", url=hop.url, blocked=True)
        connection = _PinnedHTTPSConnection(
            hop.host, address=address, port=hop.port, timeout=max(0.001, remaining)
        )
        try:
            connection.connect()
            sock = connection.sock
            if sock is None:
                raise OSError("no socket after connect")
            remaining = deadline - _monotonic()
            if remaining <= 0:
                raise FetchError("deadline exceeded before request", url=hop.url, blocked=True)
            sock.settimeout(max(0.001, remaining))
            sock.sendall(_request_bytes(hop))
            response = _SocketResponse(hop.url, sock, deadline=deadline)
            connection.sock = None  # 所有权转给 response，随它一起关
            try:
                response.read_head()
            except BaseException:
                response.close()
                raise
            return response
        except FetchError:
            connection.close()
            raise
        except (OSError, http.client.HTTPException) as exc:
            connection.close()
            failures.append(f"{address} {type(exc).__name__}")
    raise FetchError(
        f"connect failed: {hop.host} ({', '.join(failures) or 'no address'})",
        url=hop.url, blocked=True,
    )


def _monotonic() -> float:
    return time.monotonic()


def _read_body(response: Any, deadline: float, url: str) -> bytes:
    """分块读；每块前核对总墙钟，正文实际读取的期限由 :class:`_SocketResponse` 按次收紧密。

    这一层保留自己的期限检查，是因为 ``_open_response`` 可以被注入假的响应对象（测试/离线），
    那时没有 socket 可收紧，只能靠这里的检查兜底。
    """
    chunks: list[bytes] = []
    total = 0
    while True:
        remaining = deadline - _monotonic()
        if remaining <= 0:
            raise FetchError("deadline exceeded while reading body", url=url, blocked=True)
        chunk = response.read(READ_CHUNK)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_BODY_BYTES:
            raise FetchError(f"body exceeds {MAX_BODY_BYTES} bytes", url=url)
        chunks.append(chunk)
    return b"".join(chunks)


@dataclass(frozen=True)
class HttpResponse:
    """一次 GET 的结果（含非 2xx）：状态码、响应头（名字小写）、已解码正文。"""

    url: str
    status: int
    headers: Mapping[str, str]
    body: str
    hops: int

    def header(self, name: str, default: str = "") -> str:
        return str(self.headers.get(str(name).lower(), default))


def http_get(
    url: str,
    *,
    headers: Mapping[str, Any] | None = None,
    timeout: float = TIMEOUT_SECONDS,
    read_error_body: bool = True,
) -> HttpResponse:
    """GET 一个白名单 https 地址，返回状态码/响应头/正文；**非 2xx 也照实返回**。

    与 :func:`http_fetch` 共用同一条传输路径（白名单、每跳 IP 校验、5 MB/20 s 硬期限、
    自己解析响应头与正文）。区别只在此函数不把 4xx/5xx/304 当成异常——条件请求
    （``If-None-Match`` → 304）和限额应答（403/429 + ``Retry-After``）都要读头。

    ``headers`` 是调用方附加的请求头，经 :func:`_header_pairs` 校验；跨主机跳转时整组丢弃，
    不把条件头/任何调用方头带给另一个主机。

    ``read_error_body=False`` 时非 2xx 直接抛 :class:`FetchError`、不读正文：
    :func:`http_fetch` 用它保持「错误响应不下载 5 MB 垃圾」的旧行为。
    """
    budget = max(0.1, float(timeout))
    deadline = _monotonic() + budget
    current = str(url or "")
    extra = _header_pairs(headers)
    hops = 0
    origin_host = (urllib.parse.urlsplit(current).hostname or "").lower()
    while True:
        hop = _resolve_hop(current, headers=extra)
        remaining = deadline - _monotonic()
        if remaining <= 0:
            raise FetchError("deadline exceeded before request", url=url, blocked=True)
        try:
            with _open_response(hop, deadline=deadline) as response:
                status = int(getattr(response, "status", 0) or 0)
                raw_headers = getattr(response, "headers", None)
                headers_out: dict[str, str] = {}
                if raw_headers is not None:
                    for name, value in dict(raw_headers).items():
                        headers_out[str(name).strip().lower()] = str(value).strip()
                if status not in _REDIRECT_CODES:
                    if not read_error_body and not 200 <= status < 300:
                        # 403/429 与 5xx 都带着"过一会儿再来"的信息：Retry-After 是
                        # 供应商明确给的等待秒数，丢掉它就会立刻去打下一个源、把
                        # 限流当成"这个源没数据"。调用方据此退避而不是放弃。
                        raise FetchError(
                            f"http {status}",
                            url=url,
                            retry_after=_retry_after_seconds(headers_out),
                            retryable=status == 429 or status >= 500,
                        )
                    body = _read_body(response, deadline, url)
                    return HttpResponse(
                        url=hop.url,
                        status=status,
                        headers=headers_out,
                        body=body.decode(_charset(headers_out.get("content-type", "")), "replace"),
                        hops=hops,
                    )
                location = str(headers_out.get("location") or "").strip()
                source_url = hop.url
        except FetchError:
            raise
        except (ssl.SSLError, TimeoutError, OSError) as exc:
            raise FetchError(f"network blocked: {type(exc).__name__}: {exc}", url=url,
                             blocked=True) from exc
        except http.client.HTTPException as exc:
            raise FetchError(f"http protocol error: {type(exc).__name__}", url=url) from exc
        if not location:
            raise FetchError(f"http {status}", url=url)
        hops += 1
        if hops > MAX_REDIRECTS:
            raise FetchError(f"too many redirects (>{MAX_REDIRECTS})", url=url, blocked=True)
        # 每一跳都重新过白名单与目标 IP（下一轮 _resolve_hop）：跳到白名单外/内网地址直接 blocked
        target = _check_url(urllib.parse.urljoin(source_url, location))
        if (urllib.parse.urlsplit(target).hostname or "").lower() != origin_host:
            extra = ()
        current = target


def http_fetch(url: str, *, timeout: float = TIMEOUT_SECONDS) -> str:
    """GET 一个白名单 https 地址，返回文本。失败一律抛 :class:`FetchError`。

    ``timeout`` 是**整次抓取的总墙钟期限**（含跳转、连接、TLS、响应头与逐块读），不是单次
    socket 超时：底层每个 ``recv`` 前都把超时压到剩余预算，慢速滴字节拖不过期限。
    每一跳都是「解析一次 → 校验全部地址 → 只用这些 IP 建连」，解析与建连之间不再查 DNS。
    """
    response = http_get(url, timeout=timeout, read_error_body=False)
    if not 200 <= response.status < 300:
        raise FetchError(f"http {response.status}", url=url)
    return response.body


Fetch = Callable[[str], str]


# ---------------------------------------------------------------------------
# 解析工具
# ---------------------------------------------------------------------------

def _bounded_json_value(
    text: str,
    index: int,
    budget: list[int],
    depth: int = 0,
    truncated: list[bool] | None = None,
    end_limit: int | None = None,
) -> tuple[Any, int]:
    decoder = json.JSONDecoder()
    if truncated is None:
        truncated = [False]
    while index < len(text) and text[index].isspace():
        index += 1
    if index >= len(text):
        raise ValueError("empty json")
    if depth >= MAX_JSON_DEPTH:
        raise ValueError(f"json nesting exceeds {MAX_JSON_DEPTH}")
    opening = text[index]
    if opening not in "[{":
        if end_limit is not None and index > end_limit:
            raise ValueError("json value exceeds scanned array boundary")
        value, end = decoder.raw_decode(text, index)
        if end_limit is not None and end > end_limit:
            raise ValueError("json value exceeds scanned array boundary")
        return value, end
    closing = "]" if opening == "[" else "}"
    is_array = opening == "["
    result: Any = [] if is_array else {}
    index += 1
    count = 0
    while True:
        while index < len(text) and text[index].isspace():
            index += 1
        if end_limit is not None and index >= end_limit:
            truncated[0] = True
            return result, end_limit
        if index >= len(text):
            raise ValueError("unbalanced json container")
        if text[index] == closing:
            return result, index + 1
        limit = MAX_SOURCE_ROWS if is_array else MAX_JSON_OBJECT_FIELDS
        if count >= limit:
            label = "row" if is_array else "object field"
            _note("json.rows", limit,
                  f"{label} limit {limit} reached; remaining values truncated")
            truncated[0] = True
            return result, end_limit if end_limit is not None else len(text)
        if budget[0] >= MAX_JSON_VALUES:
            _note("json.values", MAX_JSON_VALUES,
                  f"value limit {MAX_JSON_VALUES} reached; remaining values truncated")
            truncated[0] = True
            return result, end_limit if end_limit is not None else len(text)
        if is_array:
            budget[0] += 1
            value, index = _bounded_json_value(
                text, index, budget, depth + 1, truncated, end_limit
            )
            result.append(value)
            if truncated[0]:
                return result, end_limit if end_limit is not None else len(text)
        else:
            if text[index] != '"':
                raise ValueError("json object key is not a string")
            key_start = index
            key_scan = index + 1
            escaped = False
            while key_scan < len(text):
                if end_limit is not None and key_scan >= end_limit:
                    raise ValueError("json object key exceeds scanned array boundary")
                char = text[key_scan]
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    if key_scan - key_start - 1 > MAX_JSON_KEY_LENGTH:
                        _note("json.key", key_scan - key_start - 1,
                              f"key length limit {MAX_JSON_KEY_LENGTH} reached")
                        raise ValueError("json object key too long")
                    break
                if key_scan - key_start > MAX_JSON_KEY_LENGTH:
                    _note("json.key", key_scan - key_start,
                          f"key length limit {MAX_JSON_KEY_LENGTH} reached")
                    raise ValueError("json object key too long")
                key_scan += 1
            else:
                raise ValueError("unterminated json object key")
            key, index = decoder.raw_decode(text, key_start)
            if index != key_scan + 1 or (end_limit is not None and index > end_limit):
                raise ValueError("json object key exceeds scanned array boundary")
            while index < len(text):
                if end_limit is not None and index >= end_limit:
                    raise ValueError("json object key exceeds scanned array boundary")
                if not text[index].isspace():
                    break
                index += 1
            if index >= len(text) or text[index] != ":":
                raise ValueError("expected colon in json object")
            budget[0] += 1
            value, index = _bounded_json_value(
                text, index + 1, budget, depth + 1, truncated, end_limit
            )
            result[key] = value
            if truncated[0]:
                return result, end_limit if end_limit is not None else len(text)
        count += 1
        while index < len(text) and text[index].isspace():
            index += 1
        if index < len(text) and text[index] == ",":
            index += 1
            while index < len(text) and text[index].isspace():
                index += 1
            if index < len(text) and text[index] == closing:
                raise ValueError("trailing comma in json container")
            continue
        if index < len(text) and text[index] == closing:
            return result, index + 1
        raise ValueError("expected separator in json container")


def _json_body(body: str) -> Any:
    try:
        truncated = [False]
        value, end = _bounded_json_value(body, 0, [0], truncated=truncated)
        if not truncated[0] and body[end:].strip():
            raise ValueError("trailing json data")
        return value
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError(f"not json: {type(exc).__name__}") from exc


def _scan_array(text: str, anchor: str) -> list[Any]:
    """从 ``anchor``（形如 ``"initialModels":``）后面扫出平衡的 JSON 数组。"""
    start = text.find(anchor)
    if start < 0:
        raise ValueError(f"anchor not found: {anchor}")
    index = start + len(anchor)
    depth = 0
    in_string = False
    escaped = False
    for position in range(index, len(text)):
        char = text[position]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                budget = [0]
                truncated = [False]
                value, end = _bounded_json_value(
                    text, index, budget, truncated=truncated, end_limit=position + 1
                )
                if end > position + 1 or (not truncated[0] and end != position + 1):
                    raise ValueError("invalid json array suffix")
                return value
    raise ValueError("unbalanced json array")


_RSC_ANCHOR = 'self.__next_f.push([1,'


def _json_string_end(text: str, start: int) -> int:
    """从 ``text[start]`` 的引号开始找配对的收尾引号下标；未闭合返回 -1。线性。"""
    escaped = False
    for index in range(start + 1, len(text)):
        char = text[index]
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == '"':
            return index
    return -1


def _rsc_payload(body: str) -> str:
    """Next.js App Router 的 RSC 分片：把 ``self.__next_f.push([1,"..."])`` 拼回来。

    旧正则 ``"(?:[^"\\\\]|\\\\.)*"`` 在「大量 anchor 但没有收尾引号」的页面上，每个起点
    都会扫到正文末尾（平方级）。这里逐个 anchor 前进、找到字符串末尾就跳过，整体单遍。
    """
    parts: list[str] = []
    position = 0
    while len(parts) < MAX_RSC_PARTS:
        anchor = body.find(_RSC_ANCHOR, position)
        if anchor < 0:
            break
        quote = anchor + len(_RSC_ANCHOR)
        position = quote
        if body[quote:quote + 1] != '"':
            continue
        end = _json_string_end(body, quote)
        if end < 0:
            break  # 没有收尾引号：后面全是坏数据，不再重扫
        position = end + 1
        try:
            parts.append(json.loads(body[quote:end + 1]))
        except ValueError:
            continue
    return "".join(parts)


def _strip_tags(fragment: str) -> str:
    """线性去标签（不用 ``re.sub(r"<[^>]+>")``：大量 ``<`` 无 ``>`` 时是平方级）。"""
    pieces: list[str] = []
    position = 0
    length = len(fragment)
    while position < length:
        opening = fragment.find("<", position)
        if opening < 0:
            pieces.append(fragment[position:])
            break
        if opening > position:
            pieces.append(fragment[position:opening])
        closing = fragment.find(">", opening)
        if closing < 0:  # 未闭合的 '<'：当普通文本留在原处（与旧正则一致）
            pieces.append(fragment[opening:])
            break
        pieces.append(" ")
        position = closing + 1
    text = "".join(pieces)
    text = text.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">").replace("&nbsp;", " ")
    return _WHITESPACE.sub(" ", text).strip()


def _find_tag(text: str, name: str, start: int, *, closing: bool = False) -> int:
    """找下一个 ``<name`` / ``</name`` 的起点；名称后必须是空白、``>`` 或 ``/``。

    只做 ``str.find`` 推进，不回溯；``<tablex`` 这类前缀不会被误配对。
    """
    prefix = f"</{name}" if closing else f"<{name}"
    position = text.find(prefix, start)
    while position >= 0:
        after = position + len(prefix)
        if after >= len(text) or text[after] in " \t\r\n/>":
            return position
        position = text.find(prefix, position + 1)
    return -1


def _iter_blocks(text: str, name: str, *, limit: int = MAX_HTML_ELEMENTS) -> Iterator[str]:
    """按 ``<name>…</name>`` 线性切块，返回含首尾标签的片段。

    旧实现 ``re.findall(r"<table.*?</table>", text, re.S)`` 在「大量重复 ``<table>`` 且
    没有 ``</table>``」的恶意页面上，每个起点都会重扫到正文末尾（平方级，5 MB 就能卡死）。
    这里开始位置只前进：每个字符最多被扫两次，且块数有上限；找不到闭合标签就停，
    不再尝试后面的起点。
    """
    position = 0
    produced = 0
    while produced < limit:
        begin = _find_tag(text, name, position)
        if begin < 0:
            return
        end = _find_tag(text, name, begin + 1, closing=True)
        if end < 0:
            return
        close = text.find(">", end)
        if close < 0:
            return
        produced += 1
        yield text[begin:close + 1]
        position = close + 1


def _tag_inner(block: str, name: str) -> str | None:
    """第一个 ``<name …>`` 的内部 HTML（找不到/未闭合返回 None）；线性。"""
    begin = _find_tag(block, name, 0)
    if begin < 0:
        return None
    opening = block.find(">", begin)
    if opening < 0:
        return None
    closing = _find_tag(block, name, opening + 1, closing=True)
    if closing < 0:
        return None
    return block[opening + 1:closing]


def _iter_cells(row: str, *, limit: int = MAX_TABLE_CELLS) -> Iterator[str]:
    """按 ``<td>``/``<th>`` 线性切出单元格内部 HTML（同样单遍推进、数量有上限）。"""
    position = 0
    produced = 0
    while produced < limit:
        candidates = [(pos, name) for name in ("td", "th")
                      if (pos := _find_tag(row, name, position)) >= 0]
        if not candidates:
            return
        begin, name = min(candidates)
        opening = row.find(">", begin)
        if opening < 0:
            return
        closing = _find_tag(row, name, opening + 1, closing=True)
        if closing < 0:
            return
        produced += 1
        yield row[opening + 1:closing]
        gt = row.find(">", closing)
        position = gt + 1 if gt >= 0 else closing + len(name) + 3


# ---------------------------------------------------------------------------
# 适配器：OpenRouter 价格 / 上下文
# ---------------------------------------------------------------------------

_CN_HINTS = (
    "qwen", "deepseek", "glm", "zhipu", "kimi", "moonshot", "minimax", "doubao", "bytedance",
    "hunyuan", "ernie", "baidu", "baichuan", "internlm", "stepfun", "step-", "yi-", "01-ai",
    "sensetime", "sensechat", "tencent", "alibaba", "xiaomi", "mimo",
)


@_bounded_parser
def _parse_openrouter(body: str, *, url: str, fetched_at: str) -> list[Observation]:
    payload = _json_body(body)
    rows = payload.get("data") if isinstance(payload, Mapping) else payload
    if not isinstance(rows, list):
        raise ValueError("openrouter: data is not a list")
    out: list[Observation] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        name = str(row.get("name") or row.get("id") or "").strip()
        identifier = str(row.get("id") or "").strip()
        if not name:
            continue
        pricing = row.get("pricing") if isinstance(row.get("pricing"), Mapping) else {}
        architecture = row.get("architecture") if isinstance(row.get("architecture"), Mapping) else {}
        inputs = [str(x) for x in (architecture.get("input_modalities") or [])]
        outputs = [str(x) for x in (architecture.get("output_modalities") or [])]
        context = _float(row.get("context_length"), field_name="context_length")
        lowered = f"{identifier} {name}".lower()
        cats = {"chat"}
        if "image" in outputs:
            cats.update(("image_gen", "vision"))
        if "video" in outputs:
            cats.add("video_gen")
        if "audio" in outputs or "speech" in outputs:
            cats.add("tts")
        if "image" in inputs or "video" in inputs:
            cats.add("vision")
        if any(hint in lowered for hint in _CN_HINTS):
            cats.add("chinese")
        published = _date(row.get("created"))
        excerpt = f"{identifier} | {row.get('name')} | ctx={row.get('context_length')} | {architecture.get('modality')}"
        in_price = _float(pricing.get("prompt"), field_name="prompt")
        out_price = _float(pricing.get("completion"), field_name="completion")
        if in_price is not None and in_price >= 0:
            out.append(_obs("openrouter_models", url, fetched_at, model_name=name, metric="price_in_per_mtok",
                            value=in_price * 1_000_000, unit="USD/Mtok", category=cats,
                            published_at=published, excerpt=excerpt, key_hint=identifier))
        if out_price is not None and out_price >= 0:
            out.append(_obs("openrouter_models", url, fetched_at, model_name=name, metric="price_out_per_mtok",
                            value=out_price * 1_000_000, unit="USD/Mtok", category=cats,
                            published_at=published, excerpt=excerpt, key_hint=identifier))
        if context and context > 0:
            out.append(_obs("openrouter_models", url, fetched_at, model_name=name, metric="context_tokens",
                            value=context, unit="tokens", category=cats,
                            published_at=published, excerpt=excerpt, key_hint=identifier))
        image_price = _float(pricing.get("image"), field_name="pricing.image")
        if image_price is not None and image_price > 0:
            out.append(_obs("openrouter_models", url, fetched_at, model_name=name, metric="price_per_image",
                            value=image_price, unit="USD/image", category=cats,
                            published_at=published, excerpt=excerpt, key_hint=identifier))
    return out


# ---------------------------------------------------------------------------
# 适配器：Artificial Analysis（智力指数 / 价格 / 速度 / 上下文）
# ---------------------------------------------------------------------------

_AA_CODING_MARKERS = ("code", "terminal", "swe-bench", "scicode", "briefcase")


def _aa_has_coding_scores(scores: Mapping[str, Any]) -> bool:
    for key in scores:
        lowered = str(key).lower()
        if any(marker in lowered for marker in _AA_CODING_MARKERS):
            return True
    return False


@_bounded_parser
def _parse_artificial_analysis(body: str, *, url: str, fetched_at: str) -> list[Observation]:
    payload = _rsc_payload(body)
    if '"initialModels":[' not in payload:
        raise ValueError("artificial_analysis: initialModels not found in RSC payload")
    models = _scan_array(payload, '"initialModels":')
    if not isinstance(models, list):
        raise ValueError("artificial_analysis: initialModels is not a list")
    scored = [
        row for row in models
        if isinstance(row, Mapping)
        and _float(row.get("intelligenceIndex"), field_name="intelligenceIndex") is not None
    ]
    scored.sort(
        key=lambda row: _float(row.get("intelligenceIndex"), field_name="intelligenceIndex") or 0.0,
        reverse=True,
    )
    ranks = {id(row): position + 1 for position, row in enumerate(scored)}
    out: list[Observation] = []
    for row in models:
        if not isinstance(row, Mapping):
            continue
        name = str(row.get("name") or row.get("shortName") or row.get("slug") or "").strip()
        if not name:
            continue
        scores = row.get("scores") if isinstance(row.get("scores"), Mapping) else {}
        context = _float(row.get("contextWindowTokens"), field_name="contextWindowTokens") or 0
        cats = {"chat"}
        if row.get("isReasoning"):
            cats.add("reasoning")
        if _aa_has_coding_scores(scores):
            cats.add("coding")
        if context >= 200_000:
            cats.add("long_context")
        excerpt = (
            f"{row.get('slug')} | {row.get('shortName')} | creator={row.get('modelCreatorName')} | "
            f"ctx={row.get('contextWindowTokens')} | reasoning={row.get('isReasoning')}"
        )
        index = _float(row.get("intelligenceIndex"), field_name="intelligenceIndex")
        if index is not None:
            out.append(_obs("artificial_analysis", url, fetched_at, model_name=name,
                            metric="intelligence_index", value=index, unit="index",
                            category=cats, rank=ranks.get(id(row)), excerpt=excerpt,
                            key_hint=row.get("slug")))
        for metric, field, unit in (
            ("price_in_per_mtok", "price1mInputTokens", "USD/Mtok"),
            ("price_out_per_mtok", "price1mOutputTokens", "USD/Mtok"),
            ("tokens_per_s", "medianOutputTokensPerSecond", "tokens/s"),
            ("context_tokens", "contextWindowTokens", "tokens"),
        ):
            number = _float(row.get(field), field_name=str(field))
            if number is not None and number > 0:
                out.append(_obs("artificial_analysis", url, fetched_at, model_name=name,
                                metric=metric, value=number, unit=unit, category=cats,
                                excerpt=excerpt, key_hint=row.get("slug")))
    return out


# ---------------------------------------------------------------------------
# 适配器：SWE-bench
# ---------------------------------------------------------------------------

def _script_by_id(body: str, element_id: str) -> str | None:
    """取 ``<script … id="element_id" …>…</script>`` 的内容。

    旧实现用 ``<script[^>]+id="leaderboard-data"[^>]*>(.*?)</script>``：页面上出现多个
    同名起始标签而没有闭合 ``</script>`` 时，每个起点都扫到末尾（平方级）。这里
    ``id=`` → ``>`` → ``</script`` 三段只前进，找不到闭合就当没有。
    """
    needle = f'id="{element_id}"'
    position = body.find(needle)
    if position < 0:
        return None
    opening = body.find(">", position)
    if opening < 0:
        return None
    closing = _find_tag(body, "script", opening + 1, closing=True)
    if closing < 0:
        return None
    return body[opening + 1:closing]


@_bounded_parser
def _parse_swebench(body: str, *, url: str, fetched_at: str) -> list[Observation]:
    payload = _script_by_id(body, "leaderboard-data")
    if payload is None:
        raise ValueError("swebench: leaderboard-data script not found")
    suites = _json_body(payload)
    if not isinstance(suites, list):
        raise ValueError("swebench: leaderboard-data is not a list")
    out: list[Observation] = []
    for suite in suites:
        if not isinstance(suite, Mapping):
            continue
        suite_name = str(suite.get("name") or "")
        results = [row for row in (suite.get("results") or []) if isinstance(row, Mapping)]
        scored = [row for row in results if _float(row.get("resolved"), field_name="resolved") is not None]
        scored.sort(key=lambda row: _float(row.get("resolved"), field_name="resolved") or 0.0,
                    reverse=True)
        seen: set[str] = set()
        rank = 0
        for row in scored:
            name = str(row.get("model_display") or row.get("name") or "").strip()
            resolved = _float(row.get("resolved"), field_name="resolved")
            if not name or resolved is None:
                continue
            tags = row.get("tags") if isinstance(row.get("tags"), list) else []
            key_hint = next(
                (str(tag).split(":", 1)[1].strip() for tag in tags
                 if str(tag).startswith("Model:")),
                None,
            )
            key = model_key(key_hint or name)
            # 同一模型可能因 agent/尝试次数不同出现多次：按 resolved 降序，只留最好的那条。
            if not key or key in seen:
                continue
            seen.add(key)
            rank += 1
            excerpt = (
                f"{suite_name} | {row.get('agent')} | {row.get('model_org')} | "
                f"{resolved}% | {row.get('date')}"
            )
            out.append(_obs("swebench", url, fetched_at, model_name=name, metric="swe_bench_pct",
                            value=resolved, unit="percent", category=("coding", "agent"),
                            published_at=row.get("date"), rank=rank,
                            excerpt=excerpt, key_hint=key_hint))
    return out


# ---------------------------------------------------------------------------
# 适配器：Aider polyglot
# ---------------------------------------------------------------------------

_ROW_ID = re.compile(r'id="(main-row|details)-(\d+)"')
_AIDER_DATE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_AIDER_MODEL = re.compile(r"--model(?:=|\s+)(\S+)")


def _aider_published(detail: str) -> str | None:
    """详情行 ``<li><strong>Dirname :</strong> 2025-08-23-…</li>`` 里的日期。

    旧实现用 ``Dirname\\s*:?\\s*</strong>…`` 正则在整段 HTML 上搜索；改成先线性切 ``<li>``
    再比对文本前缀，结构变化时宁可不给日期。
    """
    for item in _iter_blocks(detail, "li", limit=40):
        text = _strip_tags(item)
        if not text.startswith("Dirname"):
            continue
        match = _AIDER_DATE.match(text[len("Dirname"):].lstrip(" :："))
        if match:
            return f"{match.group(1)}-{match.group(2)}-{match.group(3)}"
    return None


@_bounded_parser
def _parse_aider(body: str, *, url: str, fetched_at: str) -> list[Observation]:
    main_rows: list[tuple[str, str]] = []
    details: dict[str, str] = {}
    for row in _iter_blocks(body, "tr", limit=MAX_TABLE_ROWS * 2):
        opening = row.find(">")
        open_tag = row[:opening + 1] if opening >= 0 else row
        match = _ROW_ID.search(open_tag)
        if not match:
            continue
        kind, index = match.group(1), match.group(2)
        if kind == "main-row":
            main_rows.append((index, row))
        else:
            details[index] = row
    rows: list[tuple[str, float, str | None, str | None]] = []
    for index, fragment in main_rows:
        spans = [_strip_tags(span) for span in _iter_blocks(fragment, "span", limit=8)]
        if len(spans) < 2:
            continue
        name = spans[0]
        percent = _float(spans[1], field_name="pct_correct")
        if not name or percent is None:
            continue
        published = _aider_published(details.get(index, ""))
        key_hint = None
        command = _tag_inner(fragment, "code")
        if command:
            text = _strip_tags(command)
            if "--model" in text:
                # ``aider --model openai/gpt-5 --edit-format ...``：只取紧跟 --model 的那一个
                # token，否则后面的参数会被拼进模型名，键就永远对不上。
                argument = _AIDER_MODEL.search(text)
                if argument:
                    key_hint = argument.group(1).strip("\"'“”").strip("\\") or None
        rows.append((name, percent, published, key_hint))
    rows.sort(key=lambda item: item[1], reverse=True)
    out: list[Observation] = []
    seen: set[str] = set()
    for name, percent, published, key_hint in rows:
        key = model_key(key_hint or name)
        # 同一模型在榜上常有多档（high/medium/…）。按分数降序取第一条＝该模型最好成绩，
        # 只留一条，避免下游拿到同一模型两个不同的分数。
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(_obs("aider_polyglot", url, fetched_at, model_name=name,
                        metric="aider_polyglot_pct", value=percent, unit="percent",
                        category=("coding",), published_at=published, rank=len(out) + 1,
                        excerpt=f"aider polyglot | {name} | {percent}% | {published or ''}",
                        key_hint=key_hint))
    return out


# ---------------------------------------------------------------------------
# 适配器：LiveBench（CSV）
# ---------------------------------------------------------------------------

#: LiveBench 的任务列 → 本模块允许的类别。官方 6 个类别在这里收敛成 3 个：
#: math / data_analysis 归 reasoning，language 归 chat（不新造类别，下游更好用）。
_LIVEBENCH_CATEGORY_TASKS = {
    "coding": ("code_completion", "code_generation", "python", "javascript", "typescript"),
    "reasoning": (
        "math_comp", "olympiad", "AMPS_Hard",
        "zebra_puzzle", "spatial", "logic_with_navigation", "theory_of_mind",
        "connections", "consecutive_events",
        "tablejoin", "tablereformat", "plot_unscrambling",
    ),
    "chat": ("paraphrase", "summarize", "story_generation", "typos", "simplify",
             "integrals_with_game"),
}


_LIVEBENCH_TASKS = frozenset(
    task for tasks in _LIVEBENCH_CATEGORY_TASKS.values() for task in tasks
)


def _livebench_published(url: str) -> str | None:
    match = re.search(r"table_(\d{4})_(\d{2})_(\d{2})\.csv", url)
    return f"{match.group(1)}-{match.group(2)}-{match.group(3)}" if match else None


def _skip_csv_record(body: str, index: int) -> int:
    quoted = False
    while index < len(body):
        char = body[index]
        if char == '"':
            if quoted and index + 1 < len(body) and body[index + 1] == '"':
                index += 2
                continue
            quoted = not quoted
        elif char == chr(13) and not quoted:
            return index + 2 if index + 1 < len(body) and body[index + 1] == chr(10) else index + 1
        elif char == chr(10) and not quoted:
            return index + 1
        index += 1
    return index


def _bounded_csv_body(body: str) -> str:
    if len(body.encode("utf-8")) > MAX_CSV_BODY_BYTES:
        body = body.encode("utf-8")[:MAX_CSV_BODY_BYTES].decode("utf-8", errors="ignore")
        _note("csv.bytes", MAX_CSV_BODY_BYTES,
              f"body byte limit {MAX_CSV_BODY_BYTES} reached; remaining input truncated")
    if not body.count(chr(10)) and not body.count('"') and body.count(",") >= MAX_CSV_COLUMNS:
        position = -1
        for _ in range(MAX_CSV_COLUMNS - 1):
            position = body.find(",", position + 1)
        _note("csv.columns", MAX_CSV_COLUMNS,
              f"column limit {MAX_CSV_COLUMNS} reached; remaining fields truncated")
        return body[:position] + chr(10)
    output = io.StringIO()
    quoted = False
    fields = 1
    records = 0
    record_has_content = False
    index = 0
    while index < len(body):
        char = body[index]
        if char == chr(13):
            if index + 1 < len(body) and body[index + 1] == chr(10):
                index += 1
            char = chr(10)
        if char == '"':
            if quoted and index + 1 < len(body) and body[index + 1] == '"':
                output.write('""')
                record_has_content = True
                index += 2
                continue
            quoted = not quoted
        if char == "," and not quoted:
            fields += 1
            if fields > MAX_CSV_COLUMNS:
                _note("csv.columns", MAX_CSV_COLUMNS,
                      f"column limit {MAX_CSV_COLUMNS} reached; remaining fields truncated")
                index = _skip_csv_record(body, index + 1)
                output.write(chr(10))
                records += int(record_has_content)
                record_has_content = False
                fields = 1
                if records >= MAX_SOURCE_ROWS + 1 and index < len(body):
                    _note("csv.rows", MAX_SOURCE_ROWS,
                          f"row limit {MAX_SOURCE_ROWS} reached; remaining rows truncated")
                    break
                continue
        output.write(char)
        if char == chr(10) and not quoted:
            records += int(record_has_content)
            record_has_content = False
            fields = 1
            if records >= MAX_SOURCE_ROWS + 1 and index + 1 < len(body):
                _note("csv.rows", MAX_SOURCE_ROWS,
                      f"row limit {MAX_SOURCE_ROWS} reached; remaining rows truncated")
                break
        elif char != chr(10) or quoted:
            record_has_content = True
        index += 1
    return output.getvalue()


@_bounded_parser
def _parse_livebench(body: str, *, url: str, fetched_at: str) -> list[Observation]:
    reader = csv.DictReader(io.StringIO(_bounded_csv_body(body)))
    if not reader.fieldnames:
        raise ValueError("livebench: empty csv")
    columns = [name for name in reader.fieldnames if name in _LIVEBENCH_TASKS]
    ignored = [name for name in reader.fieldnames
               if name and name != "model" and name not in _LIVEBENCH_TASKS]
    if ignored:
        # 新增/未知任务列不参与聚合：否则它会稀释总分，越界值还能互相抵消伪造出合法总分。
        _note("livebench.columns", ", ".join(sorted(ignored)[:5]), "unknown task column ignored")
    published = _livebench_published(url)
    rows: list[tuple[str, dict[str, float], float]] = []
    for row_index, row in enumerate(reader):
        if row_index >= MAX_SOURCE_ROWS:
            _note("livebench.rows", MAX_SOURCE_ROWS,
                  f"row limit {MAX_SOURCE_ROWS} reached; remaining rows truncated")
            break
        name = str(row.get("model") or "").strip()
        if not name:
            continue
        values: dict[str, float] = {}
        for column in columns:
            number = _float(row.get(column), field_name=str(column))
            if number is None:
                continue
            if not 0.0 <= number <= 100.0:
                # 先按任务校验再聚合：200 与 -100 不能互相抵消成 50。
                _note(f"livebench.{column}", number, "out of range 0..100")
                continue
            values[column] = number
        if not values:
            continue
        overall = sum(values.values()) / len(values)
        rows.append((name, values, overall))
    rows.sort(key=lambda item: item[2], reverse=True)
    out: list[Observation] = []
    for position, (name, values, overall) in enumerate(rows, start=1):
        excerpt = f"livebench {published or ''} | {name} | overall={overall:.2f}"
        out.append(_obs("livebench", url, fetched_at, model_name=name,
                        metric="livebench_overall_pct", value=overall, unit="percent",
                        category=("chat", "reasoning", "coding"), published_at=published,
                        rank=position, excerpt=excerpt))
        for category, tasks in _LIVEBENCH_CATEGORY_TASKS.items():
            picked = [values[task] for task in tasks if task in values]
            if not picked:
                continue
            out.append(_obs("livebench", url, fetched_at, model_name=name,
                            metric="livebench_pct", value=sum(picked) / len(picked), unit="percent",
                            category=(category,), published_at=published, rank=position,
                            excerpt=f"livebench {published or ''} | {name} | {category} | "
                                    f"{sum(picked)/len(picked):.2f}%"))
    return out


# ---------------------------------------------------------------------------
# 适配器：DeepSeek 官方价格（人民币）
# ---------------------------------------------------------------------------

_MONEY = re.compile(r"(\d+(?:\.\d+)?)\s*元")


@_bounded_parser
def _parse_deepseek(body: str, *, url: str, fetched_at: str) -> list[Observation]:
    for table in _iter_blocks(body, "table", limit=MAX_TABLE_BLOCKS):
        rows = [[_strip_tags(cell) for cell in _iter_cells(row)]
                for row in _iter_blocks(table, "tr", limit=MAX_TABLE_ROWS)]
        header = next((row for row in rows if row and row[0].startswith("模型")), None)
        if not header or len(header) < 2:
            continue
        names = [re.sub(r"\(\d+\)$", "", name).strip() for name in header[1:]]
        if not names:
            continue
        prices: dict[tuple[str, str], list[float]] = {}
        label = ""
        for row in rows:
            if not row:
                continue
            if row[0].startswith("百万tokens") or row[0].startswith("百万 tokens"):
                label, cells = row[0], row[1:]
            elif len(row) > 1 and row[1].startswith("百万tokens"):
                label, cells = row[1], row[2:]
            else:
                cells = row[1:]
            if not label:
                continue
            window = "peak" if row[0].startswith("高峰") else "offpeak"
            numbers = [float(match) for cell in cells for match in _MONEY.findall(cell)]
            if numbers:
                prices[(label, window)] = numbers
        out: list[Observation] = []
        for metric, needle in (("price_in_per_mtok", "缓存未命中"), ("price_out_per_mtok", "输出")):
            for label, window in list(prices):
                if needle not in label or window != "peak":
                    continue
                numbers = prices[(label, window)]
                for index, name in enumerate(names):
                    if index >= len(numbers):
                        break
                    out.append(_obs("deepseek_pricing", url, fetched_at, model_name=name,
                                    metric=metric, value=numbers[index], unit="CNY/Mtok",
                                    category=("chat", "reasoning"),
                                    excerpt=f"deepseek 官方价 | {name} | {label} | 高峰 | {numbers[index]}元/百万tokens"))
        if out:
            return out
    raise ValueError("deepseek: pricing table not found")


# ---------------------------------------------------------------------------
# 适配器：MiniMax 官方价格（人民币）
# ---------------------------------------------------------------------------

def _price_tokens(cell: str) -> list[float]:
    """把一个价格单元格拆成「完整数字 token」，混杂文本不再被截出数字。

    旧实现 ``re.findall(r"(\\d+(?:\\.\\d+)?)(?=\\s|元|$)")`` 会从 ``1e-3`` 里截出 ``3``、
    把 ``-4.20`` 读成 ``4.20``、把 ``abc12`` 读成 ``12``。这里按空白切词，先去掉币种前缀
    （页面上确实有 ``¥5.80``）与 ``元`` 后缀，再让 ``_float`` 整条匹配；不合语法的 token
    直接跳过，绝不删字符硬转。
    """
    numbers: list[float] = []
    for token in cell.split():
        candidate = token.split("元", 1)[0].lstrip("¥￥$€")
        number = _float(candidate, field_name="price")
        if number is not None:
            numbers.append(number)
    return numbers


@_bounded_parser
def _parse_minimax(body: str, *, url: str, fetched_at: str) -> list[Observation]:
    out: list[Observation] = []
    seen: set[tuple[str, str]] = set()
    for table_index, table in enumerate(_iter_blocks(body, "table", limit=MAX_TABLE_BLOCKS), start=1):
        plain = _strip_tags(table)
        if "输入价格" not in plain or "输出价格" not in plain:
            continue
        for row in _iter_blocks(table, "tr", limit=MAX_TABLE_ROWS):
            cells = [_strip_tags(cell) for cell in _iter_cells(row)]
            if len(cells) < 3:
                continue
            raw_name = cells[0]
            # 官方表把阶梯价写在模型名前：'MiniMax-M3 > 512k 输入 tokens 永久五折'。
            # 只保留基础档（≤ 阈值），否则同一模型会出现两条互相矛盾的输入价。
            if ">" in raw_name:
                continue
            name = re.split(r"\s*(?:≤|<)", raw_name)[0].strip()
            if not name or name.startswith("模型"):
                continue
            numbers: list[float] = []
            for cell in cells[1:]:
                # 只认整条匹配的数字 token：'4.20 2.10' 取前者（标准价），
                # '≤ 512k 输入 tokens' 里的 '512k' 不是完整数字，不算价。
                found = _price_tokens(cell)
                if found:
                    numbers.append(found[0])
            if len(numbers) < 2:
                continue
            excerpt = (f"minimax 官方价 | 表{table_index} | {name} | "
                       f"in={numbers[0]} out={numbers[1]} 元/百万tokens")
            for metric, value in (("price_in_per_mtok", numbers[0]),
                                  ("price_out_per_mtok", numbers[1])):
                key = (model_key(name), metric)
                # 同一模型名在页面上会按档位/场景重复出现（价格不同）。这里只留首次
                # 出现的那张表（页面自上而下的基础文本 API 价），宁可少一条也不给
                # 下游两条互相打架的价格；原始出处写在 raw_excerpt 里。
                if key in seen:
                    continue
                seen.add(key)
                out.append(_obs("minimax_pricing", url, fetched_at, model_name=name,
                                metric=metric, value=value, unit="CNY/Mtok",
                                category=("chat", "reasoning"), excerpt=excerpt))
    if not out:
        raise ValueError("minimax: pricing table not found")
    return out


# ---------------------------------------------------------------------------
# 适配器：新闻检索（packaging/search.py）
# ---------------------------------------------------------------------------

NEWS_QUERIES = (
    "大模型 发布 评测 排行榜",
    "LLM benchmark leaderboard 最新",
)

_NEWS_FAMILIES = (
    ("gemini", "chat"), ("claude", "chat"), ("gpt", "chat"), ("deepseek", "chat"),
    ("qwen", "chat"), ("glm", "chat"), ("kimi", "chat"), ("minimax", "chat"),
    ("doubao", "chat"), ("hunyuan", "chat"), ("文心", "chat"), ("混元", "chat"),
    ("llama", "chat"), ("mistral", "chat"), ("grok", "chat"),
    ("sora", "video_gen"), ("veo", "video_gen"), ("seedance", "video_gen"), ("可灵", "video_gen"),
    ("seedream", "image_gen"), ("midjourney", "image_gen"), ("flux", "image_gen"),
    ("whisper", "asr"), ("embedding", "embedding"),
)


#: 360/搜狗 的摘要日期前缀：`2026年6月15日 -`、`2026-06-15 10:22`、`[2026/6/15] ·`。
#: 只认「开头 + 分隔符/时间」这一种形态，正文里提到的历史日期不再当发布日期。
_NEWS_DATE_PREFIX = re.compile(
    r"^\s*\[?(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?\]?\s*(?:[-–—|·]|\d{1,2}:\d{2})"
)


def _news_date(text: Any) -> str | None:
    """只认**开头**的发布日期前缀（360 的摘要形如「2026年6月15日 -」）。

    旧实现在开头 40 字里找任意日期：摘要开头的正文常写「回顾 2025-12-31 的发布」，
    那个日期是历史事件，不是这篇的发布日期。现在要求日期在最前、且后面紧跟分隔符或
    时间；标题不参与推断（标题里的年份多半是榜单名）。找不到就 None——宁可不给。
    """
    match = _NEWS_DATE_PREFIX.match(_excerpt(text, 40))
    if not match:
        return None
    year, month, day = (int(part) for part in match.groups())
    if 1990 <= year <= 2100 and 1 <= month <= 12 and 1 <= day <= 31:
        return f"{year:04d}-{month:02d}-{day:02d}"
    return None


@_bounded_parser
def _parse_news(rows: Any, *, url: str, fetched_at: str) -> list[Observation]:
    if not isinstance(rows, list):
        raise ValueError("news: search did not return a list")
    out: list[Observation] = []
    for row in rows[:MAX_NEWS_ROWS]:
        if not isinstance(row, Mapping):
            continue
        # 结果当不可信数据：只看三个结构化字段，各自限长（搜索链路可能返回任意长文本）。
        title = _excerpt(row.get("title"), 300)
        snippet = _excerpt(row.get("snippet"), 500)
        link = _excerpt(row.get("url"), 500)
        if not title:
            continue
        published = _news_date(snippet)
        haystack = f"{title} {snippet}".lower()
        for needle, category in _NEWS_FAMILIES:
            if needle in haystack:
                out.append(_obs("model_news", url, fetched_at, model_name=needle,
                                metric="news_mention", value=1.0, unit="count",
                                category=(category,), published_at=published,
                                excerpt=f"{title} | {snippet} | {link}"))
                break
    return out


# ---------------------------------------------------------------------------
# 来源表
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Source:
    name: str
    url: str
    parse: Callable[..., list[Observation]]
    categories: frozenset[str]
    notes: str = ""


def _resolve_livebench(fetch: Fetch) -> str:
    """LiveBench 站点上的 CSV 已 404，改走 jsdelivr 上的同一份数据：取最新一批。"""
    listing = fetch("https://data.jsdelivr.com/v1/packages/gh/LiveBench/livebench.github.io@main?structure=flat")
    payload = _json_body(listing)
    files = payload.get("files") if isinstance(payload, Mapping) else None
    if not isinstance(files, list):
        raise ValueError("livebench: jsdelivr listing malformed")
    best: str | None = None
    for item in files:
        name = str((item or {}).get("name") or "")
        match = re.match(r"^/public/table_(\d{4}_\d{2}_\d{2})\.csv$", name)
        if match and (best is None or match.group(1) > best):
            best = match.group(1)
    if best is None:
        raise ValueError("livebench: no table_*.csv in listing")
    return f"https://cdn.jsdelivr.net/gh/LiveBench/livebench.github.io@main/public/table_{best}.csv"


def _news_url(query: str) -> str:
    """检索结果页地址：只作 ``url`` 溯源字段，本模块不会去 GET 它。"""
    return "https://www.so.com/s?q=" + urllib.parse.quote(query)


NewsSearch = Callable[[str, int], list[dict[str, Any]]]


def default_news_search(query: str, max_results: int) -> list[dict[str, Any]]:
    """默认走产品里已有的 ``search.search()``，只取结构化结果（标题/链接/摘要）。

    注意边界：``search.py`` 自己访问固定搜索引擎域名（www.so.com / www.sogou.com，可选
    ddgs），那一跳**不在**本模块的白名单/IP/5MB 边界内——红队已接受（见已接受残余风险
    清单第 6 条）。本模块对它只做三件事：① 由 :func:`collect` 用同一个**来源级硬期限**
    包住（线程 join 到期即弃用结果，慢查询拖不住整次采集）；② 只消费标题/链接/摘要/日期
    四个字段、各自限长；③ 绝不拿这些字段里的 URL 去抓正文。
    """
    import search  # 延迟导入：只有启用新闻来源时才依赖产品搜索链路

    return list(search.search(query, max_results) or [])


def _fetch_news(search_fn: NewsSearch, *, deadline: float | None = None) -> list[Any]:
    """跑完所有查询；每个查询前核对剩余预算，用完就停（结果仍返回已拿到的部分）。

    ``search.py`` 是阻塞调用，本身没有可中断的 socket 超时；来源级硬期限由
    :func:`_run_bounded` 的线程 join 兜底，这里再加一层「预算用完就不再发起下一个查询」。
    """
    rows: list[Any] = []
    for query in NEWS_QUERIES:
        if deadline is not None and deadline - _monotonic() <= 0:
            break
        try:
            rows.extend(search_fn(query, 5) or [])
        except Exception:  # 一个查询挂掉不影响另一个
            continue
    return rows


SOURCES: tuple[Source, ...] = (
    Source(
        name="openrouter_models",
        url="https://openrouter.ai/api/v1/models",
        parse=_parse_openrouter,
        categories=frozenset({"chat", "coding", "reasoning", "vision", "image_gen", "video_gen",
                              "tts", "long_context", "chinese"}),
        notes="公开 JSON，无需 key；价格单位 USD/token 已换算成每百万 tokens。",
    ),
    Source(
        name="artificial_analysis",
        url="https://artificialanalysis.ai/leaderboards/models",
        parse=_parse_artificial_analysis,
        categories=frozenset({"chat", "reasoning", "coding", "long_context"}),
        notes="页面内嵌 RSC 数据（274 个模型）；官方 API 需 key，不走 API。",
    ),
    Source(
        name="swebench",
        url="https://www.swebench.com/",
        parse=_parse_swebench,
        categories=frozenset({"coding", "agent"}),
        notes="首页 <script id=leaderboard-data> 里是完整榜单 JSON。",
    ),
    Source(
        name="aider_polyglot",
        url="https://aider.chat/docs/leaderboards/",
        parse=_parse_aider,
        categories=frozenset({"coding"}),
        notes="HTML 表格；每行后面跟着 details 行（含 Dirname 日期）。",
    ),
    Source(
        name="livebench",
        url="https://livebench.ai/",
        parse=_parse_livebench,
        # 只声明这个适配器真会产出的类别：原先还写了 math/data_analysis/language/agent，
        # 这些既不是 CATEGORIES 里的名字（过滤时会直接 ValueError），也永不出记录 → 声明必须与产出对齐。
        categories=frozenset({"chat", "reasoning", "coding"}),
        notes="站点 CSV 已 404，经 jsdelivr 取仓库 public/table_<日期>.csv。",
    ),
    Source(
        name="deepseek_pricing",
        url="https://api-docs.deepseek.com/zh-cn/quick_start/pricing",
        parse=_parse_deepseek,
        categories=frozenset({"chat", "reasoning"}),
        notes="官方文档价格表；取高峰时段（标准价），人民币/百万 tokens。",
    ),
    Source(
        name="minimax_pricing",
        url="https://platform.minimax.cn/docs/pricing/overview",
        parse=_parse_minimax,
        categories=frozenset({"chat", "reasoning"}),
        notes="官方文档价格表；人民币/百万 tokens；同格多价取第一个（标准价）。",
    ),
    Source(
        name="model_news",
        url="https://www.so.com/s?q=<query>",
        parse=lambda body, *, url, fetched_at: _parse_news(body, url=url, fetched_at=fetched_at),
        categories=frozenset({"chat", "video_gen", "image_gen", "asr", "embedding"}),
        notes="只取 packaging/search.py 的结构化结果（标题/链接/摘要/日期），不抓新闻正文。",
    ),
)

SOURCE_NAMES = tuple(source.name for source in SOURCES)
_SOURCE_BY_NAME = {source.name: source for source in SOURCES}
_RESOLVERS = {"livebench": _resolve_livebench}


def _normalise_categories(categories: Any) -> frozenset[str] | None:
    if categories is None:
        return None
    if isinstance(categories, str):
        categories = (categories,)
    try:
        wanted = {str(item).strip().lower() for item in categories}
    except TypeError:
        raise ValueError("categories must be a string or an iterable of strings") from None
    unknown = wanted - CATEGORY_SET
    if unknown:
        raise ValueError(f"unknown categories: {sorted(unknown)}")
    return frozenset(wanted)


# ---------------------------------------------------------------------------
# 采集
# ---------------------------------------------------------------------------

def _status(result: dict[str, Any], name: str, state: str, reason: str, count: int = 0,
            **extra: Any) -> None:
    entry: dict[str, Any] = {
        "status": state, "reason": _excerpt(reason, 200), "count": count,
    }
    for key, value in extra.items():
        if value:  # 空列表/0 不占字段，状态结构保持稳定
            entry[key] = value
    result.setdefault("source_status", {})
    result["source_status"][name] = entry


def _run_bounded(work: Callable[[], Any], *, budget: float, label: str) -> tuple[bool, Any]:
    """在工作线程里跑 ``work``，主线程最多等 ``budget + THREAD_GRACE_SECONDS``。

    超期返回 ``(False, None)``：结果整条弃用、来源记 blocked。线程是 daemon，而且它内部
    每一层都在同一个绝对期限下（见 :class:`_SocketResponse`），超期后很快会自己失败退出。
    这层兜底专门覆盖「socket 期限约束不到的地方」：``getaddrinfo``、TLS 握手、纯 CPU 解析。
    """
    box: dict[str, Any] = {}

    def runner() -> None:
        try:
            box["value"] = work()
        except BaseException as exc:  # 原样带回主线程，由调用方分类（FetchError / 其它）
            box["error"] = exc

    thread = threading.Thread(target=runner, name=f"intel-{label}", daemon=True)
    thread.start()
    thread.join(max(0.0, budget) + THREAD_GRACE_SECONDS)
    if thread.is_alive():
        return False, None
    if "error" in box:
        raise box["error"]
    return True, box.get("value")


def _fetch_within(fetcher: Fetch, deadline: float, url: str) -> str:
    """把来源级剩余预算交给真正的 :func:`http_fetch`；注入的假 fetch 原样调用。"""
    if fetcher is http_fetch:
        remaining = deadline - _monotonic()
        if remaining <= 0:
            raise FetchError("deadline exceeded before fetch", url=url, blocked=True)
        return http_fetch(url, timeout=remaining)
    return fetcher(url)


def _load_source(name: str, source: Source, fetcher: Fetch, news_search: NewsSearch | None, *,
                 deadline: float, offline: bool) -> tuple[Any, str]:
    """取回一个来源的原始数据，返回 ``(body, 溯源 url)``；失败抛异常由 collect 记状态。"""
    if name == "model_news":
        if news_search is None and offline:
            raise FetchError("news search not injected; injected fetch implies an offline run",
                             url=source.url, blocked=True)
        rows = _fetch_news(news_search or default_news_search, deadline=deadline)
        # 只作溯源字段：新闻正文一律不抓，外部 URL 从不进 http_fetch
        return rows, _news_url(NEWS_QUERIES[0])

    def bound(url: str) -> str:
        return _fetch_within(fetcher, deadline, url)

    target = _RESOLVERS[name](bound) if name in _RESOLVERS else source.url
    body = bound(target)
    if not isinstance(body, str):  # pyright: ignore[reportUnnecessaryIsInstance] — 注入的假 fetch 可能返回任意类型
        raise ValueError("fetcher did not return text")
    if len(body.encode("utf-8", "replace")) > MAX_BODY_BYTES:
        raise ValueError(f"body exceeds {MAX_BODY_BYTES} bytes")
    return body, target


def collect(
    categories: Any = None,
    *,
    fetch: Fetch | None = None,
    now: Any = None,
    sources: Iterable[str] | None = None,
    news_search: NewsSearch | None = None,
    timeout: float = TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """抓取所有启用的来源，返回 ``{observations, source_status, fetched_at}``。

    * ``categories`` 给定时按类别过滤（来源级别也跳过明显不相关的来源）。
    * ``fetch`` 可注入（离线测试传假函数），默认 :func:`http_fetch`。注入 ``fetch`` 视为
      「本次离线」：新闻源**不会**偷偷回落到默认搜索；要联网必须显式传
      ``news_search=default_news_search``。
    * ``news_search`` 可注入（签名同 ``search.search``），默认走产品搜索链路；新闻源只消费
      它返回的结构化字段，不抓正文。
    * ``timeout`` 是**每个来源**的硬期限（取数 + 解析共用），默认 20 s；整个 collect()
      另有 :data:`COLLECT_DEADLINE_SECONDS` 的总上限，到点后剩余来源直接 blocked。
    * 任何来源失败只写进 ``source_status``，不抛异常。
    """
    fetcher = fetch or http_fetch
    offline = fetch is not None
    per_source = max(0.1, float(timeout))
    stamp = _iso(now)
    wanted = _normalise_categories(categories)
    selected = list(SOURCE_NAMES) if sources is None else [str(name) for name in sources]
    unknown = [name for name in selected if name not in _SOURCE_BY_NAME]
    if unknown:
        raise ValueError(f"unknown sources: {sorted(set(unknown))}")
    result: dict[str, Any] = {"observations": [], "source_status": {}, "fetched_at": stamp}
    total_deadline = _monotonic() + COLLECT_DEADLINE_SECONDS
    source_observation_counts: dict[str, list[int]] = {}
    for name in selected:
        source = _SOURCE_BY_NAME[name]
        if wanted is not None and not (source.categories & wanted):
            _status(result, name, "skipped", "no requested category in this source")
            continue
        remaining = total_deadline - _monotonic()
        if remaining <= 0:
            _status(result, name, "blocked", "collect deadline exceeded before this source")
            continue
        budget = min(per_source, remaining)
        deadline = _monotonic() + budget
        observation_count = source_observation_counts.setdefault(name, [0])

        def work(source: Source = source, name: str = name, deadline: float = deadline,
                 observation_count: list[int] = observation_count) -> Any:
            count_token = _PARSE_OBSERVATION_COUNT.set(observation_count)
            try:
                body, target = _load_source(name, source, fetcher, news_search,
                                            deadline=deadline, offline=offline)
                notes = _ParseNotes()
                token = _PARSE_NOTES.set(notes)
                try:
                    rows = source.parse(body, url=target, fetched_at=stamp)
                except Exception as exc:  # 解析失败不是取数失败：带上 "parse:" 前缀分开记
                    return "parse-error", f"{type(exc).__name__}: {exc}", notes
                finally:
                    _PARSE_NOTES.reset(token)
                return "rows", rows, notes
            finally:
                _PARSE_OBSERVATION_COUNT.reset(count_token)

        try:
            finished, payload = _run_bounded(work, budget=budget, label=name)
        except FetchError as exc:
            _status(result, name, "blocked" if exc.blocked else "failed", exc.reason)
            continue
        except Exception as exc:  # 解析前/下载中的任何异常都只记状态
            _status(result, name, "failed", f"{type(exc).__name__}: {exc}")
            continue
        if not finished:
            _status(result, name, "blocked",
                    f"source deadline {budget:.1f}s exceeded; result abandoned")
            continue
        kind, value, notes = payload
        if kind == "parse-error":
            _status(result, name, "failed", f"parse: {value}", 0,
                    dropped_values=len(notes.dropped), dropped_examples=notes.dropped[:5])
            continue
        rows = value
        kept = []
        for row in rows:
            if row is None:  # 脏行（_obs 返回 None）
                continue
            if wanted is not None and not (set(row.category) & wanted):
                continue
            kept.append(row.as_dict())
        result["observations"].extend(kept)
        if not kept:
            _status(result, name, "failed", "parsed 0 usable rows", 0,
                    dropped_values=len(notes.dropped), dropped_examples=notes.dropped[:5])
        else:
            _status(result, name, "ok", "ok", len(kept),
                    dropped_values=len(notes.dropped), dropped_examples=notes.dropped[:5])
    return result


# ---------------------------------------------------------------------------
# 自评钩子（离线、不联网、不读生产数据）
# ---------------------------------------------------------------------------

def self_evaluate() -> dict[str, Any]:
    """声明这一层能做什么、做不到什么；不联网、不读生产路径、不产生副作用。"""
    return {
        "module": "model_intel_sources",
        "domain": "模型评测榜/官方价目/新闻检索 → 统一 Observation 观测记录",
        "current_version": "8 个来源适配器（openrouter_models、artificial_analysis、swebench、"
                           "aider_polyglot、livebench、deepseek_pricing、minimax_pricing、model_news）",
        "sources": list(SOURCE_NAMES),
        "source_notes": {source.name: source.notes for source in SOURCES},
        "known_limitations": [
            "LMArena（文本/视觉/WebDev/文生图/文生视频）在服务器上直连与经 7890 都不通："
            "DNS 被污染且出口规则不含该域名，因此没有适配器。",
            "Artificial Analysis 的文生图/文生视频 Arena 与官方 API 需要 key（401），只用页面内嵌的 LLM 数据。",
            "价格混币种：OpenRouter/AA 是 USD/Mtok，DeepSeek/MiniMax 官方页是 CNY/Mtok，"
            "由 unit 字段区分，本模块不做汇率换算。",
            "model_key 只做字面归一化（与 company_policy._model_key 同源），不做别名/语序消歧："
            "'claude-4.6-opus' 与花名册的 'claude-opus-4-6' 仍对不上，跨源拼接需要别名表。",
            "同一模型可能有多条同 metric 记录（供应商/档位不同）；分数类适配器已按最好成绩去重，"
            "价格类未强行去重（不同供应商价格本就不同）。SWE-bench 多个 suite 里同一模型会有"
            "同名记录、rank 是 suite 内名次：suite 名只在 raw_excerpt 里，没有单独字段，"
            "跨 suite 比较名次会串。",
            "跳转安全：不自动跟随，每跳重跑白名单与目标 IP 检查、最多 3 跳。每次请求只解析一次、"
            "校验全部地址，然后按该 IP 建连（TLS SNI/证书与 Host 仍用原域名），解析与建连之间"
            "不再查 DNS；连接建立后还会核对 peer 地址。本模块不读 HTTPS_PROXY 等环境代理变量，"
            "若某来源只能经代理访问，这里不支持（需换来源或另设受控出口）。",
            "model_news 只消费 search.py 返回的结构化结果（标题/链接/摘要/日期，各自限长、按不可信数据清洗），"
            "不抓新闻正文、不跟进结果里的任何链接。search.py 自身访问固定搜索引擎域名（www.so.com、"
            "www.sogou.com、可选 ddgs），那一跳不在本模块的白名单/IP/5MB 边界内——按已接受残余风险清单"
            "第 6 条接受；本模块对它只加三重约束：collect() 用同一个来源级硬期限包住（线程 join 到期即弃用"
            "结果，慢查询拖不住整次采集）、每查询前核对剩余预算、只取结构化字段。"
            "collect(fetch=...) 注入时新闻源视为离线，必须用 news_search= 注入结果。",
            "期限是硬上限而不是「单次 socket 超时」：连接/TLS/响应头/正文都由自建 socket 读取，每次 recv 前"
            "把超时压到剩余预算；单个来源另有工作线程兜底（getaddrinfo、TLS 握手、纯 CPU 解析），超期即弃用"
            "结果并记 blocked，不影响其它来源。整次 collect() 的上限是 COLLECT_DEADLINE_SECONDS = 180 s，"
            "单来源默认 20 s（collect(timeout=...) 可收紧）。",
            "HTML 解析全部是线性扫描（str.find 单遍推进 + 块/行/单元格数量上限），不再用跨正文的 .*? 正则；"
            "5 MB 的未闭合标签恶意页不会造成平方级 CPU 消耗。",
            "数值只接受完整数字语法（含千分位、科学记数法与尾部 %），并按指标区间校验；越界或"
            "混杂文本跳过，source_status 里记 dropped_values/dropped_examples。",
            "DeepSeek 价格表仍按行位置与跨行继承解析（红队已接受的 low）：页面结构变化时标签、"
            "时段与价格列可能错配；后续改 HTML 表格矩阵解析并显式展开 rowspan/colspan。",
            "不含文生图/文生视频/语音类指标来源：这些榜目前要么被墙、要么要 key。",
            "不做持久化、不做定时调度、不做评分或选型；collect() 只返回内存结果。",
        ],
        "improvement_directions": [
            "出口放行 lmarena.ai（含远端 DNS）后可加 LMArena 适配器，补齐 arena_elo 与文生图/视频榜。",
            "拿到 Artificial Analysis API key 后改用 /api/v2/data/llms/models，比解析 RSC 稳定。",
            "给 model_key 增加一层显式别名表（来源名 → 花名册 model_id），由 CEO 评审后落地。",
            "把 collect() 的产出接到 model_intel 的评分管线并做历史快照，才能算「定期搜索后决策」。",
        ],
        "last_evaluated_at": _iso(),
    }


# ---------------------------------------------------------------------------
# 命令行：实网探测（不进 pytest）
# ---------------------------------------------------------------------------

def summarise(result: Mapping[str, Any]) -> str:
    lines = [f"fetched_at={result.get('fetched_at')}",
             f"observations={len(result.get('observations') or [])}"]
    status = result.get("source_status") or {}
    width = max((len(name) for name in status), default=10)
    for name, info in status.items():
        dropped = info.get("dropped_values")
        suffix = f"  dropped={dropped}" if dropped else ""
        lines.append(
            f"{name:<{width}}  {info.get('status'):<7}  n={info.get('count', 0):<5}  "
            f"{info.get('reason', '')}{suffix}"
        )
    by_metric: dict[str, int] = {}
    for row in result.get("observations") or []:
        by_metric[row["metric"]] = by_metric.get(row["metric"], 0) + 1
    if by_metric:
        lines.append("metrics: " + ", ".join(f"{k}={v}" for k, v in sorted(by_metric.items())))
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    if "--probe" not in args:
        print(__doc__.split("\n")[0])
        print("用法: python3 -m model_intel_sources --probe [--only source1,source2]")
        return 2
    only = None
    for index, arg in enumerate(args):
        if arg == "--only" and index + 1 < len(args):
            only = [name.strip() for name in args[index + 1].split(",") if name.strip()]
        elif arg.startswith("--only="):
            only = [name.strip() for name in arg.split("=", 1)[1].split(",") if name.strip()]
    result = collect(sources=only)
    print(summarise(result))
    print("\n样本（每个来源最多 2 条）:")
    seen: dict[str, int] = {}
    for row in result["observations"]:
        if seen.get(row["source"], 0) >= 2:
            continue
        seen[row["source"]] = seen.get(row["source"], 0) + 1
        print(f"  {row['source']}: {row['model_name']} | {row['metric']}={row['value']} {row['unit']}"
              f" | {row['category']} | published={row['published_at']} | rank={row['rank']}")
    print("\n实测需出口放行的域名（本模块不改出口配置）: " + ", ".join(EGRESS_REQUIRED_HOSTS))
    return 0 if any(info.get("status") == "ok" for info in result["source_status"].values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
