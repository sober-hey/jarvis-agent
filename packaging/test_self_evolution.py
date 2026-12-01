"""Offline evolution regression tests with real, thread-affine SQLite stores."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch
from urllib.error import URLError

import product_home
import self_evolution as evo_module
from inner_loop import MindStore
from self_evolution import SelfEvolution, _default_eval
from skill_manifest import SkillManifest
from skill_registry import SkillRegistry

SCRATCH = Path(tempfile.gettempdir()) / "jarvis-evo-test-scratch"


def _build_evolution(case: unittest.TestCase) -> tuple[Any, Any]:
    """Return (evolution, mind) on an isolated root; no daemon, socket or network."""
    tmp = tempfile.TemporaryDirectory(prefix="hf-eval-")
    case.addCleanup(tmp.cleanup)
    root = Path(tmp.name)
    with patch.object(product_home, "protected_paths", return_value=()):
        mind = MindStore(root)
    registry = SkillRegistry(root / "skills" / "registry.db")
    case.addCleanup(registry.close)
    messages: list[dict] = []

    def enqueue(text: str, **kw: Any) -> str:
        messages.append({"text": text, **kw})
        return str(len(messages))

    loader = SimpleNamespace(
        root=root / "skills",
        registry=registry,
        search_fn=lambda *a, **kw: [],
        context=SimpleNamespace(outreach=SimpleNamespace(enqueue=enqueue)),
    )
    with patch.object(SelfEvolution, "_preload_modules", lambda *_: None):
        evo = SelfEvolution(root, mind, cast(Any, loader))
    return evo, mind


def _count_records(mind: Any, category: str) -> int:
    with mind.connection() as db:
        return int(
            db.execute(
                "SELECT COUNT(*) FROM entries WHERE category=?", (category,)
            ).fetchone()[0]
        )


class SelfEvolutionThreadTests(unittest.TestCase):
    def setUp(self) -> None:
        SCRATCH.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="root-", dir=SCRATCH)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        # Allow this test-owned host scratch fixture only; all real path/mode
        # validation remains in place. Never open the operator's product root.
        with patch.object(product_home, "protected_paths", return_value=()):
            self.mind = MindStore(self.root)
        self.registry = SkillRegistry(self.root / "skills" / "registry.db")
        self.addCleanup(self.registry.close)
        self.messages: list[dict[str, Any]] = []

        def enqueue(text: str, **kwargs: Any) -> str:
            self.messages.append({"text": text, **kwargs})
            return str(len(self.messages))

        def search_fixture(*_args: Any, **_kwargs: Any) -> list[dict[str, str]]:
            return []

        def no_preload(_evolution: Any) -> None:
            pass

        self.loader = SimpleNamespace(
            root=self.root / "skills",
            registry=self.registry,
            search_fn=search_fixture,
            context=SimpleNamespace(outreach=SimpleNamespace(enqueue=enqueue)),
        )
        with patch.object(SelfEvolution, "_preload_modules", no_preload):
            self.evolution = SelfEvolution(self.root, self.mind, cast(Any, self.loader))
        self.evolution.register_module(
            SimpleNamespace(
                self_evaluate=lambda: {
                    "module": "fixture_module",
                    "domain": "sleep data validation",
                    "current_version": "1.0.0",
                    "known_limitations": ["fixture missing adapter"],
                    "improvement_directions": ["read only adapter"],
                    "last_evaluated_at": datetime.now(UTC).isoformat(),
                }
            )
        )
        self.review_prompts: list[str] = []

        def reviewer(prompt: str) -> dict[str, str]:
            self.review_prompts.append(prompt)
            return {
                "text": json.dumps(
                    {
                        "estimated_value": 0.9,
                        "summary": "Read-only fixture data validation adapter.",
                        "skill_name": "fixture_adapter",
                        "useful": True,
                        "novel": True,
                        "evidence_sufficient": True,
                        "requires_core_change": False,
                        "rationale": "Addresses the supplied fixture gap.",
                    }
                )
            }

        self.evolution.reviewer = reviewer
        http_patch = patch.object(
            SelfEvolution, "_http", side_effect=AssertionError("network forbidden")
        )
        self.addCleanup(http_patch.stop)
        http_patch.start()
        candidates_patch = patch.object(
            SelfEvolution,
            "_candidates",
            return_value=[
                {
                    "url": "https://github.com/example/fixture-adapter",
                    "updated": datetime.now(UTC).isoformat(),
                    "title": "Fixture adapter",
                    "content": "Offline metadata only",
                }
            ],
        )
        self.addCleanup(candidates_patch.stop)
        candidates_patch.start()

    def worker(self, method: Any, *args: Any, **kwargs: Any) -> Any:
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(method, *args, **kwargs).result(timeout=5)

    def assert_research_succeeded(self, proposals: list[Any]) -> None:
        # Research catches review exceptions, so asserting only no thread crash
        # or a completion row misses ProgrammingError and yields false greens.
        self.assertEqual(self.evolution.last_session_errors, [])
        self.assertEqual(self.mind.recent("evolution_research_error", 100), [])
        self.assertEqual(len(proposals), 1)
        self.assertEqual(len(self.review_prompts), 1)
        self.assertTrue(proposals[0].requires_human_approval)
        self.assertEqual(self.mind.count("evolution_review"), 1)
        self.assertEqual(self.mind.count("evolution_proposal_approval"), 0)
        self.assertEqual(self.mind.count("evolution_proposal_processed"), 0)

    def test_background_research_uses_real_registry_created_on_main_thread(self) -> None:
        proposals = self.worker(self.evolution.research_session)
        self.assert_research_succeeded(proposals)
        self.assertEqual(self.registry.list_installed(), [])

    def test_background_weekly_uses_real_registry_created_on_main_thread(self) -> None:
        monday = datetime(2026, 10, 19, tzinfo=UTC)
        proposals = self.worker(self.evolution.run_weekly_if_due, now=monday)
        self.assert_research_succeeded(proposals)
        self.assertEqual(self.mind.count("evolution_weekly_completed"), 1)
        # 已申报的语义变化：旧=提案评审证据经 outreach 入 iMessage 队列（self.messages+1）；
        # 新=_notify_pending 改走 presenter(source=evolution)→只写内部账/总线，不再碰 outreach。
        self.assertEqual(len(self.messages), 0)
        import escalation_gate
        self.assertTrue(escalation_gate.read_today(self.root, "internal"))
        self.assertEqual(self.worker(self.evolution.run_weekly_if_due, now=monday), [])
        self.assertEqual(self.mind.count("evolution_research_session"), 1)

    def test_manual_research_can_recover_a_completed_week_without_resetting_it(self) -> None:
        monday = datetime(2026, 10, 19, tzinfo=UTC)
        reviewer = self.evolution.reviewer
        with patch.object(self.evolution, "reviewer", side_effect=ValueError("fixture failure")):
            self.assertEqual(self.worker(self.evolution.run_weekly_if_due, now=monday), [])
        completed = self.mind.recent("evolution_weekly_completed", 1)
        self.assertEqual(
            completed[0]["payload"]["errors"], [{"stage": "review", "error_type": "ValueError"}]
        )
        # Normal weekly scheduling must remain idempotent, even after repair.
        self.evolution.reviewer = reviewer
        self.assertEqual(self.worker(self.evolution.run_weekly_if_due, now=monday), [])
        proposals = self.worker(self.evolution.research_session)
        self.assertEqual(len(proposals), 1)
        self.assertEqual(self.evolution.last_session_errors, [])
        self.assertEqual(self.mind.recent("evolution_weekly_completed", 1), completed)
        self.assertEqual(self.mind.count("evolution_research_session"), 2)
        self.assertEqual(self.mind.count("evolution_proposal_approval"), 0)
        self.assertEqual(self.mind.count("evolution_proposal_processed"), 0)

    def manifest(self) -> SkillManifest:
        return SkillManifest(
            id="fixture-skill",
            name="fixture_adapter",
            version="1.0.0",
            description="Fixture data validation",
            trigger_patterns=[],
            capabilities=set(),
            dependencies=[],
            created_at=0,
            author="fixture",
        )

    def test_closed_loader_registry_is_not_reused(self) -> None:
        self.registry.close()
        proposals = self.worker(self.evolution.research_session)
        self.assert_research_succeeded(proposals)

    def test_registry_handles_are_closed_after_success_and_exception(self) -> None:
        import sqlite3

        def check() -> None:
            evolution: Any = self.evolution
            factory = evolution._registry
            with factory() as registry:
                connection = registry._connection
                self.assertEqual(registry.list_installed(), [])
            with self.assertRaises(sqlite3.ProgrammingError):
                connection.execute("SELECT 1")
            failed_connection: Any = None
            with self.assertRaisesRegex(RuntimeError, "fixture failure"):
                with factory() as registry:
                    failed_connection = registry._connection
                    raise RuntimeError("fixture failure")
            with self.assertRaises(sqlite3.ProgrammingError):
                failed_connection.execute("SELECT 1")

        self.worker(check)
        self.assertEqual(self.registry.list_installed(), [])

    def test_ordinary_install_refuses_python_skills_until_the_tmp_total_is_capped(self) -> None:
        """rss9: this path stamps no SELF_WRITTEN, so it needs the total cap first."""
        proposals = self.worker(self.evolution.research_session)
        self.assert_research_succeeded(proposals)
        proposal_id = proposals[0].proposal_id
        code = "def run():\n    return 'fixture'\n"
        manifest = self.manifest()
        self.worker(self.evolution.approve_proposal, proposal_id, code, manifest, reviewer="Hermes")
        with self.assertRaises(PermissionError) as caught:
            self.worker(self.evolution.apply_proposal, proposal_id, code, manifest)
        self.assertIn(evo_module.WORKER_TMP_TOTAL_PREREQUISITE, str(caught.exception))
        self.assertFalse((self.loader.root / manifest.name).exists())
        self.assertEqual(self.registry.list_installed(), [])

    @patch.object(evo_module, "WORKER_TMP_TOTAL_CAPPED", True)
    def test_background_operator_install_keeps_exact_approval_gate(self) -> None:
        proposals = self.worker(self.evolution.research_session)
        self.assert_research_succeeded(proposals)
        proposal_id = proposals[0].proposal_id
        code = "def run():\n    return 'fixture'\n"
        manifest = self.manifest()
        with self.assertRaises(PermissionError):
            self.worker(self.evolution.apply_proposal, proposal_id, code, manifest)
        with self.assertRaises(PermissionError):
            self.worker(
                self.evolution.approve_proposal, proposal_id, code, manifest, reviewer="untrusted"
            )
        self.assertFalse((self.loader.root / manifest.name).exists())
        self.worker(self.evolution.approve_proposal, proposal_id, code, manifest, reviewer="Hermes")
        with self.assertRaises(PermissionError):
            self.worker(self.evolution.apply_proposal, proposal_id, code + "# changed\n", manifest)
        installed = self.worker(self.evolution.apply_proposal, proposal_id, code, manifest)
        self.assertEqual((installed / "skill.py").read_text(), code)
        # registry stores the stamped manifest (with implementation_sha256 filled in);
        # compare identity fields rather than the whole frozen dataclass.
        stored = self.registry.get(manifest.name)
        self.assertIsNotNone(stored)
        self.assertEqual(stored.id, manifest.id)
        self.assertEqual(stored.name, manifest.name)
        self.assertEqual(stored.version, manifest.version)
        self.assertEqual(self.evolution.get_pending_proposals(), [])
        self.assertEqual(self.mind.count("evolution_proposal_approval"), 1)
        self.assertEqual(self.mind.count("evolution_proposal_processed"), 1)
        with self.assertRaises(ValueError):
            self.worker(self.evolution.apply_proposal, proposal_id, code, manifest)

    def test_inventory_is_fresh_and_installed_duplicates_are_rejected(self) -> None:
        # Evolution was already constructed; a cached inventory would miss this.
        manifest = self.manifest()
        self.registry.install(manifest)
        self.assertEqual(self.worker(self.evolution.research_session), [])
        self.assertEqual(self.evolution.last_session_errors, [])
        self.assertIn(manifest.name, self.review_prompts[0])
        self.assertEqual(self.mind.count("evolution_review"), 1)
        self.assertEqual(self.mind.count("evolution_proposal"), 0)

    def test_existing_pending_proposal_research_is_deduplicated_across_workers(self) -> None:
        first = self.worker(self.evolution.research_session)
        self.assert_research_succeeded(first)
        self.assertEqual(self.worker(self.evolution.research_session), [])
        self.assertEqual(self.evolution.last_session_errors, [])
        self.assertEqual(self.mind.count("evolution_proposal"), 1)
        self.assertEqual(len(self.review_prompts), 1)


class HuggingFaceAndEvalTests(unittest.TestCase):
    """A4: HF source filter, license evaluator, and capability proposal path."""

    def _make_hf_item(
        self,
        model_id: str,
        *,
        days_old: int = 5,
        downloads: int = 500,
        license_tag: str = "license:apache-2.0",
    ) -> dict:
        from datetime import datetime
        updated = (datetime.now(UTC) - timedelta(days=days_old)).strftime(
            "%Y-%m-%dT%H:%M:%S.000Z"
        )
        return {
            "id": model_id,
            "lastModified": updated,
            "downloads": downloads,
            "likes": 10,
            "pipeline_tag": "text-classification",
            "tags": [license_tag, "pytorch"],
            "cardData": {"description": "A test model for " + model_id},
        }

    def _make_evolution(self) -> tuple[Any, Any]:
        """Return (evolution, mind) with an isolated temp root."""
        return _build_evolution(self)

    def test_hf_candidates_age_and_download_filter(self) -> None:
        """Only items within MAX_AGE and downloads>=100 pass the filter."""
        import datetime as _dt
        evo, _ = self._make_evolution()
        old_str = (
            _dt.datetime.now(_dt.UTC) - _dt.timedelta(days=60)
        ).strftime("%Y-%m-%dT%H:%M:%S.000Z")

        good = self._make_hf_item("org/model-good", days_old=3, downloads=200)
        too_old = dict(self._make_hf_item("org/model-old", days_old=3, downloads=200),
                       lastModified=old_str)
        too_few = self._make_hf_item("org/model-few", days_old=3, downloads=5)

        def fake_http(url: str) -> bytes:
            if "search=" in url:
                return json.dumps([good, too_old, too_few]).encode()
            raise AssertionError("unexpected URL: " + url)

        with patch.object(evo, "_http", side_effect=fake_http):
            candidates = evo._api_candidates("text classification")

        hf = [c for c in candidates if c.get("kind") == "huggingface"]
        self.assertTrue(len(hf) >= 1, "expected at least one HuggingFace candidate")
        for c in hf:
            self.assertNotIn("model-old", c["url"])
            self.assertNotIn("model-few", c["url"])

    def test_default_eval_license_classification(self) -> None:
        passed = _default_eval({"license": "license:apache-2.0"})
        self.assertEqual(passed["status"], "passed")
        self.assertEqual(passed["reason"], "license_ok")

        nc = _default_eval({"license": "license:cc-by-nc-4.0"})
        self.assertEqual(nc["status"], "needs_sir_judgment")
        self.assertEqual(nc["reason"], "non_commercial_license")

        failed = _default_eval({"license": "license:proprietary"})
        self.assertEqual(failed["status"], "failed")

        unknown = _default_eval({"license": "license:my-custom-license"})
        self.assertEqual(unknown["status"], "needs_sir_judgment")
        self.assertEqual(unknown["reason"], "unknown_license")

    def test_failed_license_skips_proposal_counts_two_from_three(self) -> None:
        """apache-2.0 (passed) + cc-by-nc (needs_sir_judgment) -> 2; proprietary -> 0 proposals."""
        evo, mind = self._make_evolution()
        now_str = __import__("datetime").datetime.now(
            __import__("datetime").timezone.utc
        ).isoformat()

        candidates = [
            {
                "kind": "huggingface",
                "url": "https://huggingface.co/org/model-apache",
                "title": "org/model-apache",
                "updated": now_str,
                "license": "license:apache-2.0",
                "content": "Apache model",
            },
            {
                "kind": "huggingface",
                "url": "https://huggingface.co/org/model-nc",
                "title": "org/model-nc",
                "updated": now_str,
                "license": "license:cc-by-nc-4.0",
                "content": "NC model",
            },
            {
                "kind": "huggingface",
                "url": "https://huggingface.co/org/model-prop",
                "title": "org/model-prop",
                "updated": now_str,
                "license": "license:proprietary",
                "content": "Proprietary model",
            },
        ]

        reviewer_calls: list[str] = []

        def reviewer(prompt: str) -> dict:
            reviewer_calls.append(prompt)
            # Extract which model is being reviewed.
            idx = len(reviewer_calls)
            return {
                "text": json.dumps({
                    "estimated_value": 0.9,
                    "summary": "Useful HF model " + str(idx),
                    "skill_name": "hf_model_" + str(idx),
                    "useful": True,
                    "novel": True,
                    "evidence_sufficient": True,
                    "requires_core_change": False,
                    "rationale": "Addresses domain gap.",
                })
            }

        evo.reviewer = reviewer

        with patch.object(evo, "_candidates", return_value=candidates):
            proposals = evo._research(["text classification"])

        # Proprietary -> failed -> skipped; the other two should produce proposals.
        self.assertEqual(len(proposals), 2, f"expected 2 proposals, got {len(proposals)}: {proposals}")
        errors = [e for e in evo.last_session_errors if "eval_failed" in e["stage"]]
        self.assertEqual(len(errors), 1, "one eval_failed error expected for proprietary")

    def test_capability_proposal_adds_catalog_entry(self) -> None:
        """Approving a capability proposal writes to the catalog override file."""
        import pathlib
        import tempfile
        tmp = tempfile.TemporaryDirectory(prefix="cap-prop-")
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name)
        with patch.object(product_home, "protected_paths", return_value=()):
            mind = MindStore(root)
        registry = SkillRegistry(root / "skills" / "registry.db")
        self.addCleanup(registry.close)
        loader = SimpleNamespace(
            root=root / "skills",
            registry=registry,
            search_fn=lambda *a, **kw: [],
            context=SimpleNamespace(outreach=SimpleNamespace(enqueue=lambda *a, **kw: "1")),
        )
        with patch.object(SelfEvolution, "_preload_modules", lambda *_: None):
            evo = SelfEvolution(root, mind, cast(Any, loader))

        # Inject a fake capability proposal directly into MindStore.
        import hashlib as _hl
        now_str = __import__("datetime").datetime.now(
            __import__("datetime").timezone.utc
        ).isoformat()
        proposal_id_row = mind.append(
            "evolution_proposal",
            {
                "topic": "vision models",
                "summary": "HF model for image classification",
                "skill_name": "hf_image_cls",
                "estimated_value": 0.9,
                "source_url": "https://huggingface.co/org/test-vision-model",
                "requires_human_approval": True,
                "created_at": now_str,
                "processed": False,
                "fingerprint": _hl.sha256(b"test-vision-model").hexdigest(),
                "proposal_type": "capability",
                "eval_result": {"status": "passed", "reason": "license_ok", "license": "apache-2.0"},
                "catalog_entry_draft": {
                    "id": "org-test-vision-model",
                    "name": "org/test-vision-model",
                    "source_url": "https://huggingface.co/org/test-vision-model",
                    "license": "license:apache-2.0",
                    "authorization": "L3",
                },
            },
            source="self_evolution",
        )
        proposal_id = proposal_id_row["id"]

        # apply_proposal for capability type should write catalog, not skill files.
        from skill_manifest import SkillManifest
        dummy_manifest = SkillManifest(
            id="hf-image-cls",
            name="hf_image_cls",
            version="1.0.0",
            description="Placeholder",
            trigger_patterns=[],
            capabilities=set(),
            dependencies=[],
            created_at=0,
            author="fixture",
        )
        result_path = evo.apply_proposal(proposal_id, "def run(): pass\n", dummy_manifest)
        # For capability proposals, apply_proposal returns the data root.
        self.assertEqual(result_path, root)

        # The catalog override file must exist and contain the entry with L3.
        from capability_catalog import CapabilityCatalog
        catalog = CapabilityCatalog(root)
        override = catalog._read_override()
        self.assertIsNotNone(override, "catalog override file must be written")
        entries = override.get("entries", {})
        self.assertIn("org-test-vision-model", entries, f"entries: {entries}")
        self.assertEqual(entries["org-test-vision-model"]["authorization"], "L3")


class SelfEvolutionEvaluationTests(unittest.TestCase):
    def test_self_evaluate_returns_valid_public_metadata_with_real_timestamp(self) -> None:
        # Metadata evaluation must not require live stores or private module state.
        evolution = object.__new__(SelfEvolution)
        evaluate = getattr(evolution, "self_evaluate", None)
        self.assertTrue(callable(evaluate), "SelfEvolution needs a real self_evaluate hook")
        before = datetime.now(UTC)
        typed_evolution: Any = evolution
        metadata = typed_evolution._evaluation(evolution)
        after = datetime.now(UTC)
        self.assertEqual(metadata["module"], "self_evolution")
        self.assertEqual(
            set(metadata),
            {
                "module",
                "domain",
                "current_version",
                "known_limitations",
                "improvement_directions",
                "last_evaluated_at",
            },
        )
        self.assertTrue(metadata["known_limitations"])
        self.assertTrue(metadata["improvement_directions"])
        evaluated = datetime.fromisoformat(metadata["last_evaluated_at"])
        self.assertIsNotNone(evaluated.utcoffset())
        self.assertLessEqual(before, evaluated)
        self.assertLessEqual(evaluated, after)

    def test_self_evaluate_does_not_read_or_write_stores_or_call_services(self) -> None:
        import socket
        import sqlite3
        import subprocess
        from contextlib import ExitStack

        evolution = object.__new__(SelfEvolution)
        evaluate = evolution.self_evaluate
        blocked = AssertionError("self_evaluate must be metadata-only")
        with ExitStack() as guards:
            for target, method in (
                (Path, "open"),
                (sqlite3, "connect"),
                (socket, "create_connection"),
                (subprocess, "run"),
                (SelfEvolution, "_model"),
                (SelfEvolution, "_http"),
                (SelfEvolution, "_registry"),
                (MindStore, "append"),
                (MindStore, "recent"),
            ):
                guards.enter_context(patch.object(target, method, side_effect=blocked))
            guards.enter_context(patch("builtins.open", side_effect=blocked))
            metadata = evaluate()
        self.assertEqual(metadata["module"], "self_evolution")
        self.assertEqual(vars(evolution), {})

    def test_self_evaluate_returns_fresh_mutable_collections(self) -> None:
        evolution = object.__new__(SelfEvolution)
        evaluate = evolution.self_evaluate
        first = evaluate()
        original_limitations = list(first["known_limitations"])
        original_directions = list(first["improvement_directions"])
        first["known_limitations"].clear()
        first["improvement_directions"].clear()
        second = evaluate()
        self.assertEqual(second["known_limitations"], original_limitations)
        self.assertEqual(second["improvement_directions"], original_directions)

    def test_self_evaluate_is_owned_by_component_and_passes_admission_hook(self) -> None:
        from integration_registry import REGISTRY

        registry: Any = REGISTRY
        self.assertTrue(registry._has_self_evaluate(REGISTRY.get("self_evolution")))
        self.assertIn("self_evaluate", SelfEvolution.__dict__)


class HuggingFaceMirrorTests(unittest.TestCase):
    """The Hub is unreachable from Alibaba Cloud; a mirror must carry the traffic."""

    def _item(self, model_id: str) -> dict[str, Any]:
        now = datetime.now(UTC)
        return {
            "id": model_id,
            "lastModified": now.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "downloads": 5000,
            "likes": 12,
            "pipeline_tag": "text-classification",
            "tags": ["license:apache-2.0", "pytorch"],
            "cardData": {"description": "mirror fixture " + model_id},
        }

    def _hf_errors(self, evo: Any) -> list[dict[str, str]]:
        return [e for e in evo.last_session_errors if e["stage"] == "huggingface"]

    def test_direct_endpoint_failure_is_isolated_without_mirror(self) -> None:
        evo, _ = _build_evolution(self)
        with patch.object(evo, '_http', side_effect=URLError('unreachable')) as request:
            self.assertIsNone(evo._hf_models('fixture'))
        self.assertEqual(request.call_count, 1)
        self.assertEqual(self._hf_errors(evo)[0]['error_type'], 'URLError')
        self.assertNotIn('hf-mirror.com', request.call_args.args[0])

    def test_mirror_is_configurable_and_unsafe_overrides_are_rejected(self) -> None:
        evo, _ = _build_evolution(self)
        self.assertEqual(
            evo._hf_endpoints(), ["https://huggingface.co"]
        )
        with patch.dict(os.environ, {"JARVIS_HF_MIRROR": "https://mirror.example.net"}):
            self.assertEqual(
                evo._hf_endpoints(), ["https://huggingface.co"]
            )
        for bad in (
            "http://mirror.example.net",
            "https://127.0.0.1:8443",
            "https://localhost",
            "https://user:pw@mirror.example.net",
            "https://mirror.example.net/path",
            "file:///etc/passwd",
            "",
        ):
            with patch.dict(os.environ, {"JARVIS_HF_MIRROR": bad}):
                self.assertEqual(
                    evo._hf_endpoints(),
                    ["https://huggingface.co"],
                    f"unsafe mirror override accepted: {bad!r}",
                )

    def test_all_endpoints_down_records_one_bounded_error(self) -> None:
        evo, _ = _build_evolution(self)
        seen: list[str] = []

        def fake_http(url: str) -> bytes:
            seen.append(url)
            if "/api/models?" in url:
                raise URLError("network is unreachable")
            raise AssertionError("unexpected URL: " + url)

        with patch.object(evo, "_http", side_effect=fake_http):
            candidates = evo._api_candidates("text classification")

        self.assertEqual([c for c in candidates if c.get("kind") == "huggingface"], [])
        errors = self._hf_errors(evo)
        self.assertEqual(len(errors), 1, f"expected one bounded error, got {errors}")
        # The original exception type stays visible in the ledger.
        self.assertEqual(errors[0]["error_type"], "URLError")
        self.assertEqual(errors[0].get("endpoints"), ["huggingface.co"])
        # Bounded: a single official API request, then skip this source.
        hf_calls = [u for u in seen if "/api/models?" in u]
        self.assertEqual(len(hf_calls), 1, f"unbounded retries: {hf_calls}")

    def test_metadata_timeout_is_bounded_for_every_endpoint(self) -> None:
        evo, _ = _build_evolution(self)
        timeouts: list[float] = []

        class _Response:
            def __enter__(self) -> _Response:
                return self

            def __exit__(self, *exc: Any) -> None:
                return None

            def read(self, _limit: int = -1) -> bytes:
                return b"[]"

        class _Opener:
            def open(self, request: Any, timeout: float = 0) -> _Response:
                timeouts.append(timeout)
                return _Response()

        with patch.object(evo_module, "build_opener", lambda *a, **kw: _Opener()):
            evo._http("https://huggingface.co/api/models?limit=1")
            with self.assertRaises(ValueError):
                evo._http("https://hf-mirror.com/api/models?limit=1")
            evo._http("https://export.arxiv.org/api/query?max_results=1")

        self.assertEqual(len(timeouts), 2, f"requests not issued: {timeouts}")
        for value in timeouts:
            self.assertTrue(0 < value <= 15, f"unbounded timeout {value}")
        self.assertLessEqual(timeouts[0], 10)
        self.assertLessEqual(timeouts[1], 10)


class ReviewResponseTests(unittest.TestCase):
    """Review parsing must survive fenced/prose replies and bounded empty bodies."""

    def _candidate(self) -> dict[str, Any]:
        return {
            "kind": "huggingface",
            "url": "https://huggingface.co/org/model-review",
            "title": "org/model-review",
            "updated": datetime.now(UTC).isoformat(),
            "license": "license:apache-2.0",
            "content": "review fixture",
        }

    def _review_json(self, **overrides: Any) -> str:
        payload = {
            "estimated_value": 0.9,
            "summary": "Adds a concrete text-classification adapter.",
            "skill_name": "hf_text_clf",
            "useful": True,
            "novel": True,
            "evidence_sufficient": True,
            "requires_core_change": False,
            "rationale": "Addresses a named gap in the domain modules.",
        }
        payload.update(overrides)
        return json.dumps(payload)

    def _run(
        self, replies: list[Any]
    ) -> tuple[list[Any], list[str], Any, int]:
        evo, mind = _build_evolution(self)
        prompts: list[str] = []

        class _Reviewer:
            def __call__(self, prompt: str) -> dict[str, Any]:
                prompts.append(prompt)
                reply = replies[min(len(prompts) - 1, len(replies) - 1)]
                if isinstance(reply, Exception):
                    raise reply
                return {"text": reply}

        evo.reviewer = _Reviewer()
        with patch.object(evo, "_candidates", return_value=[self._candidate()]):
            proposals = evo._research(["text classification"])
        return proposals, prompts, evo, _count_records(mind, "evolution_review")

    def test_markdown_fenced_json_is_accepted(self) -> None:
        proposals, prompts, evo, reviews = self._run(
            ["```json\n" + self._review_json() + "\n```"]
        )
        self.assertEqual(len(proposals), 1, f"errors: {evo.last_session_errors}")
        self.assertEqual(proposals[0].skill_name, "hf_text_clf")
        self.assertEqual(len(prompts), 1)
        self.assertEqual(reviews, 1)

    def test_prose_around_json_is_accepted(self) -> None:
        text = (
            "Sure — {not json} assessment follows.\n"
            + self._review_json()
            + "\nHope this helps."
        )
        proposals, _prompts, evo, _reviews = self._run([text])
        self.assertEqual(len(proposals), 1, f"errors: {evo.last_session_errors}")
        self.assertEqual(evo.last_session_errors, [])

    def test_empty_body_retries_once_then_records_one_error(self) -> None:
        proposals, prompts, evo, reviews = self._run(["", self._review_json()])
        self.assertEqual(len(proposals), 1, f"errors: {evo.last_session_errors}")
        self.assertEqual(len(prompts), 2, "expected exactly one bounded retry")
        empty = [e for e in evo.last_session_errors if e["stage"] == "review"]
        self.assertEqual(len(empty), 1, f"empty body must be recorded once: {empty}")
        self.assertEqual(empty[0]["error_type"], "EmptyReviewBody")
        self.assertEqual(reviews, 1)

    def test_two_empty_bodies_are_bounded_and_never_a_success(self) -> None:
        proposals, prompts, evo, reviews = self._run(["", "   "])
        self.assertEqual(proposals, [])
        self.assertEqual(len(prompts), 2, f"unbounded replay: {prompts}")
        self.assertEqual(reviews, 0)
        errors = [e for e in evo.last_session_errors if e["stage"] == "review"]
        self.assertEqual(len(errors), 1, f"expected one entry, got {errors}")
        self.assertEqual(errors[0]["error_type"], "EmptyReviewBody")

    def test_model_outcome_unknown_is_failure_and_is_not_retried(self) -> None:
        proposals, prompts, evo, reviews = self._run([RuntimeError("ModelOutcomeUnknown")])
        self.assertEqual(proposals, [], "an unknown model outcome must never yield a proposal")
        self.assertEqual(len(prompts), 1, "ambiguous outcomes must not be replayed")
        self.assertEqual(reviews, 0)
        errors = [e for e in evo.last_session_errors if e["stage"] == "review"]
        self.assertEqual(len(errors), 1, f"expected one entry, got {errors}")
        self.assertEqual(errors[0]["error_type"], "RuntimeError")

    def test_body_without_json_is_a_recorded_known_failure(self) -> None:
        proposals, _prompts, evo, reviews = self._run(["I cannot assess this candidate."])
        self.assertEqual(proposals, [])
        self.assertEqual(reviews, 0)
        errors = [e for e in evo.last_session_errors if e["stage"] == "review"]
        self.assertEqual(len(errors), 1, f"expected one entry, got {errors}")
        self.assertEqual(errors[0]["error_type"], "ReviewBodyInvalid")

    def test_evidence_gate_is_not_relaxed_by_tolerant_parsing(self) -> None:
        reply = "```json\n" + self._review_json(evidence_sufficient=False) + "\n```"
        proposals, _prompts, evo, reviews = self._run([reply])
        self.assertEqual(proposals, [], "insufficient evidence must still be rejected")
        self.assertEqual(evo.last_session_errors, [])
        self.assertEqual(reviews, 1)

    def test_missing_text_key_is_a_recorded_failure(self) -> None:
        evo, mind = _build_evolution(self)
        evo.reviewer = lambda prompt: {"envelope": "no text"}
        with patch.object(evo, "_candidates", return_value=[self._candidate()]):
            proposals = evo._research(["text classification"])
        self.assertEqual(proposals, [])
        self.assertEqual(_count_records(mind, "evolution_proposal"), 0)


class SelfEvolutionPresenterRoutingTests(unittest.TestCase):
    """#2 收口：_notify_pending 的评审证据是内部事务，必须走 presenter，绝不 outreach。"""

    def _pending_proposal_payload(self):
        return {
            "topic": "internal proposal review",
            "summary": "machine-readable review evidence",
            "skill_name": "sk_probe",
            "estimated_value": 0.9,
            "source_url": "https://example.org/x",
            "requires_human_approval": True,
            "created_at": datetime.now(__import__("datetime").timezone.utc).isoformat(),
            "processed": False,
            "fingerprint": "a" * 64,
        }

    def test_notify_pending_routes_through_presenter_never_outreach(self) -> None:
        import escalation_gate
        import internal_bus
        import outreach as _outreach_mod

        outreach_calls: list = []

        class _FakeOutreach:
            def __init__(self, *a: Any, **k: Any) -> None:
                pass

            def enqueue(self, *a: Any, **k: Any) -> str:
                outreach_calls.append(("enqueue", a))
                return "mid"

            def enqueue_intent(self, intent, *, now=None) -> str:
                outreach_calls.append(("intent", intent))
                return intent["id"]

        original = _outreach_mod.Outreach
        _outreach_mod.Outreach = _FakeOutreach
        self.addCleanup(lambda: setattr(_outreach_mod, "Outreach", original))

        evo, mind = _build_evolution(self)
        # internal_bus 落到本用例隔离根，避免任何全局 env 串味
        prev_bus = os.environ.get("JARVIS_INTERNAL_BUS_DB")
        os.environ["JARVIS_INTERNAL_BUS_DB"] = str(evo.root / "internal-bus.db")
        self.addCleanup(
            lambda: os.environ.__setitem__("JARVIS_INTERNAL_BUS_DB", prev_bus)
            if prev_bus is not None else os.environ.pop("JARVIS_INTERNAL_BUS_DB", None)
        )

        injected: list = []
        evo.outreach = SimpleNamespace(enqueue=lambda *a, **k: injected.append(a) or "mid")

        mind.append("evolution_proposal", self._pending_proposal_payload(), source="self_evolution")
        self.assertTrue(evo.get_pending_proposals())

        mid = evo.notify_pending_proposals()
        self.assertIsNotNone(mid)
        self.assertEqual(injected, [])          # 旧注入 outreach 出口：零调用
        self.assertEqual(outreach_calls, [])     # 真实 outreach.Outreach：零调用
        recs = escalation_gate.read_today(evo.root, "internal")
        self.assertTrue(any(r.get("source") == "evolution" for r in recs), recs)  # 日报账有记录
        self.assertTrue(internal_bus.read(evo.root, consumer="probe"))           # 总线有记录


if __name__ == "__main__":
    unittest.main()
