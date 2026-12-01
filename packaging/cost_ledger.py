"""Cost ledger + daily spend cap (costcap) for JARVIS.

Purpose
-------
JARVIS records every model call (``packaging/turn_trace.py``) but had no notion
of *money spent today*, so a new 出图 (per image), 出视频 (per second), MoA
(3-4 models per question) or 子代理 (dozens of calls per task) could quietly
burn the account.  This module answers two questions:

1. 账 (the ledger): how many CNY have we spent today (Beijing calendar day),
   split by provider x model x purpose (chat/think/memory/delegation/image/
   video/moa)?
2. 闸 (the gate): given the mode and the daily cap, may a background activity
   run right now, and how much should the thinking cadence be stretched?

Hard rules encoded here (owner's rules, see docs/reports/SELFDEV_costcap.md):

* **Conversation with Sir is never blocked** — ``allows("chat")`` is always
  True, at every level, in every mode.
* An unknown model is **never billed as 0**: it falls back to the conservative
  default price in ``deploy/model-prices.yaml`` and is flagged
  ``price_unknown``.
* ``off`` / ``shadow`` never change behaviour (shadow only records what it
  *would* do); only ``mode=on`` enforces.
* Crossing a threshold writes one mind event (``source="cost"``) per crossing
  per day so JARVIS itself can decide what to do — no email, no page to Sir.

Data sources (by code fact)
---------------------------
* ``<data_root>/turn-traces/*.jsonl``  — turn_trace records, field ``usage``
  (prompt_tokens / completion_tokens), ``phase``, ``provider``, ``model``,
  ``ts``.
* ``<data_root>/delegation/*/*/usage.json`` — delegation lane engine ledger
  (``estimated_cost_usd`` / ``total_including_auxiliary``), USD.
* ``<data_root>/cost-receipts/receipts.jsonl`` — billing receipts written by
  future image/video plugins through :func:`record_receipt`.
* ``<data_root>/cost-snapshot.json`` — read-only snapshot for the 运转台.
* ``<data_root>/cost-gate-state.json`` — threshold-crossing bookkeeping.

Environment
-----------
``JARVIS_COST_CAP_MODE``            off | shadow | on   (default shadow)
``JARVIS_COST_CAP_CNY``             daily cap in CNY   (default 30)
``JARVIS_COST_CAP_CADENCE_FACTOR``  think delay x      (default 2.0)
``JARVIS_MODEL_PRICES``             path to price file (default deploy/model-prices.yaml)
``JARVIS_LOOP_DATA``                data root          (default ~/.jarvis/loop-data)
"""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import stat
import threading
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

# rts3 medium: identities live in a dependency-free module so a reader (the
# think scheduler) can import them without importing this ledger's own stack.
from mind_sources import COST_EVENT_CATEGORY as EVENT_CATEGORY
from mind_sources import COST_EVENT_SOURCE as SOURCE

__all__ = [
    "CNY",
    "DAY_TZ",
    "MODE_ENV",
    "CAP_ENV",
    "CADENCE_ENV",
    "PRICES_ENV",
    "MODES",
    "DEFAULT_MODE",
    "DEFAULT_CAP_CNY",
    "DEFAULT_CADENCE_FACTOR",
    "THROTTLE_PCT",
    "PAUSE_PCT",
    "PURPOSES",
    "BEIJING_OFFSET",
    "Split",
    "UsageEvent",
    "PriceBook",
    "DayLedger",
    "Decision",
    "beijing_day",
    "beijing_now",
    "seconds_until_beijing_midnight",
    "purposes_from_phase",
    "parse_ts",
    "price_split",
    "aggregate",
    "summarize_rows",
    "collect_splits",
    "current_ledger",
    "decide",
    "evaluate",
    "channel_allows",
    "adjust_thought_delay",
    "record_receipt",
    "write_snapshot",
    "emit_crossings",
    "refresh",
    "default_data_root",
    "default_price_path",
    "load_price_file",
    "self_evaluate",
]


def self_evaluate() -> dict[str, Any]:
    """Describe implemented behavior and gaps; never inspect runtime records.

    Static self-description for ``integration_registry``: an offline declaration
    of what this module does and does not do, not runtime proof or acceptance.
    """
    return {
        "module": "cost_ledger",
        "domain": "daily CNY model-spend ledger and cost gate (Beijing-day x provider x model x purpose)",
        "current_version": (
            "Reads turn-traces, delegation usage and image/video receipts, prices them in CNY "
            "with a conservative default for unknown models (never 0, flagged price_unknown), "
            "and enforces an off/shadow/on daily cap by stretching the thinking cadence at >=80% "
            "and pausing self-initiated thought/delegation/image/video at >=100% while chat is "
            "always allowed; writes a read-only cost-snapshot.json for the 运转台."
        ),
        "known_limitations": [
            "出图/出视频/MoA 目前只有 record_receipt 回执接收路径与价格表位，packaging/ 内没有实体插件；"
            "真实回执→账本→闸门的端到端未跑过。",
            "test_jarvis_daemon 全量没跑：单次 >7 分钟且含仓库既有的环境依赖型失败，只对直接覆盖 "
            "thought_delay 的 2 例做了分支/基线对拍，全量记为 NOT_VERIFIED。",
            "生产 shadow 尚未观察到执行效果：默认 shadow，enforced=False 时完全不改变行为，"
            "真实 on 执行态未在现网观测。",
            "价格表 deploy/model-prices.yaml 是官方页面手抄值、非 API 拉取，价格变动需人工更新；"
            "子代理 USD→CNY 汇率 7.2 为软编码假设。",
        ],
        "improvement_directions": [
            "接入出图/视频/MoA 实体插件后，用真实计费回执补端到端用例，并在 shadow 下观察 would_level 与真实账差。",
            "在部署环境跑完整 test_jarvis_daemon 与受影响模块全量回归，替换当前的 2 例局部对拍。",
            "把价格表改为可配置或定期从官方 API 校对，USD→CNY 汇率提为配置项。",
        ],
        "last_evaluated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    }


# --------------------------------------------------------------------------- #
# constants
# --------------------------------------------------------------------------- #

CNY = "CNY"
BEIJING_OFFSET = dt.timezone(dt.timedelta(hours=8), "CST")
# EVENT_CATEGORY / SOURCE are imported from mind_sources at the top: the
# writer and every reader (think_schedule) share one definition.
try:  # zoneinfo gives real DST-free Asia/Shanghai rules
    from zoneinfo import ZoneInfo

    DAY_TZ = ZoneInfo("Asia/Shanghai")
except Exception:  # pragma: no cover - python without tzdata
    DAY_TZ = BEIJING_OFFSET

MODE_ENV = "JARVIS_COST_CAP_MODE"
CAP_ENV = "JARVIS_COST_CAP_CNY"
CADENCE_ENV = "JARVIS_COST_CAP_CADENCE_FACTOR"
PRICES_ENV = "JARVIS_MODEL_PRICES"
DATA_ROOT_ENV = "JARVIS_LOOP_DATA"

MODES = ("off", "shadow", "on")
DEFAULT_MODE = "shadow"
DEFAULT_CAP_CNY = 30.0
DEFAULT_CADENCE_FACTOR = 2.0
THROTTLE_PCT = 80.0
PAUSE_PCT = 100.0

PURPOSES = ("chat", "think", "memory", "delegation", "image", "video", "moa")
#: everything the cap is allowed to slow down or stop.  ``chat`` and ``memory``
#: are deliberately absent: Sir talking is never blocked, memory compaction is
#: what keeps JARVIS coherent and is cheap compared with media generation.
GATED_PURPOSES = ("think", "delegation", "image", "video", "moa")

TRACE_DIRNAME = "turn-traces"
RECEIPTS_DIRNAME = "cost-receipts"
RECEIPTS_NAME = "receipts.jsonl"
SNAPSHOT_NAME = "cost-snapshot.json"
GATE_STATE_NAME = "cost-gate-state.json"

LEVEL_RANK = {"normal": 0, "throttle": 1, "pause": 2}

# trace ``phase`` -> billing purpose.  ``chat``/``inner`` come from the chat
# launcher; ``extraction`` is the auxiliary memory-extraction call; anything
# else (e.g. ``pre_dispatch``) is not a model call and is ignored.
PHASE_PURPOSE = {
    "chat": "chat",
    "inner": "think",
    "extraction": "memory",
    "memory": "memory",
    "delegation": "delegation",
    "image": "image",
    "video": "video",
    "moa": "moa",
}

_CACHE_TTL_SECONDS = 30.0
_SNAPSHOT_MIN_INTERVAL = 60.0

_LOCK = threading.RLock()
_FILE_CACHE: dict[str, tuple[int, int, dict[str, dict[tuple, "Split"]]]] = {}
_LEDGER_CACHE: dict[tuple, tuple[float, "DayLedger"]] = {}
_SNAPSHOT_AT: dict[str, float] = {}


# --------------------------------------------------------------------------- #
# time helpers
# --------------------------------------------------------------------------- #


def parse_ts(value: Any) -> dt.datetime:
    """Parse a trace/usage timestamp into an aware UTC datetime."""
    if isinstance(value, dt.datetime):
        return value.astimezone(dt.timezone.utc) if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)
    if isinstance(value, (int, float)):
        return dt.datetime.fromtimestamp(float(value), dt.timezone.utc)
    text = str(value or "").strip()
    if not text:
        raise ValueError("empty timestamp")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def beijing_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).astimezone(DAY_TZ)


def beijing_day(ts: Any) -> str:
    """Beijing calendar day (``YYYY-MM-DD``) for a timestamp.

    The Beijing day starts at 00:00 CST == 16:00 UTC of the *previous* day.
    """
    return parse_ts(ts).astimezone(DAY_TZ).strftime("%Y-%m-%d")


def seconds_until_beijing_midnight(now: Any | None = None) -> float:
    moment = parse_ts(now).astimezone(DAY_TZ) if now is not None else beijing_now()
    tomorrow = (moment + dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(0.0, (tomorrow - moment).total_seconds())


def purposes_from_phase(phase: Any) -> str | None:
    return PHASE_PURPOSE.get(str(phase or "").strip().lower())


# --------------------------------------------------------------------------- #
# price book
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class TokenPrice:
    input_cny_per_mtok: float
    output_cny_per_mtok: float
    unknown: bool = False


DEFAULT_PRICES: dict[str, Any] = {
    "version": 1,
    "currency": CNY,
    "defaults": {
        "token_input": 2.0,
        "token_output": 8.0,
        "image": 0.5,
        "video_per_second": 1.0,
        "delegation_usd_cny": 7.2,
    },
    "tokens": {},
    "images": {},
    "videos": {},
}


def default_data_root() -> Path:
    env = (os.environ.get(DATA_ROOT_ENV) or "").strip()
    if env:
        return Path(env).expanduser()
    # Production runs as User=jarvis with JARVIS_HOME=/var/lib/jarvis and
    # --data-root /var/lib/jarvis/loop-data (deploy/systemd/jarvis-daemon.service);
    # JARVIS_LOOP_DATA is not usually exported, so honour JARVIS_HOME before
    # falling back to Path.home() (which systemd may not line up with).
    home = (os.environ.get("JARVIS_HOME") or "").strip()
    if home:
        return Path(home).expanduser() / "loop-data"
    return Path.home() / ".jarvis" / "loop-data"


def default_price_path() -> Path:
    env = (os.environ.get(PRICES_ENV) or "").strip()
    if env:
        return Path(env).expanduser()
    return Path(__file__).resolve().parent.parent / "deploy" / "model-prices.yaml"


def _mini_yaml(text: str) -> dict[str, Any]:
    """Parse the small YAML subset used by ``deploy/model-prices.yaml``.

    Supports nested mappings by indentation, block sequences of scalars,
    ``#`` comments, quoted strings and that is all.  Used only when PyYAML is
    unavailable so the ledger never depends on a third-party import.
    """
    root: dict[str, Any] = {}
    stack: list[tuple[int, dict[str, Any]]] = [(-1, root)]
    last_key_at_indent: dict[int, str] = {}
    for raw in text.splitlines():
        line = raw.split(" #", 1)[0] if raw.lstrip().startswith("-") else raw
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if stripped.startswith("- "):
            item = _scalar(stripped[2:].strip())
            parent = stack[-1][1]
            key = last_key_at_indent.get(stack[-1][0])
            if key is None:
                continue
            bucket = parent.get(key)
            if not isinstance(bucket, list):
                bucket = []
                parent[key] = bucket
            bucket.append(item)
            continue
        if ":" not in stripped:
            continue
        key, _, value = stripped.partition(":")
        key = _scalar_text(key.strip())
        value = value.strip()
        while stack and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        if value == "":
            child: dict[str, Any] = {}
            parent[key] = child
            stack.append((indent, child))
            last_key_at_indent[indent] = key
        else:
            parent[key] = _scalar(value)
            last_key_at_indent[indent] = key
    return root


def _scalar_text(text: str) -> str:
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    return text


def _scalar(text: str) -> Any:
    text = text.strip()
    if text == "" or text in ("null", "~"):
        return None
    if text.lower() in ("true", "false"):
        return text.lower() == "true"
    if (text[0] == text[-1]) and text[0] in "\"'" and len(text) >= 2:
        return text[1:-1]
    try:
        if any(ch in text for ch in ".eE"):
            return float(text)
        return int(text)
    except ValueError:
        return text


def load_price_file(path: Path | str | None = None) -> dict[str, Any]:
    target = Path(path) if path is not None else default_price_path()
    try:
        text = target.read_text(encoding="utf-8")
    except OSError:
        return json.loads(json.dumps(DEFAULT_PRICES))
    data: Any
    try:  # prefer PyYAML when present
        import yaml  # type: ignore

        data = yaml.safe_load(text)
    except Exception:
        try:
            data = _mini_yaml(text)
        except Exception:
            return json.loads(json.dumps(DEFAULT_PRICES))
    if not isinstance(data, dict):
        return json.loads(json.dumps(DEFAULT_PRICES))
    merged = json.loads(json.dumps(DEFAULT_PRICES))
    for key, value in data.items():
        if key == "defaults" and isinstance(value, dict):
            merged["defaults"].update({k: v for k, v in value.items() if v is not None})
        elif key in ("tokens", "images", "videos") and isinstance(value, dict):
            merged[key] = value
        else:
            merged[key] = value
    return merged


class PriceBook:
    """Prices in CNY, looked up by ``provider/model`` then bare ``model``."""

    def __init__(self, data: Mapping[str, Any] | None = None) -> None:
        self.data = dict(data or DEFAULT_PRICES)
        defaults = self.data.get("defaults") or {}
        self.defaults = {**DEFAULT_PRICES["defaults"], **{k: v for k, v in defaults.items() if v is not None}}
        self.tokens = self.data.get("tokens") or {}
        self.images = self.data.get("images") or {}
        self.videos = self.data.get("videos") or {}

    @classmethod
    def from_file(cls, path: Path | str | None = None) -> "PriceBook":
        return cls(load_price_file(path))

    # -- lookup ---------------------------------------------------------- #
    def _candidates(self, provider: str, model: str) -> list[str]:
        provider = str(provider or "").strip()
        model = str(model or "").strip()
        out: list[str] = []
        if provider and model:
            out.append(f"{provider}/{model}")
        if model:
            out.append(model)
        lowered = [c.lower() for c in out]
        return out + [c for c in lowered if c not in out]

    def _get(self, section: Mapping[str, Any], provider: str, model: str) -> Any:
        for key in self._candidates(provider, model):
            if key in section:
                return section[key]
        return None

    def token_price(self, provider: str, model: str) -> TokenPrice:
        entry = self._get(self.tokens, provider, model)
        if isinstance(entry, Mapping):
            try:
                pin = float(entry.get("input", 0.0) or 0.0)
                pout = float(entry.get("output", 0.0) or 0.0)
            except (TypeError, ValueError):
                pin = pout = 0.0
            if pin > 0 and pout > 0:
                return TokenPrice(pin, pout, unknown=False)
        return TokenPrice(
            float(self.defaults["token_input"]),
            float(self.defaults["token_output"]),
            unknown=True,
        )

    def image_price(self, provider: str, model: str) -> tuple[float, bool]:
        entry = self._get(self.images, provider, model)
        try:
            price = float(entry)  # type: ignore[arg-type]
            if price > 0:
                return price, False
        except (TypeError, ValueError):
            pass
        return float(self.defaults["image"]), True

    def video_price(self, provider: str, model: str, resolution: str = "") -> tuple[float, bool]:
        entry = self._get(self.videos, provider, model)
        resolution = str(resolution or "").strip()
        if isinstance(entry, Mapping):
            if resolution and resolution in entry:
                try:
                    price = float(entry[resolution])
                    if price > 0:
                        return price, False
                except (TypeError, ValueError):
                    pass
            try:
                price = float(entry.get("default", 0.0) or 0.0)
                if price > 0:
                    return price, False
            except (TypeError, ValueError):
                pass
        return float(self.defaults["video_per_second"]), True

    def usd_to_cny(self, usd: float) -> float:
        rate = float(self.defaults.get("delegation_usd_cny") or DEFAULT_PRICES["defaults"]["delegation_usd_cny"])
        return float(usd) * rate


# --------------------------------------------------------------------------- #
# events & splits
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class UsageEvent:
    """One billable thing that happened (a model call, an image, a video...)."""

    ts: dt.datetime
    provider: str
    model: str
    purpose: str
    input_tokens: int = 0
    output_tokens: int = 0
    units: float = 0.0
    unit_kind: str = ""  # "image" | "second" | "usd" | ""
    resolution: str = ""
    reported_cny: float | None = None
    source: str = "turn-trace"
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def day(self) -> str:
        return beijing_day(self.ts)


@dataclass
class Split:
    """Accumulator for one (day, purpose, provider, model) bucket."""

    day: str
    purpose: str
    provider: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    units: float = 0.0
    unit_kind: str = ""
    resolution: str = ""
    reported_cny: float | None = None
    calls: int = 0
    cost_unknown: bool = False

    def merge(self, other: "Split") -> "Split":
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.units += other.units
        self.calls += other.calls
        self.cost_unknown = self.cost_unknown or other.cost_unknown
        if self.unit_kind == "":
            self.unit_kind = other.unit_kind
        if self.resolution == "":
            self.resolution = other.resolution
        if other.reported_cny is not None:
            self.reported_cny = (self.reported_cny or 0.0) + other.reported_cny
        return self

    def add_event(self, event: UsageEvent) -> "Split":
        self.input_tokens += int(event.input_tokens or 0)
        self.output_tokens += int(event.output_tokens or 0)
        self.units += float(event.units or 0.0)
        self.calls += 1
        if event.unit_kind:
            self.unit_kind = event.unit_kind
        if event.resolution:
            self.resolution = event.resolution
        if event.reported_cny is not None:
            self.reported_cny = (self.reported_cny or 0.0) + float(event.reported_cny)
        return self


def price_split(split: Split, book: PriceBook) -> tuple[float, bool, str]:
    """Return ``(cost_cny, price_unknown, price_source)`` for one split."""
    if split.reported_cny is not None:
        return max(0.0, float(split.reported_cny)), False, "reported"
    purpose = split.purpose
    if purpose == "image":
        price, unknown = book.image_price(split.provider, split.model)
        return float(split.units) * price, unknown, "image"
    if purpose == "video":
        price, unknown = book.video_price(split.provider, split.model, split.resolution)
        return float(split.units) * price, unknown, "video"
    if purpose == "delegation" and split.unit_kind == "usd":
        return book.usd_to_cny(split.units), split.cost_unknown, "usd_unknown" if split.cost_unknown else "usd"
    tp = book.token_price(split.provider, split.model)
    cost = split.input_tokens / 1_000_000 * tp.input_cny_per_mtok + split.output_tokens / 1_000_000 * tp.output_cny_per_mtok
    return cost, tp.unknown or split.cost_unknown, "token"


# --------------------------------------------------------------------------- #
# day ledger
# --------------------------------------------------------------------------- #


@dataclass
class DayLedger:
    day: str
    total_cny: float = 0.0
    by_purpose: dict[str, float] = field(default_factory=dict)
    by_provider: dict[str, float] = field(default_factory=dict)
    by_model: dict[str, float] = field(default_factory=dict)
    calls: int = 0
    calls_by_purpose: dict[str, int] = field(default_factory=dict)
    input_tokens: int = 0
    output_tokens: int = 0
    images: int = 0
    video_seconds: float = 0.0
    unknown_cost_cny: float = 0.0
    unknown_calls: int = 0
    unknown_models: list[str] = field(default_factory=list)
    cost_unknown: bool = False
    estimated_calls: int = 0
    unpriced_calls: int = 0

    @property
    def tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def share(self, purpose: str) -> float:
        if self.total_cny <= 0:
            return 0.0
        return round(self.by_purpose.get(purpose, 0.0) / self.total_cny, 6)

    def to_dict(self) -> dict[str, Any]:
        purposes = {p: round(self.by_purpose.get(p, 0.0), 6) for p in PURPOSES}
        # Fallback estimates are included in total_cny; only unpriced usage
        # makes that total a lower bound. Keep the legacy price_unknown bucket.
        spent_display = (
            f"{'已计' if self.estimated_calls else '已知'} {self.total_cny:.2f} 元 + {self.unpriced_calls} 笔未知"
            if self.cost_unknown else f"{self.total_cny:.2f} 元"
        )
        if self.estimated_calls:
            spent_display += f"（含 {self.estimated_calls} 笔估价）"
        return {
            "day": self.day,
            "currency": CNY,
            "spent_cny": round(self.total_cny, 6),
            "known_spent_cny": round(self.total_cny - self.unknown_cost_cny, 6),
            "cost_unknown": self.cost_unknown,
            "spent_is_lower_bound": self.cost_unknown,
            "unknown_calls": self.unknown_calls,
            "estimated_calls": self.estimated_calls,
            "unpriced_calls": self.unpriced_calls,
            "spent_display": spent_display,
            "calls": self.calls,
            "tokens": {"input": self.input_tokens, "output": self.output_tokens},
            "images": self.images,
            "video_seconds": round(self.video_seconds, 3),
            "by_purpose_cny": purposes,
            "by_purpose_share": {p: self.share(p) for p in PURPOSES},
            "by_purpose_calls": {p: self.calls_by_purpose.get(p, 0) for p in PURPOSES},
            "by_provider_cny": {k: round(v, 6) for k, v in sorted(self.by_provider.items())},
            "by_model_cny": {k: round(v, 6) for k, v in sorted(self.by_model.items())},
            "price_unknown": {
                "cost_cny": round(self.unknown_cost_cny, 6),
                "calls": self.unknown_calls,
                "models": list(self.unknown_models),
            },
        }


def summarize_rows(rows: Iterable[Split], book: PriceBook, day: str | None = None) -> DayLedger:
    """Price the buckets and aggregate them into a :class:`DayLedger`."""
    ledger = DayLedger(day=day or "")
    unknown_models: set[str] = set()
    for split in rows:
        if day is not None and split.day != day:
            continue
        cost, unknown, _source = price_split(split, book)
        ledger.cost_unknown = ledger.cost_unknown or split.cost_unknown
        if split.cost_unknown:
            ledger.unpriced_calls += split.calls
        elif unknown:
            ledger.estimated_calls += split.calls
        ledger.total_cny += cost
        ledger.by_purpose[split.purpose] = ledger.by_purpose.get(split.purpose, 0.0) + cost
        ledger.by_provider[split.provider or "unknown"] = (
            ledger.by_provider.get(split.provider or "unknown", 0.0) + cost
        )
        model_key = f"{split.provider or 'unknown'}/{split.model or 'unknown'}"
        ledger.by_model[model_key] = ledger.by_model.get(model_key, 0.0) + cost
        ledger.calls += split.calls
        ledger.calls_by_purpose[split.purpose] = ledger.calls_by_purpose.get(split.purpose, 0) + split.calls
        ledger.input_tokens += split.input_tokens
        ledger.output_tokens += split.output_tokens
        if split.purpose == "image":
            ledger.images += int(round(split.units))
        if split.purpose == "video":
            ledger.video_seconds += float(split.units)
        if unknown:
            ledger.unknown_cost_cny += cost
            ledger.unknown_calls += split.calls
            unknown_models.add(model_key)
    ledger.unknown_models = sorted(unknown_models)
    return ledger


def aggregate(events: Sequence[UsageEvent], book: PriceBook, day: str | None = None) -> DayLedger:
    """Pure function: events -> one day's ledger (used by tests and callers)."""
    buckets: dict[tuple, Split] = {}
    for event in events:
        key = (event.day, event.purpose, event.provider, event.model)
        split = buckets.get(key)
        if split is None:
            split = Split(
                day=event.day,
                purpose=event.purpose,
                provider=event.provider,
                model=event.model,
            )
            buckets[key] = split
        split.add_event(event)
    target = day if day is not None else (events[0].day if events else "")
    return summarize_rows(buckets.values(), book, target)


# --------------------------------------------------------------------------- #
# ingest: turn-traces / delegation usage / receipts
# --------------------------------------------------------------------------- #


def _trace_files(root: Path) -> list[Path]:
    directory = root / TRACE_DIRNAME
    try:
        rotated = sorted(
            p
            for p in directory.glob("trace-*.jsonl")
            if p.is_file() and not p.is_symlink()
        )
    except OSError:
        rotated = []
    current = directory / "current.jsonl"
    files = list(rotated)
    # 不跟随软链：统计/账本不该被一个指向别处的链接改写（turn_trace 自己写实体文件）。
    if current.is_file() and not current.is_symlink():
        files.append(current)
    return files


def _window_since(since: Any) -> dt.datetime | None:
    """把 ``since`` 收敛成带时区的 UTC 时间点；``None``/解析不了按「不限」处理。"""
    if since is None:
        return None
    if isinstance(since, dt.datetime):
        moment = since
    else:
        try:
            moment = parse_ts(since)
        except (ValueError, TypeError):
            return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    return moment.astimezone(dt.timezone.utc)


def _window_until(until: Any) -> dt.datetime | None:
    """把 ``until`` 收敛成带时区的 UTC 上界；``None``/解析不了按「不限」处理。"""
    return _window_since(until)


def _split_from_trace(
    record: Mapping[str, Any], since: Any = None, until: Any = None
) -> Split | None:
    # A late judge backfill row annotates an existing call; it is never a call
    # of its own, so it must not be priced even if it ever carries usage.
    if record.get("record_kind") == "judge_backfill":
        return None
    purpose = purposes_from_phase(record.get("phase"))
    if purpose is None:
        return None
    try:
        ts = parse_ts(record.get("ts"))
    except (ValueError, TypeError):
        return None
    cutoff = _window_since(since)
    if cutoff is not None and ts < cutoff:
        return None
    upper = _window_until(until)
    if upper is not None and ts > upper:
        return None
    usage = record.get("usage")
    usage = usage if isinstance(usage, Mapping) else {}
    try:
        input_tokens = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
        output_tokens = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    except (TypeError, ValueError):
        input_tokens = output_tokens = 0
    model = str(record.get("model") or record.get("requested_model") or "unknown")
    provider = str(record.get("provider") or "dashscope")
    return Split(
        day=beijing_day(ts),
        purpose=purpose,
        provider=provider,
        model=model,
        input_tokens=max(0, input_tokens),
        output_tokens=max(0, output_tokens),
        calls=1,
    )


def _splits_from_trace_file(
    path: Path, since: Any = None, until: Any = None
) -> dict[tuple, Split]:
    rows: dict[tuple, Split] = {}
    try:
        handle = path.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return rows
    with handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, Mapping):
                continue
            split = _split_from_trace(record, since, until)
            if split is None:
                continue
            key = (split.day, split.purpose, split.provider, split.model)
            existing = rows.get(key)
            if existing is None:
                rows[key] = split
            else:
                existing.merge(split)
    return rows


def _cached_trace_file(path: Path, since: Any = None, until: Any = None) -> dict[tuple, Split]:
    cutoff = _window_since(since)
    upper = _window_until(until)
    if cutoff is not None or upper is not None:
        # 时间窗口过滤后的桶不能复用「全量」缓存：按窗口重扫，正确性优先。
        return _splits_from_trace_file(path, cutoff, upper)
    try:
        stat = path.stat()
    except OSError:
        return {}
    key = str(path)
    with _LOCK:
        cached = _FILE_CACHE.get(key)
        if cached and cached[0] == stat.st_size and cached[1] == stat.st_mtime_ns:
            return cached[2]
    rows = _splits_from_trace_file(path)
    with _LOCK:
        _FILE_CACHE[key] = (stat.st_size, stat.st_mtime_ns, rows)
    return rows


_DELEGATION_COST_PATHS = (
    ("total_including_auxiliary", "estimated_cost_usd"),
    ("grand_total", "estimated_cost_usd"),
    (None, "estimated_cost_usd"),
    (None, "cost_usd"),
)


def _delegation_cost(usage: Mapping[str, Any]) -> float | None:
    for parent, key in _DELEGATION_COST_PATHS:
        node: Any = usage.get(parent) if parent else usage
        if isinstance(node, Mapping):
            value = node.get(key)
            if value is not None:
                try:
                    number = float(value)
                    if math.isfinite(number) and number >= 0:
                        return number
                except (TypeError, ValueError, OverflowError):
                    continue
    return None


def _splits_from_delegation(
    root: Path, since: Any = None, until: Any = None
) -> dict[tuple, Split]:
    rows: dict[tuple, Split] = {}
    cutoff = _window_since(since)
    upper = _window_until(until)
    # Worker lanes emit host-owned receipts outside the child-writable job tree.
    try:
        receipts = sorted((root / "tasks").glob("t-*/*.receipts/worker-usage-*.json"))
    except OSError:
        receipts = []
    receipt_attempts: set[str] = set()
    for path in receipts:
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            continue
        if not isinstance(data, Mapping):
            continue
        attempt_id = data.get("attempt_id")
        if isinstance(attempt_id, str) and attempt_id:
            receipt_attempts.add(attempt_id)
        usd = _delegation_cost(data)
        unknown = data.get("cost_unknown") is True or usd is None
        try:
            ts = dt.datetime.fromtimestamp(path.stat().st_mtime, dt.timezone.utc)
        except OSError:
            continue
        if cutoff is not None and ts < cutoff or upper is not None and ts > upper:
            continue
        # Missing usage proves an attempt; an explicit zero (e.g. route_rejected)
        # proves no calls and must not be inflated into one.
        calls: Any = data.get("api_calls")
        calls = calls if type(calls) is int and (calls > 0 or (
            calls == 0 and data.get("status") in {"route_rejected", "preflight_failed"} and not unknown)) else 1
        split = Split(day=beijing_day(ts), purpose="delegation",
                      provider=str(data.get("provider") or "unknown"),
                      model=str(data.get("model") or "unknown"),
                      units=0.0 if unknown or usd is None else usd, unit_kind="usd",
                      calls=calls, cost_unknown=unknown)
        key = (split.day, split.purpose, split.provider, split.model)
        # Keep unpriced attempts separate; merging would taint known spend.
        if unknown:
            key += ("cost_unknown",)
        existing = rows.get(key)
        rows[key] = existing.merge(split) if existing else split
    base = root / "delegation"
    try:
        job_dirs = [p for p in base.glob("*/*") if p.is_dir()]
        job_dirs += [p for p in (root / "tasks").glob("t-*/*") if p.is_dir()]
    except OSError:
        return rows
    for job_dir in job_dirs:
        if job_dir.name in receipt_attempts:
            continue
        path = job_dir / "usage.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, Mapping):
            continue
        usd = _delegation_cost(data)
        if not usd:
            continue
        try:
            ts = dt.datetime.fromtimestamp(path.stat().st_mtime, dt.timezone.utc)
        except OSError:
            continue
        if cutoff is not None and ts < cutoff:
            continue
        if upper is not None and ts > upper:
            continue
        model = str(data.get("model") or "delegation")
        provider = str(data.get("provider") or "hermes-delegation")
        split = Split(
            day=beijing_day(ts),
            purpose="delegation",
            provider=provider,
            model=model,
            units=usd,
            unit_kind="usd",
            calls=1,
        )
        key = (split.day, split.purpose, split.provider, split.model)
        existing = rows.get(key)
        rows[key] = existing.merge(split) if existing else split
    return rows


def _splits_from_receipts(
    root: Path, since: Any = None, until: Any = None
) -> dict[tuple, Split]:
    rows: dict[tuple, Split] = {}
    cutoff = _window_since(since)
    upper = _window_until(until)
    path = root / RECEIPTS_DIRNAME / RECEIPTS_NAME
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return rows
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, Mapping):
            continue
        purpose = str(record.get("purpose") or "")
        if purpose not in ("image", "video", "moa", "chat", "think", "memory", "delegation"):
            continue
        try:
            ts = parse_ts(record.get("ts"))
        except (ValueError, TypeError):
            continue
        if cutoff is not None and ts < cutoff:
            continue
        if upper is not None and ts > upper:
            continue
        try:
            units = float(record.get("units") or 0.0)
        except (TypeError, ValueError):
            continue
        reported = record.get("reported_cny")
        try:
            reported_cny = float(reported) if reported is not None else None
        except (TypeError, ValueError):
            reported_cny = None
        unit_kind = str(record.get("unit_kind") or ("image" if purpose == "image" else "second" if purpose == "video" else ""))
        split = Split(
            day=beijing_day(ts),
            purpose=purpose,
            provider=str(record.get("provider") or "dashscope"),
            model=str(record.get("model") or "unknown"),
            units=units,
            unit_kind=unit_kind,
            resolution=str(record.get("resolution") or ""),
            reported_cny=reported_cny,
            calls=1,
        )
        key = (split.day, split.purpose, split.provider, split.model)
        existing = rows.get(key)
        rows[key] = existing.merge(split) if existing else split
    return rows


def collect_splits(
    root: Path | str | None = None, *, since: Any = None, until: Any = None
) -> dict[tuple, Split]:
    """Read every source and return merged buckets (all records, or ``since <= ts <= until``).

    ``since`` / ``until`` 是可选边界（aware datetime 或 ISO 串）：给了就按每条记录自己的
    时间戳过滤，窗口与调用统计口径一致（不再按北京「天」整日计入）。``until`` 是闭区间
    上界，指定历史 ``now`` 时靠它排除「之后」的记录。
    """
    base = Path(root) if root is not None else default_data_root()
    cutoff = _window_since(since)
    upper = _window_until(until)
    rows: dict[tuple, Split] = {}
    for path in _trace_files(base):
        for key, split in _cached_trace_file(path, cutoff, upper).items():
            existing = rows.get(key)
            rows[key] = existing.merge(split) if existing else replace(split)
    for source in (
        _splits_from_delegation(base, cutoff, upper),
        _splits_from_receipts(base, cutoff, upper),
    ):
        for key, split in source.items():
            existing = rows.get(key)
            rows[key] = existing.merge(split) if existing else split
    return rows


def _env_mode(environ: Mapping[str, str] | None = None) -> str:
    raw = str((environ or os.environ).get(MODE_ENV) or "").strip().lower()
    return raw if raw in MODES else DEFAULT_MODE


def _env_cap(environ: Mapping[str, str] | None = None) -> float:
    raw = str((environ or os.environ).get(CAP_ENV) or "").strip()
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_CAP_CNY
    return value if value > 0 else DEFAULT_CAP_CNY


def _env_cadence(environ: Mapping[str, str] | None = None) -> float:
    raw = str((environ or os.environ).get(CADENCE_ENV) or "").strip()
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_CADENCE_FACTOR
    return value if value >= 1.0 else DEFAULT_CADENCE_FACTOR


def current_ledger(
    root: Path | str | None = None,
    *,
    day: str | None = None,
    book: PriceBook | None = None,
    now: Any | None = None,
    ttl: float = _CACHE_TTL_SECONDS,
) -> DayLedger:
    """Today's ledger, with a short in-process cache (daemon calls it often)."""
    base = Path(root) if root is not None else default_data_root()
    target_day = day or beijing_day(now or beijing_now())
    book = book or PriceBook.from_file()
    key = (str(base), target_day, id(book))
    now_mono = dt.datetime.now().timestamp()
    with _LOCK:
        hit = _LEDGER_CACHE.get(key)
        if hit and (now_mono - hit[0]) < ttl:
            return hit[1]
    ledger = summarize_rows(collect_splits(base).values(), book, target_day)
    with _LOCK:
        _LEDGER_CACHE[key] = (now_mono, ledger)
    return ledger


# --------------------------------------------------------------------------- #
# the gate
# --------------------------------------------------------------------------- #

_POLICY = {
    "normal": {
        "allow_think": True,
        "allow_delegation": True,
        "delegation_priority": "any",
        "allow_moa": True,
        "allow_image": True,
        "allow_video": True,
        "allow_memory": True,
    },
    "throttle": {
        "allow_think": True,  # allowed, but the cadence factor stretches the interval
        "allow_delegation": True,  # high priority only
        "delegation_priority": "high",
        "allow_moa": False,
        "allow_image": True,
        "allow_video": True,
        "allow_memory": True,
    },
    "pause": {
        "allow_think": False,
        "allow_delegation": False,
        "delegation_priority": "none",
        "allow_moa": False,
        "allow_image": False,
        "allow_video": False,
        "allow_memory": True,  # memory compaction keeps JARVIS coherent; cheap
    },
}


@dataclass(frozen=True)
class Decision:
    mode: str
    day: str
    cap_cny: float
    spent_cny: float
    percent: float
    level: str  # effective level (what is actually enforced)
    would_level: str  # level implied by spend, regardless of mode
    enforced: bool
    cadence_factor: float
    allow_think: bool
    allow_delegation: bool
    delegation_priority: str
    allow_moa: bool
    allow_image: bool
    allow_video: bool
    allow_memory: bool
    chat_always_allowed: bool = True

    def allows(self, purpose: str, priority: str = "normal") -> bool:
        purpose = str(purpose or "").strip().lower()
        if purpose == "chat":
            return True  # Sir speaking is never blocked - the one hard rule
        if purpose == "memory":
            return bool(self.allow_memory)
        if not self.enforced:
            return True
        if purpose == "think":
            return self.allow_think
        if purpose in {"delegation", "task"}:
            if self.delegation_priority == "none":
                return False
            if self.delegation_priority == "high":
                return str(priority).lower() in ("high", "critical", "urgent")
            return self.allow_delegation
        if purpose == "moa":
            return self.allow_moa
        if purpose == "image":
            return self.allow_image
        if purpose == "video":
            return self.allow_video
        return True

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "day": self.day,
            "cap_cny": round(self.cap_cny, 4),
            "spent_cny": round(self.spent_cny, 6),
            "percent": round(self.percent, 4),
            "level": self.level,
            "would_level": self.would_level,
            "enforced": self.enforced,
            "cadence_factor": self.cadence_factor,
            "allow": {
                "chat": True,
                "think": self.allow_think,
                "memory": self.allow_memory,
                "delegation": self.allow_delegation,
                "delegation_priority": self.delegation_priority,
                "moa": self.allow_moa,
                "image": self.allow_image,
                "video": self.allow_video,
            },
        }


def decide(
    ledger: DayLedger,
    *,
    mode: str | None = None,
    cap_cny: float | None = None,
    cadence_factor: float | None = None,
    environ: Mapping[str, str] | None = None,
) -> Decision:
    mode_value = mode if mode in MODES else _env_mode(environ)
    cap = float(cap_cny) if cap_cny is not None else _env_cap(environ)
    cadence = float(cadence_factor) if cadence_factor is not None else _env_cadence(environ)
    if cap <= 0:
        cap = DEFAULT_CAP_CNY
    spent = max(0.0, float(ledger.total_cny))
    percent = (spent / cap) * 100.0 if cap > 0 else (float("inf") if spent > 0 else 0.0)
    if percent >= PAUSE_PCT:
        would_level = "pause"
    elif percent >= THROTTLE_PCT:
        would_level = "throttle"
    else:
        would_level = "normal"
    enforced = mode_value == "on"
    level = would_level if enforced else "normal"
    policy = _POLICY[level]
    return Decision(
        mode=mode_value,
        day=ledger.day,
        cap_cny=cap,
        spent_cny=spent,
        percent=percent,
        level=level,
        would_level=would_level,
        enforced=enforced,
        cadence_factor=cadence if level != "normal" else 1.0,
        allow_think=policy["allow_think"],
        allow_delegation=policy["allow_delegation"],
        delegation_priority=policy["delegation_priority"],
        allow_moa=policy["allow_moa"],
        allow_image=policy["allow_image"],
        allow_video=policy["allow_video"],
        allow_memory=policy["allow_memory"],
    )


def evaluate(
    root: Path | str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    book: PriceBook | None = None,
    now: Any | None = None,
) -> tuple[DayLedger, Decision]:
    base = Path(root) if root is not None else default_data_root()
    book = book or PriceBook.from_file()
    ledger = current_ledger(base, book=book, now=now)
    return ledger, decide(ledger, environ=environ)


def channel_allows(
    purpose: str,
    *,
    priority: str = "normal",
    root: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
    book: PriceBook | None = None,
) -> bool:
    """Convenience wrapper used by call sites that only need a yes/no."""
    _ledger, decision = evaluate(root, environ=environ, book=book)
    return decision.allows(purpose, priority=priority)


def adjust_thought_delay(
    base_delay: float,
    *,
    active: bool = False,
    root: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
    book: PriceBook | None = None,
) -> float:
    """Stretch (or, at 100%, push past midnight) the thinking interval."""
    try:
        delay = float(base_delay)
    except (TypeError, ValueError):
        return base_delay
    _ledger, decision = evaluate(root, environ=environ, book=book)
    if not decision.enforced:
        return delay
    if decision.level == "pause":
        if active:
            return delay * max(1.0, decision.cadence_factor)
        return max(delay, seconds_until_beijing_midnight() + 5.0)
    if decision.level == "throttle":
        return delay * max(1.0, decision.cadence_factor)
    return delay


# --------------------------------------------------------------------------- #
# snapshot + mind events
# --------------------------------------------------------------------------- #


def write_snapshot(
    root: Path | str | None = None,
    ledger: DayLedger | None = None,
    decision: Decision | None = None,
    *,
    force: bool = False,
) -> Path:
    """Write the read-only ``cost-snapshot.json`` the 运转台 reads."""
    base = Path(root) if root is not None else default_data_root()
    if ledger is None or decision is None:
        ledger, decision = evaluate(base)
    target = base / SNAPSHOT_NAME
    now = dt.datetime.now(dt.timezone.utc)
    with _LOCK:
        last = _SNAPSHOT_AT.get(str(target), 0.0)
        if not force and last and (now.timestamp() - last) < _SNAPSHOT_MIN_INTERVAL:
            return target
    payload: dict[str, Any] = {
        "schema": "jarvis.cost_snapshot/1",
        "readonly": True,
        "generated_at": now.isoformat(),
        "beijing_day": ledger.day,
        "currency": CNY,
        "cap_cny": round(decision.cap_cny, 4),
        "spent_cny": round(ledger.total_cny, 6),
        "percent": round(decision.percent, 4),
        "remaining_cny": round(max(0.0, decision.cap_cny - ledger.total_cny), 6),
        "mode": decision.mode,
        "level": decision.level,
        "would_level": decision.would_level,
        "enforced": decision.enforced,
        "gate": decision.to_dict(),
        "usage": ledger.to_dict(),
    }
    for key in ("known_spent_cny", "cost_unknown", "spent_is_lower_bound", "unknown_calls",
                "estimated_calls", "unpriced_calls", "spent_display"):
        payload[key] = payload["usage"][key]
    try:
        base.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
        try:
            os.write(fd, json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))
            os.fchmod(fd, 0o644)
        finally:
            os.close(fd)
        os.replace(tmp, target)
    except OSError:
        return target
    with _LOCK:
        _SNAPSHOT_AT[str(target)] = now.timestamp()
    return target


def _gate_state_path(root: Path) -> Path:
    return root / GATE_STATE_NAME


def emit_crossings(
    store: Any,
    ledger: DayLedger,
    decision: Decision,
    root: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Write one mind event per upward threshold crossing per day.

    ``store`` is a ``MindStore``-like object with
    ``append(category, payload, source=..., refs=...)``.  Failures are swallowed:
    the gate must never take the daemon down over bookkeeping.
    """
    base = Path(root) if root is not None else default_data_root()
    if not decision.enforced:
        # off: 不记录也不执行；shadow: 只在快照/账上体现，不写 mind 事件，
        # 因为 mind 事件的用途是让 JARVIS 自行行动（执行），shadow 下不执行。
        return []
    path = _gate_state_path(base)
    state: dict[str, Any] = {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            state = loaded
    except (OSError, ValueError):
        state = {}
    if state.get("day") != ledger.day:
        state = {"day": ledger.day, "level": "normal", "emitted": {}}
    emitted = state.setdefault("emitted", {})
    current_rank = LEVEL_RANK.get(decision.would_level, 0)
    last_rank = LEVEL_RANK.get(str(state.get("level") or "normal"), 0)
    events: list[dict[str, Any]] = []
    if current_rank > last_rank:
        for level in ("throttle", "pause"):
            if LEVEL_RANK[level] <= last_rank or LEVEL_RANK[level] > current_rank:
                continue
            if level in emitted:
                continue
            payload = {
                "kind": "cost_cap_crossed",
                "level": level,
                "beijing_day": ledger.day,
                "spent_cny": round(ledger.total_cny, 6),
                "cap_cny": round(decision.cap_cny, 4),
                "percent": round(decision.percent, 4),
                "mode": decision.mode,
                "enforced": decision.enforced,
                "by_purpose_cny": {p: round(v, 6) for p, v in ledger.by_purpose.items()},
                "price_unknown_cny": round(ledger.unknown_cost_cny, 6),
                "note": "JARVIS 自行降频/暂停，不报警给人；对话不受影响",
            }
            try:
                append = getattr(store, "append", None)
                if append is not None:
                    append(EVENT_CATEGORY, payload, source=SOURCE)
            except Exception:
                continue
            emitted[level] = dt.datetime.now(dt.timezone.utc).isoformat()
            events.append(payload)
        state["level"] = decision.would_level
    # Never walk the stored level back down inside one day: a dip below 100% due
    # to a price refresh must not re-arm the notification (and the policy at pause
    # stays pause until midnight - see docs/reports/SELFDEV_costcap.md).
    try:
        base.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        pass
    return events


def refresh(
    root: Path | str | None = None,
    store: Any | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    book: PriceBook | None = None,
) -> dict[str, Any]:
    """Recompute, write the snapshot and emit mind events.  Returns the snapshot dict."""
    base = Path(root) if root is not None else default_data_root()
    book = book or PriceBook.from_file()
    ledger, decision = evaluate(base, environ=environ, book=book)
    path = write_snapshot(base, ledger, decision)
    if store is not None:
        emit_crossings(store, ledger, decision, base)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    return data if isinstance(data, dict) else {}


def record_receipt(
    root: Path | str | None = None,
    *,
    provider: str,
    model: str,
    purpose: str,
    units: float = 0.0,
    unit_kind: str = "",
    resolution: str = "",
    reported_cny: float | None = None,
    ts: Any | None = None,
    meta: Mapping[str, Any] | None = None,
) -> Path:
    """Append one billing receipt (used by image/video plugins).

    A receipt is the plugin's own account of what it billed; the ledger trusts
    ``reported_cny`` when present, otherwise prices ``units`` from the price book.
    """
    base = Path(root) if root is not None else default_data_root()
    directory = base / RECEIPTS_DIRNAME
    directory.mkdir(parents=True, exist_ok=True)
    stamp = parse_ts(ts).isoformat() if ts is not None else dt.datetime.now(dt.timezone.utc).isoformat()
    record: dict[str, Any] = {
        "id": uuid.uuid4().hex,
        "ts": stamp,
        "provider": provider,
        "model": model,
        "purpose": purpose,
        "units": float(units or 0.0),
        "unit_kind": unit_kind or ("image" if purpose == "image" else "second" if purpose == "video" else ""),
    }
    if resolution:
        record["resolution"] = resolution
    if reported_cny is not None:
        record["reported_cny"] = float(reported_cny)
    if meta:
        record["meta"] = dict(meta)
    path = directory / RECEIPTS_NAME
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, json.dumps(record, ensure_ascii=False).encode("utf-8") + b"\n")
    finally:
        os.close(fd)
    with _LOCK:
        _FILE_CACHE.pop(str(path), None)
        _LEDGER_CACHE.clear()
    return path
