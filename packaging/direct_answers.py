"""Deterministic lookup answers for Sir's factual questions (dlg-l0).

Six narrow intents (time, hosted addresses, unfinished development, model
balance/spend, today's body data, today's location) are recognised with
conservative keyword+shape rules.  A hit is *never* allowed to bypass the
model: the caller injects the fetched row as a "verified facts" block and the
model still speaks in JARVIS's own voice.

Every fetcher is read-only and reads the real source directly:

* time              -> :mod:`local_clock` (Asia/Shanghai)
* hosted addresses  -> :mod:`hosted_systems` (inventory ``hosted_systems.json``
                       plus the launcher's probe snapshot; its readers are reused,
                       never re-implemented here)
* unfinished work   -> ``/var/lib/jarvis/devmap/features.json``
* model balance     -> ``<loop-data>/cost-snapshot.json`` (costcap, schema
                       ``jarvis.cost_snapshot/1``; the 运转台 snapshot is the
                       second source).  A snapshot older than two hours is
                       reported as 可能过期 with its timestamp, never as fresh.
* body / location   -> :mod:`senses.digest` over the senses data root

A missing/unreadable source yields an explicit "不知道" fact, never an empty
string and never a guess.  ``JARVIS_L0_MODE`` is ``off`` / ``shadow`` /
``on`` (default ``shadow``): shadow only records the hit, on injects it.
"""

from __future__ import annotations

try:
    from site_paths import site_path as _site_path
except ImportError:
    from packaging.site_paths import site_path as _site_path

import json
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Iterable, Sequence

import local_clock

MODE_ENV = "JARVIS_L0_MODE"
DEFAULT_MODE = "shadow"
VALID_MODES = ("off", "shadow", "on")

# Conservative gate: a weak keyword-only match scores below this and is left
# to the model.  Only a shape-qualified ("strong") rule may answer.  The
# negative-control test lowers this to 0 to prove weak matches would misfire.
CONFIDENCE_THRESHOLD = 0.8
STRONG_SCORE = 1.0
WEAK_SCORE = 0.45

FEATURES_PATH = Path(_site_path("/var/lib/jarvis/devmap/features.json"))

# costcap truth source (packaging/cost_ledger.py): schema "jarvis.cost_snapshot/1".
COSTCAP_SCHEMA = "jarvis.cost_snapshot/1"
COSTCAP_SNAPSHOT_NAME = "cost-snapshot.json"
COSTCAP_DATA_ROOT_ENV = "JARVIS_LOOP_DATA"
# Second source: the 运转台's own snapshot (cost agent leaves), used only when
# the costcap snapshot is unreadable.
LEGACY_COST_SNAPSHOT_PATH = Path("/opt/sir-apps/ops/state/snapshot.json")
# A snapshot older than this is reported as 可能过期 with its timestamp.
COST_FRESH_SECONDS = 2 * 60 * 60

DEFAULT_SENSES_ROOT = Path(_site_path("/var/lib/jarvis/senses"))
SENSES_ROOT_ENV = "JARVIS_SENSES_ROOT"


# ---------------------------------------------------------------------------
# Intent rules
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Rule:
    intent: str
    strong: tuple[str, ...]
    weak: tuple[str, ...]


_RULES: tuple[Rule, ...] = (
    Rule(
        "time",
        strong=(
            r"^(?:现在|当前|此刻)(?:是)?(?:几点|什么时间|啥时间|时间是多少|几号|星期几|周几)(?:了|啊|呢)?$",
            r"^(?:今天|今日)(?:是)?(?:几号|星期几|周几|什么日子)(?:了|啊|呢)?$",
            r"^(?:报一下|告诉我|帮我看看?|查一下)?(?:现在|当前)?的?(?:时间|几点)(?:了|啊|呢)?$",
            r"^(?:现在|当前)时间(?:是)?(?:多少|几点)(?:了|啊|呢)?$",
        ),
        weak=(r"(?:几点|时间|星期几|周几|几号)",),
    ),
    Rule(
        "address",
        strong=(
            r"^(?:运转台|控制台|管理台|门户)(?:的)?(?:地址|网址|入口|链接)?(?:是什么|是多少|在哪|在哪里|在哪儿|是啥)(?:啊|呢)?$",
            r"^(?:各系统|所有系统|这些系统|系统)(?:的)?(?:地址|网址|入口|链接)(?:是什么|是多少|在哪|有哪些|列表|清单)?(?:啊|呢)?$",
            r"^(?:地址|网址|入口|链接)(?:是什么|是多少|在哪)(?:啊|呢)?$",
            r"^(?:给我|告诉我|报一下|帮我查一下|查一下)?(?:运转台|控制台|管理台|各系统)(?:的)?(?:地址|网址|入口|链接)(?:啊|呢)?$",
            r"^(?:我的|这台)?(?:服务器|主机|机器|电脑)(?:的)?(?:地址|网址|ip|IP|IP地址)(?:是什么|是多少|在哪|在哪里|在哪儿|是啥)(?:啊|呢)?$",
        ),
        weak=(r"(?:运转台|控制台|地址|网址|入口|链接|门户|系统)",),
    ),
    Rule(
        "unfinished",
        strong=(
            r"^(?:我)?(?:还有|还剩|剩下|剩)(?:什么|哪些|多少|啥).{0,6}(?:没做完|没完成|没做|未完成|没干|待办|要做|要完成)(?:的)?(?:啊|呢)?$",
            r"^(?:我)?(?:什么|哪些|多少).{0,6}(?:还没做|没做完|没完成|未完成|待完成|待办)(?:的)?(?:啊|呢)?$",
            r"^(?:没做完|未完成|待办)(?:的)?(?:有|是)?(?:哪些|什么|多少|啥|列表|清单)(?:啊|呢)?$",
            r"^(?:开发|工程)?(?:进度|待办)(?:怎么样|如何|是什么|有哪些|到哪了)(?:了)?$",
            r"^(?:我)?(?:现在|目前)?(?:还有什么|还有哪些|还剩什么|还剩哪些)(?:.{0,4})(?:要做|没做|没完成|待办)(?:啊|呢)?$",
        ),
        weak=(r"(?:没做完|未完成|待办|进度|还没做|要做)",),
    ),
    Rule(
        "cost",
        strong=(
            r"^(?:模型|账户|账号|api|API)?(?:的)?余额(?:还)?(?:剩|有)?(?:是多少|多少|多少钱|多少额度)?(?:了)?(?:啊|呢)?$",
            r"^(?:我)?(?:的)?(?:模型|账户|账号|api|API)?余额(?:还)?(?:剩|有)?(?:是多少|多少|多少钱|多少额度)?(?:了)?(?:啊|呢)?$",
            r"^(?:今天|今日)(?:一共)?(?:花了|花费|用了|消耗)(?:多少|多少钱)(?:钱)?(?:啊|呢)?$",
            r"^(?:今天|今日)(?:的)?(?:花费|成本|花销|开销)(?:是|有|为)?(?:多少|多少钱)?(?:啊|呢)?$",
            r"^(?:查一下|看一下|告诉我|报一下)?(?:模型|账户|账号|api)?(?:余额|花费|成本)(?:啊|呢)?$",
            r"^(?:我)?(?:现在)?还有(?:多少|几)(?:钱|额度)(?:了)?(?:啊|呢)?$",
            r"^(?:我)?(?:现在)?还剩(?:多少|几)?(?:钱|额度)(?:了)?(?:啊|呢)?$",
        ),
        weak=(r"(?:余额|花费|成本|花销|额度)",),
    ),
    Rule(
        "health",
        strong=(
            r"^(?:(?:今天|今日)(?:我)?|(?:我)(?:今天|今日))(?:走|跑)了(?:多少|几步|多少步)?(?:步)?(?:啊|呢)?$",
            r"^(?:(?:今天|今日)(?:我)?|(?:我)(?:今天|今日))(?:走了|跑了|步数)(?:多少|几步|多少步)?(?:步)?(?:啊|呢)?$",
            r"^(?:(?:今天|今日)(?:我)?|(?:我)(?:今天|今日))(?:的)?(?:步数|身体数据|健康数据|健康|心率|睡眠)(?:是|有|怎么样|如何|多少)?(?:啊|呢)?$",
            r"^(?:今天|今日)(?:走了|跑了)(?:多少|几步)(?:步|公里|米)?(?:啊|呢)?$",
            r"^(?:查一下|看一下|告诉我|报一下)?(?:今天|今日)(?:的)?(?:步数|身体数据|身体|健康数据|健康|心率|睡眠)(?:啊|呢)?$",
            r"^(?:我)?(?:今天|今日)(?:身体|健康)(?:怎么样|如何|还好吗)(?:啊|呢)?$",
        ),
        weak=(r"(?:步数|走了|心率|睡眠|身体数据|健康数据)",),
    ),
    Rule(
        "location",
        strong=(
            r"^(?:我)?(?:现在|此刻)(?:在|位于)(?:哪|哪里|哪儿)(?:啊|呢)?$",
            r"^(?:我)?(?:今天|今日)(?:在|位于)(?:哪|哪里|哪儿)(?:啊|呢)?$",
            r"^(?:今天|今日)(?:的)?(?:位置|地点)(?:是|在)?(?:哪|哪里|哪儿)?(?:啊|呢)?$",
            r"^(?:今天|今日)(?:去了|去过)(?:哪|哪里|哪儿)(?:啊|呢)?$",
            r"^(?:查一下|看一下|告诉我|报一下)?(?:我)?(?:现在|今天|今日)(?:的)?(?:位置|地点|在哪)(?:啊|呢)?$",
        ),
        weak=(r"(?:在哪|位置|地点|去了哪|去过哪)",),
    ),
)

_COMPILED: tuple[tuple[Rule, tuple[re.Pattern[str], ...], tuple[re.Pattern[str], ...]], ...] = tuple(
    (
        rule,
        tuple(re.compile(p) for p in rule.strong),
        tuple(re.compile(p) for p in rule.weak),
    )
    for rule in _RULES
)

_TRAILING = re.compile(r"[\s。.!！?？~～,，、;；:：]+$")


def _normalise(text: str) -> str:
    """Trim and collapse whitespace, drop trailing punctuation."""

    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return _TRAILING.sub("", text)


def detect(text: str) -> str | None:
    """Return the intent name for a question, or None if unsure.

    Only strong (shape-qualified) matches pass the confidence gate.  A weak
    keyword match is deliberately treated as "not sure" and handed back to
    the model.
    """

    normalised = _normalise(text)
    if not normalised:
        return None
    for rule, strong, weak in _COMPILED:
        score = 0.0
        if any(pattern.search(normalised) for pattern in strong):
            score = STRONG_SCORE
        elif any(pattern.search(normalised) for pattern in weak):
            score = WEAK_SCORE
        if score >= CONFIDENCE_THRESHOLD:
            return rule.intent
    return None


# ---------------------------------------------------------------------------
# Facts / sources
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Sources:
    """All read-only truth paths, injectable so tests can use fake dirs."""

    hosted_systems: Path = Path(__file__).with_name("hosted_systems.json")
    features: Path = FEATURES_PATH
    # costcap snapshot (schema jarvis.cost_snapshot/1); None -> resolved lazily
    # from packaging/cost_ledger.py's data root so import stays cheap.
    cost_snapshot: Path | None = None
    # 运转台 snapshot: second source, only when costcap is unusable.
    cost_fallback: Path = LEGACY_COST_SNAPSHOT_PATH
    senses_root: Path = DEFAULT_SENSES_ROOT
    # root of the launcher's hosted-systems probe snapshot (same as loop-data).
    state_root: Path | None = None


def loop_data_root() -> Path:
    """The costcap data root, resolved by cost_ledger itself (no second rule)."""
    try:
        import cost_ledger  # noqa: PLC0415 - lazy: keep module import cheap

        return cost_ledger.default_data_root()
    except Exception:  # pragma: no cover - cost_ledger always present in prod
        value = os.environ.get(COSTCAP_DATA_ROOT_ENV, "").strip()
        return Path(value) if value else Path(_site_path("/var/lib/jarvis/loop-data"))


def cost_snapshot_path(sources: Sources) -> Path:
    return sources.cost_snapshot or loop_data_root() / COSTCAP_SNAPSHOT_NAME


def state_root_path(sources: Sources) -> Path:
    return sources.state_root or loop_data_root()


def senses_root_from_env() -> Path:
    value = os.environ.get(SENSES_ROOT_ENV, "").strip()
    return Path(value) if value else DEFAULT_SENSES_ROOT


def default_sources() -> Sources:
    return Sources(senses_root=senses_root_from_env())


@dataclass(frozen=True)
class Fact:
    intent: str
    source: str
    ok: bool
    text: str

    def as_record(self) -> dict[str, object]:
        return {"intent": self.intent, "source": self.source, "ok": self.ok, "text": self.text}


def _unknown(intent: str, source: str, reason: str) -> Fact:
    return Fact(intent, source, False, f"不知道：{reason}（真源：{source}）")


def _read_json(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Fetchers (read-only)
# ---------------------------------------------------------------------------


def fetch_time(src: Sources, now: datetime | None = None) -> Fact:
    stamp = local_clock.local_stamp(now)
    zone = local_clock.LOCAL_TZ_NAME
    return Fact("time", f"local_clock:{zone}", True, f"现在是 {stamp}（{zone}，北京时间）。")


def fetch_addresses(src: Sources, now: datetime | None = None) -> Fact:
    """Addresses from the launcher's inventory, reusing hosted_systems' readers.

    No second parser: ``hosted_systems.load`` validates the inventory (id/name/
    url/unit/port) and ``hosted_systems.read_snapshot`` gives the last probe, so
    an address answer never disagrees with what the 运转台 itself shows.
    """
    try:
        import hosted_systems  # noqa: PLC0415 - lazy: keep module import cheap
    except Exception:  # pragma: no cover - ships with the launcher
        return _unknown("address", str(src.hosted_systems), "地址模块不可用")
    path = src.hosted_systems
    try:
        data = hosted_systems.load(path)
    except hosted_systems.InventoryError as exc:
        reason = "地址清单读不到" if str(exc) == "inventory_unreadable" else "地址清单里没有可用条目"
        return _unknown("address", str(path), reason)
    states, stamp = hosted_systems.read_snapshot(state_root_path(src))
    parts: list[str] = []
    seen: set[str] = set()

    def _add(sid: str, name: object, url: object) -> None:
        text_url = str(url or "").strip()
        if not name or not text_url or text_url in seen:
            return
        seen.add(text_url)
        state = str(states.get(sid) or "").strip()
        tail = f"（{state}，{stamp}）" if state and stamp else ""
        parts.append(f"{name}：{text_url}{tail}")

    portal = data.get("portal")
    if isinstance(portal, dict):
        _add("", portal.get("name"), portal.get("url"))
    for item in data.get("systems") or []:
        if isinstance(item, dict):
            _add(str(item.get("id") or ""), item.get("name"), item.get("url"))
    if not parts:
        return _unknown("address", str(path), "地址清单里没有可用条目")
    return Fact("address", str(path), True, "；".join(parts) + "。")


def fetch_unfinished(src: Sources, now: datetime | None = None) -> Fact:
    path = src.features
    try:
        data = _read_json(path)
    except (OSError, ValueError):
        return _unknown("unfinished", str(path), "开发地图读不到")
    nodes = data.get("nodes") if isinstance(data, dict) else None
    if not isinstance(nodes, list):
        return _unknown("unfinished", str(path), "开发地图没有 nodes 列表")
    names: list[str] = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        status = str(node.get("status") or "").strip().lower()
        if status == "done":
            continue
        if node.get("parent") in (None, ""):
            # The tree root is a container, not an actionable item.
            continue
        name = str(node.get("name") or node.get("id") or "").strip()
        if name:
            names.append(name)
    if not names:
        return Fact("unfinished", str(path), True, "开发地图里没有未完成的节点。")
    shown = names[:20]
    suffix = f"，另有 {len(names) - len(shown)} 项" if len(names) > len(shown) else ""
    return Fact(
        "unfinished",
        str(path),
        True,
        f"还没做完的有 {len(names)} 项：" + "、".join(shown) + suffix + "。",
    )


def _find_cost_agent(data: object) -> dict[str, object] | None:
    if not isinstance(data, dict):
        return None
    agents = data.get("agents")
    if not isinstance(agents, list):
        return None
    for agent in agents:
        if isinstance(agent, dict) and str(agent.get("id") or "") == "cost":
            return agent
    return None


def _leaf_by_id(agent: dict[str, object], leaf_id: str) -> dict[str, object] | None:
    leaves = agent.get("leaves")
    if not isinstance(leaves, list):
        return None
    for leaf in leaves:
        if isinstance(leaf, dict) and str(leaf.get("id") or "") == leaf_id:
            return leaf
    return None


def _number(value: object) -> float | None:
    if isinstance(value, bool) or value is None or value == "":
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _money(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _iso_ts(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=local_clock.LOCAL_TZ)
    return parsed.astimezone(local_clock.LOCAL_TZ)


def _age_note(stamp: datetime | None, moment: datetime) -> tuple[bool, str]:
    """(fresh, 说明) — 超过两小时、缺时间戳或时间戳在未来都算不可信。"""
    if stamp is None:
        return False, "快照没写生成时间，判断不了新不新"
    age = (moment - stamp).total_seconds()
    when = f"{stamp:%Y-%m-%d %H:%M}"
    if age < -600:
        return False, f"快照时间 {when} 在未来，时钟可能不对"
    if age > COST_FRESH_SECONDS:
        hours = age / 3600
        return False, f"快照时间 {when}，已经 {hours:.1f} 小时前，超过 2 小时"
    return True, f"快照时间 {when}，{(moment - stamp).total_seconds() / 60:.0f} 分钟前"


def _costcap_fact(path: Path, moment: datetime) -> Fact | None:
    """costcap 快照（首选真源）；schema 不对或没有金额时返回 None 让第二来源接手。"""
    try:
        data = _read_json(path)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or str(data.get("schema") or "") != COSTCAP_SCHEMA:
        return None
    spent = _number(data.get("spent_cny"))
    cap = _number(data.get("cap_cny"))
    remaining = _number(data.get("remaining_cny"))
    if spent is None and remaining is None:
        return None
    parts: list[str] = []
    if spent is not None:
        parts.append(f"今日花费 {_money(spent)} 元")
    if cap is not None:
        parts.append(f"每日上限 {_money(cap)} 元")
    if remaining is not None:
        parts.append(f"额度还剩 {_money(remaining)} 元")
    if not parts:  # pragma: no cover - 上面已经挡过一次
        return None
    day = str(data.get("beijing_day") or "").strip()
    stamp = _iso_ts(data.get("generated_at"))
    fresh, note = _age_note(stamp, moment)
    today = moment.date().isoformat()
    if day and day != today:
        fresh = False
        note += f"；快照是 {day} 这一天的，不是今天（{today}）"
    elif not day:
        fresh = False
        note += "；快照没写是哪一天"
    text = "；".join(parts)
    if fresh:
        return Fact("cost", str(path), True, f"{text}（{note}）。")
    return Fact(
        "cost",
        str(path),
        False,
        f"可能过期：{text}（{note}）；现在的实时值不知道。真源：{path}",
    )


def _legacy_cost_fact(path: Path, moment: datetime) -> Fact | None:
    """运转台快照（第二来源），只给余额与今日花费。"""
    try:
        data = _read_json(path)
    except (OSError, ValueError):
        return None
    agent = _find_cost_agent(data)
    if agent is None:
        return None

    parts: list[str] = []
    balance = _leaf_by_id(agent, "balance")
    if balance is not None and balance.get("metric") not in (None, ""):
        value = balance.get("metric")
        unit = str(balance.get("unit") or "").strip()
        parts.append(f"模型余额 {value} {unit}".rstrip())
    elif agent.get("metric") not in (None, "") and str(agent.get("unit") or "") == "余额":
        parts.append(f"模型余额 {agent['metric']}")

    spent = _leaf_by_id(agent, "today_cost") or _leaf_by_id(agent, "daily_cost")
    if spent is not None and spent.get("metric") not in (None, ""):
        unit = str(spent.get("unit") or "").strip()
        parts.append(f"今日花费 {spent['metric']} {unit}".rstrip())
    else:
        parts.append("今日花费：快照里没有这一项，不知道")

    if not parts:
        return None
    fresh, note = _age_note(_iso_ts(agent.get("as_of")), moment)
    text = "；".join(parts)
    mark = "第二来源（运转台快照）"
    if fresh:
        return Fact("cost", str(path), True, f"{text}（{mark}，{note}）。")
    return Fact(
        "cost",
        str(path),
        False,
        f"可能过期：{text}（{mark}，{note}）；现在的实时值不知道。真源：{path}",
    )


def fetch_cost(src: Sources, now: datetime | None = None) -> Fact:
    """今日花费与额度：costcap 快照优先，运转台快照作第二来源。"""
    moment = local_clock.to_local(now)
    primary = cost_snapshot_path(src)
    fact = _costcap_fact(primary, moment)
    if fact is not None:
        return fact
    fallback = src.cost_fallback
    fact = _legacy_cost_fact(fallback, moment)
    if fact is not None:
        return fact
    return _unknown("cost", f"{primary}（第二来源 {fallback}）", "成本快照不存在或读不到")


def _senses_modules():
    """Import senses.digest lazily so unrelated callers stay cheap."""

    from senses import digest as senses_digest  # noqa: WPS433 (intentional lazy import)

    return senses_digest


def _local_day(value: datetime, now: datetime | None) -> date:
    tz = local_clock.LOCAL_TZ
    return value.astimezone(tz).date()


def fetch_health(src: Sources, now: datetime | None = None) -> Fact:
    digest = _senses_modules()
    db_path = src.senses_root / "health" / "health.db"
    try:
        rows = digest._health_daily_rows(db_path)
    except (OSError, ValueError):
        return _unknown("health", f"senses:digest:day:{db_path}", "身体数据读不到")
    today = local_clock.to_local(now).date()
    row = next((r for r in rows if str(r.get("day") or "") == today.isoformat()), None)
    if row is None:
        return _unknown("health", f"senses:digest:day:{db_path}", "今天还没有身体数据")
    parts: list[str] = []
    if row.get("steps") is not None:
        parts.append(f"步数 {int(round(float(row['steps'])))} 步")
    if row.get("resting_heart_rate") is not None:
        parts.append(f"静息心率 {int(round(float(row['resting_heart_rate'])))} 次/分")
    sleep = row.get("sleep") or []
    if sleep:
        total = timedelta(0)
        for span in sleep:
            try:
                start_dt = datetime.fromisoformat(str(span["start"]))
                end_dt = datetime.fromisoformat(str(span["end"]))
            except (KeyError, TypeError, ValueError):
                continue
            if end_dt > start_dt:
                total += end_dt - start_dt
        if total:
            parts.append(f"睡眠 {len(sleep)} 段，合计 {total.total_seconds() / 3600:.1f} 小时")
        else:
            parts.append(f"睡眠 {len(sleep)} 段")
    if not parts:
        return _unknown("health", f"senses:digest:day:{db_path}", "今天的身体摘要为空")
    return Fact(
        "health",
        f"senses:digest:day:{db_path}",
        True,
        f"今天（{today.isoformat()}）：" + "，".join(parts) + "。",
    )


def fetch_location(src: Sources, now: datetime | None = None) -> Fact:
    digest = _senses_modules()
    tracks = src.senses_root / "tracks"
    try:
        records = digest._location_records(tracks)
    except (OSError, ValueError):
        return _unknown("location", f"senses:digest:location:{tracks}", "定位数据读不到")
    today = local_clock.to_local(now).date()
    todays = [r for r in records if _local_day(r["observed_at"], now) == today]
    if len(todays) < 2:
        return _unknown("location", f"senses:digest:location:{tracks}", "今天还没有足够的定位记录")
    result = digest.DigestBuilder().location(todays, None)
    stays = result.stays
    if not stays:
        return _unknown("location", f"senses:digest:location:{tracks}", "今天还没有停留点")
    last = stays[-1]
    start = last["start"].astimezone(local_clock.LOCAL_TZ)
    end = last["end"].astimezone(local_clock.LOCAL_TZ)
    minutes = int((last["end"] - last["start"]).total_seconds() // 60)
    text = (
        f"今天的最后停留点：{last.get('place_id', '未知地点')}"
        f"（{start:%H:%M}–{end:%H:%M}，约 {minutes} 分钟）；"
        f"今天共 {len(stays)} 个停留点，出行 {len(result.trips)} 段。"
    )
    return Fact("location", f"senses:digest:location:{tracks}", True, text)


FETCHERS: dict[str, Callable[[Sources, datetime | None], Fact]] = {
    "time": fetch_time,
    "address": fetch_addresses,
    "unfinished": fetch_unfinished,
    "cost": fetch_cost,
    "health": fetch_health,
    "location": fetch_location,
}


def lookup(
    text: str,
    *,
    sources: Sources | None = None,
    now: datetime | None = None,
) -> Fact | None:
    """Return a single verified fact for a recognised question, else None."""

    intent = detect(text)
    if intent is None:
        return None
    src = sources or default_sources()
    fetcher = FETCHERS[intent]
    try:
        return fetcher(src, now)
    except Exception as exc:  # noqa: BLE001 - any source failure means "不知道"
        return _unknown(intent, type(exc).__name__, "取数时出错")


# ---------------------------------------------------------------------------
# Prompt injection / tracing
# ---------------------------------------------------------------------------


def mode_from_env() -> str:
    value = os.environ.get(MODE_ENV, "").strip().lower()
    return value if value in VALID_MODES else DEFAULT_MODE


def verified_block(facts: Sequence[Fact]) -> str:
    if not facts:
        return ""
    lines = [f"- {fact.text}" for fact in facts]
    return (
        "\n\n【已核实事实（L0 查表；以下数字以此为准，不许改动）】\n"
        + "\n".join(lines)
        + "\n【已核实事实结束】\n"
    )


def trace_record(mode: str, facts: Sequence[Fact]) -> dict[str, object]:
    return {"mode": mode, "hits": [fact.as_record() for fact in facts]}


def apply_to_prompt(
    prompt: str,
    text: str,
    *,
    mode: str | None = None,
    sources: Sources | None = None,
    now: datetime | None = None,
) -> tuple[str, dict[str, object] | None]:
    """Return (prompt, trace record) for one turn.

    ``off`` leaves the prompt untouched and records nothing.  ``shadow``
    leaves the prompt byte-identical and records the hit.  ``on`` appends the
    verified-facts block after the original prompt.
    """

    chosen = mode or mode_from_env()
    if chosen not in VALID_MODES:
        chosen = DEFAULT_MODE
    if chosen == "off":
        return prompt, None
    fact = lookup(text, sources=sources, now=now)
    if fact is None:
        return prompt, None
    record = trace_record(chosen, [fact])
    if chosen == "shadow":
        return prompt, record
    return prompt + verified_block([fact]), record


def self_evaluate() -> dict[str, object]:
    """Integration-registry admission hook; static only, no real data read."""

    return {
        "module": "direct_answers",
        "domain": "deterministic L0 lookup answers for factual questions, injected as verified facts",
        "current_version": "six read-only intents (time/address/unfinished/cost/health/location)",
        "known_limitations": [
            "Recognition is intentionally conservative: an unmatched or weak-shaped question is left to the model, not guessed.",
            "A hit still goes through the model; this module injects facts, it never sends a reply itself.",
            "Fetchers use the live local truth sources; the offline self-evaluate does not read them, so a green hook is not proof that any source exists.",
            "No spend history exists in the cost snapshot; today's spend reports 不知道 unless a cost leaf exists.",
            "Balance/spend come from the costcap snapshot first (运转台 snapshot as second source); a snapshot older than two hours is reported as 可能过期 with its timestamp, never as fresh.",
            "Location only reports stays the digest builder derives for today; it is not a live GPS position.",
        ],
        "intents": [rule.intent for rule in _RULES],
    }
