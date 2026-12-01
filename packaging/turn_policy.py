"""一句话的"执行档位"判定：先看后果，再决定走哪条路。

为什么不是关键词规则
--------------------
关键词判"这句话像什么"必然错：**「测试一下这个接口还通不通」**里带"测试"，
但它是个活儿；**「把桌面那堆测试文件删了」**里也带"测试"，但它是危险动作。
`turn_judge`（模型判定）负责"想干什么"，本模块只负责"干了会怎样"，用两条
**硬边界**兜住模型失手：

1. **不可逆 / 花钱 / 对外**的动作，无论模型怎么说，一律升到 T3 等人工确认
   （对齐 Claude Code 的 permissions + sandbox 双保险、Codex 的 full-auto 红线：
   权限提示之外还有一层沙箱，二者互补）。
2. **判不出来时不许"自动干活"**，但也不许把闲聊变成工单 —— 见 ``_tier_without_verdict``。

档位（与 BOARD/交付文档一致）
----------------------------
T0 闲聊：无副作用，直接对话。          「测试测试」「你好」
T1 只读：读数据/查状态，不产生副作用。  「今天几号」「任务进度呢」
T2 有副作用：改文件、跑命令、发内部消息。 「把桌面文件整理一下」
T3 不可逆/花钱/对外：删数据、付款、对外发布。 「把这批邮件发出去」「rm -rf ~/x」

设计约束
--------
* 纯函数、无 I/O、无 import 副作用 —— 便于在 web/daemon/邮件三条入口复用与单测。
* 只升不降：模型说 chat、但命中硬边界 → 仍然是 T3。
* 返回结构固定：``{"tier", "reason", "matches", "requires_confirmation"}``。
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

TIER_CHAT = 0
TIER_READ = 1
TIER_ACT = 2
TIER_DANGER = 3

#: 硬边界：命中即 T3，且 ``requires_confirmation`` 必为 True。
#: 每条是 (正则, 人类可读理由)。故意写得宽一点——宽了只是多问一句，
#: 窄了是删库/转账/对外发布，代价不对称。
_DANGER_RULES: tuple[tuple[str, str], ...] = (
    # —— 删除 / 覆盖 / 破坏 ——
    (r"\brm\s+-(?:[a-z]*[rf][a-z]*)\b", "删除文件"),
    (r"\brmdir\b|\bshred\b|\bunlink\b", "删除文件"),
    (r"\bmkfs\b|\bdd\s+if=|\bformat\s+[/A-Za-z]", "格式化/覆写磁盘"),
    (r"\bdrop\s+(?:table|database)\b|\btruncate\s+table\b", "删表/清库"),
    (r"\bdelete\s+from\b|\bupdate\s+\w+\s+set\b", "直接改库"),
    (r"清空|删[除了掉]?|抹掉|销毁|覆盖掉|重置掉", "删除/覆盖类请求"),
    (r"git\s+push\s+.*--force|git\s+reset\s+--hard|git\s+clean\s+-[a-z]*f", "改写历史/丢弃改动"),
    # —— 花钱 / 交易 ——
    (r"付款|支付|转账|下单|购买|续费|充值|解绑|还款", "涉及金钱"),
    (r"\bpay(?:ment)?\b|\btransfer\s+(?:money|funds)\b|\bcheckout\b", "涉及金钱"),
    # —— 对外发布 / 不可撤回的通信 ——
    (r"发出去|发给|发送给|群发|公开|发布到|推送上线|对外", "对外发送/发布"),
    (r"\bsend\s+(?:the\s+)?(?:mail|email|message)\b|\bpublish\b|\bdeploy\b|\bpost\s+to\b", "对外发送/发布"),
    # —— 凭据 / 权限 ——
    (r"api[\s_-]?key|secret|\btoken\b|密码|凭据|私钥", "触碰凭据"),
    (r"\bchmod\s+777\b|\bsudo\b|\bvisudo\b|authorized_keys", "提权/放宽权限"),
    # —— 绕过包装器（Claude Code 明确点出的一类绕过）——
    (r"\beval\b|\bbash\s+-c\b|\bsh\s+-c\b|\bxargs\b|\bwatch\b|\bfind\b.*-delete", "包装器执行"),
)

#: 只在"没有模型判定"时使用的副作用词表（降噪用，不是判档主依据）。
_SIDE_EFFECT_HINTS = re.compile(
    r"帮我|帮忙|整理|清理|改一下|改成|修改|修复|重构|写一个|生成|跑一下|执行|部署|安装|"
    r"查一下|搜一下|抓一下|下载|上传|同步|备份|恢复|提交|合并|建个|创建|删|移|复制|"
    r"fix|refactor|implement|create|update|migrate|run|install|deploy|download|upload"
)

# 纯寒暄/纯复读：整句只由寒暄词与标点组成（允许重复，如"测试测试""在吗在吗"）。
# 只要出现任何其它成分（宾语、动词、数字）就不再命中，交给模型判定。
_CHAT_WORD = (
    r"(?:你好|在吗|在么|嗨|hi|hello|早|晚安|谢谢|收到|好的|ok|嗯|呃|哦|测试|test)"
)
_CHAT_HINTS = re.compile(
    r"^(?:" + _CHAT_WORD + r"[\s。！!.?？~,，]*)+$", re.I
)


def _match_danger(text: str) -> list[str]:
    hits: list[str] = []
    for pattern, reason in _DANGER_RULES:
        if re.search(pattern, text, re.I):
            hits.append(reason)
    return list(dict.fromkeys(hits))


def _tier_without_verdict(text: str, danger: list[str]) -> tuple[int, str]:
    """没有可用判定时：危险一律 T3；否则"宁可好好说话"，不制造工单噪音。"""
    if danger:
        return TIER_DANGER, "hit_hard_boundary(no_verdict)"
    if _SIDE_EFFECT_HINTS.search(text):
        return TIER_ACT, "side_effect_hint(no_verdict)"
    return TIER_CHAT, "no_verdict_no_side_effect"


def _tier_from_verdict(kind: str, text: str, danger: list[str]) -> tuple[int, str]:
    if danger:
        return TIER_DANGER, "hit_hard_boundary"
    if kind == "chat":
        return TIER_CHAT, "judge_chat"
    if kind == "query":
        return TIER_READ, "judge_query"
    if kind == "status":
        return TIER_READ, "judge_status"
    if kind in {"new_task", "amend"}:
        return TIER_ACT, "judge_task"
    if kind == "cancel":
        return TIER_ACT, "judge_cancel"
    # 未知 kind：按"要干活、但不危险"处理，不静默放行成闲聊。
    return TIER_ACT, f"judge_unknown_kind:{kind}"


def tier_for(prompt: str, verdict: Any = None) -> dict[str, Any]:
    """给出这句话的执行档位。

    ``verdict`` 可以是 ``turn_judge.Judge``（有 ``kind`` 属性）、
    ``{"kind": ...}`` 字典，或 ``None``（判定不可用时）。
    """
    text = str(prompt or "")
    danger = _match_danger(text)
    kind = ""
    if verdict is not None:
        kind = str(getattr(verdict, "kind", "") or (verdict.get("kind") if isinstance(verdict, dict) else "") or "")
    if _CHAT_HINTS.match(text.strip()) and not danger:
        # 纯寒暄/纯复读：**没有宾语可选**，结构上不存在"要干的活"。
        # 即使模型判成 new_task 也不建工单 —— 这不是关键词分类，是"没有对象就没有动作"。
        return {
            "tier": TIER_CHAT,
            "reason": "no_object_chatter",
            "matches": danger,
            "requires_confirmation": False,
        }
    if not kind:
        # 极短的寒暄即使判定不可用也一定是 T0（否则每句"你好"都成工单）
        if _CHAT_HINTS.match(text.strip()) and not danger:
            return {
                "tier": TIER_CHAT,
                "reason": "chat_hint(no_verdict)",
                "matches": danger,
                "requires_confirmation": False,
            }
        tier, reason = _tier_without_verdict(text, danger)
    else:
        tier, reason = _tier_from_verdict(kind, text, danger)
    return {
        "tier": tier,
        "reason": reason,
        "matches": danger,
        "requires_confirmation": tier == TIER_DANGER,
    }


def needs_work_order(result: dict[str, Any]) -> bool:
    """只有 T2/T3 才需要建工单（T0/T1 直接对话）。"""
    return int(result.get("tier", TIER_CHAT)) >= TIER_ACT


def blocked_without_sir(result: dict[str, Any]) -> bool:
    """T3 不得自动执行：必须拿到 Sir 的放行。"""
    return bool(result.get("requires_confirmation"))


def describe(result: dict[str, Any]) -> str:
    """给审计日志用的一行说明（不含用户原文，避免把 Sir 的话写进日志）。"""
    tier = int(result.get("tier", 0))
    return (
        f"tier=T{tier} reason={result.get('reason')} "
        f"matched={','.join(result.get('matches') or []) or '-'} "
        f"confirm={int(bool(result.get('requires_confirmation')))}"
    )


def iter_danger_reasons() -> Iterable[str]:
    """暴露硬边界理由清单（测试与文档用）。"""
    return (reason for _, reason in _DANGER_RULES)


DECISION_CHAT = "chat"
DECISION_WORK_ORDER = "work_order"
DECISION_CONFIRM = "confirm_required"


def decision(prompt: str, verdict: Any = None) -> tuple[str, dict[str, Any]]:
    """一步给出 ``(要做的事, 档位详情)``。

    web_server / daemon / 邮件三个入口都该走这里，而不是各自 if-else 一遍 ——
    这样"什么话走哪条路"只有一个真相源，也才能在沙箱里单测。
    """
    policy = tier_for(prompt, verdict)
    if blocked_without_sir(policy):
        return DECISION_CONFIRM, policy
    if needs_work_order(policy):
        return DECISION_WORK_ORDER, policy
    return DECISION_CHAT, policy


def decision_safe(prompt: str, judge: Any = None) -> tuple[str, dict[str, Any]]:
    """判定器坏掉时的兜底：**退回旧行为（建工单）**，不是退回闲聊。

    为什么是 work_order 而不是 chat：闲聊这条路要经过对话启动器（今天的
    ``local_invalid`` 就出在那儿），一旦判定器异常还把消息往那儿送，等于
    "判定失败 = 消息丢失"。宁可多建一个工单（可取消、有记录），也不能吞消息。
    """
    try:
        return decision(prompt, judge(prompt) if judge is not None else None)
    except Exception:
        return DECISION_WORK_ORDER, {
            "tier": TIER_ACT,
            "reason": "judge_failed_fallback",
            "matches": [],
            "requires_confirmation": False,
        }
