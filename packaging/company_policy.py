"""公司策略（CEO 写、各模块读）：岗位用哪个模型、MoA、红队、思考节奏、并发与底线。

CEO 是唯一决策者：秘书分流、岗位模型与思考强度、是否走 MoA、红队模型、
思考什么时候醒/想什么、开多少子代理，都落在这一份策略文件里。文件位置

    <data_root>/company/policy.json
    <data_root>/company/policy-audit.jsonl   （只追加审计）

字段（缺省值见 :func:`default_policy`）：

``roles``
    secretary / ceo / worker / redteam / thinker / research / moa_aggregator
    各自的 ``model_id``、``reasoning_effort``（low|medium|high|max），可选
    ``fallback_model_id``。CEO 默认 claude-opus-5-5 + medium；key 未到时
    用 :func:`role_plan` 按 roster 里 key 实际存在的模型回退到 deepseek-v4-pro。
``moa``
    预设：参考模型列表 + 汇总模型 + 思考强度。
``providers`` / ``models``
    计划白名单：``providers.allow`` 是 CEO 计划里允许出现的 provider 名
    （``jarvis-deepseek``/``jarvis-77api``/``jarvis-dashscope``/``openai-codex``/
    ``workbuddy`` 等，必须与 engine-home/config.yaml 的 provider 键一致），
    ``models.allow`` 是额外允许的模型名（角色模型与红队模型由
    ``company_ledger.allowed_models`` 自动并入）。两段都只接受 ``{allow: [str]}``，
    ``update`` 落盘会保留它们——否则 CEO 计划里的 WorkBuddy 步骤会被
    ``ceo.validate_plan`` 直接拒（集成预演 CEO_INTEGRATION §5.1）。
``redteam``
    红队模型、强度、最大对抗轮数（默认 5）。
``think``
    思考唤醒间隔（min/max 秒）、议题列表、下次唤醒时间与理由。
``workers``
    子代理并发上限；缺省按服务器内存算（每 2GB 一个，1..8），CEO 可改。
``intel``
    模型情报部（``model_intel``）的策略：情报周期 cadence 上下限（小时）、
    证据新鲜度窗口（天）、最少独立来源数、灰度转正阈值，以及每个功能
    （七个岗位 + vision/image_gen/video_gen/tts/asr/embedding）的评分权重
    ``weights``。``bindings`` 只允许非岗位功能（媒体/向量）登记当前模型条目，
    岗位模型仍以花名册 ``active_roles`` 为准。``update`` 深合并并保留本段。
``guardrails``
    三条底线：非聊天任务必须过红队、红队模型不得与执行者同模型、内核风险
    操作必须先备份。默认全 true。此外接受整数运行参数 ``max_rounds``
    （1..5，缺省 2）：它在同一段里强校验后生效，不再当未知字段丢掉。调高是更严、
    直接生效；**调低（少审一轮）算放松**，和关底线同一套门（红队 ri5 medium）。
``guardrail_attestations``
    放松底线的红队回执存档（``[{relaxed: [...], receipt: {...}}]``），只由
    ``update`` 在回执校验通过时写入，不接受 patch 注入。``load`` 每次读都拿它
    复验放松是否真被红队批准过（见下面「读侧门禁」）。

硬规则：

* 修改 ``guardrails`` 必须带红队通过回执：回执自身要 ``verdict="pass"``、
  ``accepted is True``、``requires_human`` 为假，并且经过**生产校验器**验签
  （``redteam_gate.verify_receipt(receipt, consume=True)``：HMAC 签名 + nonce/ts +
  一次性消费账本）。本模块不自己判回执真假——导入失败、校验器抛异常一律不批准
  （fail closed）。给不出结论时判 ``unavailable``（缺密钥/不可读/导入失败/抛异常/
  已用账本读不了）：读路径据此回退受保护值且该回退只对本次读取有效，校验器恢复前
  ``update`` 拒绝把它固化进文件。测试替身只改模块私有的 ``_verifier_state``；同进程代码直接赋值
  替换它属于已能执行任意 Python 的注入面，按《红队已接受残余风险》#1（2026-10-30
  裁决）接受，防线在进程边界与 0600/0700 文件权限。
* 「放松底线」（任一 baseline guardrail 从 true 改 false，或 ``max_rounds`` 调低）
  另有三道门：
  ``requires_human`` 为真无条件拒绝（单模型红队不能批准放松）；回执必须显式
  ``loosened=true``，即红队评审的对象就是「放松」这件事本身，而不是一张被挪用的
  通过回执；同一次更新里不允许既放松又使用依赖该放松的配置（例如放松
  ``redteam_differs_from_executor`` 的同时让执行岗位改用红队模型）——必须先单独
  放松、生效后另起一次更新。``non_chat_requires_redteam`` 与
  ``kernel_risk_requires_backup`` 的放松走同一套门。
* ``redteam_differs_from_executor`` 开着时**被执行**：写入时若红队模型与任一执行
  岗位同模型则拒绝（红队与执行两侧都同时取策略声明与花名册 ``active_roles`` 两个
  来源、按解析后的真实模型名比较；花名册存在但读不出来 → 拒绝，只有「花名册尚未
  建立」才等价于默认值）；读文件发现冲突时 WARNING 并把红队换成与执行者不同家族的默认
  值；运行期 :func:`role_plan` 解析红队岗位时同样做独立性检查（底线关着时照算，
  只在计划里标 ``redteam_independent=False`` / ``guardrail_relaxed=True``）。
* **读侧门禁**：写入门禁只作用于 ``update``，而 JARVIS 自己持有 root——直接写
  ``policy.json`` 就能绕过回执。所以 ``load`` 也判一次：放松集合非空时必须被
  ``guardrail_attestations`` 里的回执逐条验签通过，否则逐条回退为受保护值（布尔回
  true、``max_rounds`` 回默认）并逐条 WARNING。判定不读存档里的 ``relaxed`` 标签
  ——它在回执信封之外，谁都能改——而是要求存档带着评审时那份策略的 ``binding``，
  其摘要等于回执签过名的 ``new_sha256``，再从这份被签名覆盖的快照推出放松集合
  （红队 ri6 high：旧回执不能改指另一条底线），并要求每个放松键的**当前取值**等于
  快照里的取值（布尔两边都是 false，``max_rounds`` 完全相等；红队 ri7 medium：
  只比集合时，一张批准「下调 1」的回执能给更低的取值作证）。验签只认校验器显式返回的
  ``signature_valid``，``replayed`` 单独不构成证据（ri6 medium）；校验器给不出结论
  时（缺密钥/导入失败/抛异常）这一读照样回退，但 ``update`` 拒绝把这次回退固化，
  避免一次无关写入永久丢掉红队批过的存档（ri6 medium）。放松被批准时每次读也
  WARNING（持续告警）。回执存档里的签名是 ``redteam_gate`` 的 HMAC（不是密钥），
  密钥始终不进本模块。
* 所有更新写 ``policy-audit.jsonl``：先在锁内追加 ``phase="pending"``（含前后
  sha256），再原子替换策略文件，最后追加 ``phase="committed"``。审计写不进去就
  不改文件并抛错；进程在两步之间死掉时，下一次更新（或
  :func:`recover_pending_updates`）按文件摘要补记 committed/aborted。
* 替换已经发生、只是随后的收尾（关闭 fd、删临时名、目录 ``fsync``）失败，**不算
  失败**：文件已 rename 生效，审计记 committed 并附 ``fsync_warning``（只影响掉电
  后的持久性，不影响其它进程可见性）。只有 ``os.replace`` 之前的失败才记
  ``phase="aborted"`` + ``replaced=false``；恢复逻辑会把「记了 aborted 但文件摘要
  等于 after」的旧账补记成 committed。
* **底线可以由 CEO 改，但改动本身要先过红队**（Sir 2026-10-29 定）。因此
  ``redteam_differs_from_executor`` 关掉之后「红队与执行岗位同模型」是*有意保留*
  的显式状态，不是漏判：红队第 4 轮把它当 high 报上来，裁决是保留设计（否则就是
  用代码推翻 Sir 定的规则）。放松必须走上面那三道门（签名回执 + 显式
  ``loosened=true`` + 不和依赖它的配置同批），并且放松之后是可见的：``load()``
  每次读都 WARNING、``role_plan`` 标 ``redteam_independent=False`` /
  ``guardrail_relaxed=True``、审计留 ``relaxed_guardrails`` 与回执字段。要收回这个
  口子＝先改 Sir 的规则，不在模块里偷偷加一道不可关闭的硬门。红队 r5 把这条再报
  high，按《红队已接受残余风险》#2（2026-10-30 裁决）维持设计。
* 密钥不落盘是启发式扫描（常见厂商前缀、敏感键值、URL userinfo）+ 自由文本字段
  限长限单行；它拦得住已知格式，拦不住自定义/短凭据，不是完整保证。结构化密钥
  字段由严格 schema 直接拒绝；真正边界是文件权限与不把 key 传给本模块。
* 写盘是临时文件 + ``os.replace`` 原子替换，文件 0600、目录 0700，读改写
  期间持有 ``company/.policy.lock``；已有审计/锁文件在打开后重验所有者与权限。
* 读的时候缺文件/坏字段一律回退默认并 WARNING，读路径永不崩；写路径相反：
  坏字段、未知顶层字段直接拒绝，不让 CEO 的笔误静默变成默认值。

本模块是纯库，没有常驻循环；什么时候唤醒思考、并发多少由后续执行器读它。
"""

from __future__ import annotations

import contextlib
import copy
import datetime as dt
import fcntl
import hashlib
import json
import logging
import math
import os
import re
import stat
import sys
import uuid
from collections.abc import Callable, Generator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "SCHEMA_VERSION",
    "ROLES",
    "EXECUTOR_ROLES",
    "EFFORTS",
    "INTEL_FUNCTIONS",
    "INTEL_DIMENSIONS",
    "INTEL_BINDING_FUNCTIONS",
    "DEFAULT_INTEL_WEIGHTS",
    "BASELINE_GUARDRAILS",
    "MAX_ROUNDS_MIN",
    "MAX_ROUNDS_MAX",
    "MAX_ROUNDS_DEFAULT",
    "SECRET_PATTERNS",
    "PolicyError",
    "GuardrailRefused",
    "Policy",
    "default_data_root",
    "policy_path",
    "audit_path",
    "server_memory_bytes",
    "default_max_parallel",
    "default_policy",
    "load",
    "update",
    "role_plan",
    "load_and_resolve",
    "recover_pending_updates",
    "redteam_conflicts",
    "redteam_model_ids",
    "executor_model_map",
    "swap_redteam_conflicts",
    "effective_role_models",
    "independence_conflicts",
    "roster_active_models",
    "change_digests",
    "self_evaluate",
]

_LOG = logging.getLogger(__name__)

SCHEMA_VERSION = 1
COMPANY_DIRNAME = "company"
POLICY_NAME = "policy.json"
AUDIT_NAME = "policy-audit.jsonl"
LOCK_NAME = ".policy.lock"
MAX_FILE_BYTES = 2 * 1024 * 1024
AUDIT_TAIL_BYTES = 4 * 1024 * 1024

ROLES = ("secretary", "ceo", "worker", "redteam", "thinker", "research", "moa_aggregator")
#: redteam 之外都算执行岗位：红队模型必须与它们都不同（同模型就不是对抗评审）。
EXECUTOR_ROLES = tuple(role for role in ROLES if role != "redteam")
#: 模型情报（model_intel）覆盖的功能：七个岗位 + 六类媒体/向量能力。
#: 这份清单是策略 schema 的权威列表；``model_intel.FUNCTIONS`` 必须一一对应。
INTEL_FUNCTIONS = ROLES + ("vision", "image_gen", "video_gen", "tts", "asr", "embedding")
#: 评分维度。权重是相对值，评分时归一化；每维 0..1。
INTEL_DIMENSIONS = ("capability", "rank", "specialty", "price", "speed", "usage", "availability")
#: 只有非岗位功能可以在 ``intel.bindings`` 里登记当前模型；岗位一律走花名册
#: ``active_roles``，避免两处事实源打架。
INTEL_BINDING_FUNCTIONS = tuple(fn for fn in INTEL_FUNCTIONS if fn not in ROLES)

#: 每个功能的默认评分权重（CEO 可在 intel.weights 里改）。每行和为 1；
#: usage（花名册实际调用统计）是每一行里权重最高的维度：有实测数据时优先于
#: 任何单一外部榜单维度（capability/rank/price/speed）。
DEFAULT_INTEL_WEIGHTS: dict[str, dict[str, float]] = {
    "secretary": {
        "capability": 0.08, "rank": 0.03, "specialty": 0.05, "price": 0.24,
        "speed": 0.18, "usage": 0.32, "availability": 0.10,
    },
    "ceo": {
        "capability": 0.30, "rank": 0.08, "specialty": 0.06, "price": 0.03,
        "speed": 0.02, "usage": 0.36, "availability": 0.15,
    },
    "worker": {
        "capability": 0.14, "rank": 0.05, "specialty": 0.07, "price": 0.22,
        "speed": 0.06, "usage": 0.36, "availability": 0.10,
    },
    "redteam": {
        "capability": 0.28, "rank": 0.08, "specialty": 0.08, "price": 0.03,
        "speed": 0.02, "usage": 0.36, "availability": 0.15,
    },
    "thinker": {
        "capability": 0.30, "rank": 0.08, "specialty": 0.05, "price": 0.04,
        "speed": 0.02, "usage": 0.36, "availability": 0.15,
    },
    "research": {
        "capability": 0.20, "rank": 0.06, "specialty": 0.10, "price": 0.06,
        "speed": 0.03, "usage": 0.40, "availability": 0.15,
    },
    "moa_aggregator": {
        "capability": 0.26, "rank": 0.07, "specialty": 0.05, "price": 0.05,
        "speed": 0.03, "usage": 0.38, "availability": 0.16,
    },
    "vision": {
        "capability": 0.26, "rank": 0.08, "specialty": 0.10, "price": 0.10,
        "speed": 0.03, "usage": 0.30, "availability": 0.13,
    },
    "image_gen": {
        "capability": 0.22, "rank": 0.08, "specialty": 0.10, "price": 0.18,
        "speed": 0.03, "usage": 0.28, "availability": 0.11,
    },
    "video_gen": {
        "capability": 0.22, "rank": 0.08, "specialty": 0.10, "price": 0.16,
        "speed": 0.04, "usage": 0.28, "availability": 0.12,
    },
    "tts": {
        "capability": 0.18, "rank": 0.06, "specialty": 0.10, "price": 0.22,
        "speed": 0.08, "usage": 0.26, "availability": 0.10,
    },
    "asr": {
        "capability": 0.18, "rank": 0.06, "specialty": 0.10, "price": 0.22,
        "speed": 0.08, "usage": 0.26, "availability": 0.10,
    },
    "embedding": {
        "capability": 0.18, "rank": 0.06, "specialty": 0.10, "price": 0.22,
        "speed": 0.06, "usage": 0.28, "availability": 0.10,
    },
}
INTEL_DEFAULT_CADENCE_HOURS = 168
INTEL_FRESHNESS_DAYS = 60
INTEL_MIN_SOURCES = 2
#: 冲突修复时的候选：与 deepseek/qwen 执行者不同家族，按顺序取第一个不冲突的。
import ceo_pin
import redteam_pin
EFFORTS = ("low", "medium", "high", "max")
BASELINE_GUARDRAILS = (
    "non_chat_requires_redteam",
    "redteam_differs_from_executor",
    "kernel_risk_requires_backup",
)
MIN_INTERVAL_S = 60
MAX_INTERVAL_S = 86_400
MAX_ROUNDS_LIMIT = 20
MAX_WORKERS_LIMIT = 64
DEFAULT_MEMORY_WORKERS_CAP = 8

#: ``guardrails.max_rounds`` 的取值域、默认值与「放松方向」阈值——**唯一来源**。
#: 这里既是 schema 的校验区间（``_GUARDRAIL_INT_KEYS``），也是 ``company_ledger``
#: 钳制范围的来源（``company_ledger.max_rounds_bounds`` 现读本模块），还是
#: 「低于默认 = 放松方向、必须带回执」的判定线。分叉就会出现「文件里 4 能过 schema、
#: 执行侧却钳到 3」这种静默改口径（红队 ri5 medium）。
MAX_ROUNDS_MIN = 1
MAX_ROUNDS_MAX = 5
MAX_ROUNDS_DEFAULT = 2

#: 一份策略里最多存几张「放松回执」。任一时刻只有一张对应当前放松状态：放松集合一变，
#: 旧回执就不再生效（``update`` 顺手清掉），所以这里是防御性的上限，不是队列长度。
MAX_GUARDRAIL_ATTESTATIONS = 4

#: 花名册文件名（``model_roster`` 拥有写方）。换模型/改策略的独立性门禁要读它，
#: 但**不 import model_roster**：那会形成 company_policy <-> model_roster 的循环
#: 依赖（integration_registry 还要求显式宣告 reads_from）。这里只读很小的一块：
#: ``models[*].model`` 与 ``active_roles``，读到就按下面 :func:`roster_active_models`
#: 的规则解析，读不到一律 fail closed。
ROSTER_NAME = "roster.json"

#: 计划里允许出现的 provider（``ceo.validate_plan`` 读 ``providers.allow``）。
#: 名字必须与 engine-home/config.yaml 的 provider 键、以及 WorkBuddy 伪 provider 一致：
#: ``jarvis-deepseek`` = DeepSeek 官方、``jarvis-77api`` = 77api、``jarvis-dashscope``
#: = 阿里云百炼（DashScope）、``openai-codex`` = 上游 Codex 登录态、``workbuddy`` =
#: WorkBuddy 池（``task_workers.is_workbuddy_step``）。改动这里等于改 CEO 可选的执行面。
DEFAULT_ALLOWED_PROVIDERS = (
    "jarvis-deepseek",
    "jarvis-77api",
    "jarvis-77api-claude",
    "jarvis-77api-claude-095",
    "jarvis-dashscope",
    "openai-codex",
    "workbuddy",
)

#: 计划里额外允许的模型名（``models.allow``）。角色模型与红队模型由
#: ``company_ledger.allowed_models`` 自动并入，这里只补「不属于任何岗位、但 CEO
#: 可以在计划里点名」的型号：默认花名册（model_roster.default_roster）登记的
#: 文本/视觉/媒体模型 + WorkBuddy 池常用型号（``wb:`` 前缀是 task_workers 的约定）。
DEFAULT_ALLOWED_MODELS = (
    "deepseek-flash",
    "deepseek-v4.1-flash",
    "deepseek-v4-pro",
    "deepseek-v4-pro-official",
    "qwen-flash",
    "qwen3.8-max",
    "qwen3.8-flash",
    "qwen3-vl-plus",
    "glm-5.3",
    "claude-opus-5-5",
    "claude-sonnet-5-5",
    "claude-haiku-5-5",
    "gpt-6.1-sol",
    "gemini-3.8-flash",
    "qwen-image-3.0",
    "wan2.7-t2v",
    "text-embedding-v4",
    "wb:deepseek-v4.1-flash",
    "wb:space-bunny",
    # Codex 线路（provider=openai-codex）的型号；缺省从 JARVIS_CODEX_MODEL 取。
    "gpt-6-astra",
    "codex:gpt-6-astra",
)
MAX_ALLOW_ENTRIES = 64
MAX_ALLOW_ITEM_CHARS = 96

#: 常见凭据形态：厂商前缀 + JWT + 私钥块 + URL userinfo + 「api_key: "..."」这类键值。
#: 这是**启发式**而不是完整保证：拦得住已知格式，拦不住自定义/短凭据。落盘前统一
#: 扫描（policy、patch、审计行都过这一关），宁可报错也不写进文件；真正的边界是
#: 0600/0700 文件权限，以及严格 schema 只接受固定字段（结构化密钥字段进不来）。
#: 红队第 5 轮 medium：这里只扩已知形态并把自由文本限长限单行；「绝不落盘」不再
#: 作为承诺，残余风险写进 ``self_evaluate().known_limitations``。
SECRET_PATTERNS = (
    re.compile(r"(?i)\bsk-[a-z0-9][a-z0-9._-]{7,}"),
    re.compile(r"(?i)\bbearer\s+[a-z0-9._~+/-]{12,}=*"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    re.compile(r"\b(?:sk|rk)_(?:live|test)_[0-9A-Za-z]{10,}\b"),
    re.compile(r"\bwhsec_[A-Za-z0-9+/=]{16,}\b"),
    re.compile(r"\bhf_[A-Za-z0-9]{30,}\b"),
    re.compile(r"\bnpm_[A-Za-z0-9]{30,}\b"),
    re.compile(r"\bpypi-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bSG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bya29\.[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"(?i)https://(?:canary\.)?discord(?:app)?\.com/api/webhooks/\d+/[A-Za-z0-9_-]{20,}"),
    re.compile(r"(?i)https://hooks\.slack\.com/services/[A-Za-z0-9/]{20,}"),
    re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{30,}\b"),
    re.compile(r"(?i)\bAccountKey\s*=\s*[A-Za-z0-9+/=]{20,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    # URL 内嵌凭据：``https://user:secret@host/v1`` 没有任何厂商前缀。
    re.compile(r"(?i)\b[a-z][a-z0-9+.\-]{1,15}://[^\s/@:]+:[^\s/@]+@"),
    re.compile(
        r"(?i)\b(?:api[_-]?key|apikey|access[_-]?key|secret[_-]?key|client[_-]?secret|"
        r"access[_-]?token|refresh[_-]?token|auth[_-]?token|password|passwd|pwd|private[_-]?key)"
        r"[\"']?\s*[:=]\s*\\?[\"']?[A-Za-z0-9._\-+/=]{12,}"
    ),
)
#: 兼容模块内的旧私有名；model_roster 也复用同一份定义。
_SECRET_PATTERNS = SECRET_PATTERNS


class PolicyError(RuntimeError):
    """策略读写/校验失败。"""


class GuardrailRefused(PolicyError):
    """修改 guardrails 时没有有效的红队通过回执。"""


# --------------------------------------------------------------------------- #
# 路径与私有文件
# --------------------------------------------------------------------------- #
def default_data_root() -> Path:
    env = (os.environ.get("JARVIS_DATA_ROOT") or os.environ.get("JARVIS_LOOP_DATA") or "").strip()
    if env:
        return Path(env).expanduser()
    home = (os.environ.get("JARVIS_HOME") or "").strip()
    if home:
        return Path(home).expanduser() / "loop-data"
    return Path.home() / ".jarvis" / "loop-data"


def policy_path(root: Path | str) -> Path:
    return Path(root).expanduser() / COMPANY_DIRNAME / POLICY_NAME


def audit_path(root: Path | str) -> Path:
    return Path(root).expanduser() / COMPANY_DIRNAME / AUDIT_NAME


def _company_dir(root: Path | str) -> Path:
    base = Path(root).expanduser()
    if not base.is_absolute():
        raise PolicyError("data root must be an absolute path")
    folder = base / COMPANY_DIRNAME
    try:
        os.makedirs(folder, mode=0o700, exist_ok=True)
    except OSError as exc:
        raise PolicyError("company directory is not creatable") from exc
    info = os.lstat(folder)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        raise PolicyError("company directory must be owned by the current user")
    if stat.S_IMODE(info.st_mode) & 0o077:
        os.chmod(folder, 0o700)
    return folder


def _read_json(path: Path) -> Any:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise PolicyError(f"{path.name} is not readable") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise PolicyError(f"{path.name} must be a regular file owned by this user")
        if stat.S_IMODE(info.st_mode) & 0o077:
            raise PolicyError(f"{path.name} must not be group/other accessible")
        if info.st_size > MAX_FILE_BYTES:
            raise PolicyError(f"{path.name} exceeds the size limit")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(MAX_FILE_BYTES + 1)
    finally:
        os.close(fd)
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise PolicyError(f"{path.name} is not valid JSON") from exc


def _assert_no_secrets(text: str, *, where: str) -> None:
    for pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            raise PolicyError(f"refusing to persist key material in {where}")


#: 自由文本字段的落盘格式闸：单行、无控制字符、限长。密钥扫描是启发式，长度上限
#: 不能保证不含密钥，但能挡住「把整份凭据文件/多行配置粘进 notes/agenda/reason」。
MAX_ACTOR_CHARS = 80
MAX_REASON_CHARS = 500
MAX_NOTES_CHARS = 500
MAX_PROVIDER_CHARS = 64
MAX_AGENDA_ITEM_CHARS = 200
MAX_AGENDA_ITEMS = 50
MAX_MODEL_ID_CHARS = 96
MAX_MOA_NAME_CHARS = 64
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _bounded_text(value: Any, field_name: str, limit: int) -> str | None:
    """单行自由文本：去空白后不超过 ``limit``，且不含控制字符；不合法返回 None。"""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) > limit or "\n" in text or "\r" in text or _CONTROL_CHARS.search(text):
        return None
    return text


def _secure_fd(fd: int, name: str, *, fix_mode: bool = True) -> None:
    """打开后重验：普通文件、当前用户所有、0600（宽了就地收紧）。

    只信任 fd 上的 fstat，不信路径——审计/锁文件可能被换成软链或别人的文件。
    """
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise PolicyError(f"{name} must be a regular file")
    if info.st_uid != os.geteuid():
        raise PolicyError(f"{name} must be owned by the current user")
    if stat.S_IMODE(info.st_mode) & 0o077:
        if not fix_mode:
            raise PolicyError(f"{name} must not be group/other accessible")
        try:
            os.fchmod(fd, 0o600)
        except OSError as exc:
            raise PolicyError(f"{name} has unsafe permissions") from exc


def _write_all(fd: int, payload: bytes, *, name: str) -> None:
    """把整行写进 fd：``os.write`` 允许短写，不循环就会留下半行 JSON。

    返回 0（写不动）视为失败——不能把「只写了一部分」当成审计已落盘。
    """
    view = memoryview(payload)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError(f"{name} write made no progress")
        view = view[written:]


@dataclass(frozen=True)
class WriteOutcome:
    """一次原子替换的结果：``replaced`` 表示 ``os.replace`` 是否已经生效。

    ``_write_bytes`` 只在替换生效后返回本对象；替换前的失败一律抛异常。收尾阶段的
    问题（关闭 fd / 删临时名 / 目录 fsync）都收在 ``warnings`` 里，由提交路径写进
    committed 审计的 ``fsync_warning``，不再变成 aborted。
    """

    replaced: bool
    warnings: tuple[str, ...] = ()

    @property
    def warning(self) -> str:
        return "; ".join(self.warnings)


def _write_bytes(path: Path, body: bytes) -> WriteOutcome:
    """临时文件 + ``os.replace`` 原子替换；返回值带「替换已生效」与收尾告警。

    **不变量**（事务审计完全依赖它）：有返回值 ⇒ ``os.replace`` 已经生效；抛异常
    ⇒ 替换没有发生，文件一字节未动。所以 ``os.replace`` 之后的收尾（关闭 fd、删
    临时名、目录 ``fsync``）任何失败都只记进 ``warnings``，绝不抛出——否则文件已经
    是新的、审计却写 aborted/replaced=false，两者永久不一致（红队第 4 轮 medium：
    旧代码把 ``os.close``/清理异常也算成「没写成」）。
    """
    _assert_no_secrets(body.decode("utf-8", "replace"), where=path.name)
    temporary = path.with_name("." + path.name + "." + uuid.uuid4().hex)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb", closefd=False) as stream:
            stream.write(body)
            stream.flush()
            os.fsync(fd)
        os.replace(temporary, path)
    except BaseException:
        # 只有替换之前的失败会走到这里：文件一字节未动，调用方据此记
        # aborted + replaced=false（恢复逻辑见 replaced 字段）。
        with contextlib.suppress(Exception):
            os.close(fd)
        with contextlib.suppress(Exception):
            os.unlink(temporary)
        raise
    # ---- 以下全部发生在 os.replace 之后：文件已经是新内容，只能告警不能抛 ----
    warnings: list[str] = []
    try:
        os.close(fd)
    except Exception as exc:  # noqa: BLE001 - 替换已生效，任何收尾异常都只告警
        warnings.append(f"close failed after replace: {type(exc).__name__}: {exc}")
    try:
        os.unlink(temporary)  # rename 之后这个名字通常已不存在
    except FileNotFoundError:
        pass
    except Exception as exc:  # noqa: BLE001
        warnings.append(
            f"temporary file cleanup failed after replace: {type(exc).__name__}: {exc}"
        )
    try:
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError as exc:
        warnings.append(f"directory fsync failed after replace: {type(exc).__name__}: {exc}")
    for item in warnings:
        _LOG.warning("%s: %s", path.name, item)
    return WriteOutcome(replaced=True, warnings=tuple(warnings))


def _ends_at_record_boundary(fd: int, name: str) -> bool:
    """文件尾是不是完整的记录边界（空文件或最后一个字节是换行）。

    红队第 6 轮 medium：``_write_all`` 只保证「尽力写完」，进程被杀或磁盘满时会留下
    半行 JSON。下一次追加必须从有效记录边界开始，否则残行会和新记录拼成一行，
    两条记录一起变成不可解析的垃圾。
    """
    try:
        size = os.fstat(fd).st_size
        if size == 0:
            return True
        return os.pread(fd, 1, size - 1) == b"\n"
    except OSError as exc:
        raise PolicyError(f"{name} tail is not readable: {exc}") from exc


def _append_jsonl(path: Path, record: Mapping[str, Any]) -> None:
    line = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
    _assert_no_secrets(line, where=path.name)
    try:
        fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        raise PolicyError(f"{path.name} is not appendable") from exc
    try:
        _secure_fd(fd, path.name)
        if not _ends_at_record_boundary(fd, path.name):
            # 残行先隔离：补一个换行，让它独占一行（仍是坏行，但不会污染新记录）。
            _write_all(fd, b"\n", name=path.name)
            _LOG.warning(
                "%s: previous append left a partial line; isolating it before the next record",
                path.name,
            )
        _write_all(fd, line.encode("utf-8"), name=path.name)
        os.fsync(fd)
    except OSError as exc:
        raise PolicyError(f"{path.name} append failed: {exc}") from exc
    finally:
        os.close(fd)


def _read_audit(path: Path) -> list[dict[str, Any]]:
    """读审计尾部（最多 AUDIT_TAIL_BYTES）；坏行跳过，只做恢复判断用。"""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise PolicyError(f"{path.name} is not readable") from exc
    try:
        _secure_fd(fd, path.name)
        info = os.fstat(fd)
        size = min(info.st_size, AUDIT_TAIL_BYTES)
        os.lseek(fd, info.st_size - size, os.SEEK_SET)
        raw = os.read(fd, size)
    finally:
        os.close(fd)
    lines = raw.decode("utf-8", "replace").splitlines()
    if size < info.st_size and lines:
        lines = lines[1:]  # 掐头：可能截断半行
    records: list[dict[str, Any]] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            records.append(item)
    return records


@contextlib.contextmanager
def _locked(root: Path | str) -> Generator[None, None, None]:
    folder = _company_dir(root)
    try:
        fd = os.open(folder / LOCK_NAME, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        raise PolicyError("policy lock is not openable") from exc
    try:
        _secure_fd(fd, LOCK_NAME)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _iso(moment: Any | None = None) -> str:
    value = moment if isinstance(moment, dt.datetime) else None
    if value is None:
        value = dt.datetime.now(dt.UTC)
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.UTC)
    return value.astimezone(dt.UTC).isoformat(timespec="seconds")


def _digest(data: Mapping[str, Any]) -> str:
    body = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()


# --------------------------------------------------------------------------- #
# 缺省值：按服务器内存算并发
# --------------------------------------------------------------------------- #
def server_memory_bytes() -> int | None:
    """Read total physical memory through the host adapter; unknown remains None."""
    import host_platform
    return host_platform.memory_total_bytes()


def default_max_parallel(memory_bytes: int | None = None) -> int:
    """每 2GB 允许 1 路，至少 1、最多 8；读不到内存时保守取 2。"""
    if not isinstance(memory_bytes, int) or memory_bytes <= 0:
        return 2
    workers = int(memory_bytes // (2 * 1024**3))
    return max(1, min(DEFAULT_MEMORY_WORKERS_CAP, workers))


def company_on(environ=None) -> bool:
    """Only explicit 'on' opts in; an empty mapping is not the process environment."""
    environ = os.environ if environ is None else environ
    return environ.get("JARVIS_COMPANY_MODE", "off").strip().lower() == "on"


def _resolve_company_mode(company_mode: bool | None) -> bool:
    if company_mode is None:
        return company_on()
    if type(company_mode) is not bool:
        raise PolicyError("company_mode must be a boolean or None")
    return company_mode


def default_policy(
    memory_bytes: int | None = None, *, company_mode: bool | None = None
) -> dict[str, Any]:
    return _policy_for_mode(memory_bytes, _resolve_company_mode(company_mode))


def _policy_for_mode(memory_bytes: int | None, company_on: bool) -> dict[str, Any]:
    # Only the opt-in company selector leaves assignments to the CEO. Standalone
    # consumers (intel, role_plan/load_and_resolve and the legacy adapter) still
    # require the frozen pre-company defaults when COMPANY is off/invalid/unset.
    return {
        "schema_version": SCHEMA_VERSION,
        "version": 1,
        "updated_at": None,
        "roles": {
            "secretary": {
                "model_id": "deepseek-flash",
                "reasoning_effort": "low",
                "fallback_model_id": None,
            },
            "ceo": ceo_pin.policy_identity(),
            "worker": {
                "model_id": "" if company_on else "deepseek-v4.1-flash",
                "reasoning_effort": "medium",
                "fallback_model_id": None if company_on else "deepseek-flash",
            },
            "redteam": {
                "model_id": redteam_pin.MODEL,
                "reasoning_effort": redteam_pin.EFFORT,
                "fallback_model_id": None,
            },
            "thinker": {
                "model_id": "" if company_on else "deepseek-v4-pro",
                "reasoning_effort": "high",
                "fallback_model_id": None if company_on else "deepseek-flash",
            },
            "research": {
                "model_id": "" if company_on else "qwen3.8-max",
                "reasoning_effort": "medium",
                "fallback_model_id": None if company_on else "deepseek-v4-pro",
            },
            "moa_aggregator": {
                # 留空 = 跟随 roles.ceo：综合由 CEO 自己的模型做，不再单独钉一个模型。
                "model_id": "",
                "reasoning_effort": "",
                "fallback_model_id": None,
            },
        },
        "providers": {"allow": list(DEFAULT_ALLOWED_PROVIDERS)},
        "models": {"allow": list(DEFAULT_ALLOWED_MODELS)},
        "moa": {},
        "redteam": {"model_id": redteam_pin.MODEL, "effort": redteam_pin.EFFORT, "max_rounds": 5},
        "think": {
            "min_interval_s": 900,
            "max_interval_s": 3600,
            "agenda": ["回顾对话里未解决的请求", "检查长任务与告警", "挑一个可验证的小改进"],
            "next_wake_at": None,
            "reason": "默认节奏：15 分钟到 1 小时；CEO 可按议题调整",
        },
        "workers": {"max_parallel": default_max_parallel(memory_bytes)},
        "intel": {
            "cadence_min_hours": 6,
            "cadence_max_hours": 720,
            "default_cadence_hours": INTEL_DEFAULT_CADENCE_HOURS,
            "freshness_days": INTEL_FRESHNESS_DAYS,
            "min_sources": INTEL_MIN_SOURCES,
            "canary_min_hours": 48,
            "canary_max_hours": 72,
            "canary_min_calls": 10,
            "canary_min_success_rate": 0.8,
            "canary_max_latency_ratio": 1.5,
            "canary_max_cost_ratio": 1.2,
            "notify_min_interval_hours": 12,
            "weights": copy.deepcopy(DEFAULT_INTEL_WEIGHTS),
            "bindings": {},
        },
        "guardrails": {
            "non_chat_requires_redteam": True,
            "redteam_differs_from_executor": True,
            "kernel_risk_requires_backup": True,
        },
        # 放松底线的红队回执存档（``[{relaxed: [...], receipt: {...}}]``）。只在
        # ``update`` 带 ``loosened=true`` 回执放松成功时写入；``load`` 拿它逐张验签，
        # 验不过的放松一律回退为受保护值（见 :func:`_withdraw_unattested_loosening`）。
        "guardrail_attestations": [],
    }


# --------------------------------------------------------------------------- #
# 校验（读写共用）
# --------------------------------------------------------------------------- #
class _Issues:
    def __init__(self, strict: bool) -> None:
        self.items: list[str] = []
        self.strict = strict

    def add(self, path: str, detail: str = "") -> None:
        self.items.append(path)
        if self.strict:
            message = f"invalid policy field {path}"
            if detail:
                message += f": {detail}"
            raise PolicyError(message)


def _model_choice(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    model_id = value.get("model_id")
    if not isinstance(model_id, str) or not model_id.strip():
        return None
    model_id = model_id.strip()
    if (
        len(model_id) > MAX_MODEL_ID_CHARS
        or "\n" in model_id
        or "\r" in model_id
        or _CONTROL_CHARS.search(model_id)
    ):
        return None
    effort = value.get("reasoning_effort", "medium")
    if effort not in EFFORTS:
        return None
    out = dict(value)
    out["model_id"] = model_id
    out["reasoning_effort"] = effort
    # 自由文本字段限长限单行：宁可拒绝，也不把超长/多行内容带进策略与审计。
    for key, limit in (("notes", MAX_NOTES_CHARS), ("provider", MAX_PROVIDER_CHARS)):
        if key in out:
            cleaned = _bounded_text(out[key], key, limit)
            if cleaned is None:
                return None
            out[key] = cleaned
    return out


def _inherits_ceo_role(value: Any) -> bool:
    """``roles.moa_aggregator`` 允许留空模型 = 跟随 ``roles.ceo``。"""
    if not isinstance(value, Mapping):
        return False
    if set(value) - _MODEL_CHOICE_KEYS:
        return False
    model_id = value.get("model_id")
    if model_id is not None and (not isinstance(model_id, str) or model_id.strip()):
        return False
    effort = value.get("reasoning_effort")
    return effort is None or effort == "" or effort in EFFORTS


def _role_entry(value: Any) -> dict[str, Any] | None:
    entry = _model_choice(value)
    if entry is None:
        return None
    fallback = entry.get("fallback_model_id")
    if fallback is not None:
        if not isinstance(fallback, str) or not fallback.strip():
            return None
        entry["fallback_model_id"] = fallback.strip()
    return entry


def _redteam_block(value: Any, issues: "_Issues") -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    model_id = value.get("model_id", "")
    if not isinstance(model_id, str):
        return None
    effort = value.get("effort", "high")
    if effort not in EFFORTS:
        return None
    rounds = value.get("max_rounds", 5)
    if type(rounds) is not int or not 1 <= rounds <= MAX_ROUNDS_LIMIT:
        return None
    block = {"model_id": model_id.strip(), "effort": effort, "max_rounds": rounds}
    _note_unknown(value, _REDTEAM_KEYS, "redteam", issues)
    return block


def _think_block(value: Any, issues: "_Issues") -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    low = value.get("min_interval_s")
    high = value.get("max_interval_s")
    if type(low) not in (int, float) or type(high) not in (int, float):
        return None
    low, high = int(low), int(high)
    if not MIN_INTERVAL_S <= low <= high <= MAX_INTERVAL_S:
        return None
    agenda = value.get("agenda", [])
    if not isinstance(agenda, list) or len(agenda) > MAX_AGENDA_ITEMS:
        return None
    cleaned_agenda: list[str] = []
    for item in agenda:
        text = _bounded_text(item, "agenda item", MAX_AGENDA_ITEM_CHARS)
        if not text:
            return None
        cleaned_agenda.append(text)
    next_wake_at = value.get("next_wake_at")
    if next_wake_at is not None:
        next_wake_at = _bounded_text(next_wake_at, "next_wake_at", 64)
        if not next_wake_at:
            return None
    reason = _bounded_text(value.get("reason", ""), "reason", MAX_REASON_CHARS)
    if reason is None:
        return None
    block = {
        "min_interval_s": low,
        "max_interval_s": high,
        "agenda": cleaned_agenda,
        "next_wake_at": next_wake_at,
        "reason": reason,
    }
    _note_unknown(value, _THINK_KEYS, "think", issues)
    return block


def _workers_block(
    value: Any, default_parallel: int, issues: "_Issues"
) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    parallel = value.get("max_parallel", default_parallel)
    if type(parallel) is not int or not 1 <= parallel <= MAX_WORKERS_LIMIT:
        return None
    block: dict[str, Any] = {"max_parallel": parallel}
    # D6 split: both new fields are optional and inherit max_parallel when absent,
    # so an older policy file keeps exactly its old behaviour.
    for field in ("max_parallel_tasks", "max_parallel_steps"):
        if field not in value:
            continue
        candidate = value[field]
        if type(candidate) is not int or not 1 <= candidate <= MAX_WORKERS_LIMIT:
            return None
        block[field] = candidate
    _note_unknown(value, _WORKERS_KEYS, "workers", issues)
    return block


def _allow_block(value: Any, path: str, issues: "_Issues") -> dict[str, Any] | None:
    """``providers`` / ``models`` 白名单段：只允许 ``{"allow": [名字, ...]}``。

    ``allow`` 缺省视为空表（= 只许继承引擎配置，比默认值更严）；元素必须是非空、
    单行、限长的字符串，去重后不超过 ``MAX_ALLOW_ENTRIES``。未知字段按严格 schema
    处理（写路径拒绝、读路径丢弃并 WARNING）——自由文本进不来，密钥也进不来。
    """
    if not isinstance(value, Mapping):
        return None
    raw_allow = value.get("allow", [])
    if not isinstance(raw_allow, (list, tuple)) or len(raw_allow) > MAX_ALLOW_ENTRIES:
        return None
    allow: list[str] = []
    for item in raw_allow:
        cleaned = _bounded_text(item, f"{path}.allow", MAX_ALLOW_ITEM_CHARS)
        if not cleaned:
            return None
        if cleaned not in allow:
            allow.append(cleaned)
    _note_unknown(value, _ALLOW_KEYS, path, issues)
    return {"allow": allow}


def _guardrails_block(value: Any, issues: "_Issues") -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    out: dict[str, Any] = {}
    for key, item in value.items():
        if key in _GUARDRAIL_INT_KEYS:
            # 运行参数（``max_rounds``）也在强校验 schema 里：旧实现把它当未知字段
            # 丢掉，Sir 配的 max_rounds=3 会悄悄退回 2（红队 ri4 medium）。这里校验
            # 取值域后让它生效；不合法只回退这一个字段，不牵连三条 baseline 布尔。
            low, high = _GUARDRAIL_INT_KEYS[key]
            if isinstance(item, bool) or not isinstance(item, int) or not low <= item <= high:
                issues.add(f"guardrails.{key}", f"must be an integer {low}..{high}")
                continue
            out[key] = item
            continue
        if not isinstance(key, str) or not key.strip() or type(item) is not bool:
            return None
        out[key] = item
    if any(key not in out for key in BASELINE_GUARDRAILS):
        return None
    return _strip_unknown(
        out, _GUARDRAIL_KEYS | frozenset(_GUARDRAIL_INT_KEYS), "guardrails", issues
    )


#: 放松回执存档的字段：``relaxed`` = 该回执批准放松的全部键，``receipt`` = 回执原文，
#: ``binding`` = 评审时那份策略的稳定投影（ri6 high：验签只能证明回执是真的，要证明
#: 它批的是**这一组**放松，还得让存档里的绑定视图在回执 ``new_sha256`` 覆盖之下）。
_ATTESTATION_KEYS = frozenset({"relaxed", "receipt", "binding"})


def _attestation_key(value: Any) -> str | None:
    """放松键的规范写法：baseline 布尔用裸名，``max_rounds`` 用 ``guardrails.max_rounds``。"""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text in BASELINE_GUARDRAILS:
        return text
    if text in {f"guardrails.{name}" for name in _GUARDRAIL_INT_KEYS}:
        return text
    return None


def _attestations_block(value: Any, issues: "_Issues") -> list[dict[str, Any]]:
    """``guardrail_attestations`` 的形状校验：``[{relaxed, receipt, binding}]``。

    这里只管形状，不验签——验签在 :func:`_withdraw_unattested_loosening`（读路径）
    和 :func:`update`（写路径，回执刚拿到手）里做。读路径遇到坏条目只丢这一条并
    WARNING；写路径（``strict=True``）直接拒绝。

    ``binding`` 可以为空（ri5 落盘的旧存档没有它）：那样的条目一律不作数——读路径
    无法证明回执批的是当前这组放松，回退受保护值比放行安全。
    """
    if value is None:
        return []
    if not isinstance(value, list):
        issues.add("guardrail_attestations", "must be a list of {relaxed, receipt, binding}")
        return []
    out: list[dict[str, Any]] = []
    for index, item in enumerate(value):
        if len(out) >= MAX_GUARDRAIL_ATTESTATIONS:
            issues.add(
                "guardrail_attestations",
                f"at most {MAX_GUARDRAIL_ATTESTATIONS} records are kept",
            )
            break
        if not isinstance(item, Mapping):
            issues.add(f"guardrail_attestations.{index}", "must be an object")
            continue
        extra = sorted(str(key) for key in set(item) - _ATTESTATION_KEYS)
        if extra:
            issues.add(
                f"guardrail_attestations.{index}",
                "unknown fields are not persisted: " + ", ".join(extra),
            )
            continue
        raw_relaxed = item.get("relaxed")
        receipt = item.get("receipt")
        if not isinstance(raw_relaxed, list) or not raw_relaxed:
            issues.add(f"guardrail_attestations.{index}.relaxed", "must be a non-empty list")
            continue
        relaxed: list[str] = []
        for entry in raw_relaxed:
            key = _attestation_key(entry)
            if key is None:
                issues.add(
                    f"guardrail_attestations.{index}.relaxed",
                    "must name a baseline guardrail or guardrails.max_rounds",
                )
                relaxed = []
                break
            relaxed.append(key)
        if not relaxed:
            continue
        if not isinstance(receipt, Mapping):
            issues.add(f"guardrail_attestations.{index}.receipt", "must be an object")
            continue
        binding = item.get("binding")
        if binding is not None and not isinstance(binding, Mapping):
            issues.add(f"guardrail_attestations.{index}.binding", "must be an object")
            continue
        record: dict[str, Any] = {
            "relaxed": sorted(set(relaxed)),
            "receipt": copy.deepcopy(dict(receipt)),
        }
        if isinstance(binding, Mapping):
            record["binding"] = copy.deepcopy(dict(binding))
        out.append(record)
    return out


#: ``intel`` 段的标量字段及取值域（整数/浮点）。cadence 三值另有先后关系检查。
_INTEL_NUMBERS: dict[str, tuple[float, float, bool]] = {
    "cadence_min_hours": (1, 8760, True),
    "cadence_max_hours": (1, 8760, True),
    "default_cadence_hours": (1, 8760, True),
    "freshness_days": (1, 365, True),
    "min_sources": (1, 10, True),
    "canary_min_hours": (0, 8760, True),
    "canary_max_hours": (1, 8760, True),
    "canary_min_calls": (1, 100_000, True),
    "notify_min_interval_hours": (0, 168, True),
    "canary_min_success_rate": (0.0, 1.0, False),
    "canary_max_latency_ratio": (0.1, 10.0, False),
    "canary_max_cost_ratio": (0.1, 10.0, False),
}
_INTEL_KEYS = frozenset({"weights", "bindings", *_INTEL_NUMBERS})
_INTEL_WEIGHT_KEYS = frozenset(INTEL_DIMENSIONS)


def _intel_block(
    value: Any, defaults: Mapping[str, Any], issues: _Issues
) -> dict[str, Any] | None:
    """``intel`` 段：情报节奏、新鲜度、最少来源、灰度阈值、每功能权重、媒体绑定。

    写路径严格（未知字段/越界即拒绝），读路径丢弃坏项并保留默认值。``weights``
    按功能深合并：只改一个维度不会把其余维度清零。``bindings`` 只接受非岗位
    功能，值必须是单行模型条目 ID（≤96 字符），防止把自由文本/密钥塞进策略。
    """
    if not isinstance(value, Mapping):
        return None
    out = copy.deepcopy(dict(defaults))
    for key, (low, high, integer) in _INTEL_NUMBERS.items():
        if key not in value:
            continue
        item = value.get(key)
        if type(item) not in (int, float) or not math.isfinite(float(item)):
            issues.add(f"intel.{key}", f"must be a number in {low}..{high}")
            continue
        if integer and not float(item).is_integer():
            issues.add(f"intel.{key}", "must be an integer")
            continue
        if not low <= float(item) <= high:
            issues.add(f"intel.{key}", f"must be in {low}..{high}")
            continue
        out[key] = int(item) if integer else round(float(item), 4)

    if not (
        out["cadence_min_hours"]
        <= out["default_cadence_hours"]
        <= out["cadence_max_hours"]
    ):
        issues.add("intel", "cadence_min_hours <= default_cadence_hours <= cadence_max_hours")
        for key in ("cadence_min_hours", "default_cadence_hours", "cadence_max_hours"):
            out[key] = copy.deepcopy(defaults[key])

    # 灰度时长必须自洽：min 是「最早验收点」，max 是「最晚决策点」。max < min 会让
    # 灰度永远等不到验收，等于坏模型可以无限挂着——写路径直接拒绝，读路径回默认。
    if out["canary_max_hours"] < out["canary_min_hours"]:
        issues.add("intel", "canary_min_hours <= canary_max_hours")
        for key in ("canary_min_hours", "canary_max_hours"):
            out[key] = copy.deepcopy(defaults[key])

    raw_weights = value.get("weights", {})
    if not isinstance(raw_weights, Mapping):
        issues.add("intel.weights", "must be an object of function -> dimensions")
    else:
        weights = copy.deepcopy(dict(defaults["weights"]))
        for function, dims in raw_weights.items():
            if function not in INTEL_FUNCTIONS:
                issues.add(f"intel.weights.{function}", "unknown function is not persisted")
                continue
            if not isinstance(dims, Mapping):
                issues.add(f"intel.weights.{function}", "must be an object of dimensions")
                continue
            merged = dict(weights[function])
            for dim, raw in dims.items():
                if dim not in _INTEL_WEIGHT_KEYS:
                    issues.add(
                        f"intel.weights.{function}.{dim}", "unknown dimension is not persisted"
                    )
                    continue
                if type(raw) not in (int, float) or not math.isfinite(float(raw)):
                    issues.add(f"intel.weights.{function}.{dim}", "must be a finite number")
                    continue
                if not 0 <= float(raw) <= 1:
                    issues.add(f"intel.weights.{function}.{dim}", "must be within 0..1")
                    continue
                merged[dim] = round(float(raw), 4)
            if sum(merged.values()) <= 0:
                issues.add(f"intel.weights.{function}", "at least one weight must be positive")
                continue
            weights[function] = merged
        out["weights"] = weights

    raw_bindings = value.get("bindings", {})
    if not isinstance(raw_bindings, Mapping):
        issues.add("intel.bindings", "must be an object of function -> model id")
    else:
        bindings: dict[str, str] = {}
        for function, raw in raw_bindings.items():
            if function not in INTEL_BINDING_FUNCTIONS:
                issues.add(
                    f"intel.bindings.{function}",
                    "only non-role functions can be bound here; roles live in the roster",
                )
                continue
            model_id = _bounded_text(raw, f"intel.bindings.{function}", MAX_MODEL_ID_CHARS)
            if not model_id:
                issues.add(f"intel.bindings.{function}", "must be a single-line model id")
                continue
            bindings[function] = model_id
        out["bindings"] = bindings

    _note_unknown(value, _INTEL_KEYS, "intel", issues)
    return out


#: 模型选择对象允许的字段；其余字段不落盘（写路径报错、读路径丢弃并 WARNING）。
_MODEL_CHOICE_KEYS = frozenset(
    {"model_id", "reasoning_effort", "fallback_model_id", "provider", "notes"}
)
_REDTEAM_KEYS = frozenset({"model_id", "effort", "max_rounds"})
_THINK_KEYS = frozenset({"min_interval_s", "max_interval_s", "agenda", "next_wake_at", "reason"})
_WORKERS_KEYS = frozenset({"max_parallel", "max_parallel_tasks", "max_parallel_steps"})
#: 白名单段（providers/models）只允许一个键：``allow``。
_ALLOW_KEYS = frozenset({"allow"})
_GUARDRAIL_KEYS = frozenset(BASELINE_GUARDRAILS)
#: guardrails 里允许的整数运行参数：``键 -> (下界, 上界)``。取值域直接取
#: :data:`MAX_ROUNDS_MIN` / :data:`MAX_ROUNDS_MAX`，与 ``company_ledger.max_rounds``
#: 的钳制范围同源；校验通过即生效（``>= MAX_ROUNDS_DEFAULT`` 是更严方向，直接生效）。
_GUARDRAIL_INT_KEYS = {"max_rounds": (MAX_ROUNDS_MIN, MAX_ROUNDS_MAX)}


def _note_unknown(
    entry: Mapping[str, Any], allowed: frozenset[str], path: str, issues: "_Issues"
) -> None:
    extra = sorted(str(key) for key in set(entry) - allowed)
    if extra:
        issues.add(path, "unknown fields are not persisted: " + ", ".join(extra))


def _strip_unknown(
    entry: Mapping[str, Any], allowed: frozenset[str], path: str, issues: "_Issues"
) -> dict[str, Any]:
    """丢掉不在 schema 里的字段：写路径由 ``issues.add`` 直接拒绝，读路径只 WARNING。"""
    _note_unknown(entry, allowed, path, issues)
    return {key: entry[key] for key in entry if key in allowed}


def _strip_unknown_choice(entry: dict[str, Any], path: str, issues: "_Issues") -> dict[str, Any]:
    return _strip_unknown(entry, _MODEL_CHOICE_KEYS, path, issues)


def _normalize(
    raw: Mapping[str, Any], defaults: Mapping[str, Any], *, strict: bool,
    company_mode: bool | None = None,
) -> tuple[dict[str, Any], list[str]]:
    company_enabled = _resolve_company_mode(company_mode)
    issues = _Issues(strict)
    data = copy.deepcopy(dict(defaults))

    raw_roles = raw.get("roles")
    if not isinstance(raw_roles, Mapping):
        issues.add("roles", "must be an object")
    else:
        roles = copy.deepcopy(defaults["roles"])
        if company_enabled:
            for required_role in ROLES:
                if required_role not in raw_roles:
                    issues.add(f"roles.{required_role}", "required in company mode")
        for name, value in raw_roles.items():
            if not isinstance(name, str) or not name.strip():
                issues.add("roles", "role names must be non-empty strings")
                continue
            if name not in ROLES:
                issues.add(f"roles.{name}", "unknown role is not persisted")
                continue
            entry = _role_entry(value)
            if (entry is None and _inherits_ceo_role(value)
                    and (name == "moa_aggregator" or (
                        name != "secretary" and company_enabled
                    ))):
                # Blank assignments belong only to opt-in company selection;
                # off consumers keep the frozen invalid-field fallback contract.
                if company_enabled:
                    effort = value.get("reasoning_effort")
                    if (
                        "model_id" not in value
                        or "reasoning_effort" not in value
                        or value.get("model_id") != ""
                        or (effort not in EFFORTS and not (
                            name == "moa_aggregator" and effort == ""
                        ))
                        or ("fallback_model_id" in value
                            and value.get("fallback_model_id") is not None)
                    ):
                        issues.add(f"roles.{name}", "inherited roles need explicit valid fields")
                        continue
                if name == "moa_aggregator":
                    roles[name] = {
                        "model_id": "",
                        "reasoning_effort": value.get("reasoning_effort", ""),
                        "fallback_model_id": None,
                    }
                    continue
                roles[name] = {
                    "model_id": "",
                    "reasoning_effort": value["reasoning_effort"],
                    "fallback_model_id": None,
                }
                continue
            if entry is None:
                issues.add(f"roles.{name}", "needs model_id + reasoning_effort in low|medium|high|max")
                continue
            roles[name] = _strip_unknown_choice(entry, f"roles.{name}", issues)
        for name in defaults["roles"]:
            if name not in roles:  # pragma: no cover - defaults always present
                issues.add(f"roles.{name}")
        data["roles"] = roles

    raw_moa = raw.get("moa")
    data["moa"] = {}
    if raw_moa is not None:
        if not isinstance(raw_moa, Mapping):
            issues.add("moa", "must be an empty object; CEO names references in each step")
        else:
            _note_unknown(raw_moa, frozenset(), "moa", issues)

    redteam = _redteam_block(raw.get("redteam"), issues)
    if redteam is None:
        issues.add("redteam", "needs model_id + effort + max_rounds (1..20)")
    else:
        data["redteam"] = redteam

    think = _think_block(raw.get("think"), issues)
    if think is None:
        issues.add("think", "needs ordered min/max_interval_s (60..86400) + agenda list")
    else:
        data["think"] = think

    workers = _workers_block(
        raw.get("workers"), defaults["workers"]["max_parallel"], issues
    )
    if workers is None:
        issues.add("workers", "max_parallel must be an integer 1..64")
    else:
        data["workers"] = workers

    guardrails = _guardrails_block(raw.get("guardrails"), issues)
    if guardrails is None:
        issues.add("guardrails", "all three baseline guardrails must be explicit booleans")
    else:
        data["guardrails"] = guardrails

    data["guardrail_attestations"] = _attestations_block(
        raw.get("guardrail_attestations"), issues
    )

    # intel 段：老策略文件可能没有（新增 schema），缺省用默认值补齐、不报错；
    # 一旦出现就整段严格校验，update 深合并时保留 CEO 手写的权重/阈值。
    if "intel" in defaults and "intel" in raw:
        intel = _intel_block(raw.get("intel"), defaults["intel"], issues)
        if intel is None:
            issues.add("intel", "must be an object with cadence/freshness/weights/bindings")
        else:
            data["intel"] = intel

    # 白名单段：老策略文件可能没有这两个键（新增 schema），缺省不算错误、用默认值补齐；
    # 一旦出现就必须是严格的 {allow: [str, ...]}，否则走 issues（写路径拒绝 / 读路径 WARNING
    # 并保留默认值）。这正是集成预演里「update 落盘把手写 providers.allow 抹掉」的修法。
    for key in ("providers", "models"):
        if key not in defaults:
            # 这一版 schema 没有该段：交给下面的 unknown.* 逻辑（负控就是靠这个还原
            # 「修复前 providers 被当成未知字段抹掉」的行为）。
            continue
        if key not in raw:
            continue
        block = _allow_block(raw.get(key), key, issues)
        if block is None:
            issues.add(key, "must be {\"allow\": [name, ...]}")
        else:
            data[key] = block

    version = raw.get("version", 1)
    if type(version) is not int or version < 1:
        issues.add("version", "must be a positive integer")
    else:
        data["version"] = version
    updated_at = raw.get("updated_at")
    if updated_at is not None and (not isinstance(updated_at, str) or not updated_at.strip()):
        issues.add("updated_at", "must be an ISO string or null")
    else:
        data["updated_at"] = updated_at

    for key, value in raw.items():
        if key not in defaults and key not in ("schema_version",):
            issues.add(f"unknown.{key}", "unknown top-level field is not persisted")
    # Owner pin wins over legacy persisted assignments without selecting a substitute.
    data["roles"]["redteam"] = {"model_id": redteam_pin.MODEL,
        "reasoning_effort": redteam_pin.EFFORT, "fallback_model_id": None}
    # 2026-11-22 Sir：CEO 身份钉死（claude-fable-5-2），策略文件里写别的也钉回来。
    data["roles"]["ceo"] = ceo_pin.policy_identity()
    data["redteam"].update(model_id=redteam_pin.MODEL, effort=redteam_pin.EFFORT)
    return data, issues.items


# --------------------------------------------------------------------------- #
# 读侧门禁：放松底线必须被文件里的回执作证
# --------------------------------------------------------------------------- #
def _effective_max_rounds(data: Mapping[str, Any]) -> int:
    """策略里 ``guardrails.max_rounds`` 的生效值（缺省/越界 = :data:`MAX_ROUNDS_DEFAULT`）。

    与 ``company_ledger.max_rounds`` 同口径、同常量来源；这里只用来判方向。
    """
    guardrails = data.get("guardrails") if isinstance(data, Mapping) else None
    value = guardrails.get("max_rounds") if isinstance(guardrails, Mapping) else None
    if isinstance(value, bool) or not isinstance(value, int):
        return MAX_ROUNDS_DEFAULT
    if not MAX_ROUNDS_MIN <= value <= MAX_ROUNDS_MAX:
        return MAX_ROUNDS_DEFAULT
    return value


def _loosened_guardrails(data: Mapping[str, Any]) -> list[str]:
    """当前策略里**处在放松方向**的底线：baseline 布尔为 false，或 ``max_rounds`` 低于默认。

    ``max_rounds`` 调低等于减少红队评审轮次，所以和「关掉一条底线」同一等级
    （红队 ri5 medium）；调高是更严，不在此列。
    """
    guardrails = data.get("guardrails") if isinstance(data, Mapping) else None
    if not isinstance(guardrails, Mapping):
        return []
    out = [key for key in BASELINE_GUARDRAILS if guardrails.get(key) is False]
    if _effective_max_rounds(data) < MAX_ROUNDS_DEFAULT:
        out.append("guardrails.max_rounds")
    return sorted(out)


def _guardrail_value(data: Mapping[str, Any], key: str) -> Any:
    """取 ``guardrails`` 里的原始值（缺失/形状坏都返回 ``None``，绝不猜）。"""
    guardrails = data.get("guardrails") if isinstance(data, Mapping) else None
    if not isinstance(guardrails, Mapping):
        return None
    return guardrails.get(key)


def _relaxations_match_binding(
    data: Mapping[str, Any], binding: Mapping[str, Any], keys: Sequence[str]
) -> bool:
    """每个放松键的**当前取值**必须等于红队评审时那份绑定视图里的取值。

    只比放松键的集合会被「旧回执改指更松的取值」绕过（红队 ri7 medium）：一张只
    批准 ``max_rounds = 默认-1`` 的真回执，手改 ``policy.json`` 把 ``max_rounds``
    压到下限时，放松集合仍是 ``['guardrails.max_rounds']``，``binding`` 的摘要也
    没变，集合比较会放行一个从没被评审过的取值。所以这里逐键比较取值：

    * 布尔底线：当前值必须是 ``False``，且绑定视图里也是 ``False``（回执批的是
      关掉这条线，不是别的）；
    * ``guardrails.max_rounds``：两边**有效值完全相等**（``MIN <= v <= MAX`` 的
      int 口径，见 :func:`_effective_max_rounds`），不承认「比评审值更松」。
    """

    for key in keys:
        if key == "guardrails.max_rounds":
            if _effective_max_rounds(data) != _effective_max_rounds(binding):
                return False
            continue
        if _guardrail_value(data, key) is not False:
            return False
        if _guardrail_value(binding, key) is not False:
            return False
    return True


def _attestation_binding(record: Mapping[str, Any]) -> dict[str, Any] | None:
    """存档里的绑定视图：红队评审时那份策略的稳定投影（``_binding_view``）。

    ``None`` = 没有绑定（ri5 落盘的旧存档），这样的条目一律不作数：读路径没法证明
    回执批的是当前这组放松，回退受保护值比放行安全。
    """
    binding = record.get("binding")
    if not isinstance(binding, Mapping):
        return None
    return copy.deepcopy(dict(binding))


def _binding_matches_receipt(binding: Mapping[str, Any], receipt: Mapping[str, Any]) -> bool:
    """绑定视图的摘要必须等于回执签过名的 ``new_sha256``。

    验签只能证明「这张回执是真的」，证明不了「它批的是这份策略」。红队签发时把
    整份新策略的稳定投影哈希进 ``new_sha256``，这里用同一函数重算，才能把存档里的
    绑定视图钉在签名覆盖范围内（ri6 high）。
    """
    claimed = receipt.get("new_sha256")
    if not isinstance(claimed, str) or not claimed.strip():
        return False
    try:
        return _review_digest(binding) == claimed.strip().lower()
    except Exception:  # noqa: BLE001 - 绑定视图坏掉 = 不作数
        return False


def _attestation_authorised(
    record: Any, loosened: Sequence[str], data: Mapping[str, Any] | None = None
) -> tuple[str, dict[str, Any] | None]:
    """这条存档回执能不能为「当前这组放松」作证：``(verdict, receipt)``。

    ``verdict`` 三态，调用方必须区分（ri6 medium）：

    * ``ok`` —— 可为这组放松作证；
    * ``invalid`` —— 有明确否定结论（签名不对、绑定对不上、语义不合格）；
    * ``unavailable`` —— 校验器给不出结论（缺密钥、导入失败、抛异常、返回非映射）。

    两种失败在读路径上都回退受保护值，但只有 ``unavailable`` 不允许被下一次写入
    固化：那是「暂时读不到证据」，不是「证据不成立」。

    判据，缺一不可：
    * 存档带 ``binding``，且 ``sha256(binding)`` 等于回执的 ``new_sha256``——绑定视图
      在签名覆盖范围内，攻击者换不了「要放松的那一条」；
    * 从 ``binding`` 推出来的放松集合与当前策略的放松集合**完全一致**；
    * 每个放松键的**当前取值**等于绑定视图里的取值（ri7 medium：只比集合时，一张
      批准 ``max_rounds=默认-1`` 的回执能给更低的取值作证，见
      :func:`_relaxations_match_binding`）；调用方没给 ``data`` 时按当前集合判，
      因此生产读路径必须传；
    * 存档里的 ``relaxed`` 标签与绑定视图一致（标签只给人看，不作数，但不一致说明
      存档被改过，直接不作数）；
    * 回执语义合格（``verdict=pass`` / ``accepted`` / ``requires_human`` 为假 /
      显式 ``loosened=true``）；
    * 校验器给出 ``signature_valid=True``。``valid`` 会因为「这张已消费」而为假，
      所以只认 ``signature_valid``，不再靠 ``replayed`` 反推验过签。

    签名校验走 ``consume=False``，且**接受重放**：这张回执本来就被写这份文件的
    ``update`` 消费过，一次性账本里有记录才是正常状态。重放防线在 ``update`` 那侧。
    """
    if not isinstance(record, Mapping):
        return "invalid", None
    binding = _attestation_binding(record)
    if binding is None:
        return "invalid", None
    receipt = record.get("receipt")
    if not isinstance(receipt, Mapping):
        return "invalid", None
    if not _binding_matches_receipt(binding, receipt):
        return "invalid", None
    approved = _loosened_guardrails(binding)
    if not approved or approved != sorted(loosened):
        return "invalid", None
    if data is not None and not _relaxations_match_binding(data, binding, approved):
        return "invalid", None
    raw_relaxed = record.get("relaxed")
    if not isinstance(raw_relaxed, list) or not raw_relaxed:
        return "invalid", None
    named = {_attestation_key(item) for item in raw_relaxed}
    if None in named or sorted(key for key in named if key) != approved:
        return "invalid", None
    if str(receipt.get("verdict") or "").strip().lower() != "pass":
        return "invalid", None
    if receipt.get("accepted") is not True:
        return "invalid", None
    if bool(receipt.get("requires_human")):
        return "invalid", None
    if receipt.get("loosened") is not True:
        # 只收「红队明确评审过放松这件事」的回执：一张通过回执不能被挪用成放松许可。
        return "invalid", None
    review_id = receipt.get("review_id")
    if not isinstance(review_id, str) or not review_id.strip():
        return "invalid", None
    try:
        check = _active_receipt_verifier()
    except Exception:  # noqa: BLE001 - 拿不到校验器 = 没有结论
        return "unavailable", None
    try:
        result = check(receipt, consume=False)
    except Exception:  # noqa: BLE001 - 抛错 = 没有结论，不是「验不过」
        return "unavailable", None
    if not isinstance(result, Mapping):
        return "unavailable", None
    if result.get("unavailable") is True:
        return "unavailable", None
    if result.get("signature_valid") is not True:
        return "invalid", None
    # 签名对之后还要有一个「这张回执本身成立」的结论：``valid``（没被用过）或
    # ``replayed``（被写这份文件的 update 消费过）。二者都不成立 = 明确否决。
    if result.get("valid") is not True and result.get("replayed") is not True:
        return "invalid", None
    return "ok", dict(receipt)


def _withdraw_unattested_loosening(data: dict[str, Any]) -> tuple[list[str], list[str]]:
    """读路径的最后一道门：放松底线必须有红队回执作证，否则回退受保护值。

    为什么读路径也要判：JARVIS 自己持有 root，直接写 ``policy.json`` 把
    ``kernel_risk_requires_backup`` 改成 false，比走 ``update`` 容易得多；只把门设
    在 ``update`` 上等于「改文件就生效」。所以这里对结果再判一次：

    * 放松集合为空 → 什么也不做（默认路径，不读密钥、不验签）；
    * 有放松，且有存档回执逐条验签通过、绑定视图能对上 → 保持放松，但每次读都
      WARNING（持续告警）；
    * 有放松但没有能作证的回执 → 逐条回退（布尔回 true、``max_rounds`` 回默认）
      并逐条 WARNING，同时把键交给调用方记进 ``fallbacks``。

    返回 ``(被回退的键, 因校验器无结论而回退的键)``。第二项让 :func:`update` 能
    区分「证据不成立」和「这次读不到证据」：后者不许被一次无关写入固化（ri6 medium）。
    """
    loosened = _loosened_guardrails(data)
    if not loosened:
        return [], []
    unavailable = False
    for record in data.get("guardrail_attestations") or ():
        verdict, receipt = _attestation_authorised(record, loosened, data)
        if verdict == "ok":
            _LOG.warning(
                "policy relaxes %s under red-team receipt %s (verified); the guardrail stays "
                "relaxed and every read keeps warning",
                ", ".join(loosened),
                str((receipt or {}).get("review_id") or "")[:120],
            )
            return [], []
        if verdict == "unavailable":
            unavailable = True
    guardrails = data.get("guardrails")
    if not isinstance(guardrails, dict):  # pragma: no cover - _normalize 总是给 dict
        return [], []
    for key in loosened:
        if key == "guardrails.max_rounds":
            guardrails.pop("max_rounds", None)
        else:
            guardrails[key] = True
    for key in loosened:
        _LOG.warning(
            "policy relaxes %s without a verifiable red-team receipt; keeping the protected "
            "default instead — a baseline loosening must be written through "
            "company_policy.update with a loosened=true receipt",
            key,
        )
    if unavailable:
        _LOG.warning(
            "the red-team receipt verifier gave no verdict for %s (missing key, failed import "
            "or raised); the fallback above is for this read only and policy updates that would "
            "persist it are refused until the verifier answers again",
            ", ".join(loosened),
        )
        return loosened, list(loosened)
    return loosened, []


# --------------------------------------------------------------------------- #
# 红队独立性（模型家族口径）
# --------------------------------------------------------------------------- #
#: 模型名的「变体/路由后缀」：``gpt-5:batch``、``qwen:free`` 这类是同一模型的变体，
#: 不是 ``provider:model`` 命名空间。直接取尾会得到 ``batch``/``free``，把不同模型撞成一个键。
_MODEL_VARIANT_SUFFIXES = frozenset({
    "batch", "free", "nitro", "thinking", "extended", "online", "latest",
    "preview", "floor", "beta", "alpha", "vision", "audio",
})


def _model_key(value: Any) -> str:
    """模型比较口径：剥 provider 前缀、统一大小写、下划线当连字符。"""
    text = str(value or "").strip().lower()
    if not text:
        return ""
    for separator in (":", "/"):
        if separator in text:
            head, _, tail = text.rpartition(separator)
            head, tail = head.strip(), tail.strip()
            if head and tail:
                if separator == ":" and tail in _MODEL_VARIANT_SUFFIXES:
                    # 变体后缀保留成独立键（gpt-5:batch → gpt-5-batch），
                    # 既不会退化成 "batch"，也不会和基准模型混成一条。
                    text = f"{head}-{tail}"
                else:
                    text = tail
    return re.sub(r"[\s_]+", "-", text).strip("-")


def _role_model(data: Mapping[str, Any], role: str) -> str:
    roles = data.get("roles")
    if not isinstance(roles, Mapping):
        return ""
    entry = roles.get(role)
    if not isinstance(entry, Mapping):
        return ""
    return str(entry.get("model_id") or "").strip()


def redteam_model_ids(data: Mapping[str, Any]) -> tuple[str, ...]:
    """Legacy declarations cannot replace the pinned reviewer."""
    return (redteam_pin.MODEL,)



def executor_model_map(data: Mapping[str, Any]) -> dict[str, str]:
    return {
        role: model
        for role in EXECUTOR_ROLES
        if (model := _role_model(data, role))
    }


def redteam_conflicts(data: Mapping[str, Any]) -> dict[str, list[str]]:
    """Sir R2: shared executor/reviewer is permitted for company red-team roles."""
    return {}


def redteam_model_ids_for_swap(data: Mapping[str, Any]) -> tuple[str, ...]:
    """There is no fallback reviewer to reserve in the execution roster."""
    return (redteam_pin.MODEL,)


def _policy_fallback(data: Mapping[str, Any], role: str) -> str:
    roles = data.get("roles")
    entry = roles.get(role) if isinstance(roles, Mapping) else None
    if not isinstance(entry, Mapping):
        return ""
    return str(entry.get("fallback_model_id") or "").strip()


def effective_role_models(
    data: Mapping[str, Any],
    *,
    active_models: Mapping[str, str] | None = None,
    proposed: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """变更**之后**每个岗位实际会用的模型：``proposed`` > 花名册 ``active_models`` > 策略声明。

    红队独立性必须按「谁真的在跑」判，而不是按某个来源单独判：策略声明和花名册
    ``active_roles`` 是两个事实来源，任一来源把岗位指到红队模型都是同一次撞车。
    """
    active = {str(k): str(v).strip() for k, v in (active_models or {}).items() if str(v).strip()}
    change = {str(k): str(v).strip() for k, v in (proposed or {}).items() if str(v).strip()}
    models: dict[str, str] = {}
    for role in ROLES:
        value = (redteam_pin.MODEL if role == "redteam" else
                 ceo_pin.MODEL if role == "ceo" else
                 change.get(role) or active.get(role) or _role_model(data, role))
        if value:
            models[role] = value
    return models


def independence_conflicts(
    data: Mapping[str, Any],
    *,
    active_models: Mapping[str, str] | None = None,
    proposed: Mapping[str, str] | None = None,
    executed_models: Mapping[str, str] | None = None,
) -> dict[str, list[str]]:
    """Sir R2: red-team sharing is authorized; K1 checks are elsewhere."""
    return {}


def swap_redteam_conflicts(
    data: Mapping[str, Any],
    *,
    role: str,
    model_id: str,
    active_models: Mapping[str, str] | None = None,
) -> dict[str, list[str]]:
    """「把 ``role`` 换成 ``model_id``」之后会撞车的（岗位 -> 红队模型 id）。

    与 :func:`redteam_conflicts` 共用 ``_model_key`` 归一化（provider 前缀、大小写、
    下划线都不算区别），但这是**换模型之后**的假想视图，交给
    :func:`independence_conflicts` 做「策略声明 x 花名册生效」的全组合比较：

    * 执行岗位换到红队模型（含红队 fallback、花名册当前红队）→ 命中这个执行岗位；
    * 红队岗位换到某个执行岗位的模型 → 命中那个执行岗位。

    ``active_models`` 必须是花名册里各岗位**解析成真实 ``model`` 字段**后的模型名
    （不是条目 ID）：两个不同 ID 指向同一个模型时，只有真实模型名才能发现撞车。
    """
    return independence_conflicts(data, active_models=active_models, proposed={role: model_id})


def _redteam_guardrail_on(data: Mapping[str, Any]) -> bool:
    guardrails = data.get("guardrails")
    return isinstance(guardrails, Mapping) and guardrails.get("redteam_differs_from_executor") is True


def _enforce_redteam_separation(
    data: Mapping[str, Any], *, active_models: Mapping[str, str] | None = None
) -> None:
    """写入前强制：底线开着时，红队模型不得与任何执行岗位同模型。

    底线关着就直接放行——这不是漏判，是 Sir 2026-10-29 定的规则：三条底线 CEO 可以
    改，改动本身要先过红队。放松要过 ``update`` 里的三道门（签名回执、
    ``loosened=true``、不得同批使用），放松后 ``load`` 每次 WARNING、``role_plan``
    标 ``redteam_independent=False``。把它改成不可关闭的硬约束＝用代码推翻 Sir 的决定，
    红队第 4 轮那条 high 的裁决就是「按设计保留」。

    ``active_models`` 是花名册当前生效的岗位模型（:func:`roster_active_models`）：
    红队第 6 轮 high #1 —— 只比策略声明会漏掉「花名册里红队已经被换成 X，再把执行
    岗位写到 X」。读不到花名册由调用方 fail closed，不在这里退化成策略单源。
    """
    if not _redteam_guardrail_on(data):
        return
    effective = effective_role_models(data, active_models=active_models)
    conflicts = independence_conflicts(data, active_models=active_models)
    if not conflicts:
        return
    detail = ", ".join(
        f"{role}={_model_key(effective.get(role) or '')}~{','.join(hits)}"
        for role, hits in sorted(conflicts.items())
    )
    raise PolicyError(
        "redteam_differs_from_executor: red-team model must differ from every executor "
        f"({detail})"
    )





def _repair_redteam_separation(data: dict[str, Any]) -> bool:
    """Keep the pinned identity; never repair a collision by changing reviewer."""
    if redteam_conflicts(data):
        _LOG.warning("reviewer_not_independent: pinned reviewer collides with executor")
    return False


# --------------------------------------------------------------------------- #
# Policy 读
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Policy:
    data: dict[str, Any]
    fallbacks: tuple[str, ...] = ()
    path: Path | None = None
    #: 内容来源：``file`` = 文件过了强校验、内容被采用；``defaults`` = 文件缺失/坏/
    #: schema 不符，整份退回默认值。下游（``company_ledger``）**只**按这个字段决定
    #: 能不能把同一份文件里的非模型段当可信 —— 白名单口径，不是「标记黑名单没命中
    #: 就放行」。空串 = 调用方没标（旧构造方式），下游按标记白名单从严判。
    source: str = ""
    #: 文件里处于放松方向、但因**校验器给不出结论**（缺密钥/导入失败/抛异常）而在本次
    #: 读取中被回退的底线键。回退是对的（读不到证据就不放行），但这次回退不能靠一次
    #: 无关的 ``update`` 落盘固化掉红队批过的存档（ri6 medium）——``update`` 见到这个
    #: 字段且本次写入会丢掉这些放松时直接拒绝。
    unverified_relaxations: tuple[str, ...] = ()

    def __getitem__(self, key: str) -> Any:
        return self.data[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def to_dict(self) -> dict[str, Any]:
        return copy.deepcopy(self.data)

    @property
    def version(self) -> int:
        return int(self.data.get("version") or 1)


def load(root: Path | str, *, company_mode: bool | None = None) -> Policy:
    """读策略；缺文件/坏字段回退默认并记日志，读路径不抛。"""
    path = policy_path(root)
    company_enabled = _resolve_company_mode(company_mode)
    defaults = default_policy(
        memory_bytes=server_memory_bytes(), company_mode=company_enabled
    )
    if not path.exists():
        _LOG.warning("policy missing at %s; using defaults", path)
        return Policy(defaults, ("missing",), path, "defaults")
    try:
        raw = _read_json(path)
    except PolicyError as exc:
        _LOG.warning("policy unreadable at %s (%s); using defaults", path, exc)
        return Policy(defaults, ("unreadable",), path, "defaults")
    if not isinstance(raw, Mapping):
        _LOG.warning("policy root is not an object at %s; using defaults", path)
        return Policy(defaults, ("invalid_root",), path, "defaults")
    if raw.get("schema_version") not in (None, SCHEMA_VERSION):
        _LOG.warning("policy schema_version unsupported at %s; using defaults", path)
        return Policy(defaults, ("schema_version",), path, "defaults")
    data, issues = _normalize(raw, defaults, strict=False, company_mode=company_enabled)
    issues = list(issues)
    # 读侧门禁（红队 ri5 high）：放松底线必须有存档回执作证，否则回退受保护值。
    # 直接的后果是「不带回执手改 policy.json」不再能让底线消失——改了也只是
    # 每次 load 报一次 WARNING + 字段级回退标记，生效值仍是 true / 默认轮数。
    withdrawn, unverified = _withdraw_unattested_loosening(data)
    for key in withdrawn:
        issues.append(key if "." in key else f"guardrails.{key}")
    if _repair_redteam_separation(data):
        issues.append("guardrails.redteam_differs_from_executor")
    if issues:
        _LOG.warning("policy fields fell back to defaults at %s: %s", path, ", ".join(issues))
    if not _redteam_guardrail_on(data):
        # 底线被放松是显式事实，但每一读都提醒一次：此时红队评审可能自证。
        _LOG.warning(
            "policy at %s has redteam_differs_from_executor=false; red-team reviews are not "
            "independent of the executor",
            path,
        )
    return Policy(data, tuple(issues), path, "file", unverified_relaxations=tuple(unverified))


def roster_active_models(root: Path | str) -> dict[str, str]:
    """花名册里各岗位当前生效的**真实模型名**（``model`` 字段，不是条目 ID）。

    换模型/改策略的独立性门禁必须同时看两个事实来源：策略声明，和花名册
    ``active_roles``。否则「策略声明红队是 A，花名册把红队换成了 B，再把执行岗位
    写到 B」这类跨来源撞车（红队第 6 轮 high #1/#2）看不出来。

    规则：
    * 文件不存在 = 花名册尚未建立 → 返回 ``{}``（等价于只看策略声明，即默认值）；
    * 存在但读不到 / 坏 JSON / 结构不对 / ``active_roles`` 指向不存在的条目
      → :class:`PolicyError`（fail closed，绝不悄悄退化成「只有策略一个来源」）；
    * 条目解析到 ``model`` 字段：两个不同条目 ID 指向同一个模型，同样算撞车。

    **不 import model_roster**：那会形成 company_policy ↔ model_roster 的循环依赖。
    这里只读 ``models`` + ``active_roles`` 两个键，写方仍然是 model_roster。
    """
    path = Path(root).expanduser() / COMPANY_DIRNAME / ROSTER_NAME
    try:
        raw = _read_json(path)
    except FileNotFoundError:
        return {}
    except PolicyError as exc:
        raise PolicyError(
            f"model roster is unreadable; refusing to judge red-team independence ({exc})"
        ) from exc
    if not isinstance(raw, Mapping):
        raise PolicyError("roster.json root must be an object; refusing to judge independence")
    models = raw.get("models")
    active = raw.get("active_roles", {})
    if not isinstance(models, Mapping) or not isinstance(active, Mapping):
        raise PolicyError("roster.json must carry models and active_roles objects")
    resolved: dict[str, str] = {}
    for role, model_id in active.items():
        entry = models.get(model_id)
        if not isinstance(entry, Mapping):
            raise PolicyError(
                f"roster active role {role} points at model entry {model_id!r} which does not exist; "
                "refusing to judge independence"
            )
        model = str(entry.get("model") or "").strip()
        if not model:
            raise PolicyError(
                f"roster model entry {model_id!r} has no model name; refusing to judge independence"
            )
        resolved[str(role)] = model
    return resolved


# --------------------------------------------------------------------------- #
# Policy 写
# --------------------------------------------------------------------------- #
#: 回执校验器契约：``verify(receipt, *, consume=True) ->
#: {valid, signature_valid, unavailable?, reason, replayed, review_id}``。
#: 本模块不自己判真假——签名/一次性消费由 redteam_gate（或注入的测试替身）负责。
#: ``signature_valid`` 是「HMAC 是否验过」的独立答案（``valid`` 会因已消费而为假）；
ReceiptVerifier = Callable[..., Mapping[str, Any]]
_verifier_state: ReceiptVerifier | None = None


def _default_receipt_verifier(
    receipt: Mapping[str, Any], *, consume: bool = True
) -> dict[str, Any]:
    """默认校验器：``redteam_gate.verify_receipt``；任何导入/调用异常都判不通过。

    返回值里 ``signature_valid`` 与 ``unavailable`` 必须一起带出来：读路径只认签名
    本身（``valid`` 会因「这张已消费」而为假），并需要区分「明确验不过」和「这次
    给不出结论」（ri6 medium）。
    """
    invalid = {
        "valid": False,
        "signature_valid": False,
        "unavailable": False,
        "reason": "",
        "replayed": False,
        "review_id": "",
    }
    try:
        import redteam_gate  # noqa: PLC0415 - 可选依赖，缺失时 fail closed
    except Exception as exc:  # ImportError 及任何导入期异常
        return {
            **invalid,
            "unavailable": True,
            "reason": f"verifier_unavailable:{type(exc).__name__}",
        }
    verify = getattr(redteam_gate, "verify_receipt", None)
    if not callable(verify):
        return {**invalid, "unavailable": True, "reason": "verifier_missing"}
    try:
        result = verify(receipt, consume=consume)
    except TypeError as exc:
        # 没有 consume 参数的旧实现不能被当成「有效」：一次性消费无法保证。
        return {
            **invalid,
            "unavailable": True,
            "reason": f"verifier_signature_mismatch:{type(exc).__name__}",
        }
    except Exception as exc:
        return {
            **invalid,
            "unavailable": True,
            "reason": f"verifier_error:{type(exc).__name__}",
        }
    if not isinstance(result, Mapping):
        return {**invalid, "unavailable": True, "reason": "verifier_result_not_mapping"}
    return {
        "valid": result.get("valid") is True,
        "signature_valid": result.get("signature_valid") is True,
        # 必须透传：``verify_receipt`` 在密钥缺失/不可读时返回 unavailable=True，
        # 吞掉它就会把「这次没验成」误判成「明确验不过」（ri7 medium）。
        "unavailable": result.get("unavailable") is True,
        "reason": str(result.get("reason") or ""),
        "replayed": bool(result.get("replayed")),
        "review_id": str(result.get("review_id") or ""),
    }


def _under_pytest() -> bool:
    """当前进程是不是 pytest 在跑：测试替身只在这个前提下允许装。"""
    return "pytest" in sys.modules


def _install_test_verifier(verifier: ReceiptVerifier | None) -> ReceiptVerifier | None:
    """**测试专用**：装/卸回执校验器替身，返回旧值（``None`` 恢复默认）。

    红队第 4 轮 high：原来公开的 ``set_receipt_verifier`` 让任何调用方把
    ``redteam_gate.verify_receipt``（HMAC + nonce + 一次性消费账本）换成
    ``lambda receipt, consume=True: {"valid": True}``，等于回执验签可以整体关掉。
    现在改成：
    * 名字带下划线、不在 ``__all__`` 里，生产代码不会误用；
    * 只有「进程里有 pytest」且 ``JARVIS_POLICY_TEST_VERIFIER=1`` 才生效，否则直接
      抛 :class:`PolicyError`（生产路径永远只能走 ``redteam_gate``）；
    * 测试优先 ``patch.object(policy, "_verifier_state", ...)``——比这个函数更窄，
      不需要环境变量。
    """
    global _verifier_state
    if not _under_pytest() or os.environ.get("JARVIS_POLICY_TEST_VERIFIER") != "1":
        raise PolicyError(
            "receipt verifier injection is test-only: it requires a pytest process and "
            "JARVIS_POLICY_TEST_VERIFIER=1"
        )
    if verifier is not None and not callable(verifier):
        raise PolicyError("receipt verifier must be callable")
    previous = _verifier_state
    _verifier_state = verifier
    return previous


def _active_receipt_verifier() -> ReceiptVerifier:
    """生产路径的校验器：没有测试钩子时一律是 ``redteam_gate.verify_receipt``。

    ``_verifier_state`` 是模块级可变状态，同进程代码可以直接赋值替换它——这属于
    「已经能在进程里执行任意 Python」的注入面，按《红队已接受残余风险》#1
    （2026-10-30 裁决）接受；防线是进程隔离与 0600/0700 文件权限，不是 Python
    私有变量。测试只经 ``patch.object`` / ``_install_test_verifier``（pytest +
    环境变量门）修改。
    """
    return _verifier_state or _default_receipt_verifier


def _relaxed_guardrails(
    before: Mapping[str, Any], after: Mapping[str, Any]
) -> list[str]:
    """本次变更里处在**放松方向**的项：baseline true→false，以及 ``max_rounds`` 调低。

    ``max_rounds`` 调低等于减少红队评审轮次，是放松，必须和关底线走同一套回执门
    （红队 ri5 medium）；调高是更严，直接生效。低于默认值这个方向还会在读路径被判
    一次（:func:`_loosened_guardrails`），因为文件可以被直接改写。
    """
    old = before.get("guardrails")
    new = after.get("guardrails")
    if not isinstance(old, Mapping) or not isinstance(new, Mapping):
        return []
    relaxed = [
        key for key in BASELINE_GUARDRAILS if old.get(key) is True and new.get(key) is False
    ]
    if _effective_max_rounds(after) < _effective_max_rounds(before):
        relaxed.append("guardrails.max_rounds")
    return relaxed


def _relaxation_dependencies(
    data: Mapping[str, Any],
    relaxing: Sequence[str],
    *,
    active_models: Mapping[str, str] | None = None,
) -> list[str]:
    """本次更新里「依赖被放松的底线」的配置；同一次更新既放松又依赖就拒绝。

    目前唯一可机检的依赖是 ``redteam_differs_from_executor``：把它关掉的同时让
    红队与执行岗位同模型，等于用一次更新同时拆掉闸门和使用闸门后的配置；必须
    先单独放松（带 loosened=true 的回执），生效后再另起一次更新改模型。
    ``active_models``（花名册当前生效模型）也算进来：花名册里的撞车同样是「依赖」。
    """
    if "redteam_differs_from_executor" not in relaxing:
        return []
    return sorted(independence_conflicts(data, active_models=active_models))


def _binding_view(data: Mapping[str, Any]) -> dict[str, Any]:
    """回执绑定的稳定投影：去掉只在写入时变化的 ``updated_at`` / ``version``。

    红队评审发生在写盘之前，评审与落盘之间这两项必然变；把它们算进摘要会让
    每张回执都对不上。其余内容（模型、底线、节奏……）原样保留，足以把回执
    绑到「这一次具体变更 + 这份当前策略」上。

    ``guardrail_attestations`` 也去掉：那是**落盘时才写进去**的回执存档（放松回执
    本身），评审时还不存在。把它算进摘要会让「放松生效」这一步永远对不上——
    ``change_digests`` 给红队看的 new 摘要里不可能有还没签发的回执。
    """
    return {
        key: copy.deepcopy(value)
        for key, value in data.items()
        if key not in ("updated_at", "version", "guardrail_attestations")
    }


def _review_digest(data: Mapping[str, Any]) -> str:
    """与 ``redteam_gate.coerce_artifact`` + ``_digest`` 同口径的摘要。

    回执里带着红队评审时看到的 old/new 摘要；这里用同样的序列化重算，才能把
    回执绑到**这次**变更上（否则一张通过回执可以被挪用到别的 guardrails 变更）。
    """
    view = _binding_view(data)
    try:
        text = json.dumps(view, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        text = str(view)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _prepare_update(
    current: Policy, patch: Mapping[str, Any], at: str, *,
    company_mode: bool | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """合并 + 严格规范化，返回（新策略, 被放松的底线）；不写盘、不审回执。"""
    redteam_patch = patch.get("redteam", {})
    role_patch = patch.get("roles", {}).get("redteam", {}) if isinstance(patch.get("roles", {}), Mapping) else {}
    for entry in (redteam_patch, role_patch):
        if isinstance(entry, Mapping) and entry.get("model_id") not in (None, "", redteam_pin.MODEL):
            raise PolicyError("redteam model is owner-pinned; cannot reassign")
    ceo_patch = patch.get("ceo", {}) if isinstance(patch, Mapping) else {}
    ceo_role_patch = (patch.get("roles", {}) or {}).get("ceo", {}) if isinstance(patch.get("roles", {}), Mapping) else {}
    for entry in (ceo_patch, ceo_role_patch):
        if isinstance(entry, Mapping) and entry.get("model_id") not in (None, "", ceo_pin.MODEL):
            raise PolicyError("ceo model is owner-pinned; cannot reassign")
    merged = _deep_merge(current.data, patch)
    merged["schema_version"] = SCHEMA_VERSION
    merged["version"] = current.version + 1
    merged["updated_at"] = at
    company_enabled = _resolve_company_mode(company_mode)
    defaults = default_policy(
        memory_bytes=server_memory_bytes(), company_mode=company_enabled
    )
    data, _issues = _normalize(
        merged, defaults, strict=True, company_mode=company_enabled
    )
    data["updated_at"] = at
    return data, _relaxed_guardrails(current.data, data)


def change_digests(
    root: Path | str, patch: Mapping[str, Any], *, now: Any | None = None,
    company_mode: bool | None = None,
) -> dict[str, Any]:
    """申请回执前先算：这次 patch 的 old/new 摘要（不写盘，不改版本）。

    把 ``before`` 当 old、``after`` 当 new 交给
    ``redteam_gate.review_guardrail_change``；它签进回执的 ``old_sha256`` /
    ``new_sha256`` 必须与这里返回的一致，``update`` 才认这张回执。摘要基于
    去掉 ``updated_at``/``version`` 的稳定投影，所以评审和落盘可以隔一段时间。
    """
    company_enabled = _resolve_company_mode(company_mode)
    current = load(root, company_mode=company_enabled)
    at = _iso(now)
    data, relaxing = _prepare_update(
        current, patch, at, company_mode=company_enabled
    )
    return {
        "before": _binding_view(current.data),
        "after": _binding_view(data),
        "old_sha256": _review_digest(current.data),
        "new_sha256": _review_digest(data),
        "relaxed_guardrails": relaxing,
    }


def _check_receipt(
    receipt: Any,
    *,
    relaxing: Sequence[str] = (),
    expected: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """底线变更回执：本模块只做形状/绑定/语义判定，真假交给校验器（fail closed）。

    校验器**不接受调用方注入**（红队第 4 轮 high）：生产路径只会用到
    :func:`_default_receipt_verifier`，即 ``redteam_gate.verify_receipt(receipt,
    consume=True)``（HMAC + nonce/ts + 一次性消费）。测试替身只能改模块私有的
    ``_verifier_state``（见 ``_install_test_verifier``）。

    判据：``verdict='pass'`` + 评审 id + ``accepted is True`` +
    ``requires_human`` 为假 + 回执的 ``old_sha256``/``new_sha256`` 与本次变更
    一致 + 校验器 ``valid``。放松底线时再加两道：``requires_human`` 为真无条件
    拒绝（单模型红队不能批准放松），且回执必须显式 ``loosened=true``——证明红队
    评审的对象就是「放松」这件事，而不是一张被挪用到放松上的通过回执。审计只留
    最少可核对字段。
    """
    if not isinstance(receipt, Mapping):
        raise GuardrailRefused(
            "guardrails change requires a signed red-team receipt "
            "(review_id, verdict, accepted, requires_human, old_sha256, new_sha256, receipt_hmac)"
        )
    verdict = str(receipt.get("verdict") or "").strip().lower()
    review_id = receipt.get("review_id") or receipt.get("id") or receipt.get("assessment_id")
    if verdict != "pass":
        raise GuardrailRefused("guardrails change requires verdict='pass'")
    if not isinstance(review_id, str) or not review_id.strip():
        raise GuardrailRefused("guardrails receipt requires a review id")
    requires_human = bool(receipt.get("requires_human"))
    if relaxing and requires_human:
        raise GuardrailRefused(
            "refusing to relax a baseline guardrail with requires_human=true "
            f"({', '.join(sorted(relaxing))}): a single-model red team cannot approve this"
        )
    if receipt.get("accepted") is not True:
        raise GuardrailRefused("guardrails receipt must carry accepted=true")
    if requires_human:
        raise GuardrailRefused(
            "guardrails receipt requires_human=true: escalate to a human, "
            "the agent cannot self-approve a guardrail change"
        )
    if expected is not None:
        for field in ("old_sha256", "new_sha256"):
            claimed = receipt.get(field)
            if not isinstance(claimed, str) or not claimed.strip():
                raise GuardrailRefused(
                    f"guardrails receipt is not bound to this change: missing {field} "
                    "(use company_policy.change_digests when requesting the review)"
                )
            if claimed.strip().lower() != str(expected.get(field) or "").lower():
                raise GuardrailRefused(
                    f"guardrails receipt is bound to a different change: {field} mismatch"
                )
    if relaxing and receipt.get("loosened") is not True:
        raise GuardrailRefused(
            "refusing to relax a baseline guardrail without an explicit loosened=true in the "
            f"reviewed receipt ({', '.join(sorted(relaxing))}): the red team must have reviewed "
            "the loosening itself, not merely a passing change"
        )
    check = _active_receipt_verifier()
    try:
        result = check(receipt, consume=True)
    except Exception as exc:
        raise GuardrailRefused(
            f"guardrails receipt verifier failed: {type(exc).__name__}"
        ) from exc
    if not isinstance(result, Mapping):
        raise GuardrailRefused("guardrails receipt verifier returned no verdict")
    if result.get("valid") is not True:
        reason = str(result.get("reason") or "invalid")[:120]
        suffix = " (replayed)" if result.get("replayed") else ""
        raise GuardrailRefused(f"guardrails receipt rejected by verifier: {reason}{suffix}")
    sanitized: dict[str, Any] = {
        "verdict": "pass",
        "id": review_id.strip()[:120],
        "accepted": True,
        "requires_human": False,
        "verified": True,
        "verifier": str(getattr(check, "__name__", "verifier"))[:80],
    }
    if relaxing:
        # 审计里要能看出「这是一张显式批准放松的回执」，以及放松了哪几条底线。
        sanitized["loosened"] = True
        sanitized["relaxed_guardrails"] = sorted(relaxing)
    reason = str(result.get("reason") or "").strip()
    if reason:
        sanitized["verifier_reason"] = reason[:120]
    reviewer = receipt.get("reviewer") or receipt.get("reviewer_model")
    if isinstance(reviewer, str) and reviewer.strip():
        sanitized["reviewer"] = reviewer.strip()[:80]
    timestamp = receipt.get("ts") or receipt.get("reviewed_at") or receipt.get("created_at")
    if isinstance(timestamp, str) and timestamp.strip():
        sanitized["ts"] = timestamp.strip()[:40]
    return sanitized


def _receipt_envelope(receipt: Mapping[str, Any]) -> dict[str, Any]:
    """回执原文（去掉 ``receipt_sha256``）：以后要靠它重算 HMAC 复验签名。

    ``receipt_hmac`` 不是密钥，留在信封里才能复验；真正不能落盘的是
    ``redteam_gate`` 的签名密钥，它从不进本模块。``receipt_sha256`` 本来就不在
    HMAC 覆盖范围内（见 ``redteam_gate._receipt_body``），去掉它不破坏签名。
    """
    return {
        key: copy.deepcopy(value)
        for key, value in receipt.items()
        if key != "receipt_sha256"
    }


def _updated_attestations(
    current: Mapping[str, Any],
    data: Mapping[str, Any],
    receipt: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """算这次落盘要带的放松回执存档。

    * 本次**没有**新放松：按结果文件的放松集合原样保留（放松集合没变就还是那张）；
    * 本次**新放松**：用这张刚验过的回执，``relaxed`` 记结果文件的**全部**放松键——
      红队评审绑的是 old/new 摘要（整份新策略），所以它批准的是「这一整组放松」，
      不是单个键；同时把被评审的那份稳定投影存进 ``binding``，读路径靠它的摘要对上
      回执的 ``new_sha256``（ri6 high：``relaxed`` 在信封之外，谁都能改）；
    * 放松集合变了（收紧）而本次没有新回执：清掉旧存档——留一张已经对不上的回执
      只会让下次读盘多一次「有放松但验不过」的告警。

    保留旧条目时只认 ``binding`` 推出来的集合：``relaxed`` 是给人看的标签，不是证据。
    """
    loosened = _loosened_guardrails(data)
    if receipt is not None and loosened:
        return [
            {
                "relaxed": sorted(loosened),
                "receipt": _receipt_envelope(receipt),
                "binding": _binding_view(data),
            }
        ]
    if not loosened:
        return []
    kept: list[dict[str, Any]] = []
    for record in current.get("guardrail_attestations") or ():
        if not isinstance(record, Mapping):
            continue
        binding = _attestation_binding(record)
        if binding is None:
            continue
        if _loosened_guardrails(binding) != sorted(loosened):
            continue
        if not _relaxations_match_binding(data, binding, loosened):
            # 放松集合一样但取值更松了（例如 max_rounds 被压得更低）：这张回执批的
            # 不是这个取值，读路径本来就不认，别把一张对不上的存档继续传下去。
            continue
        receipt_body = record.get("receipt")
        if not isinstance(receipt_body, Mapping):
            continue
        if not _binding_matches_receipt(binding, receipt_body):
            continue
        kept.append(copy.deepcopy(dict(record)))
    return kept[:MAX_GUARDRAIL_ATTESTATIONS]


def _deep_merge(base: Mapping[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(dict(base))
    for key, value in patch.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


# --------------------------------------------------------------------------- #
# 审计事务：pending -> 原子替换 -> committed（崩溃后按摘要恢复）
# --------------------------------------------------------------------------- #
def _terminal_txn_ids(records: Sequence[Mapping[str, Any]]) -> set[str]:
    return {
        str(item.get("txn_id") or "")
        for item in records
        if item.get("phase") in ("committed", "aborted")
    }


def _pending_transactions(records: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    terminal = _terminal_txn_ids(records)
    pending: list[dict[str, Any]] = []
    for item in records:
        if item.get("phase") != "pending":
            continue
        txn_id = str(item.get("txn_id") or "")
        if not txn_id or txn_id in terminal:
            continue
        pending.append(dict(item))
    return pending


def _committed_txn_ids(records: Sequence[Mapping[str, Any]]) -> set[str]:
    return {
        str(item.get("txn_id") or "")
        for item in records
        if item.get("phase") == "committed"
    }


def _mislabelled_aborts(records: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """被错记成 aborted、但替换其实已经发生的旧账（旧版本的目录 fsync bug）。

    只有「显式 ``replaced=false``」才是可信的作废：新代码只在 ``os.replace``
    之前的失败里写 aborted 并带上这个字段。没有该字段（旧版本写的）或写了
    ``replaced=true`` 的记录，交给摘要判断——文件摘要等于 ``after_sha256``
    说明替换已生效，必须补记 committed，否则审计与策略状态永久不一致。
    """
    committed = _committed_txn_ids(records)
    suspects: list[dict[str, Any]] = []
    for item in records:
        if item.get("phase") != "aborted":
            continue
        txn_id = str(item.get("txn_id") or "")
        if not txn_id or txn_id in committed:
            continue
        if item.get("replaced") is False:
            continue
        suspects.append(dict(item))
    return suspects


def _current_digest(
    root: Path | str, *, company_mode: bool | None = None
) -> str | None:
    """当前策略文件的规范化摘要；文件不存在/读不了返回 None。"""
    try:
        raw = _read_json(policy_path(root))
    except (PolicyError, FileNotFoundError):
        return None
    if not isinstance(raw, Mapping):
        return None
    defaults = default_policy(
        memory_bytes=server_memory_bytes(), company_mode=company_mode
    )
    try:
        data, _issues = _normalize(
            raw, defaults, strict=False, company_mode=company_mode
        )
    except PolicyError:
        return None
    return _digest(data)


def _recover_pending_locked(
    root: Path | str, *, company_mode: bool | None = None
) -> list[dict[str, Any]]:
    """补齐 crashed update 的终态记录：文件摘要 == after 视为已提交，否则作废。

    另外修两类历史错账：替换后目录 fsync 失败被旧版本记成 aborted 的事务，以及
    写盘成功但 committed 审计没写进去的 pending 事务——都按当前文件摘要判定。
    """
    path = audit_path(root)
    records = _read_audit(path)
    pending = _pending_transactions(records)
    suspects = _mislabelled_aborts(records)
    if not pending and not suspects:
        return []
    current = _current_digest(root, company_mode=company_mode)
    recovered: list[dict[str, Any]] = []
    for item in pending:
        after = str(item.get("after_sha256") or "")
        committed = bool(current) and current == after
        marker = {
            "ts": _iso(),
            "action": str(item.get("action") or "policy.update"),
            "phase": "committed" if committed else "aborted",
            "txn_id": str(item.get("txn_id") or ""),
            "before_sha256": str(item.get("before_sha256") or ""),
            "after_sha256": after,
            "replaced": committed,
            "recovered": True,
            "recovery_detail": "digest matches" if committed else "policy digest does not match after_sha256",
        }
        _append_jsonl(path, marker)
        recovered.append(marker)
        _LOG.warning(
            "recovered unfinished policy audit transaction %s as %s",
            marker["txn_id"],
            marker["phase"],
        )
    for item in suspects:
        after = str(item.get("after_sha256") or "")
        if not current or current != after:
            continue  # 摘要对不上：原来的 aborted 是对的，不动它
        marker = {
            "ts": _iso(),
            "action": str(item.get("action") or "policy.update"),
            "phase": "committed",
            "txn_id": str(item.get("txn_id") or ""),
            "before_sha256": str(item.get("before_sha256") or ""),
            "after_sha256": after,
            "replaced": True,
            "recovered": True,
            "recovery_detail": "digest matches; the abort had been recorded after the replace landed",
        }
        warning = str(item.get("fsync_warning") or "")
        if warning:
            marker["fsync_warning"] = warning
        _append_jsonl(path, marker)
        recovered.append(marker)
        _LOG.warning(
            "corrected policy audit transaction %s: aborted -> committed (replace had landed)",
            marker["txn_id"],
        )
    return recovered


def recover_pending_updates(
    root: Path | str, *, company_mode: bool | None = None
) -> list[dict[str, Any]]:
    """公开入口：补记未完成事务（update 自己也会在锁内先跑一次）。"""
    with _locked(root):
        return _recover_pending_locked(root, company_mode=company_mode)


def update(
    root: Path | str,
    patch: Mapping[str, Any],
    actor: str,
    reason: str,
    redteam_receipt: Mapping[str, Any] | None = None,
    *,
    now: Any | None = None,
    company_mode: bool | None = None,
) -> Policy:
    """CEO 更新策略：深合并 patch、校验、两阶段审计、原子落盘。

    ``patch`` 触及 ``guardrails`` 时必须给可验证的 ``redteam_receipt``：
    形状/语义不合格或校验器不认（含重放）一律 :class:`GuardrailRefused` 且
    文件一字节不动。放松底线（true→false）额外要求 ``requires_human`` 为假、
    回执显式 ``loosened=true``，并且**不允许在同一次更新里使用依赖该放松的配置**
    （例如同时让执行岗位改用红队模型）：先单独放松、生效后另起一次更新。
    回执在校验通过时即被消费：之后写盘失败要重新申请回执（宁可多要一次，也不允许
    重放）。

    注意：这里**没有** ``verifier=`` 参数。校验器是 ``redteam_gate`` 的 HMAC 门，
    调用方注入等于把验签关掉（红队第 4 轮 high）；测试替身只能走模块私有的
    ``_verifier_state``（``_install_test_verifier``，仅在 pytest + 环境变量下生效）。
    """
    if not isinstance(patch, Mapping) or not patch:
        raise PolicyError("patch must be a non-empty object")
    if "guardrail_attestations" in patch:
        # 这份存档只由「回执校验通过」这一条路写：允许调用方塞进来就等于给放松
        # 开一条不需要验签的通道（读盘时会被验签挡掉，但没必要让脏数据落盘）。
        raise PolicyError(
            "guardrail_attestations is written only by the receipt gate; do not patch it"
        )
    actor_text = str(actor or "").strip()
    reason_text = str(reason or "").strip()
    if not actor_text or not reason_text:
        raise PolicyError("actor and reason are required for every policy update")
    if (
        len(actor_text) > MAX_ACTOR_CHARS
        or "\n" in actor_text
        or "\r" in actor_text
        or _CONTROL_CHARS.search(actor_text)
    ):
        raise PolicyError(
            f"actor must be a single line of at most {MAX_ACTOR_CHARS} characters"
        )
    if (
        len(reason_text) > MAX_REASON_CHARS
        or "\n" in reason_text
        or "\r" in reason_text
        or _CONTROL_CHARS.search(reason_text)
    ):
        raise PolicyError(
            f"reason must be a single line of at most {MAX_REASON_CHARS} characters"
        )
    try:
        json.dumps(patch, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise PolicyError("patch must be JSON-serializable") from exc

    company_enabled = _resolve_company_mode(company_mode)
    at = _iso(now)
    path = policy_path(root)
    with _locked(root):
        _recover_pending_locked(root, company_mode=company_enabled)
        current = load(root, company_mode=company_enabled)
        before_digest = _digest(current.data)
        data, relaxing = _prepare_update(
            current, patch, at, company_mode=company_enabled
        )
        # ri6 medium：这次读盘如果因为「校验器给不出结论」而回退了红队批过的放松，
        # 一次无关写入会把回退值连同被清空的存档一起固化，等于永久丢掉那次评审。
        # 只在写入**确实会丢掉它们**时拒绝：本次重新放松同一组（新回执）不受影响。
        if current.unverified_relaxations:
            still_relaxed = set(_loosened_guardrails(data))
            lost = [key for key in current.unverified_relaxations if key not in still_relaxed]
            if lost:
                raise PolicyError(
                    "refusing to persist a guardrail fallback caused by an unverifiable red-team "
                    f"receipt ({', '.join(lost)}): the verifier gave no verdict, so this read's "
                    "fallback is not proof the receipt is bad. Restore the verifier (key file or "
                    "import) and retry, or re-relax with a fresh loosened=true receipt"
                )
        # 红队第 6 轮 high #1：策略声明不是唯一事实来源，花名册里的 active_roles 才是
        # 真正在跑的岗位分配。读不到花名册就拒绝（fail closed）；只有「花名册尚未
        # 建立」（文件不存在）才等价于默认值。
        active = roster_active_models(root)
        _enforce_redteam_separation(data, active_models=active)
        dependent = _relaxation_dependencies(data, relaxing, active_models=active)
        if dependent:
            raise PolicyError(
                "refusing to relax redteam_differs_from_executor and rely on that relaxation in "
                f"the same update (conflicts: {', '.join(dependent)}); relax it in its own update "
                "with a loosened=true receipt first, then apply the dependent configuration"
            )
        receipt = (
            _check_receipt(
                redteam_receipt,
                relaxing=relaxing,
                expected={
                    "old_sha256": _review_digest(current.data),
                    "new_sha256": _review_digest(data),
                },
            )
            if "guardrails" in patch
            else None
        )
        # 放松生效的唯一凭据：把刚验过的回执存档进策略文件，读路径每次 load 复验。
        # 没有这一步，回执只管住「写」，管不住「读」——直接改文件就能绕过（ri5 high）。
        data["guardrail_attestations"] = _updated_attestations(
            current.data, data, redteam_receipt if relaxing else None
        )
        body = json.dumps(data, ensure_ascii=False, sort_keys=True, indent=1).encode()
        after_digest = _digest(data)
        txn_id = uuid.uuid4().hex
        record = {
            "ts": at,
            "action": "policy.update",
            "actor": actor_text,
            "reason": reason_text,
            "version": data["version"],
            "patch": patch,
            "guardrails_changed": "guardrails" in patch,
            "relaxed_guardrails": relaxing,
            "redteam_receipt": receipt,
            "before_sha256": before_digest,
            "after_sha256": after_digest,
            "txn_id": txn_id,
            "phase": "pending",
        }
        # 先落 pending：审计写不进去就不改文件。
        _append_jsonl(audit_path(root), record)
        try:
            outcome = _write_bytes(path, body)
        except BaseException:
            # 只有 os.replace 之前的失败会走到这里：策略文件一字节未动，
            # 所以这条 aborted 带 replaced=false（恢复逻辑据此不再按摘要翻案）。
            with contextlib.suppress(Exception):
                _append_jsonl(
                    audit_path(root),
                    {
                        "ts": at,
                        "action": "policy.update",
                        "phase": "aborted",
                        "txn_id": txn_id,
                        "before_sha256": before_digest,
                        "after_sha256": after_digest,
                        "replaced": False,
                    },
                )
            raise
        committed = {
            "ts": at,
            "action": "policy.update",
            "phase": "committed",
            "txn_id": txn_id,
            "version": data["version"],
            "before_sha256": before_digest,
            "after_sha256": after_digest,
            "replaced": True,
        }
        if outcome.warnings:
            committed["fsync_warning"] = outcome.warning
        _append_jsonl(audit_path(root), committed)
    return Policy(data, (), path, "file")


# --------------------------------------------------------------------------- #
# 读侧便利：岗位模型 + key 未到时的回退
# --------------------------------------------------------------------------- #
def _resolve_role(roles: Mapping[str, Any], role: str, available: Sequence[str] | None) -> dict[str, Any]:
    entry = roles[role]
    primary = str(entry.get("model_id") or "").strip()
    fallback = entry.get("fallback_model_id")
    fallback = str(fallback).strip() if fallback else None
    used_fallback = False
    model_id = primary
    if available is not None and primary not in set(available) and fallback:
        model_id = fallback
        used_fallback = True
    return {
        "role": role,
        "model_id": model_id,
        "requested_model_id": primary,
        "fallback_model_id": fallback,
        "reasoning_effort": entry.get("reasoning_effort", "medium"),
        "used_fallback": used_fallback,
    }


def role_plan(
    policy: Policy | Mapping[str, Any],
    role: str,
    available: Sequence[str] | None = None,
) -> dict[str, Any]:
    """把岗位策略解析成实际要调的模型。

    ``available`` 是 key 真实存在的模型 id（来自 model_roster）；主模型不在其
    中且配了 ``fallback_model_id`` 时回退，并明确标 ``used_fallback``。

    红队岗位多一道运行期独立性检查：解析后的模型（含 fallback）若与任一执行
    岗位解析后的模型相同，就换成不同家族的默认并标 ``guardrail_conflict``；
    没有可用替身时保留原模型但标 ``redteam_independent=False``，让调用方拒跑。
    这条检查在 ``redteam_differs_from_executor`` 关掉时也照算（只是不替换模型）：
    计划里会带 ``redteam_independent=False`` / ``guardrail_relaxed=True``，调用方
    据此知道红队评审是自证而不是独立评审，不会被静默放行。
    """
    data = policy.data if isinstance(policy, Policy) else policy
    roles = data.get("roles")
    if not isinstance(roles, Mapping):
        raise PolicyError("policy has no roles")
    if role not in roles:
        raise PolicyError(f"unknown role: {role}")
    if not isinstance(roles[role], Mapping):
        raise PolicyError(f"role {role} is not an object")
    if role in ("redteam", "ceo"):
        roles = dict(roles)
        if role == "redteam":
            roles[role] = {**roles[role], "model_id": redteam_pin.MODEL,
                           "reasoning_effort": redteam_pin.EFFORT, "fallback_model_id": None}
        else:
            roles[role] = {**roles[role], **ceo_pin.policy_identity()}
    plan = _resolve_role(roles, role, available)
    if role != "redteam" or not plan["model_id"]:
        return plan

    # Compatibility field means eligible, not proof of model independence.
    # Sir explicitly permits same-model/family/alias execution and review.
    plan["redteam_independent"] = True
    return plan


def load_and_resolve(
    root: Path | str, role: str, available: Sequence[str] | None = None
) -> dict[str, Any]:
    return role_plan(load(root), role, available=available)


def self_evaluate() -> dict[str, Any]:
    """静态自述：做了什么、缺什么；不读运行数据，不算验收。"""
    return {
        "module": "company_policy",
        "domain": "CEO-owned company policy: role models/effort, MoA presets, red-team gate, thinking cadence, worker concurrency, plan provider/model allowlists, model-intelligence cadence/weights, three guardrails",
        "current_version": (
            "Persists <data-root>/company/policy.json atomically; load falls back per field with "
            "WARNING and repairs a red-team/executor model collision; update validates strictly "
            "(free-text fields are single-line and length-bounded), enforces redteam_differs_from_executor, "
            "and refuses any guardrails change without a "
            "verifier-approved (HMAC + one-time consume), non-replayed, non-human-escalated "
            "red-team receipt; relaxing a baseline guardrail additionally needs loosened=true in "
            "the receipt and may not be combined with configuration that depends on the "
            "relaxation in the same update; every update appends pending+committed audit records "
            "with before/after hashes, records fsync_warning when the replace landed but the "
            "directory sync failed, and recovers/corrects interrupted transactions on the next write. "
            "Lowering guardrails.max_rounds counts as a relaxation (fewer review rounds) while raising it "
            "is stricter; the schema range, the default and the ledger's clamp all come from one constant "
            "source. load re-verifies the stored loosening receipt on every read and withdraws an "
            "unattested relaxation back to the protected value, so hand-editing policy.json cannot switch "
            "a baseline off. "
            "Carries providers.allow / models.allow plan allowlists (strict {allow: [str]} blocks that "
            "update preserves) and enforces red-team independence across both fact sources: the policy "
            "roles and the roster's active_roles, resolved to real model names, failing closed when the "
            "roster exists but cannot be read."
        ),
        "known_limitations": [
            "尚未接入运行中的秘书/CEO/思考循环：当前只是策略事实来源，改文件不会立刻改变已启动进程的行为。",
            "workers.max_parallel 缺省按 /proc/meminfo 每 2GB 一路估算（1..8），不是实测压测值；"
            "非 Linux 环境读不到内存时固定回退 2。",
            "红队回执的真假由 redteam_gate（HMAC 密钥 + 一次性账本）判定。校验器给不出结论时"
            "（缺密钥/密钥不可读/导入失败/抛异常/已用账本读不了）判 unavailable，既不是「验过」"
            "也不是「验不过」：读路径照样回退受保护值并给出 WARNING，但这份回退只对本次读取有效；"
            "校验器无结论期间，update 拒绝把该回退固化进文件（无关写入直接 PolicyError，"
            "文件字节不变），直到校验器恢复或改用新回执重新放松。未合并 ceo-redteam 分支时"
            "改 guardrails 都会被拒（这是 fail closed 而非 bug）。",
            "redteam_differs_from_executor 在写入、load 修复和 role_plan 三处执行；执行器本身若绕过"
            "role_plan 直接选模型，本模块不知道。写入门禁现在同时读策略声明与花名册 active_roles"
            "（解析成真实 model 字段，读不到花名册即拒绝），但运行期是否照 role_plan 跑仍由调用方决定。",
            "providers.allow / models.allow 只是 CEO 计划的准入白名单（由 ceo.validate_plan 消费）；"
            "它们不改变引擎实际能连哪些 provider，也不校验 provider 名在 engine-home/config.yaml"
            "里是否真的存在——写错名字只会让计划被拒，不会放宽执行面。",
            "红队独立性是可关的（设计，不是洞）：Sir 2026-10-29 定「三条底线 CEO 可以改，但改动本身"
            "要先过红队」。放松需要 redteam_gate 签发的 loosened=true 回执、requires_human 必须为假、"
            "且不得在同一次更新里使用该放松；放松之后 load() 每次 WARNING、role_plan 标 "
            "redteam_independent=False / guardrail_relaxed=True、审计留 relaxed_guardrails 与回执字段，"
            "但本模块无法阻止调用方无视这些标记继续跑。红队第 4/5 轮把这条当 high 报，"
            "按《红队已接受残余风险》#2（2026-10-30 裁决）维持设计。",
            "同进程代码可以直接给 _verifier_state 赋值替换验签器（或 monkeypatch redteam_gate）："
            "这属于已能执行任意 Python 的注入面，按《红队已接受残余风险》#1（2026-10-30 裁决）"
            "接受；防线在进程边界与 0600/0700 文件权限，不在 Python 私有变量。update() 没有 "
            "verifier 参数，_install_test_verifier 仅在 pytest + JARVIS_POLICY_TEST_VERIFIER=1 下生效。",
            "放松回执的存档绑定的是「红队评审时那份策略快照」（binding 的摘要 = 回执签过的 "
            "new_sha256），不是一次性的执行凭证：能同时读到旧 policy.json 和旧回执的人（= root）"
            "可以把一次曾被批准过的**那一组**放松原样还原回去——「原样」的判据是逐键比取值："
            "**每个放松键的当前取值必须等于签名快照（binding）里的取值**，布尔两边都是 false、"
            "max_rounds 有效值完全相等；只比放松键集合（ri7 medium 的缺口）时一张「下调 1」的"
            "回执能给任意更低的取值作证，所以集合相同但取值更松一律回退，把取值压得更松就得另要"
            "一张回执。这是「放松要过红队」"
            "这条规则允许的放松本身，不是新增通道；真正的边界仍是文件权限与进程边界。放松集合一变"
            "（多关一条 / 换成另一条 / 重新收紧），旧回执立刻失效。",
            "密钥不落盘是启发式：固定厂商格式 + 敏感键值 + URL userinfo + 自由文本限长限单行，"
            "不是完整保证；短于阈值或自定义格式的凭据仍可能写进 notes/agenda/reason。结构化密钥"
            "字段由严格 schema 拒绝；真正边界是 0600/0700 文件权限与不把 key 传给本模块。",
            "role_plan 的 available 需要调用方提供（model_roster.available_model_ids），本模块不读 key 文件。",
            "intel 段只是模型情报部的策略事实源（cadence/新鲜度/最少来源/灰度阈值/权重/媒体绑定）；"
            "本模块不抓网页、不评分、不换模，也不会校验 bindings 指向的模型是否真在花名册里——"
            "那是 model_intel 的职责；媒体功能没有运行期路由，bindings 目前只是登记。",
        ],
        "improvement_directions": [
            "接线后把 role_plan 的结果直接喂给 chat_launcher/lane，并用真实并发上限做压测校准。",
            "把 next_wake_at/agenda 接入常驻思考循环，观察实际唤醒间隔与议题命中率。",
            "为 guardrails 增加执行侧断言（非聊天任务缺红队回执直接拒跑），而不只是写入门禁。",
        ],
        "last_evaluated_at": dt.datetime.now(dt.UTC).isoformat(),
    }
