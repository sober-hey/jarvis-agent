"""Owner-authorized CEO identity — pinned, not swappable.

2026-11-22 Sir：CEO 用 claude-fable-5-2，**且不可更换**。所以这里和
``redteam_pin`` 一样，把身份写成代码常量：policy 里写别的、CEO 自己想换、
模型情报部门提议换，都会被 ``company_policy`` 在归一化与写盘处钉回这个值。

没有 env / policy 回退：改这个文件才算改 CEO 身份（那是 Sir 的授权范围）。

线路现状（如实记录，别当承诺）：77api 的 Claude 分组当下列得出
``claude-fable-5-2`` 这个模型，但**没有任何账号能实际承载**
（``404 Model ... is not supported by any configured account``），anthropic 协议回
``503 api_error``。所以 CEO 现在必然走 ``FALLBACK_MODEL``，并且每次主模型失败都会
按 Sir 2026-11-22 的要求推一条告警到他的手机告警台。
"""

MODEL = "claude-fable-5-2"
PROVIDER = "77api-claude"
EFFORT = "high"
BASE_URL = "https://77api.top"
KEY_FILE_NAME = "77api-claude.key"
API_MODE = "anthropic_messages"

#: 主模型不可用时的代班模型（GPT 分组实测可用，3.8s 回合法 JSON）。
#: 它只顶这一次调用，不改 CEO 身份——身份永远是 ``MODEL``。
FALLBACK_MODEL = "gpt-6.2-astra"
FALLBACK_PROVIDER = "77api-gpt"
FALLBACK_BASE_URL = "https://77api.top/v1"
FALLBACK_KEY_FILE_NAME = "77api-gpt.key"
FALLBACK_API_MODE = "chat_completions"


def policy_identity():
    """钉死后的岗位身份（给策略默认值/归一化用）。"""

    return {
        "model_id": MODEL,
        "reasoning_effort": EFFORT,
        "fallback_model_id": FALLBACK_MODEL,
    }


def is_pinned(model: object) -> bool:
    return str(model or "").strip() == MODEL


def self_evaluate():
    """静态声明，不是「跑过一次真调用」的证据。"""

    return {
        "module": "ceo_pin",
        "scope": "owner-pinned identity",
        "swappable": False,
        "runtime_verified": False,
    }
