"""Prices must be compared in one currency before "cheapest" is decided."""

from __future__ import annotations

import datetime as dt
import importlib
import unittest


class PriceCurrencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.intel = importlib.import_module("model_intel")

    def test_usd_is_converted_and_cny_is_left_alone(self) -> None:
        rate = self.intel.USD_CNY_RATE
        self.assertAlmostEqual(self.intel.price_in_cny(0.5, "USD/Mtok"), 0.5 * rate)
        self.assertAlmostEqual(self.intel.price_in_cny(2.0, "CNY/Mtok"), 2.0)
        self.assertAlmostEqual(self.intel.price_in_cny(2.0, ""), 2.0)

    def test_cross_currency_ranking_is_not_inverted(self) -> None:
        # 0.5 USD/Mtok is ~3.6 CNY/Mtok, i.e. more expensive than 2.0 CNY/Mtok.
        cheaper_in_cny = self.intel.price_in_cny(2.0, "CNY/Mtok")
        cheaper_in_usd = self.intel.price_in_cny(0.5, "USD/Mtok")
        self.assertGreater(cheaper_in_usd, cheaper_in_cny)

    def test_metric_means_normalises_mixed_sources(self) -> None:
        now = dt.datetime.now(dt.UTC)

        def obs(model: str, value: float, unit: str) -> object:
            return self.intel.Observation(
                evidence_id=f"{model}-{unit}",
                source="fixture",
                url="https://fixture/item",
                fetched_at=now.isoformat(),
                published_at=now.isoformat(),
                model_name=model,
                model_key=model,
                category="chat",
                metric="price_in_per_mtok",
                value=value,
                unit=unit,
                rank=None,
                raw_excerpt="",
                timestamp=now,
                source_key="fixture",
                age_days=0.0,
            )

        items = [obs("model-usd", 0.5, "USD/Mtok"), obs("model-cny", 2.0, "CNY/Mtok")]
        means = self.intel._metric_means(items, "price_in_per_mtok", freshness_days=30)
        self.assertGreater(
            means["model-usd"]["mean"], means["model-cny"]["mean"],
            "a 0.5 USD/Mtok model must not outrank a 2.0 CNY/Mtok one",
        )
        self.assertEqual({item.unit for pair in means.values() for item in pair["evidence"]}, {"CNY/Mtok"})


if __name__ == "__main__":
    unittest.main()
