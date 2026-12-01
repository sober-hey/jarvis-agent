"""「这条任务要不要过红队评审、生效模式是什么」的唯一判定口径。

同一个判断原先在两个地方各写一遍：``runner`` 决定「这次要不要拦」，``SelfDispatch``
决定「这条结果算不算已批准」。两边只要对「缺回执」的理解分叉，就会出现这样的洞：

    runner 在 on 模式下把评审结果写进 journal，但某条成功路径没有回执
    （结果被改写、被另一进程落库、或评审线程没跑起来），SelfDispatch 只检查
    「有回执且回执说 on」才拦 —— 于是「没有回执」被当成「不需要评审」，未经验证
    的结果带着 approved=true 被思考层消费。

所以口径只留在这里：

* 只有四类非只读 kind（写文件、跑沙箱、跑 root、改系统）需要评审；
* 生效模式取关口声明与 ``JARVIS_REDTEAM_MODE`` 中更严的那个（写错的未知值按 on）；
* 判定某条 job 时，journal 里记过的评审模式也算一个来源 —— 历史事实不能因为环境
  变量被改小就消失；
* 需要评审却找不到唯一有效回执时，on 模式按未通过处理，shadow 只记录。
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from typing import Any

#: 需要过红队评审的 K0 kind：只有会写、会跑、会改系统的非只读任务。
REDTEAM_KINDS = frozenset({"workspace.write", "sandbox.exec", "root.exec", "system.maintain"})

#: runner 写进 journal 的评审相关事件（``review`` 是结论，另两个是记账）。
REVIEW_EVENTS = ("redteam.review", "redteam.review_queued", "redteam.review_skipped")

#: 缺回执时合成回执的原因码：观察者一眼能分辨「真回执」与「补出来的空回执」。
MISSING_RECEIPT_REASON = "missing_redteam_receipt"

#: 结果里由关口/接入层写入的元字段：handler 不许提供，也不参与「被审产出」。
#: 同时是交付口径的唯一清单 —— 评审、签名、验签、落盘、SelfDispatch 三方比对都按它剥。
DELIVERY_META_KEYS = ("redteam",)


def delivery_result(result: Any) -> Any:
    """**交付口径**：剥掉关口元字段后的那一份结果。

    同一条结果只能有一个形状：runner 在评审之前调用它得到 ``deliverable``，之后
    评审、签名、验签、最终保存都用这一个对象；SelfDispatch 对落库结果 JSON 调用
    同一个函数重建产出摘要。两边一旦各剥各的，就会出现「签名绑的是 A、实际交付
    的是 B」的放行缺口（红队 r7）。

    非 Mapping 结果原样返回（handler 契约之外，交给上层拒绝或原样留档）。
    """

    if not isinstance(result, Mapping):
        return result
    return {key: value for key, value in result.items() if key not in DELIVERY_META_KEYS}


_RANK = {"off": 0, "shadow": 1, "on": 2}


def mode_of(value: object) -> str:
    """单个来源的模式：空 → shadow；未知值 → on（fail closed）。"""

    text = str(value or "").strip().lower()
    if not text:
        return "shadow"
    if text in _RANK:
        return text
    return "on"


def strictest(*values: object) -> str:
    """取最严的模式（on > shadow > off）；空输入按 off（没有来源声称需要评审）。

    规则本体只有一份：``redteam_gate.strictest_mode``（RedteamGate.check /
    company_round_review / 接入层 task_workers 也调它）。关口模块不可用时退回下面
    的等价实现 —— 规则相同，不会因为 import 失败而放松。
    """

    module = gate_module()
    if module is not None:
        try:
            return str(module.strictest_mode(*values))
        except Exception:  # noqa: BLE001 - 共用函数坏了也不能放宽
            pass
    best = "off"
    for value in values:
        mode = mode_of(value)
        if _RANK[mode] > _RANK[best]:
            best = mode
    return best


def effective_redteam_mode(gate: Any, environ: Mapping[str, str] | None = None) -> str:
    """生效模式取关口声明与 ``JARVIS_REDTEAM_MODE`` 中更严的那个。"""

    gate_mode = mode_of(getattr(gate, "mode", "")) if gate is not None else "off"
    env = os.environ if environ is None else environ
    return strictest(gate_mode, env.get("JARVIS_REDTEAM_MODE", ""))


def review_mode_from_journal(events: Iterable[Mapping[str, Any]]) -> str:
    """journal 里这条 job 记过的评审模式（取最严）；没有任何事件返回 off。"""

    seen = "off"
    for event in events:
        if event.get("event") not in REVIEW_EVENTS:
            continue
        raw_payload = event.get("payload")
        payload: dict[str, Any] = dict(raw_payload) if isinstance(raw_payload, Mapping) else {}
        seen = strictest(seen, payload.get("mode"))
    return seen


def job_review_mode(
    kind: object,
    *,
    gate: Any = None,
    events: Iterable[Mapping[str, Any]] = (),
    environ: Mapping[str, str] | None = None,
) -> str:
    """这条 job 的评审要求：只读 kind 一律 off，其余取现行口径与 journal 的更严者。"""

    if str(kind or "") not in REDTEAM_KINDS:
        return "off"
    return strictest(effective_redteam_mode(gate, environ), review_mode_from_journal(events))


def missing_receipt(required_mode: str) -> dict[str, Any]:
    """没有回执时补出来的「空回执」：结构完整、但显式标记为不可信。

    不返回 None：None 在调用方读起来像「不需要评审」。这里如实表达「评审口径存在、
    回执缺失」，让 on 模式可以据此拒绝批准，shadow 模式只把它记进提示里。
    """

    mode = mode_of(required_mode)
    return {
        "verdict": "error",
        "severity": "critical",
        "mode": mode,
        "review_id": None,
        "reviewer_model": None,
        "findings": [],
        "mismatches": [MISSING_RECEIPT_REASON],
        "reason": "结果缺少红队回执：这条 job 需要评审，但找不到对应记录",
        "trusted": False,
        "synthetic": True,
    }


# --------------------------------------------------------------------------- #
# 放行口径：回执能不能批准「我手上这次要交付的产出」
# --------------------------------------------------------------------------- #


def gate_module() -> Any:
    """红队关口模块；装不起来返回 None（装不起来＝任何签名都无法验证）。"""

    try:
        import redteam_gate

        return redteam_gate
    except Exception:  # noqa: BLE001 - 模块缺失等价于「无法证明回执来源」
        return None


def delivery_receipt(
    receipt: object,
    *,
    job_id: str,
    artifact: object = None,
    artifact_sha256: str = "",
    round_no: int | None = 1,
    attempt: object = None,
    module: Any = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """**放行方统一口径**：交接层（runner）与消费层（SelfDispatch）都走这里。

    与 ``task_workers`` 交付前的检查同一个实现（``redteam_gate.verify_delivery_receipt``），
    所以「什么算通过」不会两处各说一套。五件事一起做：

    * HMAC 签名 + ``job_id`` + ``round`` + 新鲜度；
    * ``attempt`` 必须是**当前**这次交付的版本号，且等于回执签过的 attempt
      （旧 attempt 的回执不能批准新 attempt，内容相同也不行）；
    * 用**本次实际产出**重算 ``artifact_sha256`` 并与回执比对（不传产出 → 不通过）；
    * 回执里的 ``findings`` 必须与签过的 ``findings_sha256`` 一致；
    * 任何异常（关口模块缺失、校验器崩溃）一律 ``valid=False``，绝不等于放行。

    返回 ``{"valid", "reason", "mismatches", "artifact_sha256", "fields", ...}``。
    """

    out: dict[str, Any] = {
        "valid": False,
        "reason": "",
        "mismatches": [],
        "artifact_sha256": "",
        "fields": {},
    }
    gate = module if module is not None else gate_module()
    if gate is None:
        out["reason"] = "gate_unavailable"
        out["mismatches"] = ["gate_unavailable"]
        return out
    if not isinstance(receipt, Mapping):
        out["reason"] = "not_a_mapping"
        out["mismatches"] = ["not_a_mapping"]
        return out
    if not str(attempt or "").strip():
        # 不知道这次是哪一版交付 → 回执批的可能是上一次，不能放行。
        out["reason"] = "attempt_unknown"
        out["mismatches"] = ["attempt_unknown"]
        return out
    if artifact is None and not str(artifact_sha256 or "").strip():
        # 不知道该批的是哪份内容 → 不能批。
        out["reason"] = "artifact_unknown"
        out["mismatches"] = ["artifact_unknown"]
        return out
    try:
        checked = gate.verify_delivery_receipt(
            receipt,
            job_id=str(job_id),
            attempt=str(attempt).strip(),
            artifact=artifact,
            artifact_sha256=str(artifact_sha256 or ""),
            round_no=round_no,
            environ=environ,
        )
    except Exception as exc:  # noqa: BLE001 - 校验器崩了也不能等于放行
        out["reason"] = f"verify_crashed:{type(exc).__name__}"
        out["mismatches"] = [out["reason"]]
        return out
    return {**out, **dict(checked)}


def artifact_digest(artifact: object, *, module: Any = None) -> str:
    """本次实际产出的摘要（与回执签名同算法）；算不出来返回空串。"""

    gate = module if module is not None else gate_module()
    if gate is None:
        return ""
    try:
        return str(gate.artifact_digest(artifact))
    except Exception:  # noqa: BLE001 - 摘要算不出来就当对不上
        return ""


def job_artifact(
    kind: object,
    params: Any = None,
    result: Any = None,
    *,
    module: Any = None,
) -> dict[str, Any] | None:
    """重算 K0 产出摘要用的构造口径；关口模块缺失时返回 None。"""

    gate = module if module is not None else gate_module()
    if gate is None:
        return None
    try:
        return dict(gate.job_artifact(str(kind or ""), params, result))
    except Exception:  # noqa: BLE001
        return None


__all__ = [
    "DELIVERY_META_KEYS",
    "MISSING_RECEIPT_REASON",
    "REDTEAM_KINDS",
    "REVIEW_EVENTS",
    "artifact_digest",
    "delivery_receipt",
    "delivery_result",
    "effective_redteam_mode",
    "gate_module",
    "job_artifact",
    "job_review_mode",
    "mode_of",
    "missing_receipt",
    "review_mode_from_journal",
    "strictest",
]
