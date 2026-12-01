"""A grant with no target must never cover a whole conversation."""

from __future__ import annotations

import importlib
import os
import tempfile
import unittest
from pathlib import Path


class TargetlessGrantTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tp = importlib.import_module("tool_policy")
        self._folder = tempfile.TemporaryDirectory(
            dir=Path(os.environ["TMPDIR"]).resolve(), prefix="tool-policy-grant-"
        )
        self.addCleanup(self._folder.cleanup)
        self.root = Path(self._folder.name)
        self.store = self.tp.PolicyStore(Path(self._folder.name) / "policy.json")             if hasattr(self.tp, "PolicyStore") else None

    def test_apply_patch_offers_only_once(self) -> None:
        assessment = self.tp.assess(
            "apply_patch",
            {"patch_text": "*** Begin Patch"},
            risk="write",
            context={"allowed_roots": [str(self._folder.name)], "repo_root": self._folder.name},
        )
        self.assertIsNone(assessment.target)
        options = self.tp.grant_options(
            assessment,
            self.tp.evaluate(self.tp.PolicyConfig.default(), assessment, {}, tainted=False),
        )
        self.assertEqual(options, ["once"])

    def test_no_bare_conversation_grant_is_persisted(self) -> None:
        policy = self.tp.ToolPolicy(self.root, config=self.tp.PolicyConfig.default())
        added = policy.add_grant("apply_patch", None, "conversation", conversation_id="conv-1")
        self.assertEqual(added, [], "a bare tool grant would cover every later call")


if __name__ == "__main__":
    unittest.main()
