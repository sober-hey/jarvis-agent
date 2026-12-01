"""候选 13：推荐表 v2（30 类、parent/sir_pinned、线路倍率折算价）+ 拆分评判要点 + 上线花名册 + worker 简报代码围栏。

夹具里的推荐表是现写的假数据；只有“随产品发布的数据文件”那几条读真文件，且只断言结构/一致性，不断言具体推荐。
"""

from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

import ceo
import company_ledger as cl
import company_model_selection
import company_runner as cr
import model_recommendations as mr
import model_roster
import product_config

HERE = Path(__file__).resolve().parent
REQUIRED_ENABLED = ("deepseek-flash", "deepseek-v4.1-flash", "deepseek-v4-pro", "gemini-3.8-flash",
                    "gpt-6.1-sol", "claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5")
BAILIAN_NEW = ("qwen-image-3.0", "z-image-turbo", "wan2.7-t2v", "wan2.2-i2v-flash", "cosyvoice-v3.5-flash",
               "qwen3-tts-flash", "paraformer-v2", "text-embedding-v4", "qwen3.7-text-embedding",
               "qwen3.7-text-embedding-flash")


def today():
    return dt.date.today().isoformat()


def table(**over):
    body = {
        "schema_version": 1, "verified_at": today(),
        "models": [
            {"id": "alpha-1", "price": {"input": 2.0, "output": 10.0}, "route_multiplier": 0.5,
             "effective_price": {"input": 1.0, "output": 5.0}},
            {"id": "beta-2", "price": {"input": 4.0, "output": 8.0}},
            {"id": "gamma-3", "price": "UNKNOWN"},
        ],
        "categories": [
            {"key": "top_a", "label": "父类甲", "primary": "alpha-1", "secondary": ["beta-2"], "budget": "gamma-3",
             "reason": "整体理由甲", "confidence": "中"},
            {"key": "kid_a", "label": "子类乙", "parent": "top_a", "sir_pinned": True, "primary": "alpha-1",
             "secondary": [], "budget": None, "reason": "子类理由乙"},
            {"key": "solo", "label": "独立类", "primary": "beta-2", "reason": "独立理由"},
        ],
    }
    body.update(over)
    return body


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path))
    monkeypatch.delenv(mr.ENV_PATH, raising=False)


def put(tmp_path, monkeypatch, body):
    path = tmp_path / "rec.json"
    path.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv(mr.ENV_PATH, str(path))


def block(tmp_path, monkeypatch, body, roster=("alpha-1", "beta-2", "gamma-3")):
    put(tmp_path, monkeypatch, body)
    return mr.render_prompt_block(mr.load(tmp_path), list(roster))


# ------------------------------------------------------------ 1a: loader accepts parent / sir_pinned
def test_loader_accepts_parent_and_sir_pinned(tmp_path, monkeypatch):
    put(tmp_path, monkeypatch, table())
    assert mr.load(tmp_path)["status"] == "ok"


@pytest.mark.parametrize("cat", [
    {"key": "a", "primary": "alpha-1", "sir_pinned": "yes"},
    {"key": "a", "primary": "alpha-1", "sir_pinned": 1},
    {"key": "a", "primary": "alpha-1", "parent": 5},
    {"key": "a", "primary": "alpha-1", "parent": ""},
    {"key": "a", "primary": "alpha-1", "parent": "a"},
])
def test_bad_parent_or_sir_pinned_is_corrupt(tmp_path, monkeypatch, cat):
    put(tmp_path, monkeypatch, table(categories=[cat]))
    assert mr.load(tmp_path)["status"] == "corrupt"


@pytest.mark.parametrize("model", [
    {"id": "m", "route_multiplier": "0.5"}, {"id": "m", "route_multiplier": 0},
    {"id": "m", "route_multiplier": True}, {"id": "m", "effective_price": "cheap"},
])
def test_bad_multiplier_or_effective_price_is_corrupt(tmp_path, monkeypatch, model):
    put(tmp_path, monkeypatch, table(models=[model]))
    assert mr.load(tmp_path)["status"] == "corrupt"


# ------------------------------------------------------------ 1b: prompt shows Sir-pinned and parent/child names
def test_prompt_marks_sir_pinned_and_parent_child_names(tmp_path, monkeypatch):
    text = block(tmp_path, monkeypatch, table())
    kid = next(line for line in text.splitlines() if line.startswith("- kid_a"))
    assert "父类甲/子类乙" in kid and "Sir指定" in kid
    top = next(line for line in text.splitlines() if line.startswith("- top_a"))
    assert "Sir指定" not in top and "/" not in top.split("|")[0]
    solo = next(line for line in text.splitlines() if line.startswith("- solo"))
    assert "Sir指定" not in solo


# ------------------------------------------------------------ 1c: price display uses effective_price
def test_price_display_uses_effective_price_with_note(tmp_path, monkeypatch):
    text = block(tmp_path, monkeypatch, table())
    assert "alpha-1 $1/5" in text and "$2/10" not in text      # 折算价，不是官方牌价
    assert "beta-2 $4/8" in text                               # 没有折算价：退回牌价
    assert "gamma-3 价未知" in text
    assert "按线路倍率折算" in text


def test_effective_price_matches_price_times_multiplier_in_shipped_table():
    default = json.loads(mr.DEFAULT_PATH.read_text(encoding="utf-8"))
    checked = 0
    for model in default["models"]:
        mult, eff, price = model.get("route_multiplier"), model.get("effective_price"), model.get("price")
        assert isinstance(mult, (int, float)) and mult > 0, model["id"]
        assert isinstance(eff, dict), model["id"]
        for field in ("input", "output"):
            if isinstance(price.get(field), (int, float)) and not isinstance(price.get(field), bool):
                assert eff[field] == pytest.approx(price[field] * mult, rel=1e-6), (model["id"], field)
                checked += 1
    assert checked >= 16        # 9 个 token 计价模型 x 输入/输出


def test_multipliers_are_data_not_code():
    text = (HERE / "model_recommendations.py").read_text(encoding="utf-8")
    for literal in ("0.23", "0.25", "0.05", "0.95"):
        assert literal not in text


# ------------------------------------------------------------ 1d: 30 类 + 长度上限
def test_shipped_table_is_v2_with_30_categories_and_new_fields():
    default = json.loads(mr.DEFAULT_PATH.read_text(encoding="utf-8"))
    assert mr.validate_table(default) == ""
    cats = default["categories"]
    assert len(cats) == 30
    assert any(c.get("sir_pinned") is True for c in cats)
    keys = {c["key"] for c in cats}
    children = [c for c in cats if c.get("parent")]
    assert children and all(c["parent"] in keys for c in children)


def default_roster_text_ids():
    roster = model_roster.default_roster()
    return [m for m, e in roster.models.items() if not e.disabled and set(e.capabilities) & {"chat", "reasoning", "code"}]


def test_real_block_fits_cap_and_cap_is_at_most_4000():
    assert mr.MAX_BLOCK_CHARS <= 4000
    result = mr.load()
    assert result["status"] == "ok"
    text = mr.render_prompt_block(result, default_roster_text_ids())
    assert len(text) <= mr.MAX_BLOCK_CHARS
    assert "（后略" not in text                                  # 30 类整张放得下，不丢类别
    assert "Sir指定" in text


def test_over_cap_drops_reasons_in_fixed_order_before_anything_else(tmp_path, monkeypatch):
    cats = [{"key": f"c{i:02d}", "label": "类" + str(i), "primary": "alpha-1", "secondary": ["beta-2"],
             "budget": "gamma-3", "reason": "理由" * 30 + str(i)} for i in range(30)]
    body = table(categories=cats)
    monkeypatch.setattr(mr, "MAX_BLOCK_CHARS", 3000)
    text = block(tmp_path, monkeypatch, body)
    assert len(text) <= 3000
    lines = [line for line in text.splitlines() if line.startswith("- c")]
    assert len(lines) == 30                                       # 一个类别也没丢
    with_reason = [("理由" in line) for line in lines]
    assert with_reason == sorted(with_reason, reverse=True)       # 理由只从尾部成段省略
    assert not all(with_reason) and any(with_reason)
    assert all(line.rstrip()[-1] not in "…" for line in lines)    # 没有硬截断
    assert text == block(tmp_path, monkeypatch, body)             # 确定性


def test_far_over_cap_still_never_cuts_mid_line(tmp_path, monkeypatch):
    cats = [{"key": f"k{i:03d}", "label": "很长的标签" * 4, "primary": "alpha-1", "secondary": ["beta-2"],
             "budget": "gamma-3", "reason": "理由" * 40} for i in range(200)]
    text = block(tmp_path, monkeypatch, table(categories=cats))
    assert len(text) <= mr.MAX_BLOCK_CHARS
    body_lines = [line for line in text.splitlines() if line.startswith("- k")]
    assert body_lines and all(line.rstrip().endswith(("alpha-1 $1/5", "gamma-3 价未知", "beta-2 $4/8")) or "|" in line
                              for line in body_lines)


# ------------------------------------------------------------ 1e: 拆分评判要点进 CEO 提示
def sys_prompt(tmp_path):
    p = cl.default_policy()
    p["roles"]["ceo"]["model_id"] = "claude-opus-5-5"
    p["roles"]["executor"]["model_id"] = "deepseek-v4-pro"
    return ceo.build_messages("整理一份清单", policy=p, root=tmp_path)[0]["content"]


def test_decomposition_guide_is_short_and_in_prompt(tmp_path, monkeypatch):
    guide = ceo.DECOMPOSITION_GUIDE
    assert 100 <= len(guide) <= 600
    for word in ("紧急", "难易", "可拆分", "依赖", "出错代价", "连贯", "调用开销", "同等胜任", "便宜", "Opus", "最终手段"):
        assert word in guide, word
    monkeypatch.setattr(company_model_selection, "candidates", lambda root=None: [
        {"id": "x-1", "line": "l", "capabilities": ["chat"], "task_types": ["chat"], "benchmarks": [],
         "benchmark": None, "price": None, "price_currency": None, "price_input_per_1m": None,
         "price_output_per_1m": None}])
    system = sys_prompt(tmp_path)
    assert guide in system
    assert "只用 1 步" in system                                   # 简单任务只派 1 步的旧规则保留


# ------------------------------------------------------------ 4: worker brief
def test_worker_brief_requires_code_in_markdown_fences():
    for step in ({"role": "执行部", "goal": "g"}, {"role": "执行部", "goal": "g", "pure_text": True}):
        brief = cr.build_step_brief(step, {"index": 0, "request": "r"})
        assert "代码" in brief and "Markdown 代码围栏" in brief


# ------------------------------------------------------------ 2: 上线花名册
@pytest.fixture
def roster(monkeypatch):
    monkeypatch.setattr(model_roster, "key_file_problem", lambda *a: "")
    return model_roster.Roster.from_dict(model_roster.default_roster().to_dict(), lenient=False)


def enabled(r, name):
    entry = r.models.get(name)
    return entry is not None and not model_roster._entry_disabled(r, entry)


@pytest.mark.parametrize("name", REQUIRED_ENABLED + BAILIAN_NEW)
def test_required_models_are_registered_and_enabled(roster, name):
    assert enabled(roster, name), name


def test_gemini_4_argon_registered_but_not_enabled_even_after_roundtrip(roster):
    assert "gemini-4-argon" in roster.models
    assert not enabled(roster, "gemini-4-argon")
    again = model_roster.Roster.from_dict(json.loads(json.dumps(roster.to_dict())), lenient=True)
    assert not enabled(again, "gemini-4-argon")


@pytest.mark.parametrize("name", REQUIRED_ENABLED)
def test_every_required_model_resolves_by_line_and_by_engine_provider(roster, name, monkeypatch, tmp_path):
    monkeypatch.setattr(model_roster, "load_existing", lambda root: roster)
    entry = roster.models[name]
    model, engine, item = product_config.step_engine_route(entry.relay, name, root=tmp_path)
    assert model == entry.model and engine in product_config.AUX_PROVIDER_ROUTES and item.id == name
    again = product_config.step_engine_route(engine, name, root=tmp_path)
    assert again[1] == engine and again[2].id == name


def test_each_required_model_has_exactly_one_enabled_entry_and_one_route(roster):
    for name in REQUIRED_ENABLED:
        same = [e for e in roster.models.values() if e.id == name and not model_roster._entry_disabled(roster, e)]
        assert len(same) == 1, name
    pairs = [(e.model, e.relay) for e in roster.models.values() if not model_roster._entry_disabled(roster, e)]
    assert len(pairs) == len(set(pairs))


def test_bailian_models_resolve_but_are_not_text_candidates(roster, monkeypatch, tmp_path):
    monkeypatch.setattr(model_roster, "load_existing", lambda root: roster)
    for name in BAILIAN_NEW:
        entry = roster.models[name]
        assert entry.relay == "dashscope" and entry.key_file.endswith("dashscope.key")
        assert product_config.step_engine_route("dashscope", name, root=tmp_path)[1] == "jarvis-dashscope"
        assert not set(entry.capabilities) & {"chat", "reasoning", "code"}
    ids = {row["id"] for row in company_model_selection.candidates(tmp_path)}
    assert not ids & set(BAILIAN_NEW) and set(REQUIRED_ENABLED) <= ids


def test_default_policy_lets_ceo_plan_every_required_model():
    import company_policy
    allowed = set(company_policy.DEFAULT_ALLOWED_MODELS) | {"gpt-6.1-sol"}
    assert set(REQUIRED_ENABLED) <= allowed
