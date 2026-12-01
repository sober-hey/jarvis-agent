"""Run real SQLite tests with in-memory-only mutations; never rewrite source."""
from __future__ import annotations

import argparse
import sys
import unittest
from unittest.mock import patch

import memory_growth


def run(module, names):
    suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromName(module + "." + name) for name in names)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return bool(result.failures) and not result.errors and not result.wasSuccessful()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("item", choices=["belief", "context"])
    args = parser.parse_args()
    if args.item == "belief":
        print("MUTATION: historical_receipt always returns None (in-memory patch only)", flush=True)
        with patch.object(memory_growth, "historical_receipt", return_value=None):
            killed = run("test_memory_growth_belief", [
                "HistoricalOriginGrowthTests.test_same_semantics_different_point_ids_writes_once",
                "HistoricalOriginGrowthTests.test_restart_seeds_existing_receipt_without_rewriting_entries",
            ])
    else:
        print("MUTATION: memory growth switch forced off (in-memory patch only)", flush=True)
        with patch.object(memory_growth, "enabled", return_value=False):
            killed = run("test_memory_growth_context", [
                "ContextScanGrowthTests.test_adjacent_round_only_change_returns_existing_row",
                "ContextScanGrowthTests.test_restart_deduplicates_against_sqlite",
            ])
    print("MUTATION_KILLED=" + str(killed), flush=True)
    return 0 if killed else 1


if __name__ == "__main__":
    sys.exit(main())
