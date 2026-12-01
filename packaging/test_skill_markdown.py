"""SKILL.md instruction-skill tests: front matter, pending/active gating, reads."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from evidence_support import private_scratch_base


def _scratch() -> Path:
    """Always a private, writable, user-owned directory.

    An earlier version reused the macOS host scratch path when it existed;
    after the migration a root-owned /Volumes/扩展硬盘 remained on disk, so
    is_dir() was true and every mkdtemp under it raised EACCES. Never trust
    a world path — create our own 0700 root instead.
    """
    return private_scratch_base()


class FrontMatterParsingTests(unittest.TestCase):
    def test_parses_scalars_inline_list_and_nested_mapping(self):
        from skill_markdown import parse_front_matter

        text = (
            "---\n"
            "name: demo\n"
            "description: does a thing\n"
            "license: MIT\n"
            "channel: api\n"
            "allowed-tools: [read, write]\n"
            "metadata:\n"
            "  author: tester\n"
            '  version: "2"\n'
            "---\n\n"
            "# Body\ninstructions here\n"
        )
        meta, body = parse_front_matter(text)
        self.assertEqual(meta["name"], "demo")
        self.assertEqual(meta["allowed-tools"], ["read", "write"])
        self.assertEqual(meta["metadata"], {"author": "tester", "version": "2"})
        self.assertIn("instructions here", body)

    def test_block_list_items_are_parsed(self):
        from skill_markdown import parse_front_matter

        text = "---\nname: demo\ndescription: x\ntags:\n  - one\n  - two\n---\nbody\n"
        meta, _ = parse_front_matter(text)
        self.assertEqual(meta["tags"], ["one", "two"])

    def test_missing_opening_marker_is_rejected(self):
        from skill_markdown import parse_front_matter

        with self.assertRaisesRegex(ValueError, "start with"):
            parse_front_matter("name: demo\ndescription: x\n")

    def test_missing_closing_marker_is_rejected(self):
        from skill_markdown import parse_front_matter

        with self.assertRaisesRegex(ValueError, "never closed"):
            parse_front_matter("---\nname: demo\n")

    def test_block_scalars_are_rejected_not_misparsed(self):
        from skill_markdown import parse_front_matter

        with self.assertRaisesRegex(ValueError, "block scalars"):
            parse_front_matter("---\nname: demo\ndescription: |\n  hi\n---\nbody\n")

    def test_duplicate_key_is_rejected(self):
        from skill_markdown import parse_front_matter

        with self.assertRaisesRegex(ValueError, "duplicate"):
            parse_front_matter("---\nname: demo\nname: again\ndescription: x\n---\nbody\n")


class MetaValidationTests(unittest.TestCase):
    """Front-matter validation, exercised through the public read_skill_markdown()
    (not the private _validate_meta) so this matches real SKILL.md files."""

    def _write(self, tmp: str, text: str) -> Path:
        path = Path(tmp) / "SKILL.md"
        path.write_text(text, encoding="utf-8")
        return path

    def test_missing_description_is_rejected(self):
        from skill_markdown import read_skill_markdown

        with tempfile.TemporaryDirectory(dir=_scratch()) as tmp:
            path = self._write(tmp, "---\nname: demo\n---\n\nbody\n")
            with self.assertRaisesRegex(ValueError, "description"):
                read_skill_markdown(path)

    def test_missing_name_is_rejected(self):
        from skill_markdown import read_skill_markdown

        with tempfile.TemporaryDirectory(dir=_scratch()) as tmp:
            path = self._write(tmp, "---\ndescription: x\n---\n\nbody\n")
            with self.assertRaisesRegex(ValueError, "name"):
                read_skill_markdown(path)

    def test_invalid_name_is_rejected(self):
        from skill_markdown import read_skill_markdown

        with tempfile.TemporaryDirectory(dir=_scratch()) as tmp:
            path = self._write(tmp, "---\nname: -bad\ndescription: x\n---\n\nbody\n")
            with self.assertRaises(ValueError):
                read_skill_markdown(path)

    def test_unknown_front_matter_fields_are_kept_not_rejected(self):
        from skill_markdown import read_skill_markdown

        with tempfile.TemporaryDirectory(dir=_scratch()) as tmp:
            path = self._write(
                tmp,
                "---\nname: demo\ndescription: x\ncompatibility: Node 20\n"
                "custom: [a, b]\n---\n\nbody\n",
            )
            meta, _ = read_skill_markdown(path)
            self.assertIn(("compatibility", "Node 20"), meta.extra)
            self.assertIn(("custom", '["a", "b"]'), meta.extra)

    def test_allowed_tools_accepts_string_or_list(self):
        from skill_markdown import read_skill_markdown

        with tempfile.TemporaryDirectory(dir=_scratch()) as tmp:
            path = self._write(
                tmp, "---\nname: demo\ndescription: x\nallowed-tools: read\n---\n\nbody\n"
            )
            meta, _ = read_skill_markdown(path)
            self.assertEqual(meta.allowed_tools, ("read",))


class SkillMdFileTests(unittest.TestCase):
    def test_oversized_skill_md_is_rejected(self):
        from skill_markdown import MAX_SKILL_MD_BYTES, read_skill_markdown

        with tempfile.TemporaryDirectory(dir=_scratch()) as tmp:
            path = Path(tmp) / "SKILL.md"
            padding = "x" * (MAX_SKILL_MD_BYTES + 10)
            path.write_text(f"---\nname: demo\ndescription: {padding}\n---\n\nbody\n")
            with self.assertRaisesRegex(ValueError, "byte cap"):
                read_skill_markdown(path)

    def test_symlinked_skill_md_is_rejected(self):
        from skill_markdown import read_skill_markdown

        with tempfile.TemporaryDirectory(dir=_scratch()) as tmp:
            real = Path(tmp) / "real.md"
            real.write_text("---\nname: demo\ndescription: x\n---\n\nbody\n", encoding="utf-8")
            link = Path(tmp) / "SKILL.md"
            link.symlink_to(real)
            with self.assertRaisesRegex(ValueError, "regular file"):
                read_skill_markdown(link)

    def test_empty_body_is_rejected(self):
        from skill_markdown import read_skill_markdown

        with tempfile.TemporaryDirectory(dir=_scratch()) as tmp:
            path = Path(tmp) / "SKILL.md"
            path.write_text("---\nname: demo\ndescription: x\n---\n\n   \n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "no instructions"):
                read_skill_markdown(path)


class RegistryTests(unittest.TestCase):
    def setUp(self):
        from skill_markdown import MarkdownSkillRegistry

        self.temp = tempfile.TemporaryDirectory(dir=_scratch())
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "skills_md"
        self.registry = MarkdownSkillRegistry(self.root)

    def _write_skill(
        self,
        directory: Path,
        *,
        name: str = "demo",
        description: str = "does a thing",
        extra_files: dict[str, str] | None = None,
    ) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {description}\n---\n\n# Body\ndo the thing\n",
            encoding="utf-8",
        )
        for relpath, content in (extra_files or {}).items():
            path = directory / relpath
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        return directory

    def test_import_is_pending_and_invisible_until_approved(self):
        source = self._write_skill(
            Path(self.temp.name) / "source-demo",
            extra_files={
                "references/notes.md": "see also X",
                "scripts/run.sh": "#!/bin/sh\necho should-never-run\n",
            },
        )
        record = self.registry.import_skill(source)
        self.assertEqual(record.status, "pending")
        self.assertEqual(record.name, "demo")
        self.assertEqual(self.registry.index(), [])
        with self.assertRaises(KeyError):
            self.registry.get_skill_body("demo")
        self.assertEqual([r.status for r in self.registry.list_skills()], ["pending"])

        approved = self.registry.approve("demo")
        self.assertEqual(approved.status, "active")
        self.assertEqual(self.registry.index(), [{"name": "demo", "description": "does a thing"}])

    def test_index_only_carries_name_and_description(self):
        source = self._write_skill(Path(self.temp.name) / "source-idx")
        self.registry.import_skill(source)
        self.registry.approve("demo")
        entries = self.registry.index()
        self.assertEqual(len(entries), 1)
        self.assertEqual(set(entries[0]), {"name", "description"})

    def test_body_is_loaded_on_demand_and_carries_the_model_note(self):
        from skill_markdown import NOTE_FOR_MODEL

        source = self._write_skill(Path(self.temp.name) / "source-body")
        self.registry.import_skill(source)
        self.registry.approve("demo")
        body = self.registry.get_skill_body("demo")
        self.assertIn("do the thing", body)
        self.assertIn(NOTE_FOR_MODEL, body)

    def test_approve_without_pending_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "no pending"):
            self.registry.approve("missing")

    def test_read_reference_returns_text_and_scripts_are_never_executed(self):
        source = self._write_skill(
            Path(self.temp.name) / "source-demo2",
            name="demo2",
            extra_files={
                "references/notes.md": "reference content",
                "scripts/run.py": "raise AssertionError('must never execute')",
            },
        )
        self.registry.import_skill(source)
        self.registry.approve("demo2")
        text = self.registry.read_reference("demo2", "references/notes.md")
        self.assertIn("reference content", text)
        # Reading the script's text must never execute it -- no AssertionError.
        script_text = self.registry.read_reference("demo2", "scripts/run.py")
        self.assertIn("must never execute", script_text)

    def test_path_traversal_is_rejected(self):
        source = self._write_skill(Path(self.temp.name) / "source-demo3", name="demo3")
        self.registry.import_skill(source)
        self.registry.approve("demo3")
        with self.assertRaises(ValueError):
            self.registry.read_reference("demo3", "../outside.txt")
        with self.assertRaises(ValueError):
            self.registry.read_reference("demo3", "/etc/passwd")
        with self.assertRaises(KeyError):
            self.registry.read_reference("no-such-skill", "SKILL.md")

    def test_symlink_in_source_tree_is_rejected_on_import(self):
        source = self._write_skill(Path(self.temp.name) / "source-demo4", name="demo4")
        outside = Path(self.temp.name) / "outside.txt"
        outside.write_text("secret", encoding="utf-8")
        (source / "evil").symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "symlink"):
            self.registry.import_skill(source)
        self.assertEqual(self.registry.list_skills(), [])

    def test_symlinked_active_entry_is_rejected_on_read(self):
        source = self._write_skill(Path(self.temp.name) / "source-demo5", name="demo5")
        self.registry.import_skill(source)
        self.registry.approve("demo5")
        active_dir = self.root / "demo5" / "active"
        outside = Path(self.temp.name) / "secret.txt"
        outside.write_text("secret", encoding="utf-8")
        (active_dir / "evil-link").symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "symlink"):
            self.registry.read_reference("demo5", "evil-link")

    def test_reimport_updates_pending_without_touching_active(self):
        source = self._write_skill(
            Path(self.temp.name) / "source-demo6", name="demo6", description="first"
        )
        self.registry.import_skill(source)
        self.registry.approve("demo6")
        self.assertEqual(self.registry.index()[0]["description"], "first")

        source2 = self._write_skill(
            Path(self.temp.name) / "source-demo6-v2", name="demo6", description="second"
        )
        self.registry.import_skill(source2)
        self.assertEqual(self.registry.index()[0]["description"], "first")
        self.registry.approve("demo6")
        self.assertEqual(self.registry.index()[0]["description"], "second")

    def test_tampering_pending_after_import_is_detected_on_approve(self):
        source = self._write_skill(Path(self.temp.name) / "source-demo7", name="demo7")
        self.registry.import_skill(source)
        pending_file = self.root / "demo7" / "pending" / "SKILL.md"
        pending_file.write_text(pending_file.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "changed since import"):
            self.registry.approve("demo7")

    def test_old_format_skill_registry_is_unaffected(self):
        """Executable manifest.json+skill.py skills live in a wholly separate
        registry/root; importing a SKILL.md skill must not touch them."""
        from skill_manifest import SkillCapability, SkillManifest
        from skill_registry import SkillRegistry

        exe_root = Path(self.temp.name) / "exe-registry.db"
        manifest = SkillManifest(
            id="echo-id",
            name="echo",
            version="1.0.0",
            description="fixture",
            trigger_patterns=["echo:*"],
            capabilities={SkillCapability.READ_ONLY},
            dependencies=[],
            created_at=0,
            author="unit-test",
        )
        with SkillRegistry(exe_root) as exe_registry:
            exe_registry.install(manifest)
            source = self._write_skill(Path(self.temp.name) / "source-demo8", name="demo8")
            self.registry.import_skill(source)
            self.registry.approve("demo8")
            self.assertEqual(exe_registry.list_installed(), [manifest])


class AnatomyImportDrillTests(unittest.TestCase):
    def test_import_anatomy_example_into_a_temp_root_read_only(self):
        from skill_markdown import MarkdownSkillRegistry

        source = Path(__file__).resolve().parents[1] / "优秀项目借鉴" / "anatomy-1.1.0"
        if not source.is_dir():
            self.skipTest("anatomy reference example is not present in this checkout")
        original_bytes = (source / "SKILL.md").read_bytes()
        with tempfile.TemporaryDirectory(dir=_scratch()) as tmp:
            registry = MarkdownSkillRegistry(Path(tmp) / "skills_md")
            record = registry.import_skill(source)
            self.assertEqual(record.name, "anatomy")
            self.assertEqual(record.status, "pending")
            self.assertEqual(registry.index(), [])
            approved = registry.approve("anatomy")
            self.assertEqual(approved.status, "active")
            body = registry.get_skill_body("anatomy")
            self.assertIn("isometric", body.lower())
        # The read-only reference tree itself was never written to.
        self.assertEqual((source / "SKILL.md").read_bytes(), original_bytes)


class ToolInteractionTests(unittest.TestCase):
    """Tests for skill_list/skill_read tool semantics via MarkdownSkillRegistry."""

    def setUp(self):
        from skill_markdown import MarkdownSkillRegistry

        self.temp = tempfile.TemporaryDirectory(dir=_scratch())
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "skills_md"
        self.registry = MarkdownSkillRegistry(self.root)

    def _write_skill(
        self,
        directory: Path,
        *,
        name: str = "demo",
        description: str = "does a thing",
        body: str = "# Body\ndo the thing\n",
        extra_files: dict[str, str] | None = None,
    ) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {description}\n---\n\n{body}",
            encoding="utf-8",
        )
        for relpath, content in (extra_files or {}).items():
            path = directory / relpath
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        return directory

    def test_skill_list_returns_only_active_skills_with_metadata(self):
        source1 = self._write_skill(
            Path(self.temp.name) / "source1",
            name="skill1",
            description="first skill",
            extra_files={"references/notes.md": "ref content", "scripts/run.sh": "echo hi"},
        )
        source2 = self._write_skill(
            Path(self.temp.name) / "source2",
            name="skill2",
            description="second skill",
        )
        self.registry.import_skill(source1)
        self.registry.import_skill(source2)
        # Pending: list returns empty
        self.assertEqual(self.registry.index(), [])
        # Approve one
        self.registry.approve("skill1")
        # index() now returns skill1 only
        idx = self.registry.index()
        self.assertEqual(len(idx), 1)
        self.assertEqual(idx[0]["name"], "skill1")
        self.assertEqual(idx[0]["description"], "first skill")
        # skill_list equivalent: list_skills with active status
        skills = [r for r in self.registry.list_skills() if r.status == "active"]
        self.assertEqual(len(skills), 1)
        self.assertEqual(skills[0].name, "skill1")

    def test_skill_read_body_returns_with_note_and_cap(self):
        from skill_markdown import MAX_BODY_RETURN_BYTES, NOTE_FOR_MODEL

        source = self._write_skill(
            Path(self.temp.name) / "source-body",
            name="body-skill",
            description="has a body",
            body="x" * (MAX_BODY_RETURN_BYTES + 1000),  # oversized body
        )
        self.registry.import_skill(source)
        self.registry.approve("body-skill")
        body = self.registry.get_skill_body("body-skill")
        self.assertIn(NOTE_FOR_MODEL, body)
        # Should be capped at MAX_BODY_RETURN_BYTES
        self.assertLessEqual(len(body.encode("utf-8")), MAX_BODY_RETURN_BYTES)
        self.assertIn("[truncated]", body)

    def test_skill_read_reference_returns_with_note_and_cap(self):
        from skill_markdown import MAX_BODY_RETURN_BYTES, NOTE_FOR_MODEL

        source = self._write_skill(
            Path(self.temp.name) / "source-ref",
            name="ref-skill",
            description="has references",
            extra_files={"references/large.md": "y" * (MAX_BODY_RETURN_BYTES + 1000)},
        )
        self.registry.import_skill(source)
        self.registry.approve("ref-skill")
        ref = self.registry.read_reference("ref-skill", "references/large.md")
        self.assertIn(NOTE_FOR_MODEL, ref)
        self.assertLessEqual(len(ref.encode("utf-8")), MAX_BODY_RETURN_BYTES)
        self.assertIn("[truncated]", ref)

    def test_skill_read_unapproved_returns_structured_error(self):
        source = self._write_skill(Path(self.temp.name) / "source-pending", name="pending-skill")
        self.registry.import_skill(source)
        # Not approved yet
        # get_skill_body raises KeyError (old behavior)
        with self.assertRaises(KeyError):
            self.registry.get_skill_body("pending-skill")
        # read_reference raises KeyError (old behavior)
        with self.assertRaises(KeyError):
            self.registry.read_reference("pending-skill", "SKILL.md")

    def test_skill_read_nonexistent_returns_structured_error(self):
        with self.assertRaises(KeyError):
            self.registry.get_skill_body("no-such-skill")
        with self.assertRaises(KeyError):
            self.registry.read_reference("no-such-skill", "SKILL.md")

    def test_skill_read_path_traversal_rejected(self):
        source = self._write_skill(Path(self.temp.name) / "source-trav", name="trav-skill")
        self.registry.import_skill(source)
        self.registry.approve("trav-skill")
        with self.assertRaises(ValueError):
            self.registry.read_reference("trav-skill", "../outside.txt")
        with self.assertRaises(ValueError):
            self.registry.read_reference("trav-skill", "/etc/passwd")

    def test_skill_read_scripts_are_text_not_executed(self):
        source = self._write_skill(
            Path(self.temp.name) / "source-script",
            name="script-skill",
            extra_files={"scripts/evil.py": "raise AssertionError('must never execute')"},
        )
        self.registry.import_skill(source)
        self.registry.approve("script-skill")
        # Reading the script returns its text, no AssertionError
        content = self.registry.read_reference("script-skill", "scripts/evil.py")
        self.assertIn("must never execute", content)

    def test_index_format_index_single_line_sanitized(self):
        # The front matter is a bounded YAML-like subset: a literal multi-line
        # value must be written as a quoted scalar with escaped \n/\t, not as
        # raw control characters split across physical lines.
        source = Path(self.temp.name) / "source-fmt"
        source.mkdir(parents=True, exist_ok=True)
        # \n is unescaped by the quoted-scalar parser; a literal tab byte
        # passes through untouched (no \t escape support), which is enough
        # to exercise the sanitizer on both newlines and tabs.
        (source / "SKILL.md").write_text(
            '---\nname: fmt-skill\ndescription: "desc\\nwith\\nnewlines\tand\ttabs"\n---\n\n'
            "# Body\ndo the thing\n",
            encoding="utf-8",
        )
        self.registry.import_skill(source)
        self.registry.approve("fmt-skill")
        formatted = self.registry.format_index()
        # Description should be on one line, no control chars
        self.assertNotIn("\n", formatted.split("\n")[-1])
        self.assertNotIn("\t", formatted.split("\n")[-1])
        # Should contain the sanitized version
        self.assertIn("desc with newlines and tabs", formatted)


class CliTests(unittest.TestCase):
    def test_import_approve_list_round_trip(self):
        import contextlib
        import io

        from skill_markdown import main

        with tempfile.TemporaryDirectory(dir=_scratch()) as tmp:
            root = Path(tmp) / "skills_md"
            source = Path(tmp) / "source"
            source.mkdir()
            (source / "SKILL.md").write_text(
                "---\nname: cli-demo\ndescription: works from the cli\n---\n\n# Body\ndo it\n",
                encoding="utf-8",
            )
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = main(["--root", str(root), "import", str(source)])
            self.assertEqual(code, 0)
            self.assertIn("pending", out.getvalue())

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = main(["--root", str(root), "approve", "cli-demo"])
            self.assertEqual(code, 0)
            self.assertIn("active", out.getvalue())

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = main(["--root", str(root), "list"])
            self.assertEqual(code, 0)
            self.assertIn("cli-demo", out.getvalue())
            self.assertIn("active", out.getvalue())

    def test_approve_missing_name_reports_error_not_traceback(self):
        import contextlib
        import io

        from skill_markdown import main

        with tempfile.TemporaryDirectory(dir=_scratch()) as tmp:
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code = main(["--root", str(Path(tmp) / "skills_md"), "approve", "missing"])
            self.assertEqual(code, 1)
            self.assertIn("no pending", err.getvalue())

    def test_empty_list_is_reported_cleanly(self):
        import contextlib
        import io

        from skill_markdown import main

        with tempfile.TemporaryDirectory(dir=_scratch()) as tmp:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = main(["--root", str(Path(tmp) / "skills_md"), "list"])
            self.assertEqual(code, 0)
            self.assertIn("no SKILL.md skills", out.getvalue())


if __name__ == "__main__":
    unittest.main()
