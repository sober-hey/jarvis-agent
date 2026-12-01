"""Single source of truth for *audience* decisions (internal vs user).

Sir 2026-11-23R4: JARVIS 的内部会话/内部派工单不能和 Sir 的对话渠道走同一条路，
否则会串线。所有下游（通知、面板、收件箱、时间线、归属、升级闸门）都只读这一
个判定函数，用「信封字段」（origin_channel / delivery_json）判来源，**绝不**用
文本语义猜归属（OpenHands 教训：source 与 LLM role 解耦）。

只做纯判定，不读库、不联网、不读环境变量。
"""
from __future__ import annotations

import json
import re
from typing import Any, Mapping

#: 新的内部入口统一用 ``internal:<source>`` 作 origin_channel。
INTERNAL_PREFIX = "internal:"
#: source 只允许小写字母/数字/下划线/连字符，长度 1..32。
INTERNAL_SOURCE_RE = re.compile(r"^[a-z0-9_-]{1,32}$")

#: 存量兼容：这两个 channel 值历史上就是“系统自己的活”，一律按内部处理。
LEGACY_INTERNAL_CHANNELS = frozenset({"feature_guard", "system"})

#: 归为「内部来源」的 intent source（evolution / 健康停滞 / 巡检 / 评测 / spine）。
INTERNAL_SOURCES = frozenset({"evolution", "health_stall", "feature_guard", "eval_curator", "spine",
                              # 内部任务池自身的运行时告警（工人崩溃重试、资源暂停）——L-N2：
                              # 这类系统态通知只进内部事务段，绝不走 Sir 的 Bark/面板。
                              "internal_pool"})

#: 只有这三类回到 Sir 手上（花钱 / 删了回不来 / 方向大改），永远即时。
SIR_CATEGORIES = frozenset({"spend", "irreversible_delete", "direction_change"})

#: 命中即判「JARVIS 内部机器/通道/工单/复核/重试状态」的词表（小写比对）。
#: 用于内在思考循环的 outreach_intent：这些念头讲的是机器自己，不是 Sir 的事，
#: 一律 internal（不推送、不进时间线，转 internal 账 + CEO 内部单）。
INTERNAL_MECHANISM_TERMS = (
    # —— 复核 / 通道 / 自审 / 沙箱 / 隔离 ——
    "复核", "通道", "沙箱", "隔离", "自审", "执行前复核", "复核模型",
    "未分配", "拦截", "held", "isolation_unavailable", "exec_failed",
    "no_review_model_assigned", "sandbox", "effect_applied", "执行通道",
    "回执", "红队", "receipt", "review_model", "dispatch", "retry", "重试",
    # —— 工单 / 队列 / 调度 / worker / lane ——
    "工单", "队列", "queue", "worker", "lane", "调度", "停摆", "探测",
    "零成功", "空转", "取证", "写盘", "卡在", "卡死",
    # —— 磁盘 / 开发台等具体机器任务 ——
    "磁盘", "读数", "结案", "开发台", "开发地图", "节点核对",
    # —— 英文的“系统自评”句式 ——
    "voi", "security-sensitive",
)

#: 低-4：话题键用的“实体词”——具体对象（磁盘/开发台/…），用来把“磁盘卡住”与
#: “开发台卡住”这类共享机制词的不同事项分开。按出现位置取首个实体词入键。
INTERNAL_TOPIC_ENTITIES = (
    "磁盘", "开发台", "开发地图", "智能设备", "设备", "邮件", "手表", "语音", "公司",
    "评测集", "评测", "归属", "记忆", "健康", "定位", "花名册", "生产库", "数据库",
    "节点", "传感器", "摄像头", "日程", "日历", "账号",
)

#: Sir 委托指示词：文本里出现这些 = 是 Sir 交代给 JARVIS 的事。
SIR_DELEGATION_TERMS = (
    "sir 交代", "sir交代", "sir让", "sir 让", "你让我", "你交代", "你吩咐",
    "你要的", "交给你的", "我让你", "让你办", "你安排的",
)

#: 「没办成」类结果词：与委托指示词同时出现 → 这是 Sir 交代的事的结果，应判 user。
DELEGATION_FAILURE_TERMS = (
    "失败", "没办成", "没做成", "没搞定", "停了", "卡住",
)

#: 命中即判「关于 Sir 本人的关怀/作息」，属 user（照常投递）。仅在未命中内部词表后使用。
SIR_CARE_TERMS = (
    "吃点东西", "进食", "吃饭", "休息", "睡眠", "未眠", "就寝", "作息",
    "通宵", "深夜", "凌晨", "关怀", "提醒", "收尾", "工位", "afk", "活跃",
)

#: Sir 三类（永远即时）的文本线索；仅用于内在 intent 的兜底归类。
SIR_SPEND_TERMS = ("花钱", "付费", "购买", "采购", "充值", "预算", "报价", "订阅", "续费", "账号")
SIR_DELETE_TERMS = ("删除", "清空", "销毁", "抹掉", "永久删除", "格式化", "rm -rf", "不可恢复")
SIR_DIRECTION_TERMS = ("方向大改", "改变方向", "战略调整", "项目方向", "重做架构")

#: 低-2：三类用正则补覆盖（常量集中，便于单测与复审）。正则只在既有词表之外“补”，
#: 不删除既有词表能命中的行为，二者取并集。
#: 花钱类：花…钱/元/美元/块、买/购买/付款/支付/充值/订阅/续费/开通/升级套餐/扣费/
#: 账单/额度/价格上涨、以及“金额数字 + 货币单位”。
SIR_SPEND_RE = re.compile(
    r"花.{0,6}(钱|元|美元|块)"
    r"|买|购买|付款|付费|支付|充值|订阅|续费|开通|升级套餐|扣费|账单|额度|价格上涨|价格上调|涨价"
    r"|[\d０-９]+\s*(元|块|美元|美金|万元|人民币|¥|￥|\$|usd)",
    re.IGNORECASE,
)
#: 删除类：删了/删掉/删除/清掉/清空/抹掉/丢弃/重置/drop/rm -rf/truncate/不可恢复。
SIR_DELETE_RE = re.compile(
    r"删了|删掉|删除|清掉|清空|抹掉|丢弃|重置|清库"
    r"|drop\s+table|rm\s+-rf|truncate|不可恢复|格式化|销毁|永久删除",
    re.IGNORECASE,
)
#: 方向类：换方向/推翻/重做整个/放弃这个项目/改成另一个方案/路线调整。
SIR_DIRECTION_RE = re.compile(
    r"换方向|换一个方向|换条路线|推翻|重做整个|重做架构|放下这个项目|放弃这个项目|放弃该项目"
    r"|改成另一个方案|改做另一个|路线调整|战略调整|改变方向|方向大改|调整方向",
)
#: 低-2 对照：明确“已完成”的琐碎内部清理（临时/缓存/日志/垃圾…）。三类的语义是
#: “要做且需 Sir 批准”，已完成的内部清理不需要 Sir 批，故不算 Sir 三类（避免误报把
#: 内部已完成动作推给 Sir）。若同一句里出现“提案标记”（把/要/重来…）则撤销豁免。
_COMPLETED_CLEANUP_RE = re.compile(
    r"(已|已经|刚刚|刚才)?(删除了?|清除了?|清理了?|清掉了?|抹掉了?|移除了?)"
    r".{0,10}(临时|缓存|垃圾|日志|tmp|temp|cache|测试数据)"
)
_DELETE_PROPOSAL_RE = re.compile(r"把|要|需要|请|准备|计划|打算|是否|要不要|将|重来|接下来")

#: 低-3：“问 Sir 授权”类措辞 + 提问线索同现时，判定为“直接问 Sir 的事”，即便夹带
#: 内部机制词也判 user。单有“授权/允许…”名词不算（例如“而非授权不足”这类机器状态描述
#: 不能被误判成问 Sir），必须同时出现提问线索（问号/你希望/是否/能不能…），避免把内部
#: 机器状态误推到 Sir 面前。
SIR_AUTHORIZATION_TERMS = ("授权", "允许", "同意", "批准", "你希望我")
_AUTH_ASK_CUES = (
    "？", "?", "是否", "吗", "如何", "怎么办", "需要我", "让我", "能不能", "可不可以",
    "你希望", "要不要", "请批准", "请你", "请授权", "请问", "能否", "可以吗", "好吗",
)


def is_internal_channel(channel: Any) -> bool:
    """true 当且仅当 ``channel`` 是内部来源（``internal:*`` 或存量内部通道）。"""
    if not isinstance(channel, str):
        return False
    if channel.startswith(INTERNAL_PREFIX):
        return True
    return channel in LEGACY_INTERNAL_CHANNELS


def internal_channel(source: str) -> str:
    """构造并校验 ``internal:<source>``。非法 source 抛 ``ValueError``。"""
    token = str(source or "")
    if not INTERNAL_SOURCE_RE.fullmatch(token):
        raise ValueError("invalid_internal_source")
    return INTERNAL_PREFIX + token


def _field(row: Any, name: str) -> Any:
    if isinstance(row, Mapping):
        return row.get(name)
    try:
        return row[name]  # sqlite3.Row / index-accessible rows
    except (KeyError, IndexError, TypeError):
        return getattr(row, name, None)


def _delivery_meta(row: Any) -> dict:
    raw = _field(row, "delivery_json")
    if not raw:
        return {}
    try:
        meta = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def audience_of_task(task_row_or_mapping: Any) -> str:
    """返回 ``"user"`` 或 ``"internal"``；规则按 S1 顺序判定。"""
    if is_internal_channel(_field(task_row_or_mapping, "origin_channel")):
        return "internal"
    # 公司内部步骤：与 company_delivery_kind 一致，origin_ref 以 company: 开头即内部步骤
    # （即使 delivery_json 缺 company_step 键，也绝不进 Sir 视野）。
    origin_ref = _field(task_row_or_mapping, "origin_ref")
    if isinstance(origin_ref, str) and origin_ref.startswith("company:"):
        return "internal"
    meta = _delivery_meta(task_row_or_mapping)
    # 公司内部步骤：现有隔离闸门 company_delivery_kind 保持不动，这里只归来源。
    if "company_step" in meta:
        return "internal"
    if "feature_guard" in meta or "spine_run" in meta:
        return "internal"
    return "user"


def audience_of_intent(reason: Any, source: Any, task_id: Any = None) -> str:
    """outreach / health / evolution 用的来源判定。

    ``source`` ∈ INTERNAL_SOURCES 或以 ``internal:`` 开头即内部；``reason`` 仅作
    兜底线索（历史调用可能只给 reason），``task_id`` 预留给需要二次核对的调用方。
    """
    if isinstance(source, str) and (source in INTERNAL_SOURCES or source.startswith(INTERNAL_PREFIX)):
        return "internal"
    return "user"


def _hit(text: str, terms) -> bool:
    low = text.lower()
    return any(term.lower() in low for term in terms)


def _sir_delete(low: str) -> bool:
    """删除类兜底：命中删除线索，且不属于“已完成的琐碎内部清理”（除非含提案标记）。"""
    if not SIR_DELETE_RE.search(low):
        return False
    if _COMPLETED_CLEANUP_RE.search(low) and not _DELETE_PROPOSAL_RE.search(low):
        return False
    return True


def sir_category_of_text(text: Any) -> str | None:
    """内在 intent 的兜底 Sir 三类识别：spend / irreversible_delete / direction_change。

    仅看文本线索，命中返回类别名，否则 ``None``。它让“花钱/不可逆删除/方向大改”
    即便来自内在循环也照常即时投递（与 ``SIR_CATEGORIES`` 对齐）。低-2 起用正则补覆盖
    （删了/删掉、花…钱/美元/买、金额+货币单位、换方向/推翻/放弃这个项目…）。
    """
    low = str(text or "")
    if low.lower().startswith("model_key_request"):
        return "spend"
    if _hit(low, SIR_SPEND_TERMS) or SIR_SPEND_RE.search(low):
        return "spend"
    if _sir_delete(low):
        return "irreversible_delete"
    if _hit(low, SIR_DIRECTION_TERMS) or SIR_DIRECTION_RE.search(low):
        return "direction_change"
    return None


def classify_intent_audience(text: Any, *, source: Any = None) -> str:
    """内在循环 outreach_intent / question 的规则层受众判定（纯函数，无 IO）。

    返回 ``"internal"`` / ``"user"`` / ``"unknown"``：

    * source ∈ INTERNAL_SOURCES 或 ``internal:`` → internal；
    * 文本命中 ``INTERNAL_MECHANISM_TERMS``（复核/通道/沙箱/isolation/重试/回执/
      红队/工单/队列/worker/lane…）或 Sir 三类线索 → internal（Sir 三类由调用方
      另行按 immediate 投递，见 ``sir_category_of_text``）；
    * 文本命中 ``SIR_CARE_TERMS``（关怀/作息）→ user；
    * 其余 → unknown（保守：调用方按 internal 处理，宁可不打扰 Sir）。
    """
    if isinstance(source, str) and (source in INTERNAL_SOURCES or source.startswith(INTERNAL_PREFIX)):
        return "internal"
    body = str(text or "")
    # Sir 委托指示词 + 「没办成」结果词同时出现 → 这是 Sir 交代的事的结果，要让 Sir 知道。
    # 放在内部词表之前：即便文本里带「磁盘/卡在/复核」等机器词，只要讲的是 Sir 交办事项的结果，
    # 就判 user（不能让内部词把「Sir 交代的任务失败了」吞进日报）。
    if _hit(body, SIR_DELEGATION_TERMS) and _hit(body, DELEGATION_FAILURE_TERMS):
        return "user"
    # 低-3：“问 Sir 授权/允许/同意/批准…”类（且带提问线索），是直接问 Sir 的事，
    # 即便文本里夹带内部机制词也判 user（不能被内部词表吞进日报/CEO）。放在内部词表之前。
    if _hit(body, SIR_AUTHORIZATION_TERMS) and _hit(body, _AUTH_ASK_CUES):
        return "user"
    if _hit(body, INTERNAL_MECHANISM_TERMS):
        return "internal"
    if _hit(body, SIR_CARE_TERMS):
        return "user"
    return "unknown"


def visible_to_sir(task_row_or_mapping: Any) -> bool:
    """Sir 视野（面板 / 收件箱）是否应出现这条任务：只有 audience=user。"""
    return audience_of_task(task_row_or_mapping) == "user"


def self_evaluate() -> dict[str, object]:
    return {
        "module": "channel_policy",
        "domain": "channel isolation",
        "current_version": "1.0",
        "known_limitations": [
            "纯判定，无 IO：audience 由 origin_channel / delivery_json 决定，不读库不联网",
            "存量的 feature_guard/system 通道按内部处理（兼容），不改历史行",
        ],
    }
