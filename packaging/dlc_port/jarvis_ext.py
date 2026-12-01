"""JARVIS 自己的自指词表（**扩展表**，不改搬来的原表）。

上游的自指名册记的是它自己的词：执念、缺口、张力、激素、化学池、gap、
state.json……那是 digital-life-core 的机制词汇。JARVIS 的执念噪声长这样：

    「记忆召回超时的根因」
    「召回超时的实际耗时分布与触发条件」
    「记忆召回「超时」与 recall_diagnostics 字段之间的对应关系」

这些句子讲的是 JARVIS 自己这台机器怎么运转，不是"我还不知道的一件外面的事"。
上游原函数一条都认不出来（287 条合成语料里，82 条 JARVIS 机制句只中 6 条，
且中的是"唤醒/张力"这类恰好重合的词）。

两条纪律，都是从真实缺口池的误杀里换来的：

1. **只认属性，不认理由。** 缺口的 ``attribute`` 是"未知的哪方面"，``reason``
   是"为何值得补足"的解释文字——那里出现"对拍""语料"往往只是在说明查法。
   拿 reason 去匹配，会把「对我近期上线质量的评价」这种真问题判成机制自指。
2. **偏好类问句一律放行。** 「希望如何接收告警」「对静默自愈的容忍边界」
   「告警的送达渠道与打扰阈值」这些句子里全是机制词，但它们是**问 Sir 的
   真问题**，不是自指。上游的取舍写得很清楚：宁可漏掉一条自指，不可错杀
   一条真心结。所以扩展表带一张排除表：命中偏好/询问口径就放行。

实测（10-29 起 610 条生产缺口，只读快照）：上游原表命中 1 条；扩展表再命中
40 条，合计 41 条（6.7%），样本全部是"召回超时的根因/频率/时刻分布"这一类。
如果只按机制词硬匹配（连偏好问句一起算），会到 226 条（37%）——那个数字看着
接近"36% 是噪声"的说法，但里面大半是问 Sir 的偏好，拦掉就是误杀。
"""

from __future__ import annotations

import re

__all__ = [
    "JARVIS_SELF_REFERENCE_RE",
    "JARVIS_SELF_REFERENCE_PHRASES",
    "JARVIS_PREFERENCE_RE",
    "is_jarvis_self_referential",
]

JARVIS_SELF_REFERENCE_PHRASES: tuple[str, ...] = (
    # 召回与检索通道（讲它自己怎么失败）
    "召回超时",
    "召回失败",
    "召回诊断",
    "召回重试",
    "召回通道",
    "词法召回",
    "语义召回",
    "词法通道",
    "语义通道",
    "记忆召回",
    "检索超时",
    # 上下文预算
    "上下文预算",
    "上下文被削",
    "上下文削减",
    "上下文裁剪",
    "预算被吃光",
    # 重试与索引
    "重试失败",
    "重试预算",
    "recall_diagnostics",
    "索引重建",
    "分词器",
    "退避曲线",
    # 运行态自述
    "认知中断",
    "静默自愈",
    "告警链路",
    "模型车道",
    "执行车道",
    "影子模式",
    "灰度打开",
    "灰度发布",
    "对拍",
    "负控",
    "语料",
    # 记账口径
    "token 账单",
    "token账单",
    "记账口径",
    "重复计费",
)

# 偏好 / 询问口径：出现这些词，说明句子是在问 Sir 要什么，不是讲机制。
# 这张表只用于**排除**，所以宁可宽一点：多排除一条，最多漏掉一条自指。
JARVIS_PREFERENCE_PHRASES: tuple[str, ...] = (
    "希望",
    "偏好",
    "意愿",
    "容忍",
    "打扰",
    "报备",
    "告知",
    "接收",
    "送达",
    "渠道",
    "阈值",
    "频次",
    "时段",
    "颗粒度",
    "优先级",
    "时限",
    "意向",
    "边界",
    "方式",
    "要不要",
    "是否",
    "期望",
    "评价",
    "标准",
    "验收",
    "要求",
    "态度",
    "打算",
)

JARVIS_SELF_REFERENCE_RE = re.compile(
    "|".join(re.escape(phrase) for phrase in JARVIS_SELF_REFERENCE_PHRASES),
    re.IGNORECASE,
)

JARVIS_PREFERENCE_RE = re.compile(
    "|".join(re.escape(phrase) for phrase in JARVIS_PREFERENCE_PHRASES),
    re.IGNORECASE,
)


def is_jarvis_self_referential(text: str) -> bool:
    """这句话是不是在讲 JARVIS 自己的机制/退化（扩展表判定）。

    命中机制词 **且** 不是在问 Sir 的偏好/口径，才算自指。
    """
    if not text:
        return False
    if JARVIS_PREFERENCE_RE.search(text):
        return False
    return JARVIS_SELF_REFERENCE_RE.search(text) is not None
