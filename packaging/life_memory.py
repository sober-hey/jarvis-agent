"""生活记忆闭环（D 包）：每天分析定位/健康 → 问 Sir → 学错因 → 定稿写分记忆库。

对外只有 `tick` / `analyze_day` / `pending_cards` / `apply_reply` / `report_lines` /
`self_evaluate` 六个入口，签名按设计 §7.4 固定，E 包按此调用。

三条硬约束：
1. import 无副作用：本模块顶层不建库、不起线程、不联网（`import mode_flags` 只读常量表）。
2. 任何失败都不许抛给 Sir 的对话与 19:00 日报：入口内部吞异常，少一段而不是断链。
3. 所有数值参数只用设计 §4 的名字与初值；高德与轻量模型在测试里全部注入。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import statistics
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

import mode_flags

MODULE = "life_memory"
VERSION = "1.0"
MODE_FLAG = "JARVIS_LIFE_MEMORY_MODE"
PROMPT_VERSION = "lm-1"

# ---------------------------------------------------------------- §4 参数（初值固定）
LIFE_ANALYZE_AT = "18:30"
LIFE_MIN_STAY_SECONDS = 600
LIFE_AMAP_DAILY_CAP = 300
LIFE_POI_RADIUS = 150
LIFE_POI_CACHE_DAYS = 30
LIFE_AUTO_CONFIDENT = 0.9
LIFE_ASK_TTL_SECONDS = 172800
LIFE_MAX_QUESTIONS_PER_DAY = 5
LIFE_PROMOTE_IMPORTANCE = 0.8
LIFE_HEALTH_BASELINE_DAYS = 28
LIFE_LESSONS_IN_PROMPT = 12
LIFE_JUDGE_DAILY_CAP = 200

DOMAINS: tuple[str, ...] = ("location", "health")
DOMAIN_CN = {"location": "定位", "health": "健康"}
KIND_CN = {"home": "家", "work": "公司", "shop": "常去的店", "food": "常去吃饭的地方",
           "leisure": "常去玩的地方", "transit": "常用站点", "other": "常去的地方"}
METRIC_CN = {"steps": "步数", "resting_heart_rate": "静息心率",
             "heart_rate_variability": "心率变异性", "sleep_total": "睡眠"}
CAUSES = ("location_error", "poi_misread", "time_pattern", "baseline", "other")
PLACE_KINDS = ("home", "work", "shop", "food", "leisure", "transit", "other")
#: Sir 的固定背景（提示词里的一句自然语言，不是事实库）。
SIR_BACKGROUND = "Sir 在甘肃天水，新媒体运营工作，工作日白天在公司"
#: amap.search_poi 的 keywords 不接受空串（amap._keywords 要求 1..64 字符），
#: 逆地理只给 base 不含 POI，所以周边搜索用一个类别串代替空串。
POI_KEYWORDS = "餐饮|购物|生活|休闲|商务|住宅"
#: senses.api.default_adapters() 在未设 JARVIS_SENSES_ROOT 时用的根。
DEFAULT_SENSES_ROOT = "/Volumes/扩展硬盘/hermes"

_WEEKDAYS = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")

LOCATION_PROMPT = (
    "你在帮一个人回顾他今天去过的地方。根据停留时间段、时长、地址和周边店铺，"
    "判断他最可能在哪个具体地点、在做什么。必须遵守“已知规则”里的每一条。"
    '只输出 JSON：{"place":地点名,"activity":在做什么（≤12字）,"confidence":0到1,"reason":一句依据}。'
    "不确定就把 confidence 给低，不要编造。"
)
HEALTH_PROMPT = (
    "你在帮一个人解释他今天某项健康指标为什么偏离平常。结合他当天去过的地方和已知规则，"
    "给出最可能的一个原因。"
    '只输出 JSON：{"explanation":一句话,"confidence":0到1}。'
    "没有依据就把 confidence 给低，并说“原因不明”。"
)
REPLY_PROMPT = (
    "你在解析一个人对一组判断的回执。逐条给出判定，没有提到的条目不要编。"
    '只输出 JSON：{"items":[{"no":序号,"verdict":"yes"或"no"或"correct","truth":"他说的真实情况"}]}。'
    "规则：只说“对/是/没错”就全部 yes；“1 对 2 不对，我在公司加班”就是 1 yes、2 correct、"
    "truth=“在公司加班”；“我没去过那”就是 no，truth 照抄原文。"
)
LESSON_PROMPT = (
    "你在把一次纠错变成下次分析要遵守的规则。"
    '只输出 JSON：{"cause":"location_error|poi_misread|time_pattern|baseline|other",'
    '"rule":"一句可执行规则","place_label":"该地点的人话名字，不知道就给空串",'
    '"place_kind":"home|work|shop|food|leisure|transit|other"}。'
)

_SCHEMA: tuple[str, ...] = (
    "PRAGMA journal_mode=WAL",
    """
    CREATE TABLE IF NOT EXISTS place_labels (
      place_id     TEXT PRIMARY KEY,
      lat REAL NOT NULL, lon REAL NOT NULL,
      label        TEXT NOT NULL,
      kind         TEXT NOT NULL DEFAULT 'other',
      usual_activity TEXT NOT NULL DEFAULT '',
      source       TEXT NOT NULL,
      updated_at   REAL NOT NULL,
      CHECK (kind IN ('home','work','shop','food','leisure','transit','other'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS poi_cache (
      place_id   TEXT PRIMARY KEY,
      lat REAL NOT NULL, lon REAL NOT NULL,
      summary_json TEXT NOT NULL,
      fetched_at REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS inferences (
      id          TEXT PRIMARY KEY,
      domain      TEXT NOT NULL,
      day         TEXT NOT NULL,
      subject     TEXT NOT NULL,
      claim       TEXT NOT NULL,
      evidence_json TEXT NOT NULL,
      confidence  REAL NOT NULL,
      state       TEXT NOT NULL,
      inbox_id    TEXT NOT NULL DEFAULT '',
      item_no     INTEGER NOT NULL DEFAULT 0,
      asked_at    REAL, answered_at REAL,
      truth       TEXT NOT NULL DEFAULT '',
      prompt_version TEXT NOT NULL,
      created_at  REAL NOT NULL,
      CHECK (domain IN ('location','health')),
      CHECK (state IN ('auto','pending','asked','confirmed','corrected','expired'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS inf_day ON inferences(domain, day)",
    "CREATE INDEX IF NOT EXISTS inf_inbox ON inferences(inbox_id)",
    """
    CREATE TABLE IF NOT EXISTS lessons (
      id          TEXT PRIMARY KEY,
      domain      TEXT NOT NULL,
      inference_id TEXT NOT NULL,
      wrong_claim TEXT NOT NULL,
      truth       TEXT NOT NULL,
      cause       TEXT NOT NULL,
      rule        TEXT NOT NULL,
      active      INTEGER NOT NULL DEFAULT 1,
      created_at  REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS day_reports (
      domain TEXT NOT NULL, day TEXT NOT NULL,
      pattern TEXT NOT NULL,
      text TEXT NOT NULL,
      finalized_at REAL NOT NULL,
      memory_ref TEXT NOT NULL DEFAULT '',
      PRIMARY KEY (domain, day)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS meta (
      key TEXT PRIMARY KEY, value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS amap_usage (
      day TEXT PRIMARY KEY, calls INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS stats (
      domain TEXT NOT NULL, day TEXT NOT NULL,
      asked INTEGER NOT NULL, confirmed INTEGER NOT NULL,
      corrected INTEGER NOT NULL, expired INTEGER NOT NULL,
      PRIMARY KEY (domain, day)
    )
    """,
)


# --------------------------------------------------------------------- 小工具

def _local_zone():
    from zoneinfo import ZoneInfo

    return ZoneInfo("Asia/Shanghai")


def _on() -> bool:
    """开关是否放行：只有明确的 on 才跑。

    shadow 档必须与 daily_life_section.enabled() 同义（也是 == "on"）：否则
    feature_guard 把开关降成 shadow 之后，分析照跑、卡照开、结论照写进 mind.db，
    而日报段被隐藏 —— 卡永远没人能答，48 小时后被批量作废，还以"影子观察"的名义
    写下了真实记忆。要真正的影子档，得另定义"只分析、不落库、不提问"。
    """
    try:
        return mode_flags.mode(MODE_FLAG) == "on"
    except Exception:  # noqa: BLE001 - 开关坏掉不影响主链路
        return False


def _sh(now: float) -> datetime:
    return datetime.fromtimestamp(float(now), _local_zone())


def _day_of(now: float) -> str:
    return _sh(now).date().isoformat()


def _hhmm(at: datetime) -> str:
    return at.astimezone(_local_zone()).strftime("%H:%M")


def _db_path(root: Path | str | None) -> Path:
    override = str(os.environ.get("JARVIS_LIFE_DB") or "").strip()
    if override:
        return Path(override)
    return Path(root if root is not None else os.environ.get("JARVIS_DATA_ROOT") or ".") / "state" / "life" / "life.db"


def _senses_root() -> Path:
    configured = str(os.environ.get("JARVIS_SENSES_ROOT") or "").strip()
    return Path(configured or DEFAULT_SENSES_ROOT)


def _open(root: Path | str | None) -> sqlite3.Connection:
    """每次操作新开连接（不缓存），WAL + busy_timeout 由 §5.1 规定。"""
    path = _db_path(root)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    conn = sqlite3.connect(path, timeout=5, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    for statement in _SCHEMA:
        conn.execute(statement)
    return conn


@contextlib.contextmanager
def _db(root: Path | str | None) -> Iterator[sqlite3.Connection]:
    conn = _open(root)
    try:
        yield conn
    finally:
        conn.close()


@contextlib.contextmanager
def _txn(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        with contextlib.suppress(sqlite3.Error):
            conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def _ident(prefix: str) -> str:
    return prefix + uuid.uuid4().hex[:12]


def _confidence(value: object) -> float:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    if number != number:  # NaN
        return 0.0
    return max(0.0, min(1.0, number))


_WINDOW_RE = re.compile(r"^\s*(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})\s+")


def _claim_line(claim: str, activity: str = "") -> str:
    text = str(claim or "").strip()
    if activity:
        extra = str(activity).strip()
        # "在住所休息" + "可能在…" 会拼成"可能在在"：活动自带方位词时不再补"在"。
        joiner = "可能" if extra.startswith(("在", "去", "到")) else "可能在"
        return f"{text}，{joiner}{extra}"
    return text


def _report_line(row: Any) -> str:
    """一行日报文本：纠正过的条目用 Sir 说的真实情况，不重复模型的错误猜测。"""
    claim = str(row["claim"] or "").strip()
    window = _WINDOW_RE.match(claim)
    prefix = window.group(0).strip() + " " if window else ""
    if str(row["state"]) == "corrected":
        truth = str(row["truth"] or "").strip()
        if truth:
            return f"{prefix}{truth}".strip()
    return _claim_line(claim, _evidence(row).get("activity", ""))


def _report_sort_key(row: Any) -> tuple[str, float, int]:
    """按当天时间顺序排；没有时间窗的（健康）保持创建顺序。"""
    window = _WINDOW_RE.match(str(row["claim"] or ""))
    return (window.group(1) if window else "99:99", float(row["created_at"] or 0.0),
            int(row["item_no"] or 0))


def _evidence(row: Any) -> dict[str, Any]:
    """evidence_json → dict；dict 与 sqlite3.Row 都吃（Row 没有 .get）。"""
    try:
        raw = row["evidence_json"]
    except (KeyError, IndexError, TypeError):
        return {}
    try:
        body = json.loads(str(raw or "{}"))
    except (TypeError, ValueError):
        return {}
    return body if isinstance(body, dict) else {}


def _route() -> str:
    import light_judge

    return light_judge.PINNED_DS_FLASH


def _call_judge(judge_fn: Callable[..., Any] | None, *, task: str, system_prompt: str,
                payload: Mapping[str, Any], schema_keys: Mapping[str, type],
                root: Path | str | None) -> dict[str, Any] | None:
    """轻量模型调用：任何失败都只是 None（调用方各有降级）。"""
    if judge_fn is None:
        return None
    try:
        result = judge_fn(task=task, system_prompt=system_prompt, user_payload=payload,
                          schema_keys=schema_keys, route=_route(),
                          daily_cap=LIFE_JUDGE_DAILY_CAP, root=root)
    except Exception:  # noqa: BLE001 - 模型/网络失败不能影响主链路
        return None
    return result if isinstance(result, dict) else None


AMAP_KEY_CANDIDATES = ("data/.jarvis/amap.key", ".jarvis/amap.key")


def _amap_client() -> Any:
    """地图客户端；找不到 key 时返回 None，并用一行 stderr 说明（不打印 key）。

    2026-11-24 生产首跑：daemon 的 HOME 不一定等于推理用的 HOME，
    `from_environment()` 只认 AMAP_API_KEY 或 `~/.jarvis/amap.key`，于是
    整条定位链静默退化成"在未知"，而日报里看到的是模型拿背景句凑的答案。
    所以这里显式补上 JARVIS_BASE 下的 key 路径。
    """
    try:
        import amap
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write("life-memory: amap import failed %s\n" % type(exc).__name__)
        return None
    try:
        client = amap.AmapClient.from_environment()
        if client is not None:
            return client
    except Exception:  # noqa: BLE001
        pass
    bases = []
    if os.environ.get("JARVIS_BASE"):
        bases.append(Path(os.environ["JARVIS_BASE"]))
    bases.append(Path("/Volumes/扩展硬盘/软件开发/JARVIS"))
    for base in bases:
        for rel in AMAP_KEY_CANDIDATES:
            path = base / rel
            try:
                key = path.read_text(encoding="utf-8").strip()
            except OSError:
                continue
            if not key:
                continue
            try:
                return amap.AmapClient(key)
            except Exception:  # noqa: BLE001
                continue
    sys.stderr.write("life-memory: amap key not found, location names will be empty\n")
    return None


# --------------------------------------------------------------- 地点标签/错因/POI

def _label(conn: sqlite3.Connection, place_id: str) -> sqlite3.Row | None:
    if not place_id:
        return None
    return conn.execute("SELECT * FROM place_labels WHERE place_id=?", (place_id,)).fetchone()


def _write_label(conn: sqlite3.Connection, *, place_id: str, lat: float, lon: float, label: str,
                 kind: str, usual_activity: str, source: str, now: float) -> None:
    if not place_id or not label:
        return
    if kind not in PLACE_KINDS:
        kind = "other"
    with _txn(conn):
        conn.execute(
            "INSERT INTO place_labels(place_id,lat,lon,label,kind,usual_activity,source,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?)"
            " ON CONFLICT(place_id) DO UPDATE SET label=excluded.label,kind=excluded.kind,"
            " usual_activity=excluded.usual_activity,source=excluded.source,updated_at=excluded.updated_at",
            (str(place_id), round(float(lat), 3), round(float(lon), 3), str(label)[:60], kind,
             str(usual_activity)[:60], source, float(now)),
        )


def _lesson_rules(conn: sqlite3.Connection, domain: str) -> list[str]:
    rows = conn.execute(
        "SELECT rule FROM lessons WHERE domain=? AND active=1 ORDER BY created_at DESC LIMIT ?",
        (domain, LIFE_LESSONS_IN_PROMPT),
    )
    return [str(row["rule"]) for row in rows if str(row["rule"]).strip()]


def _write_lesson(conn: sqlite3.Connection, *, domain: str, inference_id: str, wrong_claim: str,
                  truth: str, cause: str, rule: str, now: float) -> str:
    ident = _ident("ls-")
    if cause not in CAUSES:
        cause = "other"
    with _txn(conn):
        conn.execute(
            "INSERT INTO lessons(id,domain,inference_id,wrong_claim,truth,cause,rule,active,created_at)"
            " VALUES(?,?,?,?,?,?,?,1,?)",
            (ident, domain, inference_id, str(wrong_claim)[:400], str(truth)[:400], cause,
             str(rule)[:300], float(now)),
        )
    return ident


def _amap_reserve(conn: sqlite3.Connection, day: str) -> bool:
    """高德每日计数：调用前 +1；到上限返回 False（不再发请求）。"""
    row = conn.execute("SELECT calls FROM amap_usage WHERE day=?", (day,)).fetchone()
    calls = int(row["calls"]) if row is not None else 0
    if calls >= LIFE_AMAP_DAILY_CAP:
        return False
    with _txn(conn):
        conn.execute(
            "INSERT INTO amap_usage(day,calls) VALUES(?,1)"
            " ON CONFLICT(day) DO UPDATE SET calls=calls+1",
            (day,),
        )
    return True


def _poi_summary(conn: sqlite3.Connection, *, place_id: str, lat: float, lon: float, day: str,
                 amap_client: Any, now: float) -> dict[str, Any]:
    """当天地点的 POI 摘要（只存 formatted_address + 前 10 个 POI）。"""
    empty: dict[str, Any] = {"formatted_address": "", "pois": []}
    cached = None
    if place_id:
        cached = conn.execute("SELECT summary_json,fetched_at FROM poi_cache WHERE place_id=?",
                              (place_id,)).fetchone()
    if cached is not None and float(now) - float(cached["fetched_at"]) <= LIFE_POI_CACHE_DAYS * 86400:
        try:
            body = json.loads(str(cached["summary_json"]))
            if isinstance(body, dict):
                return {"formatted_address": str(body.get("formatted_address") or ""),
                        "pois": list(body.get("pois") or [])[:10]}
        except (TypeError, ValueError):
            pass
    if amap_client is None:
        return empty
    address = ""
    if _amap_reserve(conn, day):
        try:
            regeo = amap_client.reverse_geocode(lat, lon, radius=LIFE_POI_RADIUS)
            address = str((regeo or {}).get("formatted_address") or "")[:200]
        except Exception:  # noqa: BLE001 - 高德挂了不影响分析
            address = ""
    pois: list[dict[str, Any]] = []
    if _amap_reserve(conn, day):
        try:
            found = amap_client.search_poi(lat, lon, POI_KEYWORDS, radius=LIFE_POI_RADIUS, limit=10)
            for item in list((found or {}).get("pois") or [])[:10]:
                if not isinstance(item, dict):
                    continue
                pois.append({"name": str(item.get("name") or "")[:100],
                             "type": str(item.get("type") or "")[:120],
                             "distance": item.get("distance_m")})
        except Exception:  # noqa: BLE001
            pois = []
    summary = {"formatted_address": address, "pois": pois}
    if (address or pois) and place_id:
        with _txn(conn):
            conn.execute(
                "INSERT INTO poi_cache(place_id,lat,lon,summary_json,fetched_at) VALUES(?,?,?,?,?)"
                " ON CONFLICT(place_id) DO UPDATE SET summary_json=excluded.summary_json,"
                " fetched_at=excluded.fetched_at",
                (str(place_id), round(float(lat), 3), round(float(lon), 3),
                 json.dumps(summary, ensure_ascii=False), float(now)),
            )
    return summary


# ------------------------------------------------------------------ 推断落库

def _insert_inference(conn: sqlite3.Connection, *, domain: str, day: str, subject: str, claim: str,
                      evidence: Mapping[str, Any], confidence: float, state: str,
                      now: float) -> str:
    ident = _ident("li-")
    with _txn(conn):
        conn.execute(
            "INSERT INTO inferences(id,domain,day,subject,claim,evidence_json,confidence,state,"
            "inbox_id,item_no,asked_at,answered_at,truth,prompt_version,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,'',0,NULL,NULL,'',?,?)",
            (ident, domain, day, str(subject)[:200], str(claim)[:400],
             json.dumps(dict(evidence), ensure_ascii=False), float(confidence), state,
             PROMPT_VERSION, float(now)),
        )
    return ident


def _refresh_stats(conn: sqlite3.Connection, domain: str, day: str) -> None:
    rows = conn.execute("SELECT state, asked_at FROM inferences WHERE domain=? AND day=?",
                        (domain, day)).fetchall()
    asked = sum(1 for row in rows if row["state"] in ("asked", "confirmed", "corrected", "expired")
                and row["asked_at"] is not None)
    confirmed = sum(1 for row in rows if row["state"] == "confirmed")
    corrected = sum(1 for row in rows if row["state"] == "corrected")
    expired = sum(1 for row in rows if row["state"] == "expired")
    with _txn(conn):
        conn.execute(
            "INSERT INTO stats(domain,day,asked,confirmed,corrected,expired) VALUES(?,?,?,?,?,?)"
            " ON CONFLICT(domain,day) DO UPDATE SET asked=excluded.asked,"
            " confirmed=excluded.confirmed,corrected=excluded.corrected,expired=excluded.expired",
            (domain, day, asked, confirmed, corrected, expired),
        )


def _asked_day_pending(conn: sqlite3.Connection, domain: str, day: str) -> list[dict[str, Any]]:
    return [dict(row) for row in conn.execute(
        "SELECT * FROM inferences WHERE domain=? AND day=? AND state='pending'"
        " ORDER BY confidence ASC, created_at ASC", (domain, day))]


def _open_card(root: Path | str | None, *, domain: str, day: str,
               entries: list[dict[str, Any]], now: float) -> str:
    """开当天唯一一张待确认卡（§5.3）；返回 inbox_id（失败返回空串）。"""
    month, dayno = int(day[5:7]), int(day[8:10])
    lines = [f"我对 {month}月{dayno}日 的判断，对的回“对”，不对直接告诉我真实情况："]
    for entry in entries:
        suffix = f"（置信 {float(entry['confidence']):.2f}）"
        if entry.get("activity"):
            suffix += f"，可能在{entry['activity']}"
        lines.append(f"{int(entry['no'])}. {entry['claim']}{suffix}")
    question = "\n".join(lines)
    # idem_key 按"问题内容"去重，不按日期：账本的 idem 记录是只增的，一旦这张卡被
    # 作废/删掉，同一天的同一个 idem 就再也开不出卡（2026-11-24 生产实测踩到）。
    # 内容变了（重新分析出新判断）就该给 Sir 一张新卡；内容一样就沿用同一张。
    stamp = hashlib.sha256(question.encode("utf-8")).hexdigest()[:8]
    try:
        import decision_inbox

        return str(decision_inbox.open_item(
            root, source_kind="item_confirm", source_ref=f"life:{domain}:{day}",
            title=f"{day} {DOMAIN_CN[domain]}分析确认", question=question,
            urgency="low", due_at=float(now) + LIFE_ASK_TTL_SECONDS,
            idem_key=f"life:{domain}:{day}:{stamp}", already_gated=True) or "")
    except Exception:  # noqa: BLE001 - 卡开不出来不影响分析本身
        return ""


def _ask(root: Path | str | None, conn: sqlite3.Connection, *, domain: str, day: str,
         now: float) -> None:
    """按置信度从低到高挑前 N 条提问，其余 pending 置 expired。"""
    pending = _asked_day_pending(conn, domain, day)
    if not pending:
        return
    chosen = pending[:LIFE_MAX_QUESTIONS_PER_DAY]
    rest = pending[LIFE_MAX_QUESTIONS_PER_DAY:]
    entries = [{"no": index + 1, "claim": row["claim"], "confidence": row["confidence"],
                "activity": _evidence(row).get("activity", "")} for index, row in enumerate(chosen)]
    inbox_id = _open_card(root, domain=domain, day=day, entries=entries, now=now)
    with _txn(conn):
        for index, row in enumerate(chosen):
            conn.execute(
                "UPDATE inferences SET state=?, inbox_id=?, item_no=?, asked_at=? WHERE id=?",
                ("asked" if inbox_id else "expired", inbox_id, index + 1, float(now), row["id"]),
            )
        for row in rest:
            conn.execute("UPDATE inferences SET state='expired' WHERE id=?", (row["id"],))
    _refresh_stats(conn, domain, day)


# ------------------------------------------------------------------ 记忆写入

def _remember(root: Path | str | None, *, content: str, scope: str, source_ref: str,
              importance: float, confidence: float, idem_key: str,
              source_kind: str = "sense") -> str:
    """写一条记忆；失败返回空串（由 tick 下一轮补写）。"""
    try:
        import memory_bus

        row = memory_bus.remember_simple(
            "fact", content, scope=scope, source="life_memory", source_kind=source_kind,
            source_ref=source_ref, importance=importance, confidence=confidence,
            idem_key=idem_key, root=root,
        )
    except Exception:  # noqa: BLE001 - C 包没合并/账本忙：留空下一轮补
        return ""
    if isinstance(row, dict):
        return str(row.get("id") or "")
    return ""


def _promote(conn: sqlite3.Connection, root: Path | str | None, *, domain: str, day: str,
             now: float) -> None:
    """重要条目上卷到主记忆（global）：当天新确认的地点标签 + 健康异常原因。"""
    start = datetime.fromisoformat(day).replace(tzinfo=_local_zone()).timestamp()
    end = start + 86400
    if domain == "location":
        rows = conn.execute(
            "SELECT place_id,label,kind FROM place_labels WHERE updated_at>=? AND updated_at<?"
            " AND source IN ('sir_confirmed','sir_corrected')", (start, end)).fetchall()
        for row in rows:
            _remember(root, content=f"Sir 的{KIND_CN.get(str(row['kind']), '常去的地方')}在{row['label']}",
                      scope="global", source_ref=f"life:label:{row['place_id']}",
                      importance=LIFE_PROMOTE_IMPORTANCE, confidence=0.9,
                      idem_key=f"life:label:{row['place_id']}")
        return
    rows = conn.execute(
        "SELECT * FROM inferences WHERE domain=? AND day=? AND state IN ('confirmed','corrected')",
        (domain, day)).fetchall()
    for row in rows:
        metric = str(_evidence(row).get("metric") or row["subject"] or "")
        text = str(row["truth"] or row["claim"] or "")
        _remember(root, content=f"Sir 在 {day} 的{METRIC_CN.get(metric, metric)}异常原因：{text}",
                  scope="global", source_ref=f"life:health:{day}:{metric}",
                  importance=LIFE_PROMOTE_IMPORTANCE, confidence=0.9,
                  idem_key=f"life:health:{day}:{metric}")


# ------------------------------------------------------------------ 定稿

def _finalize(conn: sqlite3.Connection, root: Path | str | None, *, domain: str, day: str,
              now: float, text: str = "", pattern: str = "") -> str:
    """把当天已确定的推断写成日报正文（只含确定内容）并存进分记忆库。"""
    rows = [dict(row) for row in conn.execute(
        "SELECT * FROM inferences WHERE domain=? AND day=? ORDER BY created_at, item_no",
        (domain, day))]
    settled = [row for row in rows if row["state"] in ("auto", "confirmed", "corrected")]
    dropped = [row for row in rows if row["state"] not in ("auto", "confirmed", "corrected")]
    if not str(text).strip():
        pattern = "complex"
        lines = [_report_line(row) for row in sorted(settled, key=_report_sort_key)]
        lines.append(f"未确认的 {len(dropped)} 条已作废，不计入")
        text = "\n".join(lines)
    with _txn(conn):
        conn.execute(
            "INSERT INTO day_reports(domain,day,pattern,text,finalized_at,memory_ref)"
            " VALUES(?,?,?,?,?,'')"
            " ON CONFLICT(domain,day) DO UPDATE SET pattern=excluded.pattern,"
            " text=excluded.text, finalized_at=excluded.finalized_at",
            (domain, day, pattern or "complex", text, float(now)),
        )
    _refresh_stats(conn, domain, day)
    stored = conn.execute("SELECT memory_ref FROM day_reports WHERE domain=? AND day=?",
                          (domain, day)).fetchone()
    if stored is not None and not str(stored["memory_ref"]):
        ref = _remember(root, content=text, scope=f"domain:{domain}",
                        source_ref=f"life:{domain}:{day}", importance=0.5, confidence=0.95,
                        idem_key=f"life:{domain}:{day}")
        if ref:
            with _txn(conn):
                conn.execute("UPDATE day_reports SET memory_ref=? WHERE domain=? AND day=?",
                             (ref, domain, day))
    _promote(conn, root, domain=domain, day=day, now=now)
    return text


# ------------------------------------------------------------------ 定位分析

def _day_stays(senses_root: Path, day: str) -> list[dict[str, Any]]:
    """当天停留点（复用 digest 的增量读 + 滑窗，不自己解析 jsonl）。"""
    import senses.digest as digest

    records = digest._location_records(senses_root / "tracks")
    todays = [record for record in records
              if record["observed_at"].astimezone(_local_zone()).date().isoformat() == day]
    if not todays:
        return []
    with digest.PlaceRegistry(senses_root / "digest_places.sqlite3") as registry:
        result = digest.DigestBuilder().location(todays, registry)
    return [stay for stay in result.stays
            if int(stay.get("duration_seconds") or 0) >= LIFE_MIN_STAY_SECONDS]


def _location_payload(stay: Mapping[str, Any], *, weekday: str, address: str,
                      pois: list[dict[str, Any]], label: sqlite3.Row | None,
                      rules: list[str]) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "weekday": weekday,
        "start": _hhmm(stay["start"]),
        "end": _hhmm(stay["end"]),
        "minutes": int(stay.get("duration_seconds") or 0) // 60,
        "address": address,
        "pois": pois[:10],
        "rules": rules,
        "sir": SIR_BACKGROUND,
    }
    if label is not None:
        payload["place_label"] = str(label["label"])
        payload["usual_activity"] = str(label["usual_activity"])
    return payload


def _two_point_text(day: str, stays: list[dict[str, Any]], kinds: dict[str, str]) -> str:
    work_starts = [_hhmm(stay["start"]) for stay in stays if kinds.get(stay["place_id"]) == "work"]
    home_starts = [_hhmm(stay["start"]) for stay in stays if kinds.get(stay["place_id"]) == "home"]
    if not work_starts or not home_starts:
        return ""
    return f"{day} 两点一线：家 ↔ 公司（离家 {work_starts[0]}，到家 {home_starts[-1]}）"


def _analyze_location(conn: sqlite3.Connection, root: Path | str | None, day: str, *,
                      now: float, amap_client: Any, judge_fn: Callable[..., Any] | None) -> list[str]:
    stays = _day_stays(_senses_root(), day)
    if not stays:
        _finalize(conn, root, domain="location", day=day, now=now,
                  text=f"{day} 没有定位数据（手机未上传）", pattern="simple")
        return []
    rules = _lesson_rules(conn, "location")
    weekday = _WEEKDAYS[datetime.fromisoformat(day).weekday()]
    amap_day = _day_of(now)
    created: list[str] = []
    kinds: dict[str, str] = {}
    simple = True
    for stay in stays:
        place_id = str(stay.get("place_id") or "")
        span = f"{_hhmm(stay['start'])}-{_hhmm(stay['end'])}"
        label = _label(conn, place_id)
        if label is not None:
            kinds[place_id] = str(label["kind"])
            if str(label["kind"]) in ("home", "work"):
                claim = f"{span} 在{label['label']}"
                created.append(_insert_inference(
                    conn, domain="location", day=day,
                    subject=f"{place_id}@{_hhmm(stay['start'])}", claim=claim,
                    evidence={"place_id": place_id, "place": str(label["label"]),
                              "kind": str(label["kind"]), "lat": stay["lat"], "lon": stay["lon"],
                              "activity": ""},
                    confidence=1.0, state="auto", now=now))
                continue
        simple = False
        poi = _poi_summary(conn, place_id=place_id, lat=float(stay["lat"]), lon=float(stay["lon"]),
                           day=amap_day, amap_client=amap_client, now=now)
        pois = list(poi.get("pois") or [])
        address = str(poi.get("formatted_address") or "")
        first = str(pois[0]["name"]) if pois else (address or "某处")
        payload = _location_payload(stay, weekday=weekday, address=address, pois=pois,
                                    label=label, rules=rules)
        answer = _call_judge(
            judge_fn, task="life_location_infer", system_prompt=LOCATION_PROMPT, payload=payload,
            schema_keys={"place": str, "activity": str, "confidence": float, "reason": str},
            root=root)
        if answer is None:
            place, activity, confidence = f"{first}（未能分析）", "", 0.2
        else:
            place = str(answer.get("place") or first)[:60]
            activity = str(answer.get("activity") or "")[:24]
            confidence = _confidence(answer.get("confidence"))
        claim = f"{span} 在{place}"
        same_activity = bool(activity) and label is not None and activity == str(label["usual_activity"])
        auto = label is not None and confidence >= LIFE_AUTO_CONFIDENT and same_activity
        created.append(_insert_inference(
            conn, domain="location", day=day, subject=f"{place_id}@{_hhmm(stay['start'])}",
            claim=claim,
            evidence={"place_id": place_id, "place": place, "activity": activity,
                      "address": address, "lat": stay["lat"], "lon": stay["lon"],
                      "kind": str(label["kind"]) if label is not None else "",
                      "place_kind": ""},
            confidence=confidence, state="auto" if auto else "pending", now=now))
    pending = _asked_day_pending(conn, "location", day)
    if pending:
        _ask(root, conn, domain="location", day=day, now=now)
        return created
    text = _two_point_text(day, stays, kinds) if simple else ""
    _finalize(conn, root, domain="location", day=day, now=now,
              text=text, pattern="simple" if text else "")
    return created


# ------------------------------------------------------------------ 健康分析

def _health_db_path() -> Path:
    return _senses_root() / "health" / "health.db"


def _health_daily(path: Path) -> dict[str, dict[str, float]]:
    """按上海日汇总 health.db：步数求和，心率/HRV 取均值，睡眠取 sleep 表当天行。"""
    daily: dict[str, dict[str, float]] = {}
    if not path.is_file():
        return daily
    from senses.base import LOCAL_ZONE, parse_time

    rows: list[Any] = []
    sleeps: list[Any] = []
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            rows = list(conn.execute("SELECT metric,ts,qty FROM points"))
            sleeps = list(conn.execute("SELECT day,total,deep,core,rem,awake FROM sleep"))
        finally:
            conn.close()
    except sqlite3.Error:
        return daily
    sums: dict[str, dict[str, list[float]]] = {}
    for row in rows:
        metric = str(row["metric"])
        if metric not in ("step_count", "resting_heart_rate", "heart_rate_variability"):
            continue
        try:
            at = parse_time(row["ts"])
            value = float(row["qty"])
        except (TypeError, ValueError):
            continue
        key = at.astimezone(LOCAL_ZONE).date().isoformat()
        sums.setdefault(key, {}).setdefault(metric, []).append(value)
    for key, metrics in sums.items():
        entry = daily.setdefault(key, {})
        for metric, values in metrics.items():
            if metric == "step_count":
                entry["steps"] = sum(values)
            else:
                entry[metric] = sum(values) / len(values)
    for row in sleeps:
        entry = daily.setdefault(str(row["day"]), {})
        for column in ("total", "deep", "rem", "awake"):
            try:
                entry[f"sleep_{column}"] = float(row[column])
            except (TypeError, ValueError):
                continue
    return daily


def _baseline(values: list[float]) -> tuple[float, float]:
    if not values:
        return 0.0, 0.0
    median = statistics.median(values)
    return float(median), float(statistics.median([abs(value - median) for value in values]))


def _health_summary(today: Mapping[str, float]) -> str:
    parts = []
    if "steps" in today:
        parts.append(f"步数 {int(round(today['steps']))}")
    if "resting_heart_rate" in today:
        parts.append(f"静息心率 {int(round(today['resting_heart_rate']))}")
    if "sleep_total" in today:
        parts.append(f"睡眠 {today['sleep_total']:.1f} 小时")
    if not parts:
        return "今天没有健康数据"
    return "、".join(parts) + "，都在你平常的范围内"


def _analyze_health(conn: sqlite3.Connection, root: Path | str | None, day: str, *,
                    now: float, judge_fn: Callable[..., Any] | None) -> list[str]:
    daily = _health_daily(_health_db_path())
    today = daily.get(day) or {}
    if not today:
        _finalize(conn, root, domain="health", day=day, now=now,
                  text=f"{day} 没有健康数据", pattern="simple")
        return []
    rules = _lesson_rules(conn, "health")
    location = conn.execute("SELECT text FROM day_reports WHERE domain='location' AND day=?",
                            (day,)).fetchone()
    location_text = str(location["text"])[:400] if location is not None else ""
    history_start = (datetime.fromisoformat(day) - timedelta(days=LIFE_HEALTH_BASELINE_DAYS)).date().isoformat()
    anomalies: list[dict[str, Any]] = []
    for metric in ("steps", "resting_heart_rate", "heart_rate_variability", "sleep_total"):
        value = today.get(metric)
        if value is None:
            continue
        samples = [float(entry[metric]) for key, entry in sorted(daily.items())
                   if history_start < key < day and metric in entry]
        median, mad = _baseline(samples)
        if len(samples) < 7 or mad <= 0:
            continue
        if abs(value - median) > 2.5 * 1.4826 * mad:
            anomalies.append({"metric": metric, "value": float(value), "median": median,
                              "mad": mad, "samples": len(samples)})
    if not anomalies:
        _finalize(conn, root, domain="health", day=day, now=now,
                  text=_health_summary(today), pattern="simple")
        return []
    created: list[str] = []
    for anomaly in anomalies:
        metric = str(anomaly["metric"])
        payload = {
            "metric": metric,
            "metric_cn": METRIC_CN.get(metric, metric),
            "today": round(anomaly["value"], 2),
            "baseline_median": round(anomaly["median"], 2),
            "baseline_mad": round(anomaly["mad"], 2),
            "samples": anomaly["samples"],
            "location": location_text,
            "rules": rules,
        }
        answer = _call_judge(judge_fn, task="life_health_explain", system_prompt=HEALTH_PROMPT,
                             payload=payload, schema_keys={"explanation": str, "confidence": float},
                             root=root)
        if answer is None:
            claim = (f"{METRIC_CN.get(metric, metric)}今天 {anomaly['value']:.1f}，"
                     f"平常 {anomaly['median']:.1f}，原因不明")
            confidence = 0.2
        else:
            claim = str(answer.get("explanation") or "").strip()[:200] or "原因不明"
            confidence = _confidence(answer.get("confidence"))
        created.append(_insert_inference(
            conn, domain="health", day=day, subject=metric, claim=claim,
            evidence={"metric": metric, "value": anomaly["value"], "median": anomaly["median"],
                      "mad": anomaly["mad"], "activity": ""},
            confidence=confidence, state="pending", now=now))
    _ask(root, conn, domain="health", day=day, now=now)
    return created


# ------------------------------------------------------------------ 入口

def _analyzed(conn: sqlite3.Connection, domain: str, day: str) -> bool:
    if conn.execute("SELECT 1 FROM inferences WHERE domain=? AND day=? LIMIT 1",
                    (domain, day)).fetchone() is not None:
        return True
    return conn.execute("SELECT 1 FROM day_reports WHERE domain=? AND day=? LIMIT 1",
                        (domain, day)).fetchone() is not None


def analyze_day(root: Path, domain: str, day: str, *, now: float, amap_client: Any = None,
                judge: Callable[..., Any] | None = None) -> list[str]:
    """分析某天某领域，返回新建推断 id（失败返回已建的部分，绝不抛）。"""
    if not _on() or domain not in DOMAINS:
        return []
    day = str(day)
    judge_fn = judge if judge is not None else _default_judge
    created: list[str] = []
    try:
        with _db(root) as conn:
            if _analyzed(conn, domain, day):
                return []
            client = amap_client if amap_client is not None else _amap_client()
            if domain == "location":
                created = _analyze_location(conn, root, day, now=now, amap_client=client,
                                            judge_fn=judge_fn)
            else:
                created = _analyze_health(conn, root, day, now=now, judge_fn=judge_fn)
    except Exception:  # noqa: BLE001 - 分析失败不影响日报与对话
        return created
    return created


def _default_judge(**kwargs: Any) -> dict[str, Any] | None:
    import light_judge

    return light_judge.judge(**kwargs)


def _card_rows(root: Path | str | None) -> list[dict[str, Any]]:
    """生活卡（decision_inbox 里 source_ref 以 life: 开头的 item_confirm 卡）。"""
    try:
        import decision_inbox

        return [dict(row) for row in decision_inbox.list_open(root)
                if str(row["source_kind"]) == "item_confirm"
                and str(row["source_ref"]).startswith("life:")]
    except Exception:  # noqa: BLE001
        return []


def pending_cards(root: Path, *, now: float) -> list[dict[str, Any]]:
    """给日报：还没答的生活卡（含第二天的“再问一次”）。"""
    if not _on():
        return []
    cards: list[dict[str, Any]] = []
    try:
        for row in _card_rows(root):
            parts = str(row["source_ref"]).split(":")
            domain = parts[1] if len(parts) > 1 else ""
            day = parts[2] if len(parts) > 2 else ""
            due = row.get("due_at")
            hours = int(max(0.0, float(due) - float(now)) // 3600) if due else 0
            cards.append({"inbox_id": str(row["inbox_id"]), "title": str(row["title"]),
                          "question": str(row["question"]), "hours_left": hours,
                          "domain": domain, "day": day})
    except Exception:  # noqa: BLE001 - 日报少一段而不是断
        return []
    return sorted(cards, key=lambda card: (card["day"], card["domain"], card["inbox_id"]))


def report_lines(root: Path, *, now: float) -> list[str]:
    """给日报：昨天已定稿的定位/健康日报摘要（每领域 ≤3 行）。"""
    if not _on() or not _db_path(root).is_file():
        return []
    yesterday = (_sh(now).date() - timedelta(days=1)).isoformat()
    lines: list[str] = []
    try:
        with _db(root) as conn:
            for domain in DOMAINS:
                row = conn.execute("SELECT text FROM day_reports WHERE domain=? AND day=?",
                                   (domain, yesterday)).fetchone()
                if row is None:
                    continue
                body = [line for line in str(row["text"]).splitlines() if line.strip()]
                if not body:
                    continue
                lines.append(f"{DOMAIN_CN[domain]}：" + body[0])
                lines.extend(body[1:3])
    except Exception:  # noqa: BLE001
        return lines
    return lines


def _all_yes(text: str) -> bool:
    rest = str(text or "")
    for word in ("没错", "对的", "是的", "对了", "很对", "是", "对", "嗯"):
        rest = rest.replace(word, "")
    rest = "".join(ch for ch in rest if ch not in "，。！？、,.!? \n\r\t　")
    return not rest.strip()


def _parse_reply(judge_fn: Callable[..., Any] | None, root: Path | str | None, text: str,
                 rows: list[dict[str, Any]]) -> dict[int, tuple[str, str]] | None:
    """回执解析：模型优先，失败退回本地“全文只有对/是/没错就全 yes”。"""
    valid = [int(row["item_no"]) for row in rows if int(row["item_no"])]
    payload = {"text": str(text or "")[:2000],
               "items": [{"no": int(row["item_no"]), "claim": str(row["claim"])} for row in rows
                         if int(row["item_no"])]}
    answer = _call_judge(judge_fn, task="life_reply_parse", system_prompt=REPLY_PROMPT,
                         payload=payload, schema_keys={"items": list}, root=root)
    verdicts: dict[int, tuple[str, str]] = {}
    items = answer.get("items") if isinstance(answer, dict) else None
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                number = int(item.get("no"))
            except (TypeError, ValueError):
                continue
            verdict = str(item.get("verdict") or "").strip().lower()
            if number in valid and verdict in ("yes", "no", "correct"):
                verdicts[number] = (verdict, str(item.get("truth") or "")[:400])
    if verdicts:
        return verdicts
    if valid and _all_yes(text):
        return {number: ("yes", "") for number in valid}
    return None


def apply_reply(root: Path, inbox_id: str, text: str, *, now: float,
                judge: Callable[..., Any] | None = None) -> dict[str, Any]:
    """Sir 的回执写回：确认/纠正/补充 → 错因库 → 卡答复 → 定稿。"""
    result: dict[str, Any] = {"ok": False, "confirmed": 0, "corrected": 0, "ignored": 0}
    if not _on():
        return result
    inbox_id = str(inbox_id or "").strip()
    if not inbox_id:
        return result
    judge_fn = judge if judge is not None else _default_judge
    try:
        with _db(root) as conn:
            rows = [dict(row) for row in conn.execute(
                "SELECT * FROM inferences WHERE inbox_id=? AND state='asked' ORDER BY item_no",
                (inbox_id,))]
            if not rows:
                return result
            cards = {str(row["inbox_id"]): row for row in _card_rows(root)}
            if inbox_id not in cards:
                return result  # 卡已答复/已过期：不再接收
            verdicts = _parse_reply(judge_fn, root, text, rows)
            if verdicts is None:
                return {"ok": False, "confirmed": 0, "corrected": 0, "ignored": 0,
                        "reason": "unparsed"}
            domain = str(rows[0]["domain"])
            day = str(rows[0]["day"])
            for row in rows:
                number = int(row["item_no"])
                verdict, truth = verdicts.get(number, ("", ""))
                if verdict == "yes":
                    result["confirmed"] += 1
                    _apply_yes(conn, row, now)
                elif verdict in ("no", "correct"):
                    result["corrected"] += 1
                    _apply_correction(conn, root, judge_fn, row, truth, now)
                else:
                    result["ignored"] += 1
            remaining = conn.execute(
                "SELECT COUNT(*) AS n FROM inferences WHERE inbox_id=? AND state='asked'",
                (inbox_id,)).fetchone()
            if remaining is None or int(remaining["n"]) == 0:
                _answer_card(root, inbox_id, text)
                _finalize(conn, root, domain=domain, day=day, now=now)
            _refresh_stats(conn, domain, day)
    except Exception:  # noqa: BLE001 - 回执处理失败也不能影响邮件主链路
        return result
    result["ok"] = result["confirmed"] + result["corrected"] > 0
    return result


def _apply_yes(conn: sqlite3.Connection, row: Mapping[str, Any], now: float) -> None:
    with _txn(conn):
        conn.execute("UPDATE inferences SET state='confirmed', answered_at=? WHERE id=?",
                     (float(now), row["id"]))
    evidence = _evidence(row)
    place_id = str(evidence.get("place_id") or "")
    if place_id and _label(conn, place_id) is None:
        _write_label(conn, place_id=place_id, lat=float(evidence.get("lat") or 0.0),
                     lon=float(evidence.get("lon") or 0.0),
                     label=str(evidence.get("place") or ""),
                     kind=str(evidence.get("place_kind") or "other"),
                     usual_activity=str(evidence.get("activity") or ""),
                     source="sir_confirmed", now=now)


def _apply_correction(conn: sqlite3.Connection, root: Path | str | None,
                      judge_fn: Callable[..., Any] | None, row: Mapping[str, Any], truth: str,
                      now: float) -> None:
    real = str(truth or "").strip() or "Sir 说不是这样"
    with _txn(conn):
        conn.execute("UPDATE inferences SET state='corrected', truth=?, answered_at=? WHERE id=?",
                     (real[:400], float(now), row["id"]))
    evidence = _evidence(row)
    payload = {"claim": str(row["claim"]), "truth": real,
               "evidence": {key: evidence.get(key) for key in ("place", "address", "activity")},
               "rules": _lesson_rules(conn, str(row["domain"])),
               "sir": SIR_BACKGROUND}
    answer = _call_judge(judge_fn, task="life_lesson", system_prompt=LESSON_PROMPT, payload=payload,
                         schema_keys={"cause": str, "rule": str, "place_label": str,
                                      "place_kind": str}, root=root)
    answer = answer or {}
    cause = str(answer.get("cause") or "other").strip()
    rule = str(answer.get("rule") or "").strip()[:300] or f"参考 Sir 的更正：{real[:80]}"
    _write_lesson(conn, domain=str(row["domain"]), inference_id=str(row["id"]),
                  wrong_claim=str(row["claim"]), truth=real,
                  cause=cause if cause in CAUSES else "other", rule=rule, now=now)
    place_label = str(answer.get("place_label") or "").strip()[:60]
    place_id = str(evidence.get("place_id") or "")
    if place_label and place_id:
        kind = str(answer.get("place_kind") or "").strip()
        _write_label(conn, place_id=place_id, lat=float(evidence.get("lat") or 0.0),
                     lon=float(evidence.get("lon") or 0.0), label=place_label,
                     kind=kind if kind in PLACE_KINDS else "other",
                     usual_activity=str(evidence.get("activity") or ""),
                     source="sir_corrected", now=now)


def _answer_card(root: Path | str | None, inbox_id: str, text: str) -> None:
    try:
        import decision_inbox

        decision_inbox.answer_item(root, inbox_id,
                                   answer_sha256=hashlib.sha256(str(text).encode("utf-8")).hexdigest(),
                                   answered_by="sir")
    except Exception:  # noqa: BLE001 - 卡状态写失败不影响推断与定稿
        return


# ------------------------------------------------------------------ 周期入口

def _after_analyze_at(now: float) -> bool:
    try:
        hour, minute = (int(part) for part in LIFE_ANALYZE_AT.split(":", 1))
    except ValueError:
        hour, minute = 18, 30
    at = _sh(now)
    return (at.hour, at.minute) >= (hour, minute)


def _expire(root: Path | str | None, now: float) -> int:
    """asked 且超过 LIFE_ASK_TTL_SECONDS 的推断作废，卡过期，受影响的日子重定稿。"""
    expired = 0
    touched: set[tuple[str, str, str]] = set()
    with _db(root) as conn:
        rows = [dict(row) for row in conn.execute(
            "SELECT id,inbox_id,domain,day FROM inferences WHERE state='asked'"
            " AND asked_at IS NOT NULL AND (? - asked_at) > ?", (float(now), LIFE_ASK_TTL_SECONDS))]
        for row in rows:
            with _txn(conn):
                conn.execute("UPDATE inferences SET state='expired' WHERE id=?", (row["id"],))
            expired += 1
            touched.add((str(row["inbox_id"]), str(row["domain"]), str(row["day"])))
        for inbox_id, domain, day in touched:
            left = conn.execute("SELECT COUNT(*) AS n FROM inferences WHERE inbox_id=? AND state='asked'",
                                (inbox_id,)).fetchone()
            if inbox_id and (left is None or int(left["n"]) == 0):
                try:
                    import decision_inbox

                    decision_inbox.expire_item(root, inbox_id)
                except Exception:  # noqa: BLE001
                    pass
            _finalize(conn, root, domain=domain, day=day, now=now)
    return expired


def _backfill_memory(root: Path | str | None, now: float) -> int:
    """定稿了但记忆没写成的，下一轮补写。"""
    written = 0
    with _db(root) as conn:
        rows = [dict(row) for row in conn.execute(
            "SELECT domain,day,text FROM day_reports WHERE memory_ref=''")]
        for row in rows:
            domain, day = str(row["domain"]), str(row["day"])
            ref = _remember(root, content=str(row["text"]), scope=f"domain:{domain}",
                            source_ref=f"life:{domain}:{day}", importance=0.5, confidence=0.95,
                            idem_key=f"life:{domain}:{day}")
            if ref:
                with _txn(conn):
                    conn.execute("UPDATE day_reports SET memory_ref=? WHERE domain=? AND day=?",
                                 (ref, domain, day))
                written += 1
    return written


MEMORY_RETRY_INTERVAL = 1800.0     # 半小时一次：录音记忆补写（B8）

RECORDINGS_RELPATH = ("data-watch", "recordings")


def _recording_memory_store(root: Path | str | None) -> Path | None:
    """这台机器上的录音库目录；不在就返回 None（补写只在有库时动手）。"""
    if os.environ.get("JARVIS_WATCH_STATE_DIR"):
        store = Path(os.environ["JARVIS_WATCH_STATE_DIR"]) / "recordings"
    else:
        base = Path(os.environ.get("JARVIS_BASE") or "/Volumes/扩展硬盘/软件开发/JARVIS")
        store = base.joinpath(*RECORDINGS_RELPATH)
    return store if (store / "recordings.sqlite3").exists() else None


def _retry_recording_memory(root: Path | str | None, now: float) -> int:
    """把录音记忆的补写跑一遍（B8：这一环以前在生产里根本没有调度）。

    只在 recordings 库确实存在时动手；任何失败都吞掉——补写不是主链路。
    每 MEMORY_RETRY_INTERVAL 秒最多一次，时间戳记在 life.db 的 meta 表。
    """
    store = _recording_memory_store(root)
    if store is None:
        return 0
    with _db(root) as conn:
        row = conn.execute("SELECT value FROM meta WHERE key='memory_retry_at'").fetchone()
        last = float(row[0]) if row else 0.0
        if now - last < MEMORY_RETRY_INTERVAL:
            return 0
        with _txn(conn):
            conn.execute("INSERT INTO meta(key,value) VALUES('memory_retry_at',?)"
                         " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(now),))
    try:
        import recording_upload
        result = recording_upload.RecordingUpload(store).retry_failed_memory(limit=10)
    except Exception:  # noqa: BLE001 - 补写失败不影响生活记忆主流程
        return 0
    return int(result.get("retried") or 0)


def tick(root: Path, *, now: float | None = None) -> dict[str, Any]:
    """周期入口：到点分析（先补昨天再当天）、过期作废、补写记忆。"""
    if not _on():
        return {"analyzed": [], "expired": 0, "backfilled": 0}
    at = time.time() if now is None else float(now)
    result: dict[str, Any] = {"analyzed": [], "expired": 0, "backfilled": 0}
    try:
        if _after_analyze_at(at):
            today = _day_of(at)
            yesterday = (_sh(at).date() - timedelta(days=1)).isoformat()
            with _db(root) as conn:
                due = [day for day in (yesterday, today) if not _analyzed(conn, "location", day)
                       or not _analyzed(conn, "health", day)]
            for day in due:
                for domain in DOMAINS:  # 定位先、健康后
                    with _db(root) as conn:
                        if _analyzed(conn, domain, day):
                            continue
                    result["analyzed"].extend(analyze_day(root, domain, day, now=at))
        result["expired"] = _expire(root, at)
        result["backfilled"] = _backfill_memory(root, at)
        # 录音记忆补写：B8 指出"下一轮 tick 补写"这一环以前没接上。
        try:
            _retry_recording_memory(root, at)
        except Exception:  # noqa: BLE001
            pass
    except Exception:  # noqa: BLE001 - 周期任务失败不影响主链路（下一轮再来）
        return result
    return result


def self_evaluate() -> dict[str, object]:
    """静态自述：不建库、不联网、不读环境变量之外的东西。"""
    return {
        "module": MODULE,
        "domain": "生活记忆闭环：每日定位/健康分析、待确认回执、错因学习、分记忆库",
        "current_version": VERSION,
        "prompt_version": PROMPT_VERSION,
        "known_limitations": [
            "准确率只靠 Sir 的回执度量（stats 表），没有独立标注集验证",
            "定位依赖 digest 的停留点与 senses 轨迹；轨迹源空时只能写“没有定位数据”",
            "高德周边搜索走个人 key 免费额度很低，超 LIFE_AMAP_DAILY_CAP 后只用缓存与地址",
            "记忆写入依赖 C 包的分记忆库接口；未合并时 memory_ref 留空，靠 tick 补写",
        ],
        "improvement_directions": [
            "用 stats 的分领域准确率驱动提示词版本迭代（当前只记录不自动调）",
            "地点标签册积累后自动识别通勤路线与常去商圈",
        ],
    }
