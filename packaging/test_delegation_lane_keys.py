"""A delegation lane must carry only the provider key it actually talks to."""

from __future__ import annotations

import importlib
import unittest
from pathlib import Path


class LaneKeyMinimisationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.lane = importlib.import_module("delegation_lane")

    def _settings(self, provider: str):
        return self.lane.Settings(
            mode="on",
            provider=provider,
            key_files={},
            max_parallel=1,
            max_depth=1,
            max_iterations=10,
            budget_seconds=30,
            per_task_cost_usd=1.0,
        )

    def test_only_the_lanes_own_key_reaches_the_child(self) -> None:
        key_env = {
            "JARVIS_DEEPSEEK_KEY": "sk-deepseek",
            "JARVIS_DASHSCOPE_KEY": "sk-dashscope",
            "JARVIS_77API_KEY": "sk-77api",
        }
        env = self.lane.build_child_env(
            self._settings("jarvis-deepseek"), Path("/tmp/job"), key_env
        )
        self.assertEqual(env.get("JARVIS_DEEPSEEK_KEY"), "sk-deepseek")
        for leaked in ("JARVIS_DASHSCOPE_KEY", "JARVIS_77API_KEY"):
            self.assertNotIn(
                leaked, env, "the lane must not carry a key for a provider it never calls"
            )


if __name__ == "__main__":
    unittest.main()
