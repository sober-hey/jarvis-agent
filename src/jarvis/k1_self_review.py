"""K1 r4：JARVIS 自审关口——确定性规则分级 + 独立模型复核。

审批方是 JARVIS 自己，不是 Sir。规则先判定三档（auto / self_review / deny），
只有 self_review 才会去调另一次独立模型复核；复核失败/超时/输出不合法一律
defer（不执行），任何情况下都不当作 approve。

本模块做规则分级 + OpenAI 兼容复核。候选由模型登记表的 review 任务分配，
凭据按该行 key_path 安全读取且仅存内存；不写凭据、不执行动作。

    JARVIS_K1_REVIEW_MODELS     显式覆盖候选链；无缺省模型
    JARVIS_K1_REVIEW_TIMEOUT_SECONDS
    JARVIS_K1_RESTART_UNITS     restart-unit 白名单，逗号分隔

测试一律打假 HTTP 服务（本机 http.server），不打真实网络。
"""

from __future__ import annotations

try:
    from site_paths import site_path as _site_path
except ImportError:
    from packaging.site_paths import site_path as _site_path

import json
import os
import re
import stat
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

TIER_AUTO = "auto"
TIER_SELF_REVIEW = "self_review"
TIER_DENY = "deny"
TIERS = (TIER_AUTO, TIER_SELF_REVIEW, TIER_DENY)

DECISION_APPROVE = "approve"
DECISION_REJECT = "reject"
DECISION_DEFER = "defer"
REVIEW_DECISIONS = (DECISION_APPROVE, DECISION_REJECT, DECISION_DEFER)
# 复核失败（连不上/超时/回包非法）时的统一结论。必须是 defer——绝不 fail-open。
# 负控测试会把这里改成 DECISION_APPROVE，对应用例必须转红。
ON_REVIEW_FAILURE = DECISION_DEFER

REVIEW_MODELS_ENV = "JARVIS_K1_REVIEW_MODELS"
REVIEW_TIMEOUT_ENV = "JARVIS_K1_REVIEW_TIMEOUT_SECONDS"
RESTART_UNITS_ENV = "JARVIS_K1_RESTART_UNITS"
MODEL_VENDORS_PATH = Path(_site_path("/opt/jarvis/deploy/model_vendors.json"))
MODEL_VENDORS_TRUST_ROOT = Path(_site_path("/opt/jarvis"))


# 服务器部署（Linux，/opt/jarvis 由 root 安装）清单必须归 root；本机部署是
# macOS 上整棵树归运行用户、没有 root 拥有的目录，此时可信属主才是运行用户。
# 判据同时要求平台为 macOS（不可由环境变量伪造）与 JARVIS_BASE 已设；服务器即使
# 设了 JARVIS_BASE 仍只认 root。其余校验（不跟随符号链接、组/其他不可写、必须在
# 可信根内）不变。
def _vendor_owner_uid(
    environ: Mapping[str, str] | None = None, *, platform: str | None = None
) -> int:
    import sys

    env = os.environ if environ is None else environ
    host = sys.platform if platform is None else platform
    return os.getuid() if host == "darwin" and env.get("JARVIS_BASE") else 0


MODEL_VENDORS_OWNER_UID = _vendor_owner_uid()

DEFAULT_RESTART_UNITS: tuple[str, ...] = ("jarvis-daemon", "jarvis-web", "nginx", "postgresql")
DEFAULT_REVIEW_TIMEOUT_S = 20.0

# Only these outcomes prove the action never ran. Replay does not: it says the
# review was replayed, not that the original attempt was unexecuted.
_PROVEN_NOT_EXECUTED = frozenset({"denied", "superseded"})

# 写这些目录属于系统区，规则直接拒，不进模型复核。
SYSTEM_DIRS: tuple[str, ...] = (
    "/etc",
    "/usr",
    "/bin",
    "/sbin",
    "/boot",
    "/sys",
    "/proc",
    "/dev",
    "/lib",
    "/lib64",
    "/root",
)

# 已知的 system.maintain 子命令；未登记的一律 deny（fail-closed）。
KNOWN_MAINTAIN_COMMANDS = frozenset(
    {"check", "disk-report", "disk-guard", "restart-unit", "kernel-update", "security-update"}
)
# 只读/只写自家产物的体检类命令：白名单服务的检查属于低风险。
AUTO_MAINTAIN_COMMANDS = frozenset({"check", "disk-report", "disk-guard"})

# 不可撤回动作：执行前先落 planned，执行后 committed/failed，结果未知不自动重做。
IRREVERSIBLE_OPERATIONS = frozenset(
    {
        "k0.system.maintain.restart-unit",
        "k0.system.maintain.kernel-update",
        "k0.system.maintain.security-update",
        "k0.sandbox.exec.network",
        "k0.web.fetch",
        "k0.device.command",
    }
)

#: 不可撤回动作里，**真正**必须 Sir 一次性批复的那部分。
#:
#: 与 ``IRREVERSIBLE_OPERATIONS`` 刻意不同：``k0.web.fetch`` 虽然“读过就收不回”，
#: 但它只读、不改任何状态，每抓一次网页都要 Sir 回一封邮件是不可接受的噪声。
#: 这里只留下会动到生产状态或外部设备的动作（2026-11-22 Sir：可反悔的 CEO 自己签，
#: 不可反悔的才找他）。
SIR_ESCALATION_OPERATIONS = frozenset(
    {
        "k0.system.maintain.restart-unit",
        "k0.system.maintain.kernel-update",
        "k0.system.maintain.security-update",
        "k0.sandbox.exec.network",
        "k0.device.command",
    }
)


def requires_sir_approval(operation_type: str) -> bool:
    return operation_type in SIR_ESCALATION_OPERATIONS


MAX_REVIEW_RAW_CHARS = 2000
MAX_REASON_CHARS = 500
MAX_PARAM_VALUE_CHARS = 400


@dataclass(frozen=True, slots=True)
class Grade:
    """一次规则分级的结果。"""

    tier: str
    rule: str
    reason: str


def restart_unit_whitelist(environ: Mapping[str, str] | None = None) -> tuple[str, ...]:
    env = os.environ if environ is None else environ
    raw = env.get(RESTART_UNITS_ENV)
    if raw is None:
        return DEFAULT_RESTART_UNITS
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _in_system_dir(path_value: str) -> bool:
    candidate = path_value.strip()
    if not candidate.startswith("/"):
        return False
    normalised = os.path.normpath(candidate)
    for root in SYSTEM_DIRS:
        if normalised == root or normalised.startswith(root + "/"):
            return True
    return False


def classify(
    task_kind: str,
    params: Mapping[str, Any],
    *,
    risk: str,
    operation_type: str,
    network: bool = False,
    environ: Mapping[str, str] | None = None,
) -> Grade:
    """确定性规则在前：先 deny，再 auto，其余一律 self_review。

    纯函数（除环境变量白名单），不 IO、不调模型。未知一律 fail-closed 到
    self_review，绝不静默放行。
    """
    values = dict(params or {})

    # -- deny ---------------------------------------------------------
    if operation_type == "k0.system.maintain.restart-unit":
        unit = str(values.get("unit", "")).strip()
        whitelist = restart_unit_whitelist(environ)
        if unit not in whitelist:
            return Grade(
                TIER_DENY,
                "restart_unit_not_whitelisted",
                f"unit={unit or '(empty)'} 不在白名单 {list(whitelist)}",
            )
    if task_kind == "system.maintain":
        command = str(values.get("command", "")).strip()
        if command not in KNOWN_MAINTAIN_COMMANDS:
            return Grade(
                TIER_DENY,
                "unknown_maintain_command",
                f"未登记的 system.maintain 子命令：{command or '(empty)'}",
            )
    if task_kind == "workspace.write":
        path = str(values.get("path", ""))
        if _in_system_dir(path):
            return Grade(
                TIER_DENY,
                "write_system_dir",
                f"写入系统目录被规则拒绝：{os.path.normpath(path)}",
            )

    # -- auto ---------------------------------------------------------
    if risk == "LOW":
        return Grade(TIER_AUTO, "risk_low", f"{operation_type} 分级为 LOW")
    if operation_type == "k0.workspace.write":
        return Grade(TIER_AUTO, "write_inside_authorized_root", "授权根内写入")
    if task_kind == "system.maintain" and str(values.get("command", "")) in AUTO_MAINTAIN_COMMANDS:
        return Grade(TIER_AUTO, "whitelisted_maintenance", "白名单体检类维护命令")

    # -- self_review（其余全部） --------------------------------------
    rule = "high_risk_operation"
    if operation_type == "k0.workspace.write.outside_root":
        rule = "write_outside_authorized_root"
    elif operation_type == "k0.sandbox.exec.network":
        rule = "sandbox_with_network"
    elif operation_type.startswith("k0.system.maintain."):
        rule = "system_change"
    elif risk == "HIGH":
        rule = "high_risk_operation"
    else:
        rule = "unclassified_fail_closed"
    return Grade(TIER_SELF_REVIEW, rule, f"{operation_type} 分级为 {risk}，需独立模型复核")


def is_irreversible(operation_type: str) -> bool:
    return operation_type in IRREVERSIBLE_OPERATIONS


@dataclass(frozen=True, slots=True)
class ReviewOutcome:
    """复核结论。decision 只有 approve/reject/defer 三种，绝不缺省 approve。"""

    decision: str
    reason: str
    model: str | None = None
    raw: str = ""
    attempts: tuple[dict[str, Any], ...] = field(default=())

    def as_event(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "reason": self.reason[:MAX_REASON_CHARS],
            "model": self.model,
            "raw_sha16": _sha16(self.raw) if self.raw else None,
            "raw_chars": len(self.raw),
            "attempts": [dict(item) for item in self.attempts],
        }


def _sha16(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def compact_params(params: Mapping[str, Any]) -> dict[str, Any]:
    """把参数压到可安全送进复核提示的形态：超长值只留摘要。"""

    compact: dict[str, Any] = {}
    for key, value in dict(params or {}).items():
        name = str(key)
        if isinstance(value, str) and len(value) > MAX_PARAM_VALUE_CHARS:
            compact[name] = {
                "sha16": _sha16(value),
                "chars": len(value),
                "head": value[:80],
            }
        else:
            compact[name] = value
    return compact


def build_messages(
    *,
    task_kind: str,
    params: Mapping[str, Any],
    grade: Grade,
    risk: str,
    operation_type: str,
    irreversible: bool,
    recent: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...] = (),
) -> list[dict[str, str]]:
    """复核提示只给：任务、参数、分级理由、最近同类任务结果。"""

    system = (
        "你是 JARVIS 的第二道审批关口。你只能根据给出的事实判断是否放行这一个动作，"
        "不执行、不寒暄、不解释格式。只输出一个 JSON 对象："
        '{"decision":"approve|reject|defer","reason":"不超过80字的中文理由"}。'
        "approve 仅当影响面已受控且失败可恢复；不确定、信息不足或风险不可逆时一律 defer。"
        "历史 outcome=unknown 表示可能已执行，不得按未执行或零次处理，也不得据此自动重发。"
    )
    payload = {
        "task": {"kind": task_kind, "params": compact_params(params)},
        "grading": {
            "tier": grade.tier,
            "rule": grade.rule,
            "reason": grade.reason,
            "risk": risk,
            "operation_type": operation_type,
            "irreversible": bool(irreversible),
        },
        "recent_same_kind": [dict(item) for item in recent],
        # Count uncertainty conservatively, never as a proven non-execution.
        # Replay says nothing about the original run. This is the bounded
        # recent-history window, not a lifetime total.
        "execution_accounting": {
            "possibly_executed": sum(
                item.get("outcome") not in _PROVEN_NOT_EXECUTED for item in recent
            ),
            "proven_not_executed": sum(
                item.get("outcome") in _PROVEN_NOT_EXECUTED for item in recent
            ),
            "unknown": sum(item.get("outcome") == "unknown" for item in recent),
            "scope": "recent_same_kind",
        },
    }
    return [
        {"role": "system", "content": system},
        {
            "role": "user",
            "content": json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str),
        },
    ]


_FENCE = re.compile(r"^```[a-zA-Z0-9_-]*\s*\n?(?P<body>.*?)\n?```$", re.DOTALL)


def parse_reply(text: str) -> dict[str, str] | None:
    """严格解析复核回包；不合法一律返回 None（调用方按 defer 处理）。"""

    raw = (text or "").strip()
    fenced = _FENCE.match(raw)
    if fenced:
        raw = fenced.group("body").strip()
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None
    decision = parsed.get("decision")
    if not isinstance(decision, str) or decision.strip().lower() not in REVIEW_DECISIONS:
        return None
    reason = parsed.get("reason", "")
    if not isinstance(reason, str):
        return None
    return {"decision": decision.strip().lower(), "reason": reason.strip()[:MAX_REASON_CHARS]}


class ReviewClient:
    """OpenAI 兼容 chat/completions 复核客户端（只用标准库）。"""

    def __init__(
        self,
        *,
        base_url: str,
        models: tuple[str, ...] = (),
        proposer_model: str = "",
        api_key: str = "",
        routes: Mapping[str, Mapping[str, Any]] | None = None,
        timeout_s: float = DEFAULT_REVIEW_TIMEOUT_S,
        opener: Callable[..., Any] | None = None,
        identity_resolver: Callable[
            [],
            tuple[
                str,
                Mapping[str, Mapping[str, Any]],
                Mapping[str, Mapping[str, Any]],
                Mapping[str, Mapping[str, Any]],
                tuple[str, ...],
            ],
        ]
        | None = None,
        vendor_rules: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        self.base_url = (base_url or "").strip().rstrip("/")
        self.models = tuple(model for model in models if model)
        self.proposer_model = (proposer_model or "").strip()
        self._api_key = api_key
        self._routes = {model: dict(route) for model, route in (routes or {}).items()}
        self.timeout_s = float(timeout_s)
        self._opener = opener
        self._identity_resolver = identity_resolver
        self._vendor_rules = dict(vendor_rules or {})

    # -- 候选链 --------------------------------------------------------
    def candidates(self) -> tuple[str, ...]:
        """厂商不同才算独立；身份或路线不明确时拒绝所有不安全候选。"""

        if self._identity_resolver is None or not self._vendor_rules:
            return ()
        eligible: list[str] = []
        try:
            proposer, thinking_routes, candidate_routes, vendor_rules, candidate_ids = (
                self._identity_resolver()
            )
            if not proposer or not thinking_routes:
                return ()
            self.proposer_model = proposer
            self._vendor_rules = dict(vendor_rules)
            self._routes = {model: dict(candidate_routes[model]) for model in candidate_ids}
            self.models = tuple(candidate_ids)
            proposer_vendors: set[str] = set()
            for route in thinking_routes.values():
                vendor = _vendor_for(
                    (
                        *tuple(str(item) for item in route.get("identity_ids", ())),
                        str(route.get("id") or ""),
                        str(route.get("model") or ""),
                    ),
                    self._vendor_rules,
                )
                if vendor is None:
                    return ()
                proposer_vendors.add(vendor)
            if len(proposer_vendors) != 1:
                return ()
            for model in self.models:
                route = self._routes.get(model, {})
                vendor = _vendor_for((model, str(route.get("model") or "")), self._vendor_rules)
                if vendor is not None and vendor not in proposer_vendors:
                    eligible.append(model)
            return tuple(eligible)
        except Exception:  # noqa: BLE001 - route or identity uncertainty fails closed
            return ()

    # -- 调用 ----------------------------------------------------------
    def _post(self, model: str, messages: list[dict[str, str]]) -> tuple[int, str]:
        route = self._routes.get(model, {})
        base_url = str(route.get("base_url") or self.base_url).rstrip("/")
        api_key = str(route.get("api_key") or self._api_key)
        body = json.dumps(
            {
                "model": route.get("model") or model,
                "messages": messages,
                "temperature": 0,
                "max_tokens": 400,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        headers = {"Content-Type": "application/json", **dict(route.get("headers") or {})}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        request = urllib.request.Request(  # noqa: S310 - 地址由可信配置给出，测试走本机假服务
            f"{base_url}/chat/completions",
            data=body,
            headers=headers,
            method="POST",
        )
        opener = self._opener or urllib.request.urlopen
        try:
            response = opener(request, timeout=self.timeout_s)
            try:
                status = int(getattr(response, "status", 200))
                text = response.read().decode("utf-8", errors="replace")
            finally:
                close = getattr(response, "close", None)
                if close is not None:
                    close()
            return status, text
        except urllib.error.HTTPError as exc:
            try:
                text = exc.read().decode("utf-8", errors="replace")
            except Exception:  # noqa: BLE001 - 读错误体失败不影响判定
                text = ""
            return int(exc.code), text

    @staticmethod
    def _content(raw: str) -> str | None:
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            return None
        if not isinstance(parsed, dict):
            return None
        choices = parsed.get("choices")
        if not isinstance(choices, list) or not choices:
            return None
        first = choices[0] if isinstance(choices[0], dict) else {}
        message = first.get("message") if isinstance(first.get("message"), dict) else {}
        content = message.get("content")
        return content if isinstance(content, str) else None

    def review(self, messages: list[dict[str, str]]) -> ReviewOutcome:
        """ "不可用"（连接/超时/HTTP 非 2xx）才换下一个模型；拿到回包但内容不合法直接 defer。"""

        attempts: list[dict[str, Any]] = []
        candidates = self.candidates()
        if not candidates:
            return ReviewOutcome(
                decision=ON_REVIEW_FAILURE,
                reason="无可用复核模型（候选为空或都与提出任务的模型相同）",
                attempts=(),
            )
        if not self.base_url and not self._routes:
            return ReviewOutcome(
                decision=ON_REVIEW_FAILURE,
                reason="复核服务地址未配置",
                attempts=(),
            )
        for model in candidates:
            try:
                status, raw = self._post(model, messages)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                attempts.append({"model": model, "unavailable": type(exc).__name__})
                continue
            if status < 200 or status >= 300:
                attempts.append({"model": model, "unavailable": f"http_{status}"})
                continue
            content = self._content(raw)
            if content is None:
                return ReviewOutcome(
                    decision=ON_REVIEW_FAILURE,
                    reason="复核回包不是合法的 chat/completions 结构",
                    model=model,
                    raw=raw[:MAX_REVIEW_RAW_CHARS],
                    attempts=tuple(attempts),
                )
            parsed = parse_reply(content)
            if parsed is None:
                return ReviewOutcome(
                    decision=ON_REVIEW_FAILURE,
                    reason="复核输出不是合法 JSON 契约，按 defer 处理",
                    model=model,
                    raw=content[:MAX_REVIEW_RAW_CHARS],
                    attempts=tuple(attempts),
                )
            return ReviewOutcome(
                decision=parsed["decision"],
                reason=parsed["reason"] or "(复核未给理由)",
                model=model,
                raw=content[:MAX_REVIEW_RAW_CHARS],
                attempts=tuple(attempts),
            )
        return ReviewOutcome(
            decision=ON_REVIEW_FAILURE,
            reason="复核模型全部不可用",
            model=None,
            raw="",
            attempts=tuple(attempts),
        )


def _model_identity(value: str) -> str:
    return value.strip().casefold()


def _identity_names(values: Any) -> set[str]:
    if isinstance(values, str):
        values = (values,)
    names: set[str] = set()
    for value in values:
        text = str(value or "").strip().casefold()
        if text:
            names.add(text)
            names.add(text.rsplit("/", 1)[-1])
    return names


def _load_model_vendors() -> dict[str, dict[str, Any]]:
    path = Path(os.path.abspath(MODEL_VENDORS_PATH))
    trust_root = Path(os.path.abspath(MODEL_VENDORS_TRUST_ROOT))
    if ".." in path.parts or ".." in trust_root.parts:
        raise ValueError("model vendor manifest path is unsafe")
    try:
        relative = path.relative_to(trust_root)
    except ValueError as exc:
        raise ValueError("model vendor manifest is outside trusted root") from exc
    if not relative.parts:
        raise ValueError("model vendor manifest path is unsafe")
    current = trust_root
    for component in ("", *relative.parts):
        if component:
            current = current / component
        metadata = os.lstat(current)
        if stat.S_ISLNK(metadata.st_mode):
            raise ValueError("model vendor manifest path contains a symlink")
        if metadata.st_uid != MODEL_VENDORS_OWNER_UID or metadata.st_mode & 0o022:
            raise ValueError("model vendor manifest ownership or permissions are unsafe")
        if current != path and not stat.S_ISDIR(metadata.st_mode):
            raise ValueError("model vendor manifest parent is not a directory")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError("model vendor manifest is not a regular file")
        if metadata.st_uid != MODEL_VENDORS_OWNER_UID or metadata.st_mode & 0o022:
            raise ValueError("model vendor manifest ownership or permissions are unsafe")
        with os.fdopen(fd, "r", encoding="utf-8", closefd=False) as stream:
            payload = json.load(stream)
    finally:
        os.close(fd)
    if (
        not isinstance(payload, dict)
        or type(payload.get("version")) is not int
        or payload["version"] != 1
    ):
        raise ValueError("invalid model vendor manifest")
    vendors = payload.get("vendors")
    if not isinstance(payload.get("source"), str) or not payload["source"].strip():
        raise ValueError("missing model vendor source")
    if not isinstance(vendors, dict) or not vendors:
        raise ValueError("missing model vendors")
    normalized: dict[str, dict[str, Any]] = {}
    for vendor, entry in vendors.items():
        if not isinstance(vendor, str) or not vendor.strip() or not isinstance(entry, dict):
            raise ValueError("invalid model vendor")
        if not isinstance(entry.get("source"), str) or not entry["source"].strip():
            raise ValueError("missing model vendor source")
        prefixes = entry.get("prefixes", [])
        patterns = entry.get("patterns", [])
        if (
            not isinstance(prefixes, list)
            or not isinstance(patterns, list)
            or not (prefixes or patterns)
        ):
            raise ValueError("invalid model vendor rules")
        if any(not isinstance(item, str) or not item.strip() for item in prefixes + patterns):
            raise ValueError("invalid model vendor rule")
        normalized[vendor] = {
            "prefixes": tuple(item.casefold() for item in prefixes),
            "patterns": tuple(re.compile(item, re.IGNORECASE) for item in patterns),
        }
    return normalized


def _vendor_for(values: Any, vendors: Mapping[str, Mapping[str, Any]]) -> str | None:
    if isinstance(values, str):
        values = (values,)
    names: set[str] = set()
    for value in values:
        names.update(_identity_names(str(value or "")))
    if not names:
        return None
    matches: set[str] = set()
    for name in names:
        matches.update(
            vendor
            for vendor, rules in vendors.items()
            if any(name.startswith(prefix) for prefix in rules["prefixes"])
            or any(pattern.search(name) for pattern in rules["patterns"])
        )
        if len(matches) > 1:
            return None
    return next(iter(matches)) if len(matches) == 1 else None


def _review_rows(registry: Any, root: Path) -> list[dict[str, Any]]:
    """复核候选：先认登记表 task_types 含 review 的模型；没有时认 CEO 在公司
    策略里给 redteam 角色分配的模型（Sir 11-01：复核模型由 CEO 分配）。

    策略侧只取 roles.redteam 的 model_id / fallback_model_id，线路与 key_file
    一律从花名册读，不猜 endpoint；读不到就是没有候选（fail closed）。
    """
    rows = list(registry.best_for_task("review"))
    if rows:
        return rows
    try:
        from company_policy import load as load_policy
        from model_roster import model_route
    except ImportError:
        return []
    try:
        policy = load_policy(root)
        role = (policy.data.get("roles") or {}).get("redteam") or {}
    except Exception:  # noqa: BLE001 - policy uncertainty yields no candidate
        return []
    out: list[dict[str, Any]] = []
    for model_id in (role.get("model_id"), role.get("fallback_model_id")):
        if not isinstance(model_id, str) or not model_id.strip():
            continue
        route = model_route(root, model_id.strip())
        key_file = route.get("key_file") if route else None
        if isinstance(key_file, str) and key_file.strip():
            out.append(
                {
                    "id": model_id.strip(),
                    "has_key": 1,
                    "key_path": key_file,
                    "source": "company_policy.roles.redteam",
                }
            )
    return out


def reviewer_from_env(
    environ: Mapping[str, str] | None = None, *, opener: Callable[..., Any] | None = None
) -> ReviewClient | None:
    """读取 CEO 的 review 分配；不初始化/改写登记表，也不猜 provider endpoint。"""

    from jarvis.k0.tasks.runner import _thinking_model_from

    env = os.environ if environ is None else environ
    raw_models = env.get(REVIEW_MODELS_ENV, "").strip()
    override = tuple(part.strip() for part in raw_models.split(",") if part.strip())
    raw_timeout = env.get(REVIEW_TIMEOUT_ENV, "").strip()
    try:
        timeout_s = float(raw_timeout) if raw_timeout else DEFAULT_REVIEW_TIMEOUT_S
    except ValueError:
        timeout_s = DEFAULT_REVIEW_TIMEOUT_S
    root = Path(env.get("JARVIS_DATA_ROOT", _site_path("/var/lib/jarvis/loop-data")))
    try:
        from model_registry import ModelRegistry
        from model_roster import model_route, model_routes, read_key_file

        registry = ModelRegistry(root, read_only=True)
        initial_rows = _review_rows(registry, root)
        initial_ids = tuple(
            str(row["id"])
            for row in initial_rows
            if row.get("has_key") == 1 and (not override or row.get("id") in override)
        )
        if not initial_ids:
            return None
    except Exception:  # noqa: BLE001 - registry or roster uncertainty fails closed
        return None

    def resolve_identity() -> tuple[
        str,
        Mapping[str, Mapping[str, Any]],
        Mapping[str, Mapping[str, Any]],
        Mapping[str, Mapping[str, Any]],
        tuple[str, ...],
    ]:
        proposer = _thinking_model_from(env)
        if not proposer:
            return "", {}, {}, {}, ()
        vendors = _load_model_vendors()
        # 提出者/复核者身份要在全部已知模型里比对：登记表之外，CEO 花名册里的
        # 模型同样是真实线路（本机部署登记表只有出厂种子一行）。
        all_rows = list(registry.list_all())
        try:
            from model_roster import load_existing

            roster = load_existing(root)
            known = {str(r.get("id") or "") for r in all_rows}
            for roster_id in roster.models if roster is not None else {}:
                if roster_id not in known:
                    all_rows.append({"id": roster_id})
        except Exception:  # noqa: BLE001 - roster uncertainty keeps registry-only view
            pass
        direct = model_route(root, proposer)
        thinking_routes: list[dict[str, Any]] = []
        if direct:
            route_ids = [proposer]
        else:
            route_ids = []
            requested_names = _identity_names(proposer)
            for row in all_rows:
                model_id = str(row.get("id") or "")
                route = model_route(root, model_id)
                if route and requested_names & _identity_names(
                    (model_id, str(route.get("model") or ""))
                ):
                    route_ids.append(model_id)
        if not route_ids:
            return proposer, {}, {}, vendors, ()
        for route_id in route_ids:
            routes = model_routes(root, route_id)
            if not routes:
                route = model_route(root, route_id)
                routes = [route] if route else []
            for route in routes:
                if not route:
                    continue
                described = dict(route)
                described["id"] = route_id
                described["identity_ids"] = [route_id]
                signature = tuple(
                    described.get(field) for field in ("model", "base_url", "key_file", "api_mode")
                )
                existing = next(
                    (
                        item
                        for item in thinking_routes
                        if tuple(
                            item.get(field)
                            for field in ("model", "base_url", "key_file", "api_mode")
                        )
                        == signature
                    ),
                    None,
                )
                if existing is None:
                    thinking_routes.append(described)
                else:
                    existing["identity_ids"].append(route_id)
        for route in thinking_routes:
            signature = tuple(
                route.get(field) for field in ("model", "base_url", "key_file", "api_mode")
            )
            for row in all_rows:
                model_id = str(row.get("id") or "")
                alias_route = model_route(root, model_id)
                if (
                    alias_route
                    and tuple(
                        alias_route.get(field)
                        for field in ("model", "base_url", "key_file", "api_mode")
                    )
                    == signature
                    and model_id not in route["identity_ids"]
                ):
                    route["identity_ids"].append(model_id)
        fresh_rows = _review_rows(registry, root)
        if override:
            indexed = {str(row.get("id") or ""): row for row in fresh_rows}
            fresh_rows = [indexed[item] for item in override if item in indexed]
        candidate_routes: dict[str, dict[str, Any]] = {}
        for row in fresh_rows:
            model_id = str(row.get("id") or "")
            if row.get("has_key") != 1:
                continue
            route = model_route(root, model_id)
            if not route or route.get("api_mode") != "chat_completions":
                continue
            key_path = row.get("key_path")
            if not isinstance(key_path, str) or not key_path.strip():
                continue
            try:
                api_key = read_key_file(str(Path(key_path).expanduser()), route["base_url"])
            except Exception:  # noqa: BLE001 - an unreadable candidate key excludes only this route
                continue
            candidate_routes[model_id] = {
                **dict(route),
                "id": model_id,
                "model": route.get("model") or model_id,
                "headers": route.get("headers") or {},
                "api_key": api_key,
            }
        candidate_ids = tuple(
            model_id
            for row in fresh_rows
            if (model_id := str(row.get("id") or "")) in candidate_routes
        )
        return (
            proposer,
            {str(i): route for i, route in enumerate(thinking_routes)},
            candidate_routes,
            vendors,
            candidate_ids,
        )

    try:
        proposer, thinking_routes, routes, vendors, model_ids = resolve_identity()
    except Exception:  # noqa: BLE001 - startup snapshot uncertainty fails closed
        return None
    if not proposer or not thinking_routes or not routes or not model_ids:
        return None
    client = ReviewClient(
        base_url="",
        models=model_ids,
        proposer_model=proposer,
        routes=routes,
        timeout_s=timeout_s,
        opener=opener,
        identity_resolver=resolve_identity,
        vendor_rules=vendors,
    )
    return client if client.candidates() else None
