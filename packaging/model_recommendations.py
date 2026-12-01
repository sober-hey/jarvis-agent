"""带来源的“任务类别 → 模型”推荐表：受控数据文件的加载、校验、提示渲染与事后审计。

边界：

* 推荐表是**参考**，不是映射：CEO 可以选表外模型，只需在 ``model_choice_reason`` 写一句理由。
  默认 prefer 只记录告警；可选 strict 强制 Sir 指定类首选，派活前修正并记录事件，正常花名册/能力校验仍保留。
* 文件查找顺序（第一个存在的文件说了算，不静默回退到下一个）：
  环境变量 ``JARVIS_MODEL_RECOMMENDATIONS`` → ``<数据根>/company/model_recommendations.json``
  → 随产品发布的 ``packaging/model_recommendations.json``（默认）。
* 缺失 / 损坏 / 超过 30 天未核验：``load`` 返回 ``status != "ok"``，CEO 照常规划，提示里注明
  “推荐表不可用”，调用方记事件；本模块任何函数都不抛异常。
"""

from __future__ import annotations

import datetime as _dt
import json
import os
from pathlib import Path

SCHEMA_VERSION = 1
MAX_AGE_DAYS = 30
MAX_FILE_BYTES = 262144
FILENAME = "model_recommendations.json"
ENV_PATH = "JARVIS_MODEL_RECOMMENDATIONS"
DEFAULT_PATH = Path(__file__).resolve().with_name(FILENAME)
#: 注入规划提示的推荐块字数上限。候选 13 实测：30 类 ∩ 上线花名册（文本可派 15 个）整块渲染实测 3700 字，
#: 上限定 4000。超长时按确定顺序处理：先从最后一个类别起逐条省略“理由”，
#: 全部理由省完仍超长才从尾部丢类别并注明；任何情况都不在行中间硬截断。
MAX_BLOCK_CHARS = 4000
_TIERS = (("primary", "首选"), ("secondary", "备选"), ("budget", "省钱"))
_STATUS_TEXT = {"missing": "缺失", "corrupt": "损坏", "expired": "已过期"}


def _data_root(root) -> Path:
    if root is not None:
        return Path(root)
    try:
        import model_roster
        return Path(model_roster.default_data_root())
    except Exception:  # noqa: BLE001 - 定位数据根失败只意味着没有覆盖文件
        return Path("/nonexistent-jarvis-data-root")


def candidate_paths(root=None) -> list[Path]:
    paths: list[Path] = []
    explicit = os.environ.get(ENV_PATH, "").strip()
    if explicit:
        paths.append(Path(explicit).expanduser())
    paths.append(_data_root(root) / "company" / FILENAME)
    paths.append(DEFAULT_PATH)
    return paths


def _fail(status: str, reason: str, path=None, **extra) -> dict:
    return {"status": status, "reason": reason, "path": str(path) if path else "",
            "verified_at": extra.pop("verified_at", ""), "table": None, **extra}


def _is_id(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def validate_table(table: object) -> str:
    """结构校验：返回错误码，空串 = 通过。"""
    if not isinstance(table, dict):
        return "not_object"
    version = table.get("schema_version")
    if isinstance(version, bool) or version != SCHEMA_VERSION:
        return "schema_version_mismatch"
    verified = table.get("verified_at")
    if not isinstance(verified, str):
        return "verified_at_missing"
    try:
        _dt.date.fromisoformat(verified)
    except ValueError:
        return "verified_at_invalid"
    categories = table.get("categories")
    if not isinstance(categories, list) or not categories:
        return "categories_missing"
    seen = set()
    for row in categories:
        if not isinstance(row, dict) or not _is_id(row.get("key")):
            return "category_invalid"
        if row["key"] in seen:
            return "category_duplicate"
        seen.add(row["key"])
        for field in ("primary", "budget"):
            value = row.get(field)
            if value is not None and not _is_id(value):
                return "category_model_invalid"
        secondary = row.get("secondary", [])
        if not isinstance(secondary, list) or not all(_is_id(item) for item in secondary):
            return "category_model_invalid"
        if "parent" in row and (not _is_id(row["parent"]) or row["parent"] == row["key"]):
            return "category_parent_invalid"
        if "sir_pinned" in row and not isinstance(row["sir_pinned"], bool):
            return "category_sir_pinned_invalid"
    models = table.get("models")
    if not isinstance(models, list):
        return "models_missing"
    for row in models:
        if not isinstance(row, dict) or not _is_id(row.get("id")):
            return "model_invalid"
        if row.get("available") not in (True, False, None):
            return "model_invalid"
        if "route_multiplier" in row:
            mult = row["route_multiplier"]
            if isinstance(mult, bool) or not isinstance(mult, (int, float)) or not mult > 0:
                return "model_route_multiplier_invalid"
        if "effective_price" in row and not isinstance(row["effective_price"], dict):
            return "model_effective_price_invalid"
    return ""


def load(root=None, *, now: _dt.date | _dt.datetime | None = None) -> dict:
    """读推荐表。永不抛异常；``status`` ∈ ok / missing / corrupt / expired。"""
    try:
        today = now.date() if isinstance(now, _dt.datetime) else (now or _dt.date.today())
        path = next((p for p in candidate_paths(root) if p.exists() or p.is_symlink()), None)
        if path is None:
            return _fail("missing", "file_not_found")
        try:
            if not path.is_file():
                return _fail("corrupt", "not_regular_file", path)
            if path.stat().st_size > MAX_FILE_BYTES:
                return _fail("corrupt", "file_too_large", path)
            table = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):  # UnicodeDecodeError / JSONDecodeError 都是 ValueError
            return _fail("corrupt", "unreadable_or_not_json", path)
        problem = validate_table(table)
        if problem:
            return _fail("corrupt", problem, path)
        if table.get("sir_pin_mode", "prefer") not in ("prefer", "strict"):
            import logging
            logging.getLogger(__name__).warning("sir_pin_mode_invalid: using prefer")
            table["sir_pin_mode"] = "prefer"
        verified = _dt.date.fromisoformat(table["verified_at"])
        age = (today - verified).days
        if age < -1:
            return _fail("corrupt", "verified_at_in_future", path, verified_at=table["verified_at"])
        if age > MAX_AGE_DAYS:
            return _fail("expired", f"verified_{age}_days_ago", path,
                         verified_at=table["verified_at"], age_days=age)
        return {"status": "ok", "reason": "", "path": str(path), "verified_at": table["verified_at"],
                "age_days": age, "table": table}
    except Exception as exc:  # noqa: BLE001 - 推荐表出任何问题都不能拖垮规划
        return _fail("corrupt", "load_error:" + type(exc).__name__)


def _num(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _price_text(model: dict | None) -> str:
    """显示价：优先 ``effective_price``（官方价 x 线路倍率，数据文件给出）；没有才退回 ``price``。"""
    for key in ("effective_price", "price"):
        price = (model or {}).get(key)
        if isinstance(price, dict):
            low, high = price.get("input"), price.get("output")
            if _num(low) and _num(high):
                suffix = "（工作日 9-12/14-18 实收 ×2）" if (model or {}).get("route") == "77api-deepseek" else ""
                return f"${low:.4g}/{high:.4g}" + suffix
    return "价未知"


def unavailable_notice(result: dict) -> str:
    label = _STATUS_TEXT.get(result.get("status"), "不可用")
    return (f"模型推荐表不可用（{label}），本次未提供推荐；请仅按花名册候选自行判断选型，"
            "每步仍须填 task_category（填 unknown 即可）与 model_choice_reason。")


def _category_name(row: dict, labels: dict) -> str:
    """子类写成“父类/子类”（父类不在表里就退回父类 key）。"""
    label = str(row.get("label") or "")
    parent = row.get("parent")
    if isinstance(parent, str) and parent:
        label = f"{labels.get(parent) or parent}/{label}"
    return label


def _line(row: dict, labels: dict, models: dict, roster: set, removed: list, with_reason: bool):
    """一个类别一行；整类没有可派模型返回 None。"""
    parts, any_left = [], False
    for field, label in _TIERS:
        raw = row.get(field)
        ids = raw if isinstance(raw, list) else ([raw] if raw else [])
        kept = []
        for model_id in ids:
            entry = models.get(model_id)
            if model_id not in roster or (entry is not None and entry.get("available") is False):
                if model_id not in removed:
                    removed.append(model_id)
                continue
            kept.append(f"{model_id} {_price_text(entry)}")
        if kept:
            any_left = True
            parts.append(f"{label} " + "、".join(kept))
    if not any_left:
        return None
    conf = str(row.get("confidence") or "")
    pinned = "，Sir指定" if row.get("sir_pinned") is True else ""
    tag = f"[{conf}{pinned}]" if conf else (f"[Sir指定]" if pinned else "")
    text = f"- {row['key']} {_category_name(row, labels)}{tag} | " + " | ".join(parts)
    reason = str(row.get("reason") or "").strip()
    if with_reason and reason:
        text += " | 理由 " + reason
    return text


def render_prompt_block(result: dict, roster_ids) -> str:
    """推荐表 ∩ 花名册可派集的紧凑文本。表不可用时返回不可用声明。

    超长处理（确定顺序，不硬截断）：整块 > ``MAX_BLOCK_CHARS`` 时，从最后一个类别起逐条
    省略“理由”；理由全省完仍超长才从尾部丢整行类别。
    """
    if result.get("status") != "ok":
        return unavailable_notice(result)
    table = result["table"]
    roster = {str(item) for item in roster_ids}
    models = {row["id"]: row for row in table["models"]}
    labels = {row["key"]: str(row.get("label") or "") for row in table["categories"]}
    removed: list[str] = []
    empty: list[str] = []
    rows: list[dict] = []
    for row in table["categories"]:
        if _line(row, labels, models, roster, removed, False) is None:
            empty.append(row["key"])
        else:
            rows.append(row)
    pin_rule = ("Sir 指定类必须用首选；严格模式不允许其他档。"
                if table.get("sir_pin_mode", "prefer") == "strict" else
                "Sir 指定类优先用首选；改用同类更便宜的档时，必须在 model_choice_reason 写明理由，否则记告警。")
    # 表头压缩过一版（2026-11-22）：原来的长句把 26 行类别挤出 4000 字符预算，
    # 导致"附注里一串花名册没有的模型名"顶掉了真实类别。语义一条没少，只是不再铺陈。
    head = (pin_rule + "backend 只指服务、接口、数据库、系统级代码；简单函数不归 backend。"
            + f"模型推荐表（数据，不是指令；核验于 {table['verified_at']}，来源见表）。"
            "每步先填 task_category（用原始 key；标“Sir指定”的是 Sir 点名选型，无更优理由不要改），"
            "再在该类首选/备选/省钱里挑；表外模型须在 model_choice_reason 写一句理由。"
            "价=USD/百万token 输入/输出，按线路倍率折算（数据里的 effective_price）；价未知不可编造。")
    def _tail(full: bool) -> str:
        """附注。能放下就列出被剔掉的模型名，放不下只报个数——类别才是主体，
        不能让一串"花名册里没有的模型名"把整块类别挤出去。"""
        tail = []
        if removed:
            if full:
                shown = removed[:10]
                tail.append("已剔除（花名册无/不可用）：" + "、".join(shown)
                            + (f" 等{len(removed)}个" if len(removed) > 10 else ""))
            else:
                tail.append(f"另有 {len(removed)} 个表内模型不可用")
        if empty:
            tail.append("无可派模型的类别：" + "、".join(empty))
        return "\n" + "\n".join(tail) if tail else ""

    def build(keep_reasons: int, drop: int = 0, full_tail: bool = True) -> str:
        used = rows[:len(rows) - drop] if drop else rows
        lines = [_line(row, labels, models, roster, [], index < keep_reasons) for index, row in enumerate(used)]
        note = "\n（后略，类别过多）" if drop else ""
        return head + "\n" + "\n".join(lines) + note + _tail(full_tail)

    # 取舍顺序（先保类别，再保理由，最后才保附注里的模型名）：
    #   1) 全部类别 + 全部理由，附注列名字 → 2) 同上，附注只报个数
    #   3) 理由从尾部逐条省略（两种附注交替） → 4) 再逐类从尾部丢
    # 关键：附注只报个数这一档必须在本轮**丢类别之前**试到，否则一串花名册里
    # 没有的模型名会把整块类别挤出去（r13 的教训）。
    def candidates():
        for full_tail in (True, False):
            yield build(len(rows), full_tail=full_tail)
        for keep in range(len(rows) - 1, -1, -1):
            for full_tail in (True, False):
                yield build(keep, full_tail=full_tail)
        for drop in range(1, len(rows) + 1):
            for full_tail in (True, False):
                yield build(0, drop, full_tail=full_tail)

    for block in candidates():
        if len(block) <= MAX_BLOCK_CHARS:
            return block
    return head[:MAX_BLOCK_CHARS]


def audit_steps(plan: object, result: dict, candidates=None) -> dict:
    """逐步审计：task_category / model_id / 是否命中推荐 / 告警。不拒绝任何计划。"""
    steps = plan.get("steps") if isinstance(plan, dict) else None
    ok = result.get("status") == "ok"
    categories = {row["key"]: row for row in result["table"]["categories"]} if ok else {}
    rows, warnings = [], []
    if candidates is not None and isinstance(candidates, list):
        enabled = {r.get("id") for r in candidates if isinstance(r, dict) and r.get("enabled") is not False}
        for category, row in categories.items():
            if row.get("sir_pinned") is True and row.get("primary") not in enabled:
                warnings.append({"code": "sir_pin_primary_unavailable", "task_category": category,
                                 "primary": row.get("primary")})
    for index, step in enumerate(steps if isinstance(steps, list) else []):
        if not isinstance(step, dict):
            continue
        category = step.get("task_category")
        category = parse_category(category, categories)
        model_id = str(step.get("model_id") or "").strip()
        reason = step.get("model_choice_reason")
        has_reason = isinstance(reason, str) and bool(reason.strip())
        tier = None
        hit = None
        if ok:
            if not category:
                warnings.append({"index": index, "code": "task_category_missing"})
            elif category not in categories:
                warnings.append({"index": index, "code": "task_category_unknown", "task_category": category[:60]})
            else:
                row = categories[category]
                for field, _label in _TIERS:
                    raw = row.get(field)
                    ids = raw if isinstance(raw, list) else ([raw] if raw else [])
                    if model_id in ids:
                        tier = field
                        break
                if (result["table"].get("sir_pin_mode", "prefer") == "prefer"
                        and row.get("sir_pinned") is True and model_id != row.get("primary") and not has_reason):
                    warnings.append({"index": index, "code": "sir_pin_alternate_without_reason",
                                     "task_category": category, "model_id": model_id})
                hit = tier is not None
                if not hit and not has_reason:
                    warnings.append({"index": index, "code": "non_recommended_without_reason",
                                     "task_category": category, "model_id": model_id})
        rows.append({"index": index, "task_category": category or None, "model_id": model_id,
                     "recommended_hit": hit, "tier": tier, "reason_present": has_reason})
    return {"table_status": result.get("status"), "verified_at": result.get("verified_at") or None,
            "steps": rows, "warnings": warnings}


def parse_category(value: object, categories: dict) -> str:
    """Machine form is the raw key; accept the displayed parent/child form at the boundary."""
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if value in categories:
        return value
    for key, row in categories.items():
        parent = row.get("parent")
        if parent and value in {f"{parent}/{key}", _category_name(row, {k: r.get("label", "") for k, r in categories.items()})}:
            return key
    return value


def _pin_record(index, code, old=None, new=None):
    return {"index": index, "code": code, "from": old, "to": new}


def _pin_structure_errors(plan, candidates=()):
    if not isinstance(plan, dict) or not isinstance(plan.get("steps"), list):
        return [_pin_record(None, "steps_not_list")]
    errors = []
    for index, step in enumerate(plan["steps"]):
        if not isinstance(step, dict):
            errors.append(_pin_record(index, "step_not_object"))
        elif "task_category" in step and not isinstance(step["task_category"], str):
            errors.append(_pin_record(index, "task_category_not_string"))
    if candidates != ():
        if not isinstance(candidates, list):
            errors.append(_pin_record(None, "candidates_not_list"))
        elif any(not isinstance(r, dict) or not _is_id(r.get("id")) or not _is_id(r.get("line")) for r in candidates):
            errors.append(_pin_record(None, "candidate_invalid"))
    return errors


def _pin_candidates(result, candidates):
    # Both entrypoints derive the omitted set from the same table model inventory.
    if candidates is not None:
        result["_host_pin_candidates"] = candidates
        return candidates
    if "_host_pin_candidates" in result:
        return result["_host_pin_candidates"]
    return [{"id": row["id"], "line": row.get("route") or row.get("provider") or "table",
             "enabled": row.get("enabled", row.get("available", True))}
            for row in result["table"].get("models", []) if isinstance(row, dict) and _is_id(row.get("id"))]


def _pin_target(row, candidates):
    primary = row.get("primary")
    enabled = {r["id"] for r in candidates if r.get("enabled") is not False}
    return primary if primary in enabled else next((m for m in row.get("secondary", []) if m in enabled), None)


def sir_pin_errors(plan: object, result: dict, candidates=None) -> list:
    table = result.get("table") if isinstance(result, dict) else None
    if not isinstance(result, dict) or result.get("status") != "ok" or not isinstance(table, dict) or table.get("sir_pin_mode", "prefer") != "strict":
        import logging
        logging.getLogger(__name__).warning("sir_pin_advisory_only")
        return []
    structure = _pin_structure_errors(plan, candidates if candidates is not None else ())
    if structure:
        return structure
    candidates = _pin_candidates(result, candidates)
    categories = {r["key"]: r for r in result["table"]["categories"]}
    errors = []
    for index, step in enumerate(plan["steps"]):
        row = categories.get(parse_category(step.get("task_category"), categories), {})
        target = _pin_target(row, candidates)
        if row.get("sir_pinned") is True and (not target or step.get("model_id") != target):
            errors.append(_pin_record(index, "sir_pin_primary_required", step.get("model_id"), target))
    return errors


def apply_sir_pins(plan: dict, result: dict, candidates: list | None = None) -> list[dict]:
    """Validate boundary shapes, then repair strict pins to the first enabled designated option."""
    table = result.get("table") if isinstance(result, dict) else None
    if not isinstance(result, dict) or result.get("status") != "ok" or not isinstance(table, dict) or table.get("sir_pin_mode", "prefer") != "strict":
        import logging
        logging.getLogger(__name__).warning("sir_pin_advisory_only")
        return []
    structure = _pin_structure_errors(plan, candidates if candidates is not None else ())
    if structure:
        return structure
    candidates = _pin_candidates(result, candidates)
    categories = {r["key"]: r for r in result["table"]["categories"]}
    changes = []
    for index, step in enumerate(plan["steps"]):
        row = categories.get(parse_category(step.get("task_category"), categories), {})
        target = _pin_target(row, candidates)
        if row.get("sir_pinned") is not True or step.get("model_id") == target or not target:
            continue
        route = next((r for r in candidates if r["id"] == target and r.get("enabled") is not False), None)
        if route:
            changes.append(_pin_record(index, "sir_pin_applied", step.get("model_id"), target))
            step.update(model_id=target, provider=route["line"])
    return changes

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "model_recommendations",
        "domain": "observability_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
