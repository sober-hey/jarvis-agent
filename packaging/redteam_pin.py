"""Owner-authorized red-team identity. No policy/env fallback or secret material."""
MODEL = 'deepseek-flash'
PROVIDER = 'deepseek-official'
EFFORT = 'high'
BASE_URL = 'https://api.deepseek.com/v1'
KEY_FILE_NAME = 'deepseek-official.key'


FALLBACK_MODEL = 'deepseek-v4-pro'
FALLBACK_PROVIDER = 'deepseek-official'
FALLBACK_EFFORT = 'high'
FALLBACK_BASE_URL = 'https://api.deepseek.com/v1'
# 2026-11-18：大产出（28 模型 JSON）评审 180s 全墙钟不够，主候选 120s 就被砍。
# 抬到 420s 总预算 / 240s 单候选 / 90s 兜底预留。
FALLBACK_RESERVE_S = 90.0
TOTAL_TIMEOUT_S = 420.0
CANDIDATE_TIMEOUT_S = 240.0


def policy_identity():
    return {'model_id': MODEL, 'provider': PROVIDER, 'effort': EFFORT,
            'fallback': [{'model': FALLBACK_MODEL, 'provider': FALLBACK_PROVIDER}],
            'moa': False, 'moa_members': [],
            'timeout_s': CANDIDATE_TIMEOUT_S, 'total_timeout_s': TOTAL_TIMEOUT_S}

def self_evaluate():
    """Static declared contracts, not evidence of a live model request."""
    return {"module": "redteam_pin", "scope": "offline helper", "runtime_verified": False}
