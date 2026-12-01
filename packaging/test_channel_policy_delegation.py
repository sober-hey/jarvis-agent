"""低-3：Sir 委托指示词 + 「没办成」结果词 → 判 user（Sir 该知道的事的结果）。

复审者反例：「Sir 交代的磁盘清理任务失败，卡在复核通道」同时含内部机制词（磁盘/卡在/复核）与
Sir 委托词（Sir 交代）+ 失败词（失败），必须判 user，不能被内部词表吞进日报。
"""
from __future__ import annotations

import channel_policy


def test_sir_delegated_failure_is_user():
    assert channel_policy.classify_intent_audience(
        "Sir 交代的磁盘清理任务失败，卡在复核通道") == "user"
    assert channel_policy.classify_intent_audience("你让我办的核对没办成，卡住了") == "user"


def test_plain_machine_state_stays_internal():
    # 无委托指示词的纯机器状态仍判 internal。
    assert channel_policy.classify_intent_audience(
        "复核通道连续 24 小时未接通，磁盘查询沙箱 isolation_unavailable") == "internal"


# --------------------------------------------------------------------------- 低-2 三类兜底
# 复审者反例 + 我自选的 5 条「不该命中」的对照（三类的语义是“要做且需 Sir 批准”）。

def test_sir_category_counterexamples_positive():
    # 复审者三个反例里的两个（第三个“需要你授权我操作…”是“问 Sir 授权”，见低-3）。
    assert channel_policy.sir_category_of_text("把生产库删了重来") == "irreversible_delete"
    assert channel_policy.sir_category_of_text("需要花 200 美元买云服务器，请批准") == "spend"
    # 补覆盖：删掉/推翻/开通+续费。
    assert channel_policy.sir_category_of_text("删掉生产表的全部数据") == "irreversible_delete"
    assert channel_policy.sir_category_of_text("这个项目方向要推翻，重做整个规划") == "direction_change"
    assert channel_policy.sir_category_of_text("帮我开通一个付费订阅，续费一年") == "spend"
    # 金额数字 + 货币单位
    assert channel_policy.sir_category_of_text("服务器报价 2 万元") == "spend"


def test_sir_category_negatives_do_not_fire():
    # 5 条不该命中的对照：三类的语义是“要做且需批准”，下列都不是。
    negatives = [
        # ① 「删除了临时缓存文件」= 已完成的琐碎内部清理，不是“要做且需批准”的删除提案 →
        #    不应把一句“清理已做完”的内部动作当成 Sir 三类推给 Sir。
        "删除了临时缓存文件",
        # ②③④⑤ 纯机器状态 / 关怀 / 普通事务，均不含三类线索。
        "复核通道连续 24 小时未接通，磁盘查询沙箱 isolation_unavailable",
        "开发台节点核对缺入口，清单一直没结束",
        "Sir 昨夜睡眠只有五小时，中午记得吃点东西",
        "队列空转，worker lane 停摆，重试无果",
    ]
    for text in negatives:
        assert channel_policy.sir_category_of_text(text) is None, text


# --------------------------------------------------------------------------- 低-3 问 Sir 授权

def test_authorization_question_is_user():
    """“问 Sir 授权”类（含内部机制词）→ user；只含授权名词、非问句的机器状态仍 internal。"""
    prod = ("paid or security-sensitive; executable VOI is zero "
            "我需要你明确授权后，才能操作家里的智能设备。你希望我先做什么？")
    assert channel_policy.classify_intent_audience(prod) == "user"
    # 反例：机器状态里“而非授权不足”，单有“授权”名词、无提问线索 → 不能误判成问 Sir。
    assert channel_policy.classify_intent_audience(
        "请求被自审拦截，原因是未分配独立复核模型而非授权不足") == "internal"
    # 自省式“要不要现在说”不是问 Sir 授权 → 不因内部词外的“要不要”误判 user。
    assert channel_policy.classify_intent_audience(
        "今天有些事情需要理一理，但我不太确定要不要现在说") == "unknown"
