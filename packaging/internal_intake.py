"""内在思考循环 outreach_intent / 问题 的受众归类与内部落地。

P0 之前 ``daemon_wiring.contact()`` 把 ``mind.reconcile_outreach()`` 产生的
``outreach_intent``（模型念头）逐条 ``self.outreach.enqueue_intent`` 投给 Sir：
iMessage + 统一时间线。生产 outreach.db 里 92 条 intent 中有 80 条讲的是
「独立复核通道连续 24 小时未接通」「磁盘查询沙箱 isolation_unavailable」
「开发台核对缺入口」这类**内部机器状态**，根本不该打扰 Sir。

本模块只做一件事：把一条 intent 归类成

* ``user``     —— 关于 Sir 本人的事 / Sir 交代的事的结果 / 关怀作息 → 照常投递；
* ``internal`` —— JARVIS 内部机器/通道/工单/复核/重试状态 → 不推送、不进时间线，
  写 ``escalation_gate`` 的 internal 账（进日报「内部事务」段），并建一张
  ``internal:<source>`` 修复单交给 CEO；同一 reason 指纹 24h 内只建一次。

判定分三层，全部失败/不确定时一律回落到 ``internal``（宁可不打扰 Sir）：

1. 规则层（``channel_policy.classify_intent_audience``，纯函数、无 IO、<1ms）；
2. Sir 三类（花钱/不可逆删除/方向大改）走 ``channel_policy.sir_category_of_text``，
   直接判 ``user``（照常即时投递）；
3. 规则不确定时用钉住线路 ``light_judge``（77api deepseek-v4.1-flash，不思考档）补判。
   ``contact()`` 跑在 daemon 的 15 秒 stage 预算里，**绝不**同步调模型：这里只读
   上一次线程写入的判定缓存；缓存缺失则先按 internal 保守处理，并起一个后台线程
   在下一轮之前把补判写进缓存。测试进程里钉住线路默认不联网 → 直接返回 None →
   按 internal。

不读生产树、不改线路、不改岗位模型；只写 ``<root>/state/escalation/`` 下的本地账。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping

import channel_policy
import escalation_gate

#: 同一 reason 指纹在多少秒内只建一张内部修复单。
DEDUPE_SECONDS = 24 * 3600
#: 每个 source（如 ``mind``）每日建单上限；超出只记 internal 账，不建单。
INTERNAL_INTAKE_DAILY_CAP = 10

_CACHE_NAME = "intent_judge_cache.json"
_INTAKE_NAME = "intent_intake.json"
_COUNTS_NAME = "intent_intake_counts.json"

_JUDGE_TASK = "intent_audience"
_JUDGE_PROMPT = (
    "你在替 JARVIS 判断一条主动推送该不该发给 Sir（老板本人）。"
    "只输出 JSON：{\"audience\":\"user|internal\"}。"
    "user = 关于 Sir 本人的事、他的作息关怀、或他交代的事情的结果；"
    "internal = JARVIS 自己的机器/通道/复核/沙箱/工单/重试/队列等内部运行状态。"
    "判断不了就选 internal（宁可不打扰 Sir）。"
)

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()
_inflight: set[str] = set()


def _root(root: Any) -> Path:
    if root is not None:
        return Path(root)
    base = os.environ.get("JARVIS_DATA_ROOT")
    return Path(base) if base else Path("/var/lib/jarvis/loop-data")


def _state_dir(root: Any) -> Path:
    return _root(root) / "state" / "escalation"


def fingerprint(text: Any) -> str:
    return hashlib.sha1(str(text or "").strip().encode("utf-8")).hexdigest()[:16]


def intent_text(intent: Mapping[str, Any]) -> str:
    """一条 intent 的可读判定文本：reason 为主，兼容 reviewed_question 的问句。"""
    if not isinstance(intent, Mapping):
        return str(intent or "")
    parts = [str(intent.get("reason") or "")]
    q = intent.get("reviewed_question")
    if isinstance(q, str):
        parts.append(q)
    elif isinstance(q, Mapping):
        parts.extend(str(v) for v in q.values() if isinstance(v, str))
    return " ".join(p for p in parts if p).strip()


# --------------------------------------------------------------------------- 判定缓存

def _cache_path(root: Any) -> Path:
    return _state_dir(root) / _CACHE_NAME


def _load_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json(path: Path, data: dict) -> None:
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def cache_get(root: Any, fp: str) -> str | None:
    entry = _load_json(_cache_path(root)).get(fp)
    if isinstance(entry, dict) and entry.get("audience") in ("user", "internal"):
        return entry["audience"]
    return None


def _cache_put(root: Any, fp: str, audience: str) -> None:
    path = _cache_path(root)
    data = _load_json(path)
    data[fp] = {"audience": audience, "at": time.time()}
    with _locks_guard:
        _write_json(path, data)


# --------------------------------------------------------------------------- 模型补判

def model_judge(text: str, *, root: Any = None, timeout: float = 15.0) -> str | None:
    """用钉住线路补判；任何失败/超时/测试进程 → None（调用方按 internal）。"""
    try:
        import light_judge

        verdict = light_judge.judge(
            _JUDGE_TASK,
            _JUDGE_PROMPT,
            {"text": str(text or "")[:1500]},
            schema_keys={"audience": str},
            timeout=timeout,
            root=_root(root),
            route=light_judge.PINNED_DS_FLASH,
        )
    except Exception:  # noqa: BLE001 - 补判永远不抛
        return None
    if isinstance(verdict, dict) and verdict.get("audience") in ("user", "internal"):
        return verdict["audience"]
    return None


def _spawn_judge(text: str, root: Any, fp: str) -> None:
    """在后台线程补判并写缓存；不阻塞 contact() 的 15s 预算。"""
    with _locks_guard:
        if fp in _inflight:
            return
        _inflight.add(fp)

    def run() -> None:
        try:
            verdict = model_judge(text, root=root)
            if verdict:
                _cache_put(root, fp, verdict)
        finally:
            with _locks_guard:
                _inflight.discard(fp)

    try:
        threading.Thread(target=run, name="intent-judge-" + fp, daemon=True).start()
    except Exception:  # noqa: BLE001
        with _locks_guard:
            _inflight.discard(fp)


# --------------------------------------------------------------------------- 受众判定

def decide(intent: Mapping[str, Any], *, root: Any = None, source: Any = "mind",
           allow_model: bool = False, judge: Callable[..., Any] | None = None,
           default: str = "internal") -> str:
    """返回 ``"user"`` 或 ``"internal"``。纯规则优先；不确定时按 ``default`` 保守处理。

    ``default`` 区分两类上游：
    * 内在念头 outreach_intent（needs_response=false）→ ``internal``（宁可不打扰 Sir）；
    * 已过复核门的 ask_sir 问题（needs_response=true）→ ``user``（本就是问 Sir 的，
      除非文本命中内部机制词表才转 CEO）。

    ``source`` 只在它是内部来源（``internal:*`` / INTERNAL_SOURCES）时参与判定，
    内在循环传 ``"mind"`` 这类非内部来源，判定完全依赖文本。
    """
    text = intent_text(intent)
    # 1) Sir 三类 → 照常即时投递
    if channel_policy.sir_category_of_text(text) in channel_policy.SIR_CATEGORIES:
        return "user"
    # 2) 规则层
    rule = channel_policy.classify_intent_audience(
        text, source=source if channel_policy.is_internal_channel(source) else None
    )
    if rule in ("user", "internal"):
        return rule
    # 3) 规则不确定：先看上一轮补判缓存
    fp = fingerprint(text)
    cached = cache_get(root, fp)
    if cached in ("user", "internal"):
        return cached
    if allow_model:
        if judge is not None:
            try:
                verdict = judge(text)
            except Exception:  # noqa: BLE001
                verdict = None
        else:
            verdict = model_judge(text, root=root)
        if verdict in ("user", "internal"):
            _cache_put(root, fp, verdict)
            return verdict
        return default if default in ("user", "internal") else "internal"
    # 后台路径：起线程补判；本轮按 default 保守处理
    if default == "user":
        return "user"
    _spawn_judge(text, root, fp)
    return "internal"


# --------------------------------------------------------------------------- 内部落地

def _source_token(source: Any) -> str:
    token = re.sub(r"[^a-z0-9_-]", "", str(source or "mind").lower()) or "mind"
    return token[:32]


def _intake_path(root: Any) -> Path:
    return _state_dir(root) / _INTAKE_NAME


def _counts_path(root: Any) -> Path:
    return _state_dir(root) / _COUNTS_NAME


def topic_key(text: Any, source: Any) -> str:
    """内部修复单的去重话题键（替代精确文本指纹）。

    低-4 起：话题键 = ``<source>|<首个实体词>|<前2机制词>``，例如 ``mind|磁盘|复核+通道``。
    实体词取自 ``INTERNAL_TOPIC_ENTITIES``（按出现位置取最先出现的一个），这样
    “磁盘查询卡在复核通道”与“开发台核对卡在复核通道”会因实体不同而各建一张单，
    而“磁盘查询卡住”与“磁盘那边不通”则落同一键只建一张。机制词取
    ``INTERNAL_MECHANISM_TERMS`` 命中项按词表固定优先级排序后前 2 个。
    **无实体词时退回精确文本指纹**（不再只用机制词——机制词相同的不同事项不应并单）。
    """
    token = _source_token(source)
    low = str(text or "").lower()
    entity = ""
    best_pos: int | None = None
    for cand in channel_policy.INTERNAL_TOPIC_ENTITIES:
        pos = low.find(cand.lower())
        if pos >= 0 and (best_pos is None or pos < best_pos):
            best_pos = pos
            entity = cand
    if not entity:
        return "fp|" + fingerprint(text)
    hits: list[tuple[int, str]] = [
        (i, term)
        for i, term in enumerate(channel_policy.INTERNAL_MECHANISM_TERMS)
        if term.lower() in low
    ]
    hits.sort(key=lambda pair: pair[0])
    terms = [term for _, term in hits[:2]]
    if terms:
        return token + "|" + entity + "|" + "+".join(terms)
    return token + "|" + entity


def _existing_task(root: Any, key: str, now: float) -> str | None:
    record = _load_json(_intake_path(root)).get(key)
    if isinstance(record, dict):
        at = float(record.get("at") or 0)
        if now - at < DEDUPE_SECONDS:
            return str(record.get("task") or "") or None
    return None


def _remember_task(root: Any, key: str, task_id: str | None, now: float) -> None:
    path = _intake_path(root)
    data = _load_json(path)
    data[key] = {"at": now, "task": task_id or ""}
    _write_json(path, data)


def _day_key(moment: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(moment))


def _source_day_count(root: Any, token: str, moment: float) -> int:
    data = _load_json(_counts_path(root))
    day = data.get(_day_key(moment))
    if isinstance(day, dict):
        try:
            return int(day.get(token) or 0)
        except (TypeError, ValueError):
            return 0
    return 0


def _bump_source_day_count(root: Any, token: str, moment: float) -> None:
    path = _counts_path(root)
    data = _load_json(path)
    day_key = _day_key(moment)
    day = data.get(day_key)
    if not isinstance(day, dict):
        day = {}
    day[token] = int(day.get(token) or 0) + 1
    data = {day_key: day}  # 只保留当天，避免无限增长
    _write_json(path, data)


def _park_for_ceo(root: Any, task_id: str | None, moment: float) -> None:
    """把刚建的内部单立即转 waiting_ceo，交 CEO 分诊；不花工人钱、不进执行队列。

    走哪本账必须与 ``_default_submit`` 一致：on 档内部单只在 ``internal-ledger.db``，
    旧账本里没有这一行（对着旧账本 park 只会白建一个空库、永远 no-op）。
    """
    if not task_id:
        return
    try:
        import task_workers as tw

        ledger = (tw.open_internal_ledger(root) if tw.split_mode() == "on"
                  else tw.open_ledger(root))
        ledger.park_for_ceo(str(task_id), reason="awaiting_ceo_triage")
    except Exception:  # noqa: BLE001 - 分诊转移失败不影响记账；建单仍在队列
        pass


def _default_submit(root: Any, title: str, brief: str, channel: str) -> str | None:
    try:
        import task_workers as tw

        if not tw.enabled():
            return None
        # channel 形如 "internal:mind"；内部单统一入口只收 source（总则 §8 的取值）。
        source = _source_token(str(channel or "").split(":", 1)[-1])
        # 低-1：一步到位——建成即 waiting_ceo（dispatch_ready=0，任务池不派），
        # 与建单同一事务；不再“先建 queued 再另一个事务 park”，消除可被派发的间隙。
        return tw.submit_internal(root, source, title, brief,
                                 ready=False, initial_state="waiting_ceo")
    except Exception:  # noqa: BLE001 - 建单失败也不外抛；internal 账仍已记
        return None


def route(intent: Mapping[str, Any], *, root: Any = None, source: Any = "mind",
          submit: Callable[..., Any] | None = None, now: float | None = None,
          kind: str = "mind_intent") -> dict:
    """把一条 internal intent 落到内部：写 internal 账 + 建/复用内部修复单。

    返回 ``{"verdict": "internal", "fingerprint": fp, "task": tid|None, "duplicate": bool}``。
    同一 reason 指纹 24h 内只建一张单（``duplicate=True`` 时不重复建）。
    """
    text = intent_text(intent)
    fp = fingerprint(text)
    topic = topic_key(text, source)
    moment = time.time() if now is None else float(now)
    token = _source_token(source)
    # 内部账（日报「内部事务」段聚合）
    try:
        escalation_gate.submit(
            kind, text, source=channel_policy.internal_channel(token),
            root=root, severity=str(intent.get("urgency") or "normal"),
        )
    except Exception:  # noqa: BLE001 - 记账失败不挡后续
        pass
    existing = _existing_task(root, topic, moment)
    if existing:
        return {"verdict": "internal", "fingerprint": fp, "topic": topic,
                "task": existing, "duplicate": True}
    # 每个 source 每日建单上限：超出只记 internal 账，不再建单（不花工人钱）。
    if _source_day_count(root, token, moment) >= INTERNAL_INTAKE_DAILY_CAP:
        return {"verdict": "internal", "fingerprint": fp, "topic": topic,
                "task": None, "duplicate": False, "capped": True}
    title = "内部事务修复：" + (text[:100] or fp)
    brief = (
        "来源：内在思考循环 outreach_intent（机器内部状态，非 Sir 委托）。\n"
        f"原始 reason：{text[:800]}\n指纹：{fp}\n话题：{topic}\n"
        "请 CEO 处理该内部阻塞；不要推送 Sir。"
    )
    creator = submit or _default_submit
    task_id = creator(root, title, brief, channel_policy.internal_channel(token))
    _remember_task(root, topic, task_id, moment)
    _bump_source_day_count(root, token, moment)
    # 低-1：_default_submit 已把建单与转 waiting_ceo 收进同一事务（一步到位）。这里的
    # _park_for_ceo 是幂等兜底：对注入的非原子 creator（测试/兼容路径）仍能把 queued 转
    # 成 waiting_ceo；正常路径下任务已是 waiting_ceo，直接 no-op（返回 False）。
    _park_for_ceo(root, task_id, moment)
    return {"verdict": "internal", "fingerprint": fp, "topic": topic,
            "task": task_id, "duplicate": False}


def self_evaluate() -> dict[str, object]:
    return {
        "module": "internal_intake",
        "domain": "channel isolation",
        "current_version": "1.0",
        "known_limitations": [
            "规则不确定时保守按 internal；模型补判在线程里异步写缓存，不在 15s stage 内同步",
            "内部修复单依赖 task_workers.enabled()；关闭时只记 internal 账不建单",
        ],
        "dedupe_seconds": DEDUPE_SECONDS,
    }
