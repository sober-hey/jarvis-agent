"""公司任务账本（company.db）与本地策略读取；控制台只读 API 也在这里。

设计边界：

* 只持久化公司任务（秘书→CEO→下属步骤→红队→验收），不替代
  ``task-ledger.db``；后台工人的执行细节仍归 ``task_workers``。
* Sir 的原话不落库：``sir_text_hash`` 只存 SHA-256，``summary`` 只存字数标签。
  CEO 计划目标与步骤产出是办件内容（模型产出的、执行必需的），单独存在
  ``ceo_plan_json`` / ``steps.output_summary``，不冒充「从未落正文」。
* 每个任务有 ``owner``（进程名 + pid + 启动 id）：多进程共用 company.db 时，
  ``claim`` / ``fail_stale`` 只碰自己的任务，绝不把别的进程在办的任务判失败。
* ``origin``（web:<attempt> / email:<Message-ID>）在库级别唯一，重复入口不会建第二单。
* WAL + ``busy_timeout``，写路径有界重试；任何重试都只针对 SQLite 的
  ``locked/busy``，其余错误原样抛出，不掩盖真实故障。
* ``company/policy.json`` 缺失、损坏或字段不全时用内置默认值，绝不因为
  策略文件没写好就让整个入口不可用。策略里的模型名只是「建议」，真正的
  provider/key 由调用方（web_server 当前路由或环境变量）注入。
"""

from __future__ import annotations

try:
    from site_paths import site_path as _site_path
except ImportError:
    from packaging.site_paths import site_path as _site_path

import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

DB_NAME = "company.db"
COMPANY_DIR = "company"
POLICY_NAME = "policy.json"
DEFAULT_DATA_ROOT = _site_path("/var/lib/jarvis/loop-data")
#: ``company_policy.load`` 用这些标记说明「这份文件没被信任，交回的是默认值」。
_POLICY_REFUSALS = frozenset({"missing", "unreadable", "invalid_root", "schema_version"})
#: **白名单**：只有这些文件级状态可以按默认值继续（文件不存在 = 新装机/被清掉，
#: 没人动过手脚）。红队 ri2 medium：以前是「黑名单里有才算拒收」，``company_policy``
#: 将来新增的任何文件级拒收标记（``insecure_mode``/``symlink``…）都会默认放行，
#: 于是被拒文件里的非模型段照样被宽松合并进来。现在反过来：不认识的一律按拒收。
_POLICY_SAFE_STATES = frozenset({"missing"})
#: 字段级回退标记都长这样（``guardrails.max_rounds``）：文件本身过了强校验，只是某个
#: 字段用了默认值。带点的标记按「字段级」放行，不带点的必须是已知安全状态。
_POLICY_FIELD_PATH = re.compile(r"[a-z][a-z0-9_]*(\.[a-z0-9_]+)+")
#: 模型段与白名单段：这些字段只认 ``company_policy`` 的强校验读取结果。
_MODEL_SECTIONS = frozenset({"roles", "redteam", "models", "providers"})

LOG = logging.getLogger("jarvis.company_ledger")

STATUSES = ("triage", "planning", "running", "review", "done", "failed")
ACTIVE_STATUSES = ("triage", "planning", "running", "review")
ACTORS = ("secretary", "ceo")
VERDICTS = ("pass", "fail")

DDL = r"""
PRAGMA journal_mode=WAL;
PRAGMA busy_timeout=5000;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS tasks (
  id               TEXT PRIMARY KEY,          -- 'c-' || 12 hex
  created_at       REAL NOT NULL,
  source_channel   TEXT NOT NULL,             -- web|email|socket
  sir_text_hash    TEXT NOT NULL,             -- sha256(原始请求)，不存原话
  summary          TEXT NOT NULL,             -- 字数标签（不复制原话）
  status           TEXT NOT NULL CHECK (status IN
                     ('triage','planning','running','review','done','failed')),
  secretary_verdict TEXT NOT NULL DEFAULT '', -- 秘书 triage JSON
  ceo_plan_json    TEXT,                      -- CEO 计划 JSON
  result_summary   TEXT,                      -- 验收后的结果摘要
  cost_cny         REAL NOT NULL DEFAULT 0,
  owner            TEXT NOT NULL DEFAULT '',  -- 进程名/pid/启动 id：只认自己的任务
  origin           TEXT                       -- 入口稳定 id，库级别唯一
);
CREATE INDEX IF NOT EXISTS tasks_by_status ON tasks(status, created_at);
CREATE INDEX IF NOT EXISTS tasks_by_channel ON tasks(source_channel, created_at);

CREATE TABLE IF NOT EXISTS steps (
  id             TEXT PRIMARY KEY,            -- 's-' || 12 hex
  task_id        TEXT NOT NULL,
  role           TEXT NOT NULL,
  model          TEXT NOT NULL DEFAULT '',
  effort         TEXT NOT NULL DEFAULT '',
  moa            INTEGER NOT NULL DEFAULT 0,  -- 0/1
  status         TEXT NOT NULL,               -- ok|failed|skipped
  started_at     REAL NOT NULL,
  ended_at       REAL,
  cost_cny       REAL NOT NULL DEFAULT 0,
  output_summary TEXT NOT NULL DEFAULT '',
  step_index     INTEGER NOT NULL DEFAULT -1, -- 计划里的位置：重做时认回同一步
  round          INTEGER NOT NULL DEFAULT 0,  -- 第几轮红队复核里跑的
  artifact       TEXT NOT NULL DEFAULT ''     -- 可复用产出（上限 ARTIFACT_LIMIT）
);
CREATE INDEX IF NOT EXISTS steps_by_task ON steps(task_id, started_at);

-- 外部副作用的幂等记录：key 跨轮稳定（task_id+步骤位置），不是每轮新 key。
-- 同一个 key 只允许真正执行一次；重做时读回上次结果，不再做一遍外部动作。
-- 状态：pending（已认领、结果未知）/ done（已成功）/ released（确定没执行，可重试）。
CREATE TABLE IF NOT EXISTS effects (
  key            TEXT PRIMARY KEY,               -- '<task_id>:s<index>'
  task_id        TEXT NOT NULL,
  step_index     INTEGER NOT NULL DEFAULT -1,
  round          INTEGER NOT NULL DEFAULT 0,     -- 第一次认领它的轮次（审计用）
  started_at     REAL NOT NULL,
  done_at        REAL,
  output         TEXT NOT NULL DEFAULT '',
  released_at    REAL,                           -- 非空 = 确定没执行过，可以重新认领
  release_reason TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS effects_by_task ON effects(task_id, step_index);

CREATE TABLE IF NOT EXISTS reviews (
  id             TEXT PRIMARY KEY,            -- 'r-' || 12 hex
  task_id        TEXT NOT NULL,
  step_id        TEXT,                        -- 可空：整任务评审
  round          INTEGER NOT NULL DEFAULT 1,
  reviewer_model TEXT NOT NULL DEFAULT '',
  verdict        TEXT NOT NULL CHECK (verdict IN ('pass','fail')),
  findings_json  TEXT NOT NULL DEFAULT '[]',
  created_at     REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS reviews_by_task ON reviews(task_id, created_at);

CREATE TABLE IF NOT EXISTS decisions (
  id          TEXT PRIMARY KEY,               -- 'd-' || 12 hex
  at          REAL NOT NULL,
  actor       TEXT NOT NULL CHECK (actor IN ('secretary','ceo')),
  kind        TEXT NOT NULL,
  detail_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS decisions_by_kind ON decisions(kind, at);
"""

#: 旧库升级：``CREATE TABLE IF NOT EXISTS`` 不会给已有表加列，必须显式迁移。
MIGRATIONS = (
    ("tasks", "owner", "ALTER TABLE tasks ADD COLUMN owner TEXT NOT NULL DEFAULT ''"),
    ("tasks", "origin", "ALTER TABLE tasks ADD COLUMN origin TEXT"),
    ("steps", "step_index", "ALTER TABLE steps ADD COLUMN step_index INTEGER NOT NULL DEFAULT -1"),
    ("steps", "round", "ALTER TABLE steps ADD COLUMN round INTEGER NOT NULL DEFAULT 0"),
    ("steps", "artifact", "ALTER TABLE steps ADD COLUMN artifact TEXT NOT NULL DEFAULT ''"),
    # 副作用状态：released = 确定没执行过（可重试）；没有它，「执行前就失败」的
    # 认领会永久占着键，同一单再也办不了。
    ("effects", "released_at", "ALTER TABLE effects ADD COLUMN released_at REAL"),
    ("effects", "release_reason",
     "ALTER TABLE effects ADD COLUMN release_reason TEXT NOT NULL DEFAULT ''"),
    # P4 F4.3：取活改按优先级降序（同分再按 created_at）
    ("tasks", "priority_score", "ALTER TABLE tasks ADD COLUMN priority_score REAL NOT NULL DEFAULT 0"),
    ("tasks", "priority_reason", "ALTER TABLE tasks ADD COLUMN priority_reason TEXT NOT NULL DEFAULT ''"),
)
#: 可复用产出的上限：验收要读完整产出，但不能让一行撑爆库。
ARTIFACT_LIMIT = 8000
#: 入口 id 唯一：同一封邮件 / 同一个 web attempt 只允许一单，跨进程也成立。
ORIGIN_INDEX = (
    "CREATE UNIQUE INDEX IF NOT EXISTS tasks_origin_unique "
    "ON tasks(origin) WHERE origin IS NOT NULL AND origin<>''"
)
#: owner 上建索引（放在迁移之后：旧库还没这一列时建索引会直接失败）。
OWNER_INDEX = "CREATE INDEX IF NOT EXISTS tasks_by_owner ON tasks(owner, status)"


class OriginTaken(Exception):
    """``origin`` 已被另一单占用；``task_id`` 是已在办的那一单。"""

    def __init__(self, task_id: str) -> None:
        self.task_id = task_id
        super().__init__("origin_taken:" + str(task_id))


def migrate(db: sqlite3.Connection) -> None:
    """给旧库补列并建 origin 唯一索引；旧库里有重复 origin 时不删数据。"""
    columns: dict[str, set[str]] = {}
    for table, column, statement in MIGRATIONS:
        if table not in columns:
            columns[table] = {str(row[1]) for row in db.execute(f"PRAGMA table_info({table})")}
        if column not in columns[table]:
            db.execute(statement)
            columns[table].add(column)
    db.execute(OWNER_INDEX)
    try:
        db.execute(ORIGIN_INDEX)
    except sqlite3.IntegrityError:
        # 旧库里已有重复 origin：索引建不上，仍旧靠事务内查重（create_task_once）。
        pass


#: 缺省模型：**默认策略里的红队必须与执行模型不同家族**。策略写成同一个模型时，
#: 执行器的独立性校验会把默认红队判成自审 —— 任务要等执行完、外部副作用已经发生
#: 之后才失败。所以这些值与 ``ceo-roster`` 分支 ``company_policy.default_policy()``
#: 对齐（redteam ``glm-5.3`` / 回退 ``qwen3.8-flash``）；能 import 到 company_policy
#: 时以它为准，只有导入失败（分支未合并、``sys.path`` 里没有 packaging）才用这里的
#: 字面量。见 :func:`default_policy` 与 :func:`company_policy_module`。
DEFAULT_SECRETARY_MODEL = "deepseek-flash"
#: 秘书默认走官方端点；自己的 key 文件由 ``JARVIS_SECRETARY_KEY_FILE`` 指定。
SECRETARY_DEFAULT_BASE_URL = "https://api.deepseek.com"
SECRETARY_BASE_URL_ENV = "JARVIS_SECRETARY_BASE_URL"
SECRETARY_KEY_FILE_ENV = "JARVIS_SECRETARY_KEY_FILE"
DEFAULT_CEO_MODEL = "claude-opus-5-5"
DEFAULT_CEO_FALLBACK_MODEL = "deepseek-v4-pro"
DEFAULT_EXECUTOR_MODEL = "deepseek-v4-pro"
DEFAULT_EXECUTOR_EFFORT = "medium"
import redteam_pin
DEFAULT_REDTEAM_MODEL = redteam_pin.MODEL
DEFAULT_REDTEAM_EFFORT = redteam_pin.EFFORT
DEFAULT_REDTEAM_FALLBACK_MODEL = ""

#: 策略缺省值。只放结构与安全默认，不含任何密钥。
DEFAULT_POLICY: dict = {
    "version": 1,
    "roles": {
        "secretary": {"model_id": DEFAULT_SECRETARY_MODEL, "effort": "low"},
        "ceo": {
            "model_id": "",
            "effort": "medium",
            "fallback_model_id": None,
        },
        "executor": {"model_id": "", "effort": DEFAULT_EXECUTOR_EFFORT},
        # 红队岗位（与 company_policy 同构）：主选必须不是执行家族。
        "redteam": {
            "model_id": "",
            "effort": DEFAULT_REDTEAM_EFFORT,
            "fallback_model_id": None,
        },
    },
    # 计划里的红队配置读顶层这一段（``roles.redteam`` 只是岗位登记）。
    "redteam": {
        "model_id": "",
        "effort": DEFAULT_REDTEAM_EFFORT,
        "fallback_model_id": None,
    },
    # 计划里允许出现的模型/供应商白名单之外的取值：角色模型总是允许，其余要显式登记。
    # 红队候选也必须登记，否则 CEO 换成「独立候选」时会被白名单拒掉。
    "models": {"allow": [DEFAULT_REDTEAM_MODEL, DEFAULT_REDTEAM_FALLBACK_MODEL]},
    "providers": {"allow": []},
    "moa": {"enabled": True, "presets": []},
    "workers": {"max_parallel": 3},
    "guardrails": {
        "non_chat_needs_redteam": True,
        "ceo_self_step_requires_reason": True,
        "max_rounds": 2,  # 与 company_policy.MAX_ROUNDS_DEFAULT 同源（见 max_rounds_bounds）
    },
}

_HERE = str(Path(__file__).resolve().parent)


@contextmanager
def _siblings():
    """临时把本模块所在目录（packaging）放进 ``sys.path``。

    与 ``ceo`` / ``company_runner`` 同一写法：``web_server`` 会把自己的目录插进
    ``sys.path`` 再在收尾时弹出来，所以「能不能 import 兄弟模块」随时会变，
    用的时候现查，不在导入期缓存结论。
    """
    if _HERE in sys.path:
        yield
        return
    sys.path.insert(0, _HERE)
    try:
        yield
    finally:
        try:
            sys.path.remove(_HERE)
        except ValueError:
            pass


def company_policy_module():
    """``company_policy``（ceo-roster 分支的策略读取器）；导入失败返回 ``None``。

    两个分支各写一份缺省模型迟早会漂：r7 就是执行模型与红队都被写成
    ``deepseek-v4-pro``，默认红队被独立性校验判成自审。能 import 到就以它为准。
    """
    try:
        with _siblings():
            import company_policy  # noqa: PLC0415 - 可选依赖，用时现查
    except Exception:  # noqa: BLE001 - 分支未合并、依赖缺失都按「没有」处理
        return None
    return company_policy


def _company_policy_models(data: object) -> dict:
    """把 ``company_policy`` 的策略结构翻成本模块认识的**模型段**。

    ``company_policy`` 的 ``Policy`` 包装（``.data``）或裸 dict 都收。只翻译
    「谁能执行、谁来审」相关的字段；MoA、节奏、白名单来源等仍由本模块默认值决定。
    字段缺失/类型不对一律跳过，绝不因为对方结构变了让入口不可用。
    """
    raw = _loaded_data(data)
    if not raw:
        return {}
    roles = raw.get("roles") if isinstance(raw.get("roles"), dict) else {}
    out: dict = {}

    def take(role: str, target: str | None = None) -> None:
        entry = roles.get(role)
        if not isinstance(entry, dict):
            return
        value: dict = {}
        model_id = str(entry.get("model_id") or "").strip()
        if model_id:
            value["model_id"] = model_id
        effort = str(entry.get("reasoning_effort") or entry.get("effort") or "").strip()
        if effort:
            value["effort"] = effort
        fallback = str(entry.get("fallback_model_id") or "").strip()
        if fallback:
            value["fallback_model_id"] = fallback
        if value:
            out.setdefault("roles", {})[target or role] = value

    take("secretary")
    take("ceo")
    # 账本只有一个 executor 岗位：对齐花名册里真正干活的 worker（没有才认 executor）。
    take("worker", "executor")
    if "executor" not in out.get("roles", {}):
        take("executor")
    take("redteam")
    block = raw.get("redteam") if isinstance(raw.get("redteam"), dict) else {}
    redteam: dict = {}
    model_id = str(block.get("model_id") or "").strip()
    if model_id:
        redteam["model_id"] = model_id
    effort = str(block.get("effort") or "").strip()
    if effort:
        redteam["effort"] = effort
    allowed = block.get("candidates")
    if isinstance(allowed, (list, tuple)):
        names = [str(item).strip() for item in allowed if isinstance(item, str)]
        names = [item for item in names if item]
        if names:
            redteam["candidates"] = names
    if redteam:
        out["redteam"] = redteam
    allow = (raw.get("models") or {}).get("allow") if isinstance(raw.get("models"), dict) else None
    if isinstance(allow, (list, tuple)):
        names = [str(item).strip() for item in allow if isinstance(item, str)]
        names = [item for item in names if item]
        if names:
            out["models"] = {"allow": names}
    # provider 白名单同样以花名册为准：漏掉这段，`provider="workbuddy"` 的公司步骤
    # 会被 validate_plan 判 provider_not_allowed（WorkBuddy 步骤直接过不了计划校验）。
    providers = (raw.get("providers") or {}).get("allow") if isinstance(raw.get("providers"), dict) else None
    if isinstance(providers, (list, tuple)):
        names = [str(item).strip() for item in providers if isinstance(item, str)]
        names = [item for item in names if item]
        if names:
            out["providers"] = {"allow": names}
    return out


def _fallback_tokens(loaded: object) -> tuple[str, ...] | None:
    """``company_policy.load`` 的 ``fallbacks``：属性形态、映射形态都认。

    同一个字段有两种载体（``Policy`` 数据类 / 裸 dict）。**取不到就返回 ``None``**，
    调用方必须按「不知道这份文件有没有被拒收」处理（fail closed）—— 把「读不出来」
    当成「没拒收」，等于让接口形态变化悄悄关掉整道检查（集成本轮 medium）。
    """
    tokens = None
    if isinstance(loaded, dict):
        tokens = loaded.get("fallbacks")
    if tokens is None:
        tokens = getattr(loaded, "fallbacks", None)
    if tokens is None:
        return None
    if isinstance(tokens, str):
        return (tokens,)
    try:
        return tuple(str(item) for item in tokens)
    except TypeError:
        return None


def _loaded_data(loaded: object) -> dict:
    """``Policy`` 包装里的 ``.data``，或裸 dict 本身（``{"data": {...}}`` 也认）。"""
    data = getattr(loaded, "data", None)
    if isinstance(data, dict):
        return data
    if isinstance(loaded, dict):
        inner = loaded.get("data")
        return inner if isinstance(inner, dict) else loaded
    return {}


def _allow_block(loaded: object, key: str) -> list[str] | None:
    """强校验读取器的 ``models.allow`` / ``providers.allow``；不是名单就 ``None``。"""
    block = _loaded_data(loaded).get(key)
    allow = block.get("allow") if isinstance(block, dict) else None
    if not isinstance(allow, (list, tuple)):
        return None
    names = [str(item).strip() for item in allow if isinstance(item, str)]
    return [item for item in names if item]


def _policy_source(loaded: object) -> str:
    """``company_policy.load`` 有没有**明说**这份文件被采用了（新接口）。

    返回 ``"file"``（过了强校验、内容被采用）/ ``"defaults"``（整份退回默认值）/
    ``""``（旧接口没这个字段）。空串不再退到标记白名单：既然不知道它采信了哪份
    内容，调用方一律按拒收（fail closed，红队 ri3 low）。
    """
    value = None
    if isinstance(loaded, dict):
        value = loaded.get("source")
    if value is None:
        value = getattr(loaded, "source", None)
    if not isinstance(value, str):
        return ""
    return value.strip().lower()


def _policy_issue_roots(loaded: object) -> set[str]:
    """``company_policy`` 可能用哪些**顶层段名**报「这一段整体退回默认」。

    从读回来的数据本身取（段名就是数据里的键），再补上默认策略一定有的几段：
    这样「roles」这类裸标记是已知的字段级回退，而 ``insecure_mode`` 这种不存在的
    段名/状态名仍旧落到白名单之外 → 拒收。
    """
    roots = {str(key).strip().lower() for key in _loaded_data(loaded) if str(key).strip()}
    roots |= {"roles", "moa", "guardrails", "think", "workers", "models",
              "providers", "redteam"}
    return roots


def _unrecognised_policy_tokens(tokens: tuple[str, ...], roots: object = ()) -> str:
    """``fallbacks`` 里有没有**不认识**的文件级标记；有就返回它（= 拒收）。

    白名单口径，只认三类：

    * ``missing`` —— 已知安全的文件级状态；
    * 字段级路径（``guardrails.max_rounds``）—— 文件本身过了校验，只是某个字段用了默认值；
    * 顶层段名（``roles``/``moa``…）—— ``company_policy`` 用段名报「这一段整体退回默认」。

    其余裸标记一律拒收。黑名单口径下，``company_policy`` 将来新增的任何文件级拒收
    标记都会被当成「没拒收」，于是被拒文件的非模型段照样被宽松合并进来
    （红队 ri2 medium）。
    """
    known = {str(item).strip().lower() for item in (roots if isinstance(roots, (list, tuple, set, frozenset)) else ()) if str(item).strip()}
    for token in tokens:
        text = str(token).strip()
        if not text or text in _POLICY_SAFE_STATES:
            continue
        if _POLICY_FIELD_PATH.fullmatch(text) and text.split(".", 1)[0].lower() in known:
            # 字段级标记的首段必须是**已知顶层段名**：任意带点的 token 都放行的话，
            # 将来 ``company_policy`` 新增 ``file.symlink`` / ``permissions.insecure``
            # 这类文件级拒收标记会被当成字段级回退直接放过（红队 ri3 low）。
            continue
        if text.lower() in known:
            continue
        return text
    return ""


def _policy_reading(
    root: Path | str | None = None,
    *, company_mode: bool | None = None,
) -> tuple[dict, str, str, dict, tuple[str, ...]]:
    """用 ``company_policy`` 的强校验口径读同一份 ``company/policy.json``。

    返回 ``(模型段, 状态, 拒收原因, 归一化全文, 字段级回退标记)``；状态：

    * ``verified`` —— 文件真被读到了，并且过了它的权限/格式/schema 校验；
    * ``missing``  —— 文件不存在。这是唯一可以「按默认值继续」的拒收；
    * ``refused``  —— **文件在，但不可信**（权限不安全、坏 JSON、根不是对象、schema
      版本不符，或对方接口形态认不出）。调用方必须整份 fail closed；
    * ``absent``   —— ``company_policy`` 没合进来（分支未合并），走旧路径。

    ``fallbacks`` 无法确定时同样按 ``refused``：这条链上任何一步「不知道」都只能
    更严，不能更松。``归一化全文`` 是 ``company_policy`` 校验后的结果：字段级回退
    的字段在里面已经是默认值，调用方**只**能从这里取非模型段。
    """
    module = company_policy_module()
    if module is None:
        return {}, "absent", "company_policy_unavailable", {}, ()
    try:
        if company_mode is None:
            loaded = module.load(data_root(root))
        else:
            loaded = module.load(data_root(root), company_mode=company_mode)
    except Exception as exc:  # noqa: BLE001 - 读文件抛错 = 没读到可信文件
        return {}, "refused", "load_" + type(exc).__name__, {}, ()
    tokens = _fallback_tokens(loaded)
    if tokens is None:
        return {}, "refused", "fallbacks_unknown", {}, ()
    source = _policy_source(loaded)
    if source == "defaults":
        # company_policy 明说这份文件没被采用：只有「文件不存在」能按默认值继续。
        if "missing" in tokens:
            return {}, "missing", "missing", {}, ()
        refused = [str(token).strip() for token in tokens if str(token).strip()]
        return {}, "refused", (refused[0] if refused else "policy_not_applied"), {}, ()
    unknown = _unrecognised_policy_tokens(tokens, _policy_issue_roots(loaded))
    if unknown:
        # 白名单之外的文件级标记：按拒收（不能再靠「黑名单没命中」放行）。
        return {}, "refused", unknown, {}, ()
    if source != "file":
        # 旧接口不给 source（空串）/认不出的取值：不知道它到底采信了哪份内容，只能拒。
        # 只接受 company_policy 明说「文件过了强校验且内容被采用」（红队 ri3 low）。
        return {}, "refused", "source_" + (source or "unknown"), {}, ()
    if "missing" in tokens:
        return {}, "missing", "missing", {}, ()
    models = _company_policy_models(loaded)
    # 白名单段以强校验读取器为唯一来源：它规范出空名单就是空名单（最严），
    # 绝不让宽松读取器从同一份文件里把被拒的名单补回来。
    for key in ("models", "providers"):
        allow = _allow_block(loaded, key)
        if allow is not None:
            models[key] = {"allow": allow}
        else:
            models.pop(key, None)
    return models, "verified", "", _loaded_data(loaded), tokens


def _warn_field_fallbacks(tokens: tuple[str, ...]) -> None:
    """把每一个字段级回退逐条写进日志：配置不能静默失效（ri4 medium）。

    ``company_policy`` 用字段路径（``guardrails.max_rounds``）或段名
    （``guardrails`` = 整段退回默认）报回退。两种情况都要留痕：只写一句
    「有些字段回退了」等于让 Sir 以为 policy.json 还生效。
    """
    for token in tokens:
        text = str(token).strip()
        if not text or text in _POLICY_SAFE_STATES:
            continue
        LOG.warning(
            "policy field %s did not pass company_policy validation; it is NOT in effect "
            "(the validated default is used instead)", text)


def load_policy_checked(
    root: Path | str | None = None, *, company_mode: bool | None = None
) -> tuple[dict, str]:
    """``(策略, 拒收原因)``；拒收原因非空 = 这一单一步都不能走。

    ``company_policy`` 判定「文件不可信」时，这里交回的**只有内置默认值**：宽松
    读取器从同一份被拒文件里读到的模型段、``providers.allow`` 一个字段都不用。
    否则能写宽权限 ``policy.json`` 的低权限主体就能越过 ``company_policy`` 和关口
    自己的权限检查，决定 provider 白名单、模型白名单和红队评审模型（本轮 high）。

    文件过了强校验时，非模型段（MoA/节奏/guardrails/workers）也**只**取
    ``company_policy`` 归一化后的值：字段级回退的字段在归一化结果里已是默认值，
    绝不再从同一份文件里宽松读一遍、把被判不合法的原值合并回来（ri3 high）。
    底线参数也一样：放松底线（或调低 ``max_rounds``）必须有红队回执作证，否则
    ``company_policy.load`` 已经把该字段回退成受保护值并逐条 WARNING（ri5 high）。
    文件只读一次，也消除了两次读取之间的 TOCTOU 窗口。

    回退不等于静默（ri4 medium）：``company_policy`` 报回来的每一个字段级回退都在
    这里逐条 WARNING「该字段未生效、用的是强校验后的默认值」。schema 覆盖的运行参数
    （``guardrails.max_rounds``）校验通过就生效，不再被当成未知字段丢弃。
    """
    if company_mode is not None and type(company_mode) is not bool:
        raise ValueError("company_mode must be a boolean or None")
    models, state, reason, normalized, fallbacks = _policy_reading(
        root, company_mode=company_mode
    )
    if company_mode is True and state == "missing":
        LOG.warning("company policy is missing; explicit company mode fails closed")
        return default_policy(company_mode=True), "missing"
    if company_mode is not None:
        role_fallbacks = [
            str(token).strip() for token in fallbacks
            if str(token).strip() == "roles" or str(token).strip().startswith("roles.")
        ]
        if role_fallbacks:
            reason = role_fallbacks[0]
            LOG.warning(
                "company policy role fields were rejected (%s); company tasks must fail closed",
                ", ".join(role_fallbacks),
            )
            return default_policy(company_mode=company_mode), reason
    if state == "refused":
        LOG.warning(
            "company/policy.json was refused (%s); company tasks must fail closed, "
            "using built-in defaults only", reason)
        return default_policy(company_mode=company_mode), reason
    policy = default_policy(company_mode=company_mode)
    if state == "verified":
        # 非模型段只取强校验归一化结果；模型段取 _model 翻译结果（含 allow 白名单）。
        # ``guardrail_attestations`` 是 company_policy 自己的放松回执存档（读侧验签用），
        # 不是执行侧配置：不并进来，免得把回执原文当策略字段传给下游。
        _merge(policy, {key: value for key, value in normalized.items()
                        if key not in _MODEL_SECTIONS
                        and key != "guardrail_attestations"})
        _merge(policy, models)
        _warn_field_fallbacks(fallbacks)
        return policy, ""
    if state == "absent":
        # ``company_policy`` 不在（分支未合并/装坏）：这份文件**没人强校验过**，不能当
        # 可信内容合并进来（原来还会宽松读 roles/redteam/models，等于没人看权限）。
        # 集成登记表里 company_policy 已是 company_ledger 的依赖，absent 本身就是
        # 部署异常 —— 提醒并只用内置默认值（红队 ri2 low）。
        LOG.warning(
            "company_policy is not importable (%s); company/policy.json was NOT validated, "
            "using built-in defaults only", reason)
    return policy, ""


def load_policy(
    root: Path | str | None = None, *, company_mode: bool | None = None
) -> dict:
    """读 ``company/policy.json``；缺失/损坏/非对象一律退到默认值。

    已知字段缺项由默认值补齐；``company_policy`` 不认识的字段不会被采信（强校验
    归一化时已丢弃），所以这里不做「未知字段保留」—— 那等于给没校验的值一条生效
    通道。这里绝不读密钥文件。

    能 import ``company_policy`` 时以它的强校验结果为准（见
    :func:`load_policy_checked`）；需要知道「这份策略可信不可信」的调用方用
    ``load_policy_checked``，不要猜。
    """
    return load_policy_checked(root, company_mode=company_mode)[0]


def data_root(root: Path | str | None = None) -> Path:
    return Path(
        root
        or os.environ.get("JARVIS_DATA_ROOT")
        or DEFAULT_DATA_ROOT
    )


def db_path(root: Path | str | None = None) -> Path:
    explicit = os.environ.get("JARVIS_COMPANY_DB", "").strip()
    return Path(explicit) if explicit else data_root(root) / DB_NAME


def policy_path(root: Path | str | None = None) -> Path:
    return data_root(root) / COMPANY_DIR / POLICY_NAME


def new_task_id() -> str:
    return "c-" + uuid.uuid4().hex[:12]


def owner_pid(token: str) -> int | None:
    """owner token（``服务/pid/启动id``）里的 pid；认不出来就是 ``None``。"""
    parts = str(token or "").split("/")
    if len(parts) < 2:
        return None
    try:
        value = int(parts[1])
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def pid_alive(pid: int) -> bool:
    """这个 pid 在本机是否还活着（``kill -0``）。拿不到结论按「活着」处理。

    fail_stale 用它区分「同一服务上一个已经退出的进程」和「同一服务的另一个
    正在跑的实例」：只看服务名前缀会把后者也判死。判错方向也只影响清理时机
    （宁可不清理，也不误杀）。
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


def _label(text: str) -> str:
    """任务标签只留字数，不复制 Sir 的原话（原话的指纹另存 sir_text_hash）。"""
    clean = (text or "").strip().replace("\n", " ")
    return f"公司任务（{len(clean)} 字）"


def _copy(value):
    # 策略是纯 JSON 数据；用 JSON 往返避免调用方改到 DEFAULT_POLICY。
    return json.loads(json.dumps(value))


def default_policy(*, company_mode: bool | None = None) -> dict:
    """内置默认策略；能 import ``company_policy`` 时用它的默认模型覆盖。

    ``company_policy`` 是 ``ceo-roster`` 分支对同一份 ``company/policy.json`` 的强
    校验读取器。两个分支各写一份缺省值迟早会漂（r7 就是执行模型和红队都被写成
    ``deepseek-v4-pro``，默认红队被独立性校验判成自审），所以有它就听它的；
    import 不到才用本模块的字面量（:data:`DEFAULT_POLICY`）。
    """
    policy = _copy(DEFAULT_POLICY)
    # Company roles have no built-in assignments, including the legacy adapter.
    # Standalone redteam_gate owns its separate off-mode compatibility defaults.
    for role, entry in policy.get("roles", {}).items():
        if role != "secretary":
            entry["model_id"] = ""
            entry["fallback_model_id"] = None
    import redteam_pin
    policy["roles"].setdefault("redteam", {}).update(model_id=redteam_pin.MODEL, effort=redteam_pin.EFFORT,
        reasoning_effort=redteam_pin.EFFORT, fallback_model_id=None)
    policy["redteam"].update(redteam_pin.policy_identity())
    policy["redteam"]["fallback_model_id"] = None
    if company_mode is not None and type(company_mode) is not bool:
        raise ValueError("company_mode must be a boolean or None")
    module = company_policy_module()
    if module is not None:
        try:
            if company_mode is None:
                company_defaults = module.default_policy()
            else:
                company_defaults = module.default_policy(company_mode=company_mode)
            _merge(policy, _company_policy_models(company_defaults))
        except Exception:  # noqa: BLE001 - 对方接口变了也不能让入口不可用
            pass
    return policy


def _merge(base: dict, override: dict) -> None:
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _merge(base[key], value)
        else:
            base[key] = value


def role_setting(policy: dict, role: str, field: str, default=None):
    roles = policy.get("roles") if isinstance(policy, dict) else None
    entry = roles.get(role) if isinstance(roles, dict) else None
    if isinstance(entry, dict) and entry.get(field) not in (None, ""):
        return entry[field]
    return default


#: ``guardrails.max_rounds`` 的兜底取值域/默认值：**只有**在 ``company_policy``
#: 不可导入时才用（分支未合并、部署异常）。正常情况一律从 ``company_policy`` 读：
#: schema 的校验区间与这里的钳制范围必须是同一份常量，否则会出现「文件里 4 过了
#: 强校验、执行侧却按 3 跑」这种静默改口径（红队 ri5 medium）。
_MAX_ROUNDS_FALLBACK = (1, 5, 2)


def max_rounds_bounds() -> tuple[int, int, int]:
    """``(下界, 上界, 默认值)``；来源是 ``company_policy`` 的同名常量。

    两边共用一份常量而不是各写一遍注释：``company_policy._GUARDRAIL_INT_KEYS``
    由 ``MAX_ROUNDS_MIN``/``MAX_ROUNDS_MAX`` 拼出来，这里读的也是它们。
    """
    module = company_policy_module()
    fallback = _MAX_ROUNDS_FALLBACK
    if module is None:
        return fallback
    try:
        low = int(getattr(module, "MAX_ROUNDS_MIN", fallback[0]))
        high = int(getattr(module, "MAX_ROUNDS_MAX", fallback[1]))
        default = int(getattr(module, "MAX_ROUNDS_DEFAULT", fallback[2]))
    except (TypeError, ValueError):  # pragma: no cover - 常量被人改成非数字
        return fallback
    if low > high:
        return fallback
    return low, high, default


def max_rounds(policy: dict) -> int:
    guards = policy.get("guardrails") if isinstance(policy, dict) else None
    value = guards.get("max_rounds") if isinstance(guards, dict) else None
    low, high, default = max_rounds_bounds()
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return max(low, min(high, value))


def redteam_setting(policy: dict, field: str, default=None):
    """红队配置读顶层 ``policy["redteam"]``，再退回 ``roles.redteam``。"""
    pinned = {"model_id": redteam_pin.MODEL, "effort": redteam_pin.EFFORT,
              "reasoning_effort": redteam_pin.EFFORT, "provider": redteam_pin.PROVIDER,
              "fallback_model_id": None, "fallback": [], "candidates": []}
    if field in pinned:
        return pinned[field]
    block = policy.get("redteam") if isinstance(policy, dict) else None
    if isinstance(block, dict) and block.get(field) not in (None, ""):
        return block[field]
    return role_setting(policy, "redteam", field, default)


def _names(values) -> set[str]:
    return {str(item).strip() for item in values or []
            if isinstance(item, str) and str(item).strip()}


def allowed_models(policy: dict) -> set[str]:
    """计划里允许出现的模型：策略登记过的角色模型 + 显式 ``models.allow``。

    CEO 不能凭空指定模型名 —— 模型名直通执行引擎，是可注入的执行面。
    空集合表示策略里没有任何登记（调用方自己保证），此时不做限制。
    """
    names: set[str] = set()
    roles = policy.get("roles") if isinstance(policy, dict) else None
    for entry in (roles or {}).values() if isinstance(roles, dict) else ():
        if isinstance(entry, dict):
            names |= _names((entry.get("model_id"), entry.get("fallback_model_id")))
    names |= _names((redteam_setting(policy, "model_id", ""),))
    block = policy.get("models") if isinstance(policy, dict) else None
    if isinstance(block, dict):
        names |= _names(block.get("allow"))
    return names


def allowed_providers(policy: dict) -> set[str]:
    """计划里允许出现的 provider：只认 ``providers.allow``（空 = 只许继承引擎配置）。"""
    block = policy.get("providers") if isinstance(policy, dict) else None
    return _names(block.get("allow")) if isinstance(block, dict) else set()


# --------------------------------------------------------------------------- #
# 红队独立性（模型家族口径）
# --------------------------------------------------------------------------- #
_PROVIDER_PREFIX = re.compile(r"^[a-z0-9_.\-]+[/:]")
_DATE_SUFFIX = re.compile(r"-(?:\d{4}|\d{4}-\d{2}-\d{2})$")


def norm_model(name: object) -> str:
    """模型名的比较口径：去首尾/连续空白、忽略大小写。"""
    if not isinstance(name, str):
        name = "" if name in (None, "") else str(name)
    return " ".join(name.split()).lower()


def model_key(name: object) -> str:
    """强归一化：再去 provider 前缀、下划线、日期后缀。

    与 ``redteam_gate._model_key`` 同口径：``deepseek/deepseek-v4-pro`` 和
    ``deepseek-v4-pro-2026-10`` 都是同一个模型，写法不该改变独立性判定。
    """
    text = _PROVIDER_PREFIX.sub("", norm_model(name))
    return _DATE_SUFFIX.sub("", text.replace("_", "-"))


def model_family(name: object) -> str:
    """模型家族：``qwen3.8-max`` → ``qwen``，``deepseek-v4-pro`` → ``deepseek``。"""
    key = model_key(name)
    match = re.match(r"[a-z]+", key)
    return match.group(0) if match else key


def same_model(left: object, right: object) -> bool:
    """两个 model id 是不是同一个模型（忽略前缀/大小写/日期后缀）。"""
    first, second = model_key(left), model_key(right)
    return bool(first) and bool(second) and first == second


def same_family(left: object, right: object) -> bool:
    """两个 model id 是不是同一家族 —— 同源模型互审不算独立复核。"""
    family = model_family(left)
    return bool(family) and family == model_family(right)


def executor_models(plan: object, policy: dict | None, results: object = None) -> set[str]:
    """这份计划里下场执行的模型（策略的 executor 模型 + 每个步骤指定的模型）。

    用来判红队是否独立：一个模型审自己刚写出来的东西，不能算独立复核。

    ``results`` 给了就把每一步**实际**用的模型也算进来：WorkBuddy 步骤的计划模型
    名（``wb:space-bunny``）只是「请求」，池子可能换了号/换了模型；只按计划判
    独立性，等于用一个没真跑过的名字当证据。

    ``model_unverified`` 的结果不进集合：它带的是「未知」，不是某个模型名。把它
    当成一个普通名字会让独立性判定以为执行者是 ``unknown:wb``（谁都不是），反而
    放行 —— 未知执行模型由 ``company_runner`` 在评审前 fail closed。
    """
    names = [role_setting(policy or {}, "executor", "model_id", "")]
    steps = plan.get("steps") if isinstance(plan, dict) else None
    for step in steps if isinstance(steps, list) else []:
        if isinstance(step, dict):
            names.append(step.get("model_id"))
    for result in results if isinstance(results, (list, tuple)) else []:
        if isinstance(result, dict) and not result.get("model_unverified"):
            names.append(result.get("model_id"))
    return {item for item in (norm_model(name) for name in names) if item}


def redteam_model_chain(policy: dict) -> list[str]:
    """The owner pin is the complete chain; there is no backup."""
    return [redteam_pin.MODEL]


def independence_violation(plan: object, policy: dict | None) -> str:
    """Sir R2: company red-team may review any executor model."""
    return ""


def max_parallel(policy: dict) -> int:
    workers = policy.get("workers") if isinstance(policy, dict) else None
    value = workers.get("max_parallel") if isinstance(workers, dict) else None
    if isinstance(value, bool) or not isinstance(value, int):
        return 3
    return max(1, min(8, value))


def _workers_int(policy: dict, field: str) -> int:
    """``field`` else the legacy ``max_parallel`` else 3, clamped to 1..8."""
    workers = policy.get("workers") if isinstance(policy, dict) else None
    value = workers.get(field) if isinstance(workers, dict) else None
    if isinstance(value, bool) or not isinstance(value, int):
        value = workers.get("max_parallel") if isinstance(workers, dict) else None
    if isinstance(value, bool) or not isinstance(value, int):
        return 3
    return max(1, min(8, value))


def max_parallel_tasks(policy: dict) -> int:
    """Concurrent task tickets (D6: separate from in-ticket step parallelism)."""
    return _workers_int(policy, "max_parallel_tasks")


def max_parallel_steps(policy: dict) -> int:
    """Parallel steps inside one ticket."""
    return _workers_int(policy, "max_parallel_steps")


def _looks_locked(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def retry_bounded(action, *, attempts: int = 5, base_delay: float = 0.05):
    """对 SQLite locked/busy 做有界指数退避；其他异常立即抛出。"""
    last: BaseException | None = None
    for index in range(attempts):
        try:
            return action()
        except sqlite3.OperationalError as exc:
            last = exc
            if not _looks_locked(exc) or index == attempts - 1:
                raise
            time.sleep(base_delay * (2**index))
    raise last  # pragma: no cover - 循环必然 return 或 raise


class CompanyLedger:
    """company.db 的唯一写入点。所有公开写方法都在有界重试里执行。"""

    def __init__(self, path: Path | str | None = None, *, root: Path | str | None = None,
                 readonly: bool = False) -> None:
        self.path = Path(path) if path is not None else db_path(root)
        self.readonly = readonly
        if readonly:
            if not self.path.is_file():
                raise FileNotFoundError(self.path)
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.executescript(DDL)
            migrate(db)
            db.commit()

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=5.0)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=5000")
        try:
            yield db
        finally:
            db.close()

    def _write(self, action):
        def attempt():
            with self.connection() as db:
                # BEGIN IMMEDIATE：先拿写锁再读，保证 reserve_once 的
                # “查重→插入”跨进程原子，邮件这类不可撤回副作用不会发两遍。
                db.execute("BEGIN IMMEDIATE")
                try:
                    result = action(db)
                    db.commit()
                    return result
                except BaseException:
                    db.rollback()
                    raise

        return retry_bounded(attempt)

    # ---- 写 API ---------------------------------------------------------

    def create_task(self, source_channel: str, text: str, *, verdict: str = "",
                    summary: str = "", origin: str | None = None,
                    owner: str = "", task_id: str | None = None) -> str:
        """建一单公司任务；``origin`` 已存在时抛 ``OriginTaken``。

        ``summary`` 只接受调用方给的标签；缺省是字数标签，绝不拿原话兜底。
        """
        task_id = task_id or new_task_id()
        now = time.time()
        digest = hashlib.sha256((text or "").encode("utf-8")).hexdigest()
        short = (summary or "").strip().replace("\n", " ")[:200] or _label(text)

        def action(db):
            if origin:
                row = db.execute("SELECT id FROM tasks WHERE origin=?", (origin,)).fetchone()
                if row is not None:
                    raise OriginTaken(str(row["id"]))
            db.execute(
                "INSERT INTO tasks(id,created_at,source_channel,sir_text_hash,summary,status,"
                "secretary_verdict,owner,origin) VALUES(?,?,?,?,?,'triage',?,?,?)",
                (task_id, now, source_channel, digest, short, verdict, owner, origin or None),
            )

        self._write(action)
        return task_id

    def create_task_once(self, task_id: str, source_channel: str, text: str, *,
                         verdict: str = "", summary: str = "", origin: str = "",
                         owner: str = "") -> str:
        """同 ``create_task``，但由调用方先定 id：原话能在任务可见前就备好。"""
        created = self.create_task(
            source_channel, text, verdict=verdict, summary=summary,
            origin=origin or None, owner=owner, task_id=task_id)
        try:
            from session_registry import register_dispatch_ref
            register_dispatch_ref(None, "company_task", created)
        except Exception:
            pass  # 登记层失败不得影响开单（S1.2.x，铁律 7）
        return created

    def set_status(self, task_id: str, status: str) -> None:
        if status not in STATUSES:
            raise ValueError("invalid_company_status")
        self._write(lambda db: db.execute(
            "UPDATE tasks SET status=? WHERE id=?", (status, task_id)))

    def set_plan(self, task_id: str, plan: dict) -> None:
        payload = json.dumps(plan, ensure_ascii=False)
        self._write(lambda db: db.execute(
            "UPDATE tasks SET ceo_plan_json=? WHERE id=?", (payload, task_id)))

    def record_result(self, task_id: str, summary: str) -> None:
        self._write(lambda db: db.execute(
            "UPDATE tasks SET result_summary=? WHERE id=?", (summary, task_id)))

    def start_step(self, task_id: str, role: str, model: str = "", effort: str = "",
                   moa: bool = False, *, index: int = -1, round_: int = 0) -> str:
        step_id = "s-" + uuid.uuid4().hex[:12]
        now = time.time()

        def action(db):
            db.execute(
                "INSERT INTO steps(id,task_id,role,model,effort,moa,status,started_at,"
                "step_index,round) VALUES(?,?,?,?,?,?,'running',?,?,?)",
                (step_id, task_id, role, model or "", effort or "", int(bool(moa)), now,
                 int(index), int(round_)),
            )

        self._write(action)
        return step_id

    def finish_step(self, step_id: str, status: str, *, cost_cny: float = 0.0,
                    output_summary: str = "", artifact: str | None = None) -> None:
        if status not in ("ok", "failed", "skipped"):
            raise ValueError("invalid_step_status")
        value = max(0.0, float(cost_cny or 0.0))
        saved = (output_summary or "")[:ARTIFACT_LIMIT] if artifact is None else \
            (artifact or "")[:ARTIFACT_LIMIT]

        def action(db):
            row = db.execute("SELECT task_id FROM steps WHERE id=?", (step_id,)).fetchone()
            db.execute(
                "UPDATE steps SET status=?,ended_at=?,cost_cny=?,output_summary=?,artifact=?"
                " WHERE id=?",
                (status, time.time(), value, (output_summary or "")[:2000], saved, step_id),
            )
            if row is not None and value:
                db.execute("UPDATE tasks SET cost_cny=cost_cny+? WHERE id=?", (value, row["task_id"]))

        self._write(action)

    def step_artifacts(self, task_id: str) -> dict[int, dict]:
        """每一步最近一次成功的产出：重做时的 checkpoint（不是每轮从头再来）。"""
        with self.connection() as db:
            rows = db.execute(
                "SELECT step_index, role, artifact, round, status FROM steps"
                " WHERE task_id=? AND step_index>=0 AND status='ok'"
                " ORDER BY round, started_at, rowid",
                (task_id,),
            ).fetchall()
        latest: dict[int, dict] = {}
        for row in rows:
            latest[int(row["step_index"])] = {
                "role": str(row["role"] or ""),
                "output": str(row["artifact"] or ""),
                "index": int(row["step_index"]),
                "status": "ok",
                "round": int(row["round"] or 0),
                "reused": True,
            }
        return latest

    # ---- 外部副作用幂等键 ------------------------------------------------

    def claim_effect(self, key: str, *, task_id: str = "", step_index: int = -1,
                     round_: int = 0) -> bool:
        """认领一次外部副作用：同一个 key 只有第一个认领成功。

        key 跨轮稳定（``<task_id>:s<index>``），所以「红队驳回后重做同一步」
        拿到的是同一个 key，不会把已经发出去的邮件/已经提交的表单再做一遍。

        例外只有一种：上一轮**确定没执行**（``release_effect`` 释放过、
        ``done_at`` 仍为空）。那时键可以重新认领 —— 否则一次「提交前就失败」
        会把这一步永久锁死，同一单再也办不了。
        """
        def action(db):
            cur = db.execute(
                "INSERT OR IGNORE INTO effects(key,task_id,step_index,round,started_at)"
                " VALUES(?,?,?,?,?)",
                (str(key), str(task_id), int(step_index), int(round_), time.time()),
            )
            if cur.rowcount == 1:
                return True
            took = db.execute(
                "UPDATE effects SET released_at=NULL, release_reason='', task_id=?,"
                " step_index=?, round=?, started_at=?"
                " WHERE key=? AND done_at IS NULL AND released_at IS NOT NULL",
                (str(task_id), int(step_index), int(round_), time.time(), str(key)),
            )
            return took.rowcount == 1

        return bool(self._write(action))

    def release_effect(self, key: str, reason: str = "") -> bool:
        """确定这次外部动作**没有发生**：释放认领，允许同一键重试。

        只该在「执行器在实际动作前就确定失败」时调用（提交失败、任务根本没建成）。
        结果未知（跑了但不知道成没成）绝不能释放 —— 那会把可能已经发出去的邮件
        再发一遍；那种键就该一直留着等人工核对。
        """
        def action(db):
            cur = db.execute(
                "UPDATE effects SET released_at=?, release_reason=?"
                " WHERE key=? AND done_at IS NULL AND released_at IS NULL",
                (time.time(), str(reason or "")[:200], str(key)),
            )
            return cur.rowcount == 1

        return bool(self._write(action))

    def finish_effect(self, key: str, output: str = "") -> None:
        self._write(lambda db: db.execute(
            "UPDATE effects SET done_at=?, output=?, released_at=NULL, release_reason=''"
            " WHERE key=?",
            (time.time(), (output or "")[:ARTIFACT_LIMIT], str(key))))

    def effect(self, key: str) -> dict | None:
        """读幂等记录。

        ``state`` 三档：``done``（已成功，``output`` 是上次结果）/ ``pending``
        （认领了但结果未知）/ ``released``（确定没执行过，可重试）。
        ``done`` 兼容旧调用方。
        """
        with self.connection() as db:
            row = db.execute(
                "SELECT key, task_id, step_index, round, started_at, done_at, output,"
                " released_at, release_reason FROM effects WHERE key=?",
                (str(key),),
            ).fetchone()
        if row is None:
            return None
        done = row["done_at"] is not None
        released = row["released_at"] is not None
        return {"key": row["key"], "task_id": row["task_id"],
                "step_index": int(row["step_index"]), "round": int(row["round"] or 0),
                "done": done, "output": str(row["output"] or ""),
                "released": bool(released and not done),
                "release_reason": str(row["release_reason"] or ""),
                "state": "done" if done else ("released" if released else "pending")}

    def add_review(self, task_id: str, step_id: str | None, round_: int,
                   reviewer_model: str, verdict: str, findings) -> str:
        if verdict not in VERDICTS:
            raise ValueError("invalid_review_verdict")
        review_id = "r-" + uuid.uuid4().hex[:12]
        payload = json.dumps(findings if findings is not None else [], ensure_ascii=False)

        def action(db):
            db.execute(
                "INSERT INTO reviews(id,task_id,step_id,round,reviewer_model,verdict,findings_json,created_at)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (review_id, task_id, step_id, int(round_), reviewer_model or "", verdict,
                 payload, time.time()),
            )

        self._write(action)
        return review_id

    def decide(self, actor: str, kind: str, detail: dict | None = None) -> str:
        if actor not in ACTORS:
            raise ValueError("invalid_decision_actor")
        decision_id = "d-" + uuid.uuid4().hex[:12]
        payload = json.dumps(detail or {}, ensure_ascii=False)

        def action(db):
            db.execute(
                "INSERT INTO decisions(id,at,actor,kind,detail_json) VALUES(?,?,?,?,?)",
                (decision_id, time.time(), actor, kind, payload),
            )

        self._write(action)
        return decision_id

    def reserve_once(self, task_id: str, kind: str, detail: dict | None = None) -> str | None:
        """同一 task 的同一 kind 只允许成功一次（邮件外发等不可撤回副作用）。"""
        decision_id = "d-" + uuid.uuid4().hex[:12]
        payload = json.dumps({**(detail or {}), "task_id": task_id}, ensure_ascii=False)

        def action(db):
            exists = db.execute(
                "SELECT 1 FROM decisions WHERE kind=? AND json_extract(detail_json,'$.task_id')=? LIMIT 1",
                (kind, task_id),
            ).fetchone()
            if exists:
                return None
            db.execute(
                "INSERT INTO decisions(id,at,actor,kind,detail_json) VALUES(?,?,'ceo',?,?)",
                (decision_id, time.time(), kind, payload),
            )
            return decision_id

        return self._write(action)

    # ---- 读 API（控制台） ----------------------------------------------

    def get_task(self, task_id: str):
        with self.connection() as db:
            row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        return dict(row) if row else None

    def list_tasks(self, limit: int = 50, status: str | None = None) -> list[dict]:
        limit = max(1, min(500, int(limit)))
        query = "SELECT * FROM tasks"
        args: tuple = ()
        if status:
            if status not in STATUSES:
                raise ValueError("invalid_company_status")
            query += " WHERE status=?"
            args = (status,)
        query += " ORDER BY created_at DESC LIMIT ?"
        with self.connection() as db:
            rows = db.execute(query, args + (limit,)).fetchall()
        return [dict(row) for row in rows]

    def task_detail(self, task_id: str) -> dict | None:
        task = self.get_task(task_id)
        if task is None:
            return None
        with self.connection() as db:
            steps = [dict(r) for r in db.execute(
                "SELECT * FROM steps WHERE task_id=? ORDER BY started_at,rowid", (task_id,))]
            reviews = [dict(r) for r in db.execute(
                "SELECT * FROM reviews WHERE task_id=? ORDER BY created_at,rowid", (task_id,))]
            decisions = [dict(r) for r in db.execute(
                "SELECT * FROM decisions WHERE json_extract(detail_json,'$.task_id')=? "
                "ORDER BY at,rowid", (task_id,))]
        for row in reviews:
            try:
                row["findings"] = json.loads(row.pop("findings_json"))
            except ValueError:
                row["findings"] = []
        for row in decisions:
            try:
                row["detail"] = json.loads(row.pop("detail_json"))
            except ValueError:
                row["detail"] = {}
        return {"task": task, "steps": steps, "reviews": reviews, "decisions": decisions}

    def active_task(self) -> dict | None:
        with self.connection() as db:
            row = db.execute(
                "SELECT * FROM tasks WHERE status IN ('triage','planning','running','review')"
                " ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
        return dict(row) if row else None

    def task_for_origin(self, origin: str) -> dict | None:
        """按入口稳定 id（web:<attempt_id>/email:<uid>）找回已建的公司任务。"""
        if not origin:
            return None
        with self.connection() as db:
            row = db.execute(
                "SELECT * FROM tasks WHERE origin=? ORDER BY created_at DESC LIMIT 1",
                (origin,),
            ).fetchone()
            if row is None:
                # 旧版本只把 origin 写在 secretary_verdict 里：读旧账仍然要能认出来。
                row = db.execute(
                    "SELECT * FROM tasks WHERE json_valid(secretary_verdict)"
                    " AND json_extract(secretary_verdict,'$.origin')=?"
                    " ORDER BY created_at DESC LIMIT 1",
                    (origin,),
                ).fetchone()
        return dict(row) if row else None

    def pending(self, limit: int = 10, *, owner: str = "") -> list[dict]:
        """只返回本进程名下的待办：多进程共用 company.db 时互相不抢。"""
        with self.connection() as db:
            rows = db.execute(
                "SELECT * FROM tasks WHERE status='triage' AND owner=? ORDER BY priority_score DESC, created_at LIMIT ?",
                (owner, max(1, min(100, limit))),
            ).fetchall()
        return [dict(row) for row in rows]

    def claim(self, task_id: str, *, owner: str = "") -> bool:
        """把 triage 原子认领为 planning（只认自己 owner 的任务）。"""
        def action(db):
            cur = db.execute(
                "UPDATE tasks SET status='planning' WHERE id=? AND status='triage' AND owner=?",
                (task_id, owner))
            return cur.rowcount == 1

        return bool(self._write(action))

    def fail_stale(self, *, owner: str = "", service: str = "", alive: object = None) -> int:
        """启动时把本服务上一次已经退出的进程留下的在办任务标失败，不重跑。

        ``owner`` 是本次启动的实例 id；``service`` 是稳定的服务名。

        **只按服务名前缀判死是不够的**：同一服务可能有多个实例同时在跑
        （滚动重启、worker＋面板各起一份），前缀一样但都活着，把它们正在办的
        任务标失败就是误杀。所以每个候选都要过存活判定 ``alive``（默认
        ``pid_alive``，读 owner token 里的 pid）：pid 还活着的一律不碰。
        认不出 pid 的旧 token 才退回「前缀即本服务遗留」的老规则。
        """
        check = alive if callable(alive) else pid_alive

        def action(db):
            rows = db.execute(
                "SELECT id, owner FROM tasks WHERE status IN ('planning','running','review')"
            ).fetchall()
            targets: list[str] = []
            for row in rows:
                token = str(row["owner"] or "")
                if token == owner:
                    # 本实例自己的 token：只可能是上一轮同名实例没退干净，按遗留处理。
                    targets.append(row["id"])
                    continue
                # 别的服务、以及旧版本的无主行（owner=''）都不归这里管：
                # 无主 triage 由 retire_unowned 明确标失败。
                if not token or not service or not token.startswith(service + "/"):
                    continue
                pid = owner_pid(token)
                if pid is not None and check(pid):
                    # 同一服务的另一个实例还在跑：不许判失败。
                    continue
                targets.append(row["id"])
            if not targets:
                return 0
            marks = ",".join("?" for _ in targets)
            cur = db.execute(
                "UPDATE tasks SET status='failed',"
                "result_summary=COALESCE(result_summary,'服务重启，该任务未完成；未自动重跑。')"
                f" WHERE id IN ({marks}) AND status IN ('planning','running','review')",
                tuple(targets),
            )
            return cur.rowcount

        return int(self._write(action))

    def retire_unowned(self) -> int:
        """旧版本留下的无主 triage 任务：不抢、不重跑，明确标失败并留话。"""
        def action(db):
            cur = db.execute(
                "UPDATE tasks SET status='failed',"
                "result_summary=COALESCE(result_summary,"
                "'旧版本遗留的无主任务，未自动重跑；需要请 Sir 再说一次。')"
                " WHERE status='triage' AND owner=''")
            return cur.rowcount

        return int(self._write(action))

    def release_once(self, task_id: str, kind: str) -> None:
        """撤回一次 ``reserve_once`` 占位（投递失败、需要下一轮重试时用）。"""
        def action(db):
            db.execute(
                "DELETE FROM decisions WHERE kind=? AND json_extract(detail_json,'$.task_id')=?",
                (kind, task_id))

        self._write(action)

    def delivery_failed(self, limit: int = 10, *, include_email: bool = False) -> list[dict]:
        """投递失败过、还没投递成功、且不是邮件出口的任务（邮件默认归 mail_bridge）。

        ``include_email=True`` 给「注入了自己投递器」的服务用：那时 email 也由
        ``CompanyService._deliver_text`` 投递，失败同样要能重投。
        """
        clause = "" if include_email else " AND source_channel<>'email'"
        with self.connection() as db:
            rows = db.execute(
                "SELECT * FROM tasks WHERE status IN ('done','failed')"
                + clause
                + " AND result_summary IS NOT NULL AND result_summary<>''"
                " AND EXISTS (SELECT 1 FROM decisions d WHERE d.kind='delivery_failed'"
                "   AND json_extract(d.detail_json,'$.task_id')=tasks.id)"
                " AND NOT EXISTS (SELECT 1 FROM decisions d WHERE d.kind='delivered'"
                "   AND json_extract(d.detail_json,'$.task_id')=tasks.id)"
                " ORDER BY created_at LIMIT ?",
                (max(1, min(100, limit)),),
            ).fetchall()
        return [dict(row) for row in rows]

    def email_target(self, task_id: str) -> dict | None:
        with self.connection() as db:
            row = db.execute(
                "SELECT detail_json FROM decisions WHERE kind='email_target'"
                " AND json_extract(detail_json,'$.task_id')=? ORDER BY at DESC LIMIT 1",
                (task_id,),
            ).fetchone()
        if row is None:
            return None
        try:
            return json.loads(row["detail_json"])
        except ValueError:
            return None

    def undelivered_email(self, limit: int = 10) -> list[dict]:
        with self.connection() as db:
            rows = db.execute(
                "SELECT * FROM tasks WHERE source_channel='email' AND status IN ('done','failed')"
                " AND result_summary IS NOT NULL AND result_summary<>''"
                " AND NOT EXISTS (SELECT 1 FROM decisions d WHERE d.kind='email_sent'"
                "   AND json_extract(d.detail_json,'$.task_id')=tasks.id)"
                " ORDER BY created_at LIMIT ?",
                (max(1, min(100, limit)),),
            ).fetchall()
        return [dict(row) for row in rows]


def open_ledger(root: Path | str | None = None, *, readonly: bool = False) -> "CompanyLedger":
    """控制台/入口的便捷入口；路径仍由数据根或 ``JARVIS_COMPANY_DB`` 决定。"""
    return CompanyLedger(root=root, readonly=readonly)


def _read_key_file(path: str) -> str:
    """读密钥文件；读不到就当没有。内容只进内存，绝不打印、绝不写日志。"""
    if not path:
        return ""
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError, ValueError):
        return ""


def model_endpoint(route: dict | None = None) -> dict | None:
    """秘书/CEO 的 HTTP 端点：优先用调用方的当前路由，其次环境变量。

    返回 ``{"base_url", "api_key", "api_mode", "headers"}`` 或 ``None``。密钥只在
    内存中传递，不写日志、不落盘；``None`` 时秘书按保守策略把事转给 CEO。
    ``api_mode``/``headers`` 让 Anthropic Messages 线路（77api Claude）与 OpenAI
    兼容线路共用同一个出口；缺省是 ``chat_completions`` 且无自定义头。
    """

    def _extras(source: dict, *, env_default: bool) -> dict:
        # 显式 route 有自己的协议：缺 api_mode 就是 chat_completions，**不能**被
        # JARVIS_COMPANY_API_MODE 覆盖（否则一条 OpenAI 线路会被当成 Anthropic 发）。
        # 只有环境端点（没有 route 可用）才允许环境变量给协议与头。
        mode = str(
            source.get("api_mode")
            or (os.environ.get("JARVIS_COMPANY_API_MODE") if env_default else "")
            or "chat_completions"
        ).strip() or "chat_completions"
        raw_headers = source.get("headers")
        headers = dict(raw_headers) if isinstance(raw_headers, dict) else {}
        return {"api_mode": mode, "headers": headers}

    if isinstance(route, dict):
        base_url = str(route.get("base_url") or "").strip()
        api_key = str(route.get("api_key") or "").strip()
        if base_url and api_key:
            return {"base_url": base_url, "api_key": api_key, **_extras(route, env_default=False)}
    base_url = os.environ.get("JARVIS_COMPANY_BASE_URL", "").strip()
    api_key = os.environ.get("JARVIS_COMPANY_API_KEY", "").strip()
    key_file = ""
    if not api_key:
        key_file = os.environ.get("JARVIS_COMPANY_KEY_FILE", "").strip()
        if key_file:
            api_key = _read_key_file(key_file)
    if base_url and api_key:
        endpoint = {"base_url": base_url, "api_key": api_key, **_extras({}, env_default=True)}
        # 只有 key 真的来自文件时才带上路径：CEO 侧据此判定 1.0/0.95 线路
        # （红队 rc2 medium：095 key 不能被当成直连；API_KEY 覆盖时路径不代表实际 key）。
        if key_file:
            endpoint["key_file"] = key_file
        return endpoint
    return None


def secretary_endpoint(route: dict | None = None, *, allow_fallback: bool = True) -> dict | None:
    """秘书自己的线路：配置了专线文件就只读该文件，不跟调用方当前路由。

    公司模式可在完全未配置专线时保留历史调用方线路回退；配置过专线但不可用时
    一律拒绝回退。工作台传 ``allow_fallback=False``，保证只使用秘书专线。
    """
    key_file = os.environ.get(SECRETARY_KEY_FILE_ENV, "").strip()
    if key_file:
        api_key = _read_key_file(key_file)
        if not api_key:
            return None
        base_url = (os.environ.get(SECRETARY_BASE_URL_ENV, "").strip()
                    or SECRETARY_DEFAULT_BASE_URL)
        return {"base_url": base_url, "api_key": api_key,
                "api_mode": "chat_completions", "headers": {}}
    if not allow_fallback:
        return None
    return model_endpoint(route)


def self_evaluate() -> dict[str, object]:
    """注册表自检：只核对离线不变量，不建库、不读策略文件、不调模型。"""
    statuses_ok = set(STATUSES) == {
        "triage", "planning", "running", "review", "done", "failed"}
    policy = default_policy()
    with _siblings():
        import company_policy
    import ceo_pin
    company_on = company_policy.company_on()
    # 2026-11-22 Sir 令：CEO 身份与备用都来自所有者钉（ceo_pin），不再随公司口子变。
    expected_ceo = (ceo_pin.MODEL, ceo_pin.FALLBACK_MODEL)
    policy_ok = (
        role_setting(policy, "secretary", "model_id") == DEFAULT_SECRETARY_MODEL
        and (role_setting(policy, "ceo", "model_id") or "",
             role_setting(policy, "ceo", "fallback_model_id") or "") == expected_ceo
        and max_rounds(policy) >= 1
    )
    schema_ok = all(
        f"CREATE TABLE IF NOT EXISTS {name}" in DDL
        for name in ("tasks", "steps", "reviews", "decisions", "effects")
    )
    migrated = {(table, name) for table, name, _statement in MIGRATIONS}
    # 默认策略必须自证独立：执行模型与红队同模型/同家族时，默认公司任务会执行完
    # 才被独立性校验拒掉（外部副作用已经发生）。这条不变量不能靠人工记。
    default_plan = {"steps": [{"model_id": DEFAULT_EXECUTOR_MODEL}],
                    "redteam": {"model_id": redteam_setting(policy, "model_id", "")}}
    same_model_plan = {"steps": [{"model_id": DEFAULT_EXECUTOR_MODEL}],
                       "redteam": {"model_id": DEFAULT_EXECUTOR_MODEL}}
    guard_ok = (
        "owner" in DDL and "origin" in DDL
        and all(pair in migrated for pair in (
            ("tasks", "owner"), ("tasks", "origin"),
            ("steps", "step_index"), ("steps", "round"), ("steps", "artifact")))
        and redteam_setting(policy, "model_id") == redteam_pin.MODEL
        and not redteam_setting(policy, "fallback_model_id")
        and allowed_models(policy) >= {"deepseek-flash", "claude-opus-5-5",
                                       DEFAULT_EXECUTOR_MODEL, DEFAULT_REDTEAM_MODEL,
                                       }
        and independence_violation(default_plan, policy) == ""
        and independence_violation(same_model_plan, policy) == ""
    )
    return {
        "ok": bool(statuses_ok and policy_ok and schema_ok and guard_ok),
        "checks": 4,
        "statuses": statuses_ok,
        "policy": policy_ok,
        "schema": schema_ok,
        "guardrails": guard_ok,
    }
