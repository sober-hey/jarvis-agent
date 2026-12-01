"""Candidate 24 route and Sir-pin regression contract."""
import json
from pathlib import Path
ROOT = Path(__file__).resolve().parent

def test_candidate24_uses_only_the_gemini_route_and_replaces_cross_vendor_fallback():
    table = json.loads((ROOT / "model_recommendations.json").read_text(encoding="utf-8"))
    models = {row["id"]: row for row in table["models"]}
    assert models["gpt-6.1-sol"]["route_key_file"] == "77api-gpt.key"
    pro = models["gemini-3.1-pro-preview"]
    assert pro["integrated"] is True and pro["probe"] == "HTTP 200"
    assert pro["route_key_file"] == "77api-gemini.key" and pro["route_multiplier"] == 0.25
    for key in ("wr_gzh", "wr_fiction", "wr_polish"):
        category = next(row for row in table["categories"] if row["key"] == key)
        assert "gemini-3.1-pro-preview" in category["secondary"]
        assert "gpt-6.1-sol" not in category["secondary"]
        assert "Sir decision" not in category.get("sources", "")

def test_candidate24_sir_pinning_is_limited_to_four_owner_categories():
    table = json.loads((ROOT / "model_recommendations.json").read_text(encoding="utf-8"))
    pinned = {row["key"] for row in table["categories"] if row.get("sir_pinned") is True}
    assert pinned == {"web_research", "translation", "writing_zh", "backend"}

def test_candidate24_default_roster_registers_new_model_on_gemini_relay():
    source = (ROOT / "model_roster.py").read_text(encoding="utf-8")
    start = source.index('"gemini-3.1-pro-preview"')
    excerpt = source[start-100:start+220]
    assert '"77api-gemini"' in excerpt and '"77api-gpt"' not in excerpt

def test_candidate24_model_inventory_is_unique_and_unverified_price_is_unknown():
    import model_recommendations as recommendations
    table = json.loads((ROOT / "model_recommendations.json").read_text(encoding="utf-8"))
    ids = [row["id"] for row in table["models"]]
    assert len(ids) == len(set(ids)), "duplicate inventory entries silently overwrite metadata"
    model = next(row for row in table["models"] if row["id"] == "gemini-3.1-pro-preview")
    assert recommendations._price_text(model) == "价未知"
    assert "not confirmed" in model["price"]["note"]
