"""离线反思（梦境）调度：上游 ``dreamTick`` / ``runDream`` 的 JARVIS 版。

上游的形状（index.ts 5404 / 5458）：

    dreamTick(): 已在梦里 → 关闭 → 能量 ≤ 门槛 → 没有 open 缺口 →
                 不在静默时段且不够久置 → 入梦
    runDream():  取张力最高的缺口 → 静默调 LLM（不产生聊天消息）→
                 结论交给记忆器官（**必须带回执**）→ 缓解张力 → 留档

搬到 JARVIS 之后的对应物：

* 「张力最高的缺口」= knowledge_gap 里 importance 最高的那条（JARVIS 没有张力，
  用 importance×100 当同量纲的替代，写明是替代）。
* 「记忆器官」= mind 账本本身，但**分两层**：
  * 模型原文进 ``dream_raw``——隔离的审计类别，带 ``trust=untrusted``、``verified=False``，
    不进召回索引（召回只索引 thought/event），只备查；
  * 解析出的结构化候选进 ``dlc_dream_candidate``（假设 / 怎么查证 / 置信度），
    同样标 unverified；只有 ``promote_candidate(evidence_ref=...)`` 拿到真回执后
    才写成 thought 进记忆。**未经查证的不是记忆。**
* 落点回执沿用上游纪律：没有回执就说没存住，不写"大概存住了"；解不出结构就当
  这场梦作废（原文仍留档），不产生候选、不缓解张力。
* 「缓解张力」= 追加一条 ``gap_relief``，由 ``curiosity.context`` 在把缺口交给
  模型之前按 relief 调低 importance（只调展示与 VOI，不改写历史 payload）。
* 模型调用**不在这里创建**：``generate`` 由 daemon 注入（走现有对话车道），
  这里只负责"什么时候梦、梦什么、梦完怎么记账"。
* 频率常量可配：构造参数 > 环境变量 > 上游默认（10 分钟 / 2–5 点 / 久置 2 小时）。

关着时 ``tick()`` 返回 ``None``，daemon 侧连这个对象都不会建。
"""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from . import adapter, flags
from .dream import empty_dream

__all__ = ["DEFAULTS", "DreamScheduler", "config_from_env"]

DEFAULTS: dict[str, Any] = {
    "interval_minutes": 10.0,
    "quiet_hours": (2, 5),
    "idle_hours": 2.0,
    "min_energy": 30.0,
    "tension_relief": 10.0,
    "max_insight_chars": 4000,
    # 连续失败退避的封顶：10 分钟 × 2^n，最多等到 4 小时再试一次。
    "max_backoff_minutes": 240.0,
}


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


def config_from_env(base: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """频率常量可配：环境变量覆盖上游默认，读不懂就退回默认（不抛错）。"""
    config = {**DEFAULTS, **(base or {})}
    config["interval_minutes"] = max(
        1.0, _env_float("JARVIS_DLC_DREAM_INTERVAL_MINUTES", float(config["interval_minutes"]))
    )
    config["idle_hours"] = max(
        0.0, _env_float("JARVIS_DLC_DREAM_IDLE_HOURS", float(config["idle_hours"]))
    )
    config["max_backoff_minutes"] = max(
        float(config["interval_minutes"]),
        _env_float("JARVIS_DLC_DREAM_MAX_BACKOFF_MINUTES", float(config["max_backoff_minutes"])),
    )
    raw_quiet = os.environ.get("JARVIS_DLC_DREAM_QUIET_HOURS")
    if raw_quiet:
        parts = [part.strip() for part in raw_quiet.split("-") if part.strip()]
        if len(parts) == 2 and all(part.isdigit() for part in parts):
            start, end = int(parts[0]), int(parts[1])
            if 0 <= start <= 23 and 0 <= end <= 24:
                config["quiet_hours"] = (start, end)
    return config


class DreamScheduler:
    """一次只做一个梦；同一个进程里用 ``threading.Lock`` 防并发。"""

    def __init__(
        self,
        store: Any,
        *,
        generate: Callable[[str], str],
        now: Callable[[], datetime] | None = None,
        config: Mapping[str, Any] | None = None,
        energy: Callable[[], float] | None = None,
    ) -> None:
        self.store = store
        self.generate = generate
        self.now = now or (lambda: datetime.now(UTC))
        self.config = config_from_env(config)
        self.energy = energy or (lambda: 100.0)
        self._lock = threading.Lock()
        self._running = False

    # ── 读池子 ────────────────────────────────────────────────────────

    def open_gaps(self) -> list[dict[str, Any]]:
        gaps = [
            {
                "id": str(belief.get("belief_id") or ""),
                "summary": str(belief.get("attribute") or ""),
                "tension": float(belief.get("importance") or 0.0) * 100.0,
                "created_at": str(belief.get("obtained_at") or ""),
            }
            for belief in self.store.beliefs()
            if belief.get("source") == "gap"
        ]
        gaps.sort(key=lambda gap: -float(gap["tension"]))
        return gaps

    def last_dream_ms(self) -> float | None:
        rows = self.store.recent("dlc_dream", 1)
        if not rows:
            return None
        try:
            return datetime.fromisoformat(str(rows[0]["created_at"]).replace("Z", "+00:00")).timestamp() * 1000
        except ValueError:
            return None

    # ── 认领与退避 ────────────────────────────────────────────────────
    #
    # 上游只按"成功那场梦"的时间限频。JARVIS 的后台 tick 是一小时一次，但同一
    # 小时内也可能被重入；一旦模型抛异常/回空/落盘失败，成功记录根本不写，
    # 于是下一次 tick 立刻再调一次模型——频率上限形同虚设。所以：
    #   * **调模型之前**先落一条 ``dlc_dream_attempt``（认领），限频按**尝试时间**算；
    #   * 连续失败按 2^n 退避，有上限（``max_backoff_minutes``）——漏一次不无限等。

    def _attempt_rows(self, limit: int = 32) -> list[dict[str, Any]]:
        return list(self.store.recent("dlc_dream_attempt", limit))

    def _now_ms(self) -> float:
        return self.now().timestamp() * 1000

    def _stamp_ms(self, row: Mapping[str, Any]) -> float | None:
        """一条记录的时刻：优先取 payload 里记账的 ``at_ms``（与调度同一时钟），

        没有就退回账本 ``created_at``。两者在生产里是同一时刻；分开读是为了让
        调度时钟可注入（测试、补跑），限频基准不必依赖墙钟。
        """
        payload = row.get("payload") or {}
        at_ms = payload.get("at_ms") if isinstance(payload, Mapping) else None
        if isinstance(at_ms, (int, float)) and not isinstance(at_ms, bool):
            return float(at_ms)
        try:
            return (
                datetime.fromisoformat(str(row.get("created_at")).replace("Z", "+00:00")).timestamp()
                * 1000
            )
        except ValueError:
            return None

    def last_attempt_ms(self) -> float | None:
        """最近一次**尝试**（成功或失败）的时间：限频的基准。"""
        stamps: list[float] = []
        for category in ("dlc_dream_attempt", "dlc_dream"):
            rows = self.store.recent(category, 1)
            if not rows:
                continue
            stamp = self._stamp_ms(rows[0])
            if stamp is not None:
                stamps.append(stamp)
        return max(stamps) if stamps else None

    def failure_streak(self) -> int:
        """从最近一次尝试往回数：连续几次没有成功。

        只认 ``ok is True`` 的 ``dlc_dream`` 行。非结构化输出也是一次失败的尝试，
        它的审计行同样带 ``attempt_id``（``ok=False, error=unstructured_output``），
        把这些行当成功会让退避永远停在"零连败"：模型持续回散文时每个基础间隔都
        烧一次 token（红队 rdp2 medium #2）。
        """
        successes: set[str] = set()
        for row in self.store.recent("dlc_dream", 32):
            payload: Mapping[str, Any] = row.get("payload") or {}
            attempt = str(payload.get("attempt_id") or "")
            if attempt and payload.get("ok") is True:
                successes.add(attempt)
        streak = 0
        for row in reversed(self._attempt_rows()):  # recent 是老的在前，倒着数
            if str(row.get("id")) in successes:
                break
            streak += 1
        return streak

    def backoff_interval_ms(self) -> float:
        """本次允许的最短间隔：基础间隔 × 2^连续失败次数，封顶配置值。"""
        base = float(self.config["interval_minutes"]) * 60_000
        cap = max(base, float(self.config["max_backoff_minutes"]) * 60_000)
        streak = self.failure_streak()
        if streak <= 0:
            return base
        return float(min(cap, base * (2 ** min(streak, 8))))

    def _claim(self, reason: str, gap_id: str) -> dict[str, Any]:
        """调模型前把这次尝试落盘（原子认领）；落不下去就不许调模型。"""
        return self.store.append(
            "dlc_dream_attempt",
            {
                "reason": reason,
                "gap_id": gap_id,
                "at_ms": self._now_ms(),
                "streak": self.failure_streak(),
                "interval_minutes": float(self.config["interval_minutes"]),
                "backoff_ms": round(self.backoff_interval_ms()),
            },
            source="dream",
        )

    def idle_ms(self, now: datetime) -> float:
        rows = self.store.recent("thought", 1)
        if not rows:
            return 0.0
        try:
            last = datetime.fromisoformat(str(rows[0]["created_at"]).replace("Z", "+00:00"))
        except ValueError:
            return 0.0
        return max(0.0, (now - last).total_seconds() * 1000)

    # ── 决策与执行 ────────────────────────────────────────────────────

    def tick(self) -> dict[str, Any] | None:
        """每小时被 daemon 调一次：该梦就梦，返回结果；不该梦返回 ``None``。

        ``shadow`` 在这里就分流：只写一条 ``dlc_shadow``（候选缺口 + 调度判定），
        不调模型、不写 thought / gap_relief / dlc_dream。判定本身照常算，
        否则"本来会梦到什么"就没法回答。
        """
        if flags.mode("dream") == flags.OFF:
            return None
        moment = self.now()
        gaps = self.open_gaps()
        now_ms = moment.timestamp() * 1000
        ready, reason = adapter.dream_ready(
            now_ms=now_ms,
            now_hour=moment.hour,
            quiet_hours=tuple(self.config["quiet_hours"]),
            idle_ms=self.idle_ms(moment),
            idle_hours=float(self.config["idle_hours"]),
            open_gaps=len(gaps),
            energy=float(self.energy()),
            min_energy=float(self.config["min_energy"]),
            last_dream_ms=self.last_attempt_ms(),
            interval_ms=self.backoff_interval_ms(),
            running=self._running,
        )
        if flags.mode("dream") == flags.SHADOW:
            self._record_shadow(ready=ready, decision=reason, gaps=gaps)
            return None
        if not ready:
            return None
        return self.run_once(reason)

    def _record_shadow(
        self, *, ready: bool, decision: str, gaps: Sequence[Mapping[str, Any]]
    ) -> None:
        """shadow 的唯一落点：一条 ``dlc_shadow``，写明候选缺口与调度判定。

        shadow 的承诺是"行为不变"，所以这里**只**写这一条审计事件：不调模型、
        不写 thought（会被召回索引检索到）、不写 gap_relief（会真的降低张力）。
        写不进去也不能挡住后台——那是这条观测自己的问题，不是认知的问题。
        """
        candidate = gaps[0] if gaps else None
        try:
            self.store.append(
                "dlc_shadow",
                {
                    "feature": "dream",
                    "ready": bool(ready),
                    "decision": str(decision)[:120],
                    "open_gaps": len(gaps),
                    "candidate": (
                        {
                            "gap_id": str(candidate.get("id") or ""),
                            "summary": str(candidate.get("summary") or "")[:120],
                            "tension": round(float(candidate.get("tension") or 0.0)),
                        }
                        if candidate is not None
                        else None
                    ),
                },
                source="dream",
            )
        except Exception:  # noqa: BLE001 - 观测失败不能影响后台
            pass

    def run_once(self, reason: str) -> dict[str, Any]:
        """做一场梦。**失败必须返回 empty_dream 的形状**，不能假装梦到了。"""
        if flags.mode("dream") == flags.SHADOW:
            # 兜底：调用方绕过 tick 直接喊 run_once 时，shadow 也只能观测。
            self._record_shadow(ready=False, decision="shadow 不执行 run_once", gaps=self.open_gaps())
            return empty_dream("dlc_dream_shadow：只记录，不执行")
        with self._lock:
            if self._running:
                return empty_dream("已经在梦里了")
            self._running = True
            try:
                return self._run(reason)
            finally:
                self._running = False

    def _note_failure(self, claim: Mapping[str, Any], reason: str, gap_id: str) -> None:
        """失败也要留痕：哪个认领失败了、为什么。写不进去不影响返回值。"""
        try:
            self.store.append(
                "dlc_dream_failed",
                {
                    "attempt_id": str(claim.get("id") or ""),
                    "gap_id": gap_id,
                    "reason": reason,
                },
                source="dream",
                refs=[str(claim.get("id") or "")],
            )
        except Exception:  # noqa: BLE001 - 记账失败不能盖住"没梦到"这个结论
            pass

    def _run(self, reason: str) -> dict[str, Any]:
        gaps = self.open_gaps()
        if not gaps:
            return empty_dream("没有可入梦的缺口")
        top = gaps[0]
        # 调模型**之前**先认领这次尝试：认领落不下去就不许调模型——否则一旦
        # 失败（异常/空回复/落盘失败），下一次 tick 会立刻再花一次调用。
        try:
            claim = self._claim(reason, top["id"])
        except Exception as error:  # noqa: BLE001 - 认领失败等于不许调模型
            return empty_dream(f"尝试认领失败，本次不调模型：{type(error).__name__}")
        prompt = adapter.dream_prompt(top["summary"])
        try:
            raw = str(self.generate(prompt) or "").strip()
        except Exception as error:  # noqa: BLE001 - 一场梦失败不能停认知
            self._note_failure(claim, f"model_error:{type(error).__name__}", top["id"])
            return empty_dream(f"梦境失败：{type(error).__name__}")
        if not raw:
            self._note_failure(claim, "empty_output", top["id"])
            return empty_dream("模型没有返回内容")
        keep = int(self.config["max_insight_chars"])
        if len(raw) > keep:
            raw = raw[:keep]
        # 梦境原文进**隔离的审计类别**：它不可信、未验证，所以不进 thought
        # （thought 会被召回索引检索到），也不参与任何事实判断。
        raw_row = self.store.append(
            "dream_raw",
            {
                "text": raw,
                "gap_id": top["id"],
                "reason": reason,
                "trust": "untrusted_model_output",
                "verified": False,
            },
            source="dream",
            refs=[top["id"]] if top["id"] else [],
        )
        candidate = adapter.parse_dream_insight(raw)
        if candidate is None:
            # 没按结构回答：只留原文备查，既不产生候选，也不缓解张力。
            self._note_failure(claim, "unstructured_output", top["id"])
            self.store.append(
                "dlc_dream",
                {
                    "reason": reason,
                    "gap_id": top["id"],
                    "summary": top["summary"],
                    "ok": False,
                    "at_ms": self._now_ms(),
                    "error": "unstructured_output",
                    "attempt_id": str(claim.get("id") or ""),
                    "raw_id": raw_row["id"],
                },
                source="dream",
                refs=[raw_row["id"]],
            )
            return empty_dream("模型没有按结构回答（只留原文备查）")
        cand_row = self.store.append(
            "dlc_dream_candidate",
            {
                **candidate,
                "gap_id": top["id"],
                "gap_summary": top["summary"],
                "reason": reason,
                "verified": False,
                "reliability": "unverified",
                "raw_id": raw_row["id"],
            },
            source="dream",
            refs=[raw_row["id"]] + ([top["id"]] if top["id"] else []),
        )
        relief = float(self.config["tension_relief"])
        self.store.append(
            "gap_relief",
            {"belief_id": top["id"], "relief": relief, "dream_id": cand_row["id"], "reason": reason},
            source="dream",
            refs=[cand_row["id"]],
        )
        outcome = {
            "ok": True,
            "reason": "",
            "summary": top["summary"],
            "insight": candidate["hypothesis"],
            "tensionBefore": round(top["tension"]),
            "tensionAfter": round(max(0.0, top["tension"] - relief)),
            # 回执：这条梦产出的是一个**待验证候选**（id 可查），不是一条记忆。
            "memory": {
                "saved": True,
                "id": cand_row["id"],
                "tool": "mind.dream_candidate",
                "note": "候选假设，未经查证",
            },
        }
        self.store.append(
            "dlc_dream",
            {
                "reason": reason,
                "gap_id": top["id"],
                "summary": top["summary"],
                "ok": True,
                "at_ms": self._now_ms(),
                "attempt_id": str(claim.get("id") or ""),
                "candidate_id": cand_row["id"],
                "raw_id": raw_row["id"],
                "memory_id": cand_row["id"],
                "insight_chars": len(raw),
                "confidence": candidate["confidence"],
                "relief": relief,
            },
            source="dream",
            refs=[cand_row["id"]],
        )
        return outcome

    def promote_candidate(
        self, candidate_id: str, *, evidence_ref: str, confidence: float | None = None
    ) -> dict[str, Any]:
        """把一条候选提升成可用记忆——**必须有真实验证回执**，否则拒绝。

        这是"未经查证的不是记忆"这条纪律的出口：只有真的跑过工具、拿到答案
        （``evidence_ref`` 按 id 指向那条回执）之后，候选才能变成 thought 进召回索引，
        并且带上出处与可信度。

        ``evidence_ref`` 不是"随便一个非空字符串"：按 id 读出来的账本行必须是
        回执类、状态成功、点名了执行它的能力、指向**这条候选对应的缺口**，并且
        显式答上了那条缺口的问题（``adapter.receipt_rejection`` 的五道闸）。
        少任何一道，写出去的就是一条没查证过却盖着"已验证"戳的长期记忆
        （红队 rdp2 medium #1）。
        """
        evidence = str(evidence_ref or "").strip()
        if not evidence:
            raise ValueError("没有验证回执的候选不能提升为记忆")
        row = self.store.get(candidate_id)
        if row is None or row.get("category") != "dlc_dream_candidate":
            raise ValueError("没有这条候选")
        payload: Mapping[str, Any] = row.get("payload") or {}
        receipt = self.store.get(evidence)
        gap_id = str(payload.get("gap_id") or "")
        gap_text = str(payload.get("gap_summary") or "")
        rejection = adapter.receipt_rejection(receipt, gap_id=gap_id, gap_text=gap_text)
        if rejection is not None:
            raise ValueError(f"回执不能证明这条候选：{rejection}")
        # 已经提升过就不再写第二个 thought（entries 是 append-only，标记也在新行上）。
        for existing in self.store.recent("dlc_dream_candidate", 200):
            mark = existing.get("payload") or {}
            if mark.get("candidate_id") == candidate_id and mark.get("verified") is True:
                return {
                    "promoted_id": mark.get("promoted_id"),
                    "candidate_id": candidate_id,
                    "evidence": mark.get("verified_by"),
                }
        level = float(confidence if confidence is not None else payload.get("confidence") or 0.0)
        thought = self.store.append(
            "thought",
            {
                "text": f"[REM 梦境·已验证] 关于「{payload.get('gap_summary') or ''}」："
                f"{payload.get('hypothesis') or ''}",
                "kind": "dream_verified",
                "gap_id": payload.get("gap_id"),
                "candidate_id": candidate_id,
                "evidence": evidence,
                "confidence": round(min(1.0, max(0.0, level)), 3),
            },
            source="dream",
            refs=[candidate_id, evidence],
        )
        self.store.append(
            "dlc_dream_candidate",
            {
                **payload,
                "candidate_id": candidate_id,
                "verified": True,
                "promoted_id": thought["id"],
                "verified_by": evidence,
            },
            source="dream",
            refs=[candidate_id, evidence],
        )
        return {"promoted_id": thought["id"], "candidate_id": candidate_id, "evidence": evidence}


def relief_map(store: Any) -> dict[str, float]:
    """读出每条缺口累计的梦境缓解量（同一缺口多次入梦要相加）。"""
    totals: dict[str, float] = {}
    for row in store.recent("gap_relief", 200):
        payload: Mapping[str, Any] = row.get("payload") or {}
        belief_id = str(payload.get("belief_id") or "")
        if not belief_id:
            continue
        totals[belief_id] = totals.get(belief_id, 0.0) + float(payload.get("relief") or 0.0)
    return totals


def apply_relief(gaps: Sequence[Mapping[str, Any]], totals: Mapping[str, float]) -> list[dict[str, Any]]:
    """把缓解量折进 importance（只影响交给模型的副本，不改账本）。"""
    adjusted: list[dict[str, Any]] = []
    for gap in gaps:
        row = dict(gap)
        relief = float(totals.get(str(gap.get("belief_id") or ""), 0.0))
        if relief > 0:
            importance = float(gap.get("importance") or 0.0)
            row["importance"] = max(0.05, round(importance - relief / 100.0, 4))
            row["relief_applied"] = relief
        adjusted.append(row)
    return adjusted
