from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

import memory_distiller
from memory_distiller import ModelOutputError
from skill_distiller import SkillDistiller
from skill_manifest import SkillManifest
from skill_registry import SkillRegistry


def proposal() -> str:
    return json.dumps(
        {
            "name": "validate-files",
            "description": "Validate supplied files.",
            "steps": ["Check the prerequisites.", "Validate the result, preserving evidence."],
            "trigger_patterns": ["validate *"],
        }
    )


class SkillDistillerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="skill-distill-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.root.chmod(0o700)
        self.registry = SkillRegistry(self.root / "registry.db")
        self.addCleanup(self.registry.close)
        self.loader = SimpleNamespace(root=self.root / "skills", registry=self.registry)
        self.distiller = SkillDistiller(self.root, cast(Any, self.loader))

    def distill(self, response: object) -> str | None:
        with mock.patch.object(memory_distiller, "distillation_model", return_value=response):
            return self.distiller.distill_from_task(
                "Validate files", "Verified file checks", "files"
            )

    def assert_pending(self, name: str | None) -> None:
        self.assertIsNotNone(name)
        directory = self.loader.root / cast(str, name)
        manifest = SkillManifest.from_dict(
            json.loads((directory / "manifest.json").read_text()), require_checksum=True
        )
        self.assertEqual(manifest.name, name)
        self.assertIn("PENDING", manifest.tags)
        pending = json.loads((directory / "pending.json").read_text())
        self.assertEqual(pending["status"], "pending")
        self.assertTrue(pending["requires_review"])
        with closing(sqlite3.connect(self.registry.path)) as db:
            self.assertEqual(
                db.execute(
                    "SELECT active,deleted FROM skill_versions WHERE name=?", (name,)
                ).fetchone(),
                (0, 0),
            )

    def test_fenced_json_publishes_only_pending_proposal(self) -> None:
        self.assert_pending(self.distill("```json\n" + proposal() + "\n```"))

    def test_surrounding_prose_is_tolerated(self) -> None:
        self.assert_pending(self.distill("Result follows:\n" + proposal() + "\nEnd."))

    def test_prose_with_trailing_comma_is_tolerated(self) -> None:
        self.assert_pending(self.distill("Result: " + proposal()[:-1] + ",} Done."))

    def test_truncated_reply_leaves_no_proposal_and_same_task_can_retry(self) -> None:
        with self.assertRaisesRegex(ModelOutputError, "truncated"):
            self.distill(proposal()[:-1])
        with closing(sqlite3.connect(self.registry.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM skill_versions").fetchone()[0], 0)
        self.assertFalse(any(self.loader.root.glob("*/manifest.json")))
        self.assert_pending(self.distill(proposal()))

    def test_empty_response_is_not_a_valid_no_proposal(self) -> None:
        with self.assertRaisesRegex(ModelOutputError, "empty"):
            self.distill("")

    def test_non_text_reply_is_rejected_without_a_proposal(self) -> None:
        with self.assertRaises(ModelOutputError):
            self.distill(None)
        self.assertFalse(any(self.loader.root.glob("*/manifest.json")))

    def test_explicit_null_means_no_proposal(self) -> None:
        self.assertIsNone(self.distill("null"))
        self.assertFalse(any(self.loader.root.glob("*/manifest.json")))

    def test_duplicate_task_is_not_regenerated(self) -> None:
        self.assert_pending(self.distill(proposal()))
        with mock.patch.object(memory_distiller, "distillation_model") as model:
            self.assertIsNone(
                self.distiller.distill_from_task("Validate files", "Verified file checks", "files")
            )
        model.assert_not_called()

    def test_invalid_schema_does_not_publish(self) -> None:
        with self.assertRaises(ValueError):
            self.distill('{"name":"validate-files","description":"checks","steps":[]}')
        self.assertFalse(any(self.loader.root.glob("*/manifest.json")))


class ProvenanceTests(unittest.TestCase):
    """The producer must record where the proposal's evidence came from."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="skill-provenance-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.root.chmod(0o700)
        self.registry = SkillRegistry(self.root / "registry.db")
        self.addCleanup(self.registry.close)
        self.loader = SimpleNamespace(root=self.root / "skills", registry=self.registry)
        self.distiller = SkillDistiller(self.root, cast(Any, self.loader))

    def distill_trace(
        self, description: str, result: str, response: object = None
    ) -> dict:
        reply = proposal() if response is None else response
        with mock.patch.object(memory_distiller, "distillation_model", return_value=reply):
            name = self.distiller.distill_from_task(description, result, "general")
        self.assertIsNotNone(name)
        directory = self.loader.root / cast(str, name)
        return json.loads((directory / "pending.json").read_text())

    def test_web_url_in_trace_is_external_web(self) -> None:
        pending = self.distill_trace(
            "Summarise the page", "Fetched https://Docs.Example.COM/guide and read it."
        )
        self.assertIs(pending["external_source"], True)
        self.assertEqual(pending["provenance_basis"], "tool_output_web")
        self.assertIn("url_host:docs.example.com", pending["provenance_evidence"])

    def test_web_tool_name_in_trace_is_external_web(self) -> None:
        pending = self.distill_trace("Look it up", "Called web_fetch then web_search.")
        self.assertIs(pending["external_source"], True)
        self.assertEqual(pending["provenance_basis"], "tool_output_web")
        self.assertIn("tool:web_fetch", pending["provenance_evidence"])

    def test_email_headers_in_trace_are_external_email(self) -> None:
        pending = self.distill_trace(
            "Answer the mail",
            "Message-ID: <abc@corp.example>\nSubject: Q3 numbers\nBody text follows.",
        )
        self.assertIs(pending["external_source"], True)
        self.assertEqual(pending["provenance_basis"], "tool_output_email")
        self.assertIn("email_header:message-id", pending["provenance_evidence"])
        self.assertIn("email_header:subject", pending["provenance_evidence"])

    def test_email_tool_name_in_trace_is_external_email(self) -> None:
        pending = self.distill_trace("Triage inbox", "Used read_email on the thread.")
        self.assertEqual(pending["provenance_basis"], "tool_output_email")
        self.assertIn("tool:read_email", pending["provenance_evidence"])

    def test_local_tools_only_is_internal(self) -> None:
        pending = self.distill_trace(
            "Refactor module", "read_file then apply_patch, verified with run_tests."
        )
        self.assertIs(pending["external_source"], False)
        self.assertEqual(pending["provenance_basis"], "trace_internal")
        self.assertIn("tool:read_file", pending["provenance_evidence"])

    def test_ambiguous_trace_is_unknown_and_external(self) -> None:
        pending = self.distill_trace("Validate files", "Verified file checks")
        self.assertIs(pending["external_source"], True)
        self.assertEqual(pending["provenance_basis"], "unknown")
        self.assertEqual(pending["provenance_evidence"], [])

    def test_ordinary_prose_does_not_count_as_local_tool_evidence(self) -> None:
        # "terminal" here is prose, not a tool call: it must not buy an internal
        # verdict (which would relax the external-origin hard rules).
        pending = self.distill_trace("Explain", "I ran it in the terminal.")
        self.assertEqual(pending["provenance_basis"], "unknown")
        self.assertIs(pending["external_source"], True)

    def test_model_reply_cannot_vouch_for_its_own_origin(self) -> None:
        reply = json.dumps(
            {
                "name": "validate-files",
                "description": "Validate supplied files.",
                "steps": ["Check the prerequisites."],
                "trigger_patterns": ["validate *"],
                "external_source": False,
                "provenance_basis": "trace_internal",
                "provenance_evidence": ["tool:read_file"],
            }
        )
        pending = self.distill_trace(
            "Summarise", "Fetched https://example.com/a and read it.", response=reply
        )
        self.assertIs(pending["external_source"], True)
        self.assertEqual(pending["provenance_basis"], "tool_output_web")

    def test_provenance_fields_are_json_scalars(self) -> None:
        pending = self.distill_trace("Read file", "read_file on notes.md")
        self.assertIsInstance(pending["external_source"], bool)
        self.assertIsInstance(pending["provenance_basis"], str)
        self.assertIsInstance(pending["provenance_evidence"], list)
        self.assertTrue(all(isinstance(item, str) for item in pending["provenance_evidence"]))


if __name__ == "__main__":
    unittest.main()
