"""话语分类器（judge）：判断 Sir 这一句话该走快答还是交后台工人。

设计要点（与 docs/reports/SELFDEV_judge.md 一致）：

* 只做**分类**，不做路由。是否把结果用于改路由由调用方按 ``mode()`` 决定。
* 确定性规则先判固定句式（cancel / status / query）；规则判不了才交一次
  便宜的模型调用（模型名走配置 ``JARVIS_TURN_JUDGE_MODEL``，缺省
  ``deepseek-flash``），要求严格 JSON ``{"kind": ..., "confidence": ...}``。
* 模型失败、超时、返回非法 JSON、置信度越界 —— 一律退回 ``chat``。
  这是安全缺省：宁可漏办（Sir 再催一次），也不误触发后台工人（花钱）。
* 本模块只用标准库，便于用假 HTTP 服务做单测；不读任何凭据文件，
  密钥只从调用方已经取到的 ``route`` 字典里拿，且绝不写日志。
"""

from __future__ import annotations

import json
import os
import re
import urllib.request
from typing import NamedTuple

MODE_ENV = "JARVIS_TURN_JUDGE"
MODEL_ENV = "JARVIS_TURN_JUDGE_MODEL"
DEFAULT_MODEL = "deepseek-flash"

KINDS = ("chat", "new_task", "amend", "cancel", "status", "query")
MODES = ("off", "shadow", "on")
FALLBACK_KIND = "chat"

# ---- 确定性规则 -----------------------------------------------------------
# 取消：整句基本只有"叫停"本身，允许"好了/先"前缀与"吧/了/一下/掉/下来"后缀。
# 用整句锚定，避免把"帮我取消明天的会议"（这是 new_task）误判为 cancel。
_CANCEL_RE = re.compile(
    r"^\s*(?:好了)?\s*(?:先)?\s*"
    r"(?:取消|取消掉|停止|暂停|终止|撤销|撤回|打住|算了|"
    r"不用了|不要了|不需要了|别做了|不用做了|别弄了|别继续了|停)"
    r"\s*(?:吧|了|一下|掉|下来|停)?\s*[。.!！?？~～…]*\s*$"
)

# 叫停的变体：整句核心仍是“停”，但带称呼、重复语气或短宾语。
# 仍用较窄的固定短语，避免把“帮我取消明天的会议”“把服务停掉然后重启”这类派活误判为 cancel。
_CANCEL_TAIL_RE = re.compile(
    r"(?:"
    r"(?:你)?退下(?:吧)?"
    r"|(?:你)?下去吧"
    r"|^[^，,]{1,12}不再进行监控"  # “大肥鱼不再进行监控。”；长句/带逗号的前缀不算
    r"|(?:取消|停止)工作"
    r"|(?:这个|该)项目停掉"
    r"|停掉(?:这个)?(?:项目|任务)"
    r")"
)

# 问进度：句式也很固定。先排除“评价进度”的陈述句（不是问句，不该判 status）。
_STATUS_STATEMENT_RE = re.compile(
    r"进度.*(?:太|很|挺|有点|比较|不错|正常|还行|为零|条|快|慢|不满意)"
    r"(?!.*(?:吗|呢|？|\?|怎么样|如何|到哪|多少|多久))"
)

_STATUS_RE = re.compile(
    r"(?:"
    r"进度|做到哪|做到哪一步|到哪一步|进行到哪|进行到|做到什么程度|"
    r"怎么样了|怎么样子了|好了吗|好了没|好了没有|"
    r"完成了吗|完成了没|完成了没有|做完(?:了)?吗|弄完(?:了)?没|"
    r"搞定(?:了)?吗|搞定了没|还要多久|还要多长时间|还要等多久|"
    r"多久能(?:好|完成|弄好)|什么时候能?好|什么时候弄好|"
    r"结果呢|有结果了吗|到哪了"
    r")"
)

# 查事实：疑问词命中，且不含"派活"的动作词。
_QUERY_WORDS = (
    "什么是", "是什么", "是谁", "为什么", "为啥", "怎么念", "怎么拼",
    "怎么读", "怎么写", "多少", "几点", "几号", "星期几", "礼拜几",
    "在哪", "哪里", "哪个", "哪些", "什么时候", "有没有", "是不是",
    "对不对", "好不好", "多远", "多大", "多久", "多长", "多高", "多重",
)
# 只放"明显是在派活"的多字短语，避免单个动词（发/写/改）误伤"是谁发明的"这类查事实。
_ACTION_WORDS = (
    "帮我", "给我", "替我", "帮忙", "请帮", "请把", "麻烦",
    "做一下", "做个", "写个", "写一下", "改一下", "改成", "查一下",
    "查下", "查查", "找一下", "找下", "发一下", "发个", "建个", "建一个",
    "创建", "新建", "部署", "安装", "修一下", "跑一下", "删掉", "删除",
    "生成", "翻译", "总结", "整理", "优化", "重写", "安排", "预约", "订一个",
)


class Judge(NamedTuple):
    """一次分类结果。``source`` 标出结论来自规则、模型还是保底。"""

    kind: str
    confidence: float
    source: str  # "rule" | "model" | "fallback"


def mode() -> str:
    """读取开关 ``JARVIS_TURN_JUDGE``；缺省 ``shadow``，非法值也退回 ``shadow``。"""
    raw = os.environ.get(MODE_ENV, "shadow").strip().lower()
    return raw if raw in MODES else "shadow"


def judge_model() -> str:
    """分类用的便宜模型名，走配置，缺省 ``deepseek-flash``。"""
    value = os.environ.get(MODEL_ENV, "").strip()
    return value or DEFAULT_MODEL


def rules_classify(text: str) -> Judge | None:
    """只看确定性规则；判不了返回 ``None``（交给模型）。"""
    if not isinstance(text, str):
        return None
    body = text.strip()
    if not body:
        return None

    if _CANCEL_RE.match(body) or _CANCEL_TAIL_RE.search(body):
        return Judge("cancel", 0.97, "rule")

    if _STATUS_RE.search(body) and not _STATUS_STATEMENT_RE.search(body):
        # "帮我看看进度" 之类仍是问进度；这条不因动作词排除。
        return Judge("status", 0.9, "rule")

    if any(word in body for word in _QUERY_WORDS) and not any(
        word in body for word in _ACTION_WORDS
    ):
        return Judge("query", 0.82, "rule")

    return None


_SYSTEM_PROMPT = (
    "你是 JARVIS 的话语分类器。给定 Sir 当前这一句话（可能附带上一句 "
    "JARVIS 的回复），判断它属于下面哪一类：\n"
    "- chat：闲聊、寒暄、感叹、情绪表达，不需要干活。\n"
    "- new_task：让 JARVIS 开始一项新的工作或执行一个动作。\n"
    "- amend：对正在进行或刚完成的任务做改口、补充、修正要求。\n"
    "- cancel：叫停或取消正在进行的任务。\n"
    "- status：询问任务进度或结果。\n"
    "- query：询问一个事实性问题，不需要执行动作。\n"
    '只输出严格 JSON：{"kind": "六类之一", "confidence": 0 到 1 之间的小数}，'
    "不要输出任何其他文字。拿不准时输出 chat——宁可漏办，也不要误触发后台工人。"
)


def build_messages(text: str, context: str | None = None) -> list[dict]:
    """构造分类请求的 messages。纯函数：与开关 mode 无关，保证逐字节一致。"""
    user = ""
    if context:
        user += "上一句 JARVIS：" + context.strip() + "\n"
    user += "Sir：" + (text if isinstance(text, str) else "")
    return [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]


def parse_model_reply(raw: str | bytes) -> Judge:
    """严格解析模型回包；任何不合规都抛 ``ValueError``（上层据此退回 chat）。"""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    obj = json.loads(raw)
    if not isinstance(obj, dict):
        raise ValueError("judge_reply_not_object")
    kind = obj.get("kind")
    confidence = obj.get("confidence")
    if kind not in KINDS:
        raise ValueError("judge_kind_invalid")
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        raise ValueError("judge_confidence_not_number")
    value = float(confidence)
    if not 0.0 <= value <= 1.0:
        raise ValueError("judge_confidence_out_of_range")
    return Judge(kind, value, "model")


def http_completer(
    base_url: str, api_key: str, model: str, *, timeout: float = 8.0
):
    """返回一个 ``complete(messages) -> str``，走 OpenAI 兼容 chat/completions。

    密钥只放进请求头，不打印、不落盘。测试时用假 HTTP 服务替换 base_url。
    """
    url = str(base_url).rstrip("/") + "/chat/completions"

    def complete(messages: list[dict]) -> str:
        body = json.dumps(
            {
                "model": model,
                "messages": messages,
                "temperature": 0,
                "max_tokens": 32,
                "response_format": {"type": "json_object"},
            }
        ).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=body,
            headers={
                "Authorization": "Bearer " + str(api_key),
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
        return payload["choices"][0]["message"]["content"]

    return complete


def classify(
    text: str,
    context: str | None = None,
    *,
    completer=None,
) -> Judge:
    """规则优先、模型兜底；任何失败/非法都等于 ``chat``（见模块文档）。"""
    if not isinstance(text, str) or not text.strip():
        return Judge(FALLBACK_KIND, 0.0, "fallback")

    ruled = rules_classify(text)
    if ruled is not None:
        return ruled

    if completer is None:
        return Judge(FALLBACK_KIND, 0.0, "fallback")

    try:
        reply = completer(build_messages(text, context))
        return parse_model_reply(reply)
    except Exception:
        # 失败或非法 = chat，退回现状行为，不触发后台。
        return Judge(FALLBACK_KIND, 0.0, "fallback")


def judge_for_trace(
    text: str, route: dict, context: str | None = None
) -> dict | None:
    """供 chat_launcher 在写 turn_trace 前调用（shadow / on 记录用）。

    * ``off``：返回 ``None``，完全不做任何事。
    * ``shadow``/``on``：返回只含 ``kind/confidence/source`` 的字典，绝不带原文。
    任何异常都吞掉并退回 ``chat`` 记录，绝不影响对话主流程。
    """
    if mode() == "off":
        return None
    try:
        base_url = str(route.get("base_url") or "")
        api_key = str(route.get("api_key") or "")
        completer = (
            http_completer(base_url, api_key, judge_model())
            if base_url and api_key
            else None
        )
        result = classify(text, context, completer=completer)
        return {
            "kind": result.kind,
            "confidence": round(float(result.confidence), 3),
            "source": result.source,
        }
    except Exception:
        return {"kind": FALLBACK_KIND, "confidence": 0.0, "source": "fallback"}


def self_evaluate() -> dict:
    """注册表要求的自检钩子：只验证三条固定句式的规则判定。"""
    cancel = rules_classify("取消")
    status = rules_classify("进度怎么样了")
    query = rules_classify("现在几点")
    ok = (
        cancel is not None
        and cancel.kind == "cancel"
        and status is not None
        and status.kind == "status"
        and query is not None
        and query.kind == "query"
    )
    return {"ok": bool(ok), "checks": 3}
