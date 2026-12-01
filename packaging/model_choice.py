"""Pure, evidence-aware ranking of catalogued text models.

Complete candidates are ranked by a weighted blend of benchmark quality and
relative token cost. Incomplete candidates remain visible after complete ones,
with an explicit missing list and no imputed total score.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from typing import Any


DEFAULT_WEIGHTS = {"benchmark": 0.7, "cost": 0.3}


def _benchmark_score(model: Mapping[str, Any]) -> float | None:
    benchmarks = model.get("benchmarks")
    if not isinstance(benchmarks, list) or not benchmarks:
        return None
    scores: list[float] = []
    for benchmark in benchmarks:
        if not isinstance(benchmark, Mapping):
            continue
        value = benchmark.get("score")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        score = float(value)
        if math.isfinite(score):
            scores.append(score)
    return sum(scores) / len(scores) if scores else None


def rank_models(
    task_type: str,
    catalog: Sequence[Mapping[str, Any]],
    exclude: Iterable[str] = (),
    weights: Mapping[str, float] | None = None,
) -> tuple[list[Mapping[str, Any]], list[dict[str, Any]]]:
    """Rank candidates matching ``task_type`` and not named in ``exclude``.

    Benchmark values are averaged on the catalog's existing scale; they are
    never normalized against the current candidate set. Cost compares the
    equally weighted input/output prices in one currency among candidates that
    have complete benchmark and price data. Cross-currency prices are explicitly
    incomparable; no exchange rate is inferred.

    Returns ``(models, details)`` in the same order. Every detail contains the
    separate benchmark/cost components, weighted total (or ``None`` if data is
    incomplete), and any missing data reasons. Unknown or invalid weights fail
    fast rather than silently changing ranking semantics.
    """
    configured = dict(DEFAULT_WEIGHTS if weights is None else weights)
    if set(configured) != {"benchmark", "cost"}:
        raise ValueError("weights must contain exactly benchmark and cost")
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0 for v in configured.values()):
        raise ValueError("weights must be finite, non-negative numbers")
    weight_sum = float(configured["benchmark"]) + float(configured["cost"])
    if weight_sum <= 0:
        raise ValueError("at least one weight must be positive")
    benchmark_weight = float(configured["benchmark"]) / weight_sum
    cost_weight = float(configured["cost"]) / weight_sum
    excluded = set(exclude)

    eligible = [
        model
        for model in catalog
        if task_type in model.get("task_types", ()) and model.get("id") not in excluded
    ]

    raw: list[dict[str, Any]] = []
    for model in eligible:
        benchmark = _benchmark_score(model)
        input_price = model.get("price_input_per_1m")
        output_price = model.get("price_output_per_1m")
        currency = model.get("price_currency")
        valid_price = (
            isinstance(input_price, (int, float))
            and not isinstance(input_price, bool)
            and math.isfinite(float(input_price))
            and input_price >= 0
            and isinstance(output_price, (int, float))
            and not isinstance(output_price, bool)
            and math.isfinite(float(output_price))
            and output_price >= 0
            and isinstance(currency, str)
            and bool(currency)
        )
        missing: list[str] = []
        if benchmark is None:
            missing.append("benchmark")
        if not valid_price:
            missing.append("price")
        raw.append(
            {
                "model": model,
                "id": model.get("id"),
                "benchmark_raw": benchmark,
                "cost_raw": (float(input_price) + float(output_price)) / 2 if valid_price else None,
                "currency": currency if valid_price else None,
                "missing": missing,
            }
        )

    currencies = {item["currency"] for item in raw if item["currency"] is not None}
    incomparable_currencies = len(currencies) > 1
    for item in raw:
        if incomparable_currencies and item["currency"] is not None:
            item["missing"].append("incomparable_currency")

    for item in raw:
        if item["missing"]:
            item["benchmark_score"] = None
            item["cost_score"] = None
            item["score"] = None
            continue
        benchmark_score = float(item["benchmark_raw"])
        # A bounded, monotone transform keeps costs interpretable without
        # normalizing against whichever candidates happen to be in this call.
        cost_score = 100.0 / (1.0 + float(item["cost_raw"]))
        item["benchmark_score"] = benchmark_score
        item["cost_score"] = cost_score
        item["score"] = benchmark_weight * benchmark_score + cost_weight * cost_score

    raw.sort(
        key=lambda item: (
            bool(item["missing"]),
            str(item["currency"] or "") if "incomparable_currency" in item["missing"] else "",
            -(item["score"] if item["score"] is not None else 0.0),
            str(item["id"]),
        )
    )
    details = [
        {
            "id": item["id"],
            "score": item["score"],
            "benchmark_raw": item["benchmark_raw"],
            "benchmark_score": item["benchmark_score"],
            "cost_raw": item["cost_raw"],
            "cost_score": item["cost_score"],
            "currency": item["currency"],
            "weights": {"benchmark": benchmark_weight, "cost": cost_weight},
            "missing": list(item["missing"]),
        }
        for item in raw
    ]
    return [item["model"] for item in raw], details

def self_evaluate():
    """Static declared contracts, not evidence of a live model request."""
    return {"module": "model_choice", "scope": "offline helper", "runtime_verified": False}
