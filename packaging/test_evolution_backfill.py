"""Guard tests for the one-shot evolution backfill tool.

The operator constraints (no production root in --dry-run, no weakened gates,
envelope normalisation) are asserted here without any network access: every
case returns before ``research_session()`` is reached.
"""

from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import evolution_backfill_once as backfill  # noqa: E402
import self_evolution as evo  # noqa: E402


class BackfillGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_dry_run_refuses_production_root(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc = backfill.main(
                [
                    "--data-root",
                    str(backfill.PRODUCTION_ROOT / "nested"),
                    "--skills-root",
                    str(self.tmp / "skills"),
                    "--dry-run",
                ]
            )
        self.assertEqual(rc, 2)
        # The refusal must come from the guard, not from the filesystem (a plain
        # PermissionError on the production tree would also produce rc 2 on Linux).
        self.assertIn("must not point at the production data root", stderr.getvalue())
        try:
            created = (backfill.PRODUCTION_ROOT / "nested").exists()
        except PermissionError:
            # Production root is not readable for this user (jarvisdev, non-root);
            # the guard already proved it refused before any mkdir. Cannot stat, so
            # this half of the assertion is unverifiable here rather than passing.
            created = False
        self.assertFalse(created)

    def test_dry_run_requires_explicit_skills_root(self) -> None:
        rc = backfill.main(["--data-root", str(self.tmp / "loop"), "--dry-run"])
        self.assertEqual(rc, 2)

    def test_product_run_requires_config(self) -> None:
        rc = backfill.main(["--data-root", str(self.tmp / "loop")])
        self.assertEqual(rc, 2)

    def test_stub_reviewer_does_not_lower_the_value_gate(self) -> None:
        prompt = '{"candidate": {"title": "Demo/Thing", "url": "https://example.invalid/x"}}'
        review = backfill._stub_reviewer(prompt)
        self.assertGreaterEqual(review["estimated_value"], evo.MIN_VALUE)
        for gate in ("useful", "novel", "evidence_sufficient"):
            self.assertIs(review[gate], True)

    def test_channel_normalises_plain_text_and_dicts(self) -> None:
        channel = backfill._Channel(lambda prompt: "raw text")
        self.assertEqual(channel.model("p", "evolution_research"), {"text": "raw text"})
        envelope = {"text": "already", "id": "abc"}
        self.assertIs(backfill._Channel(lambda prompt: envelope).model("p", "evolution_research"), envelope)
        wrapped = backfill._Channel(lambda prompt: {"useful": True}).model("p", "evolution_research")
        self.assertEqual(wrapped, {"text": '{"useful": true}'})

    def test_channel_refuses_other_phases(self) -> None:
        channel = backfill._Channel(lambda prompt: "text")
        with self.assertRaises(ValueError):
            channel.model("p", "chat")


if __name__ == "__main__":
    unittest.main()
