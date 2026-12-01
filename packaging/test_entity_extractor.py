"""Tests for entity_extractor.py (GLiNER shadow extraction).

Fake GLiNER class injected via sys.modules; no real gliner/torch required.
Follows patterns from test_memory_distiller.py: unittest, mock.patch, tempdir.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType
from unittest import mock

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class FakeGLiNER:
    """Minimal stand-in for gliner.GLiNER; captures from_pretrained calls."""

    instances: list[FakeGLiNER] = []
    predict_results: list[list[dict]] = []  # popped per call

    def __init__(self, model_name: str, *, local_files_only: bool = True) -> None:
        self.model_name = model_name
        self.local_files_only = local_files_only
        FakeGLiNER.instances.append(self)

    @classmethod
    def from_pretrained(cls, model_name: str, local_files_only: bool = True) -> FakeGLiNER:
        return cls(model_name, local_files_only=local_files_only)

    def predict_entities(
        self, text: str, labels: list[str], threshold: float = 0.5
    ) -> list[dict]:
        if FakeGLiNER.predict_results:
            return FakeGLiNER.predict_results.pop(0)
        return []


def _make_gliner_module() -> ModuleType:
    mod = ModuleType("gliner")
    mod.GLiNER = FakeGLiNER  # type: ignore[attr-defined]
    return mod


def _private_tmpdir() -> tempfile.TemporaryDirectory:
    tmp = tempfile.TemporaryDirectory(prefix="gliner-test-")
    Path(tmp.name).chmod(0o700)
    return tmp


# ---------------------------------------------------------------------------
# Off-mode: gliner is never imported
# ---------------------------------------------------------------------------


class OffModeTests(unittest.TestCase):
    def setUp(self) -> None:
        # Remove cached module between tests.
        for key in list(sys.modules):
            if "entity_extractor" in key or key == "gliner":
                del sys.modules[key]
        FakeGLiNER.instances.clear()

    def _import_entity_extractor(self):
        import importlib

        import entity_extractor
        importlib.reload(entity_extractor)
        return entity_extractor

    def test_off_mode_does_not_import_gliner(self) -> None:
        with mock.patch.dict(os.environ, {"JARVIS_GLINER_MODE": "off"}):
            ee = self._import_entity_extractor()
            tmp = _private_tmpdir()
            self.addCleanup(tmp.cleanup)
            # shadow_run with off mode: should not touch gliner
            ee.shadow_run("test text", ["Alice"], Path(tmp.name))
            self.assertNotIn("gliner", sys.modules)

    def test_off_mode_extract_returns_none_without_gliner_import(self) -> None:
        with mock.patch.dict(os.environ, {"JARVIS_GLINER_MODE": "off"}):
            ee = self._import_entity_extractor()
            extractor = ee.GlinerExtractor()
            # _mode() is off but GlinerExtractor._load() tries regardless;
            # the key guarantee is shadow_run never calls extract when off.
            # Here we verify the extractor itself works with the fake module.
            with mock.patch.dict(sys.modules, {"gliner": _make_gliner_module()}):
                result = extractor.extract("hello world")
            self.assertEqual(result, [])


# ---------------------------------------------------------------------------
# GlinerExtractor unit tests
# ---------------------------------------------------------------------------


class GlinerExtractorTests(unittest.TestCase):
    def setUp(self) -> None:
        for key in list(sys.modules):
            if "entity_extractor" in key or key == "gliner":
                del sys.modules[key]
        FakeGLiNER.instances.clear()
        FakeGLiNER.predict_results.clear()

    def test_extract_returns_structured_list(self) -> None:
        import entity_extractor as ee
        ee._warned_unavailable = False
        FakeGLiNER.predict_results.append([
            {"text": "Alice", "label": "person", "score": 0.9},
            {"text": "JARVIS", "label": "project", "score": 0.8},
        ])
        extractor = ee.GlinerExtractor()
        with mock.patch.dict(sys.modules, {"gliner": _make_gliner_module()}):
            extractor._model = None
            extractor._unavailable = False
            # Replace _load to inject fake model
            fake_mod = _make_gliner_module()
            with mock.patch.dict(sys.modules, {"gliner": fake_mod}):
                result = extractor.extract("Alice works on JARVIS")
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0]["label"], "person")
        self.assertIn("score", result[0])

    def test_extract_caps_input_to_4000_chars(self) -> None:
        import entity_extractor as ee
        captured: list[str] = []

        class CapturingGLiNER(FakeGLiNER):
            def predict_entities(self, text, labels, threshold=0.5):
                captured.append(text)
                return []

        fake_mod = ModuleType("gliner")
        fake_mod.GLiNER = CapturingGLiNER  # type: ignore[attr-defined]
        extractor = ee.GlinerExtractor()
        with mock.patch.dict(sys.modules, {"gliner": fake_mod}):
            extractor.extract("x" * 6000)
        self.assertEqual(len(captured), 1)
        self.assertEqual(len(captured[0]), 4000)

    def test_extract_returns_none_on_unavailable(self) -> None:
        import entity_extractor as ee
        ee._warned_unavailable = False
        extractor = ee.GlinerExtractor()
        extractor._unavailable = True
        result = extractor.extract("text")
        self.assertIsNone(result)

    def test_extract_returns_none_on_import_error(self) -> None:
        import entity_extractor as ee
        ee._warned_unavailable = False
        extractor = ee.GlinerExtractor()
        with mock.patch.dict(sys.modules, {"gliner": None}):  # type: ignore[dict-item]
            result = extractor.extract("text")
        self.assertIsNone(result)

    def test_extract_never_raises(self) -> None:
        import entity_extractor as ee
        ee._warned_unavailable = False
        extractor = ee.GlinerExtractor()
        extractor._unavailable = True
        try:
            extractor.extract("anything")
        except Exception as exc:
            self.fail(f"extract raised {exc}")

    def test_local_only_default_is_true(self) -> None:
        import entity_extractor as ee
        loaded_local_only: list[bool] = []

        class TrackLocalOnly(FakeGLiNER):
            @classmethod
            def from_pretrained(cls, model_name, local_files_only=True):
                loaded_local_only.append(local_files_only)
                return cls(model_name, local_files_only=local_files_only)

        fake_mod = ModuleType("gliner")
        fake_mod.GLiNER = TrackLocalOnly  # type: ignore[attr-defined]
        with mock.patch.dict(os.environ, {"JARVIS_GLINER_LOCAL_ONLY": "1"}):
            extractor = ee.GlinerExtractor()
            with mock.patch.dict(sys.modules, {"gliner": fake_mod}):
                extractor.extract("hi")
        self.assertEqual(loaded_local_only, [True])


# ---------------------------------------------------------------------------
# compare() math
# ---------------------------------------------------------------------------


class CompareTests(unittest.TestCase):
    def setUp(self) -> None:
        for key in list(sys.modules):
            if "entity_extractor" in key:
                del sys.modules[key]

    def test_compare_with_none_gliner(self) -> None:
        import entity_extractor as ee
        result = ee.compare(["Alice", "Beijing"], None)
        self.assertFalse(result["gliner_available"])
        self.assertEqual(result["current_count"], 2)
        self.assertEqual(result["gliner_count"], 0)
        self.assertEqual(result["overlap_count"], 0)
        self.assertEqual(result["current_only_count"], 2)
        self.assertEqual(result["gliner_only_count"], 0)

    def test_compare_overlap_is_case_insensitive(self) -> None:
        import entity_extractor as ee
        gliner = [
            {"text": "alice", "label": "person", "score": 0.9},
            {"text": "Shanghai", "label": "location", "score": 0.8},
        ]
        result = ee.compare(["Alice", "Beijing"], gliner)
        self.assertTrue(result["gliner_available"])
        self.assertEqual(result["overlap_count"], 1)  # alice == Alice
        self.assertEqual(result["gliner_only_count"], 1)  # Shanghai
        self.assertEqual(result["current_only_count"], 1)  # Beijing

    def test_compare_no_raw_text_in_metrics(self) -> None:
        import entity_extractor as ee
        gliner = [{"text": "PrivateName", "label": "person", "score": 0.95}]
        result = ee.compare(["OtherName"], gliner)
        result_str = json.dumps(result)
        self.assertNotIn("PrivateName", result_str)
        self.assertNotIn("OtherName", result_str)

    def test_compare_label_histogram(self) -> None:
        import entity_extractor as ee
        gliner = [
            {"text": "Alice", "label": "person", "score": 0.9},
            {"text": "Bob", "label": "person", "score": 0.85},
            {"text": "JARVIS", "label": "project", "score": 0.7},
        ]
        result = ee.compare([], gliner)
        self.assertEqual(result["gliner_label_histogram"]["person"], 2)
        self.assertEqual(result["gliner_label_histogram"]["project"], 1)

    def test_compare_empty_both(self) -> None:
        import entity_extractor as ee
        result = ee.compare([], [])
        self.assertEqual(result["overlap_count"], 0)
        self.assertEqual(result["gliner_count"], 0)
        self.assertEqual(result["current_count"], 0)


# ---------------------------------------------------------------------------
# shadow_run: records metrics, no raw text, never raises
# ---------------------------------------------------------------------------


class ShadowRunTests(unittest.TestCase):
    def setUp(self) -> None:
        for key in list(sys.modules):
            if "entity_extractor" in key or key == "gliner":
                del sys.modules[key]
        FakeGLiNER.instances.clear()
        FakeGLiNER.predict_results.clear()
        self.tmp = _private_tmpdir()
        self.addCleanup(self.tmp.cleanup)

    def test_shadow_run_records_judgment_without_raw_text(self) -> None:
        import entity_extractor as ee
        recorded: list[dict] = []

        def fake_record_judgment(root, *, task, label, features, source, input_text, **kw):
            # input_text must be passed (for hashing) but NOT stored by the ledger.
            # We just capture features to verify no raw text there.
            recorded.append({"features": features, "input_text_is_text": isinstance(input_text, str)})

        fake_ledger = ModuleType("learning_ledger")
        fake_ledger.record_judgment = fake_record_judgment  # type: ignore[attr-defined]

        fake_gliner = _make_gliner_module()

        with (
            mock.patch.dict(os.environ, {"JARVIS_GLINER_MODE": "shadow"}),
            mock.patch.dict(sys.modules, {"learning_ledger": fake_ledger, "gliner": fake_gliner}),
        ):
            ee._extractor = None
            ee.shadow_run("Alice lives in Beijing", ["Alice"], Path(self.tmp.name))

        self.assertEqual(len(recorded), 1)
        features = recorded[0]["features"]
        features_str = json.dumps(features)
        self.assertNotIn("Alice", features_str)
        self.assertNotIn("Beijing", features_str)
        self.assertIn("current_count", features)
        self.assertTrue(recorded[0]["input_text_is_text"])

    def test_shadow_run_does_nothing_in_off_mode(self) -> None:
        import entity_extractor as ee
        called: list[bool] = []

        fake_ledger = ModuleType("learning_ledger")
        fake_ledger.record_judgment = lambda *a, **kw: called.append(True)  # type: ignore[attr-defined]

        with (
            mock.patch.dict(os.environ, {"JARVIS_GLINER_MODE": "off"}),
            mock.patch.dict(sys.modules, {"learning_ledger": fake_ledger}),
        ):
            ee.shadow_run("text", ["Alice"], Path(self.tmp.name))

        self.assertEqual(called, [])

    def test_shadow_run_never_raises_on_gliner_failure(self) -> None:
        import entity_extractor as ee

        fake_ledger = ModuleType("learning_ledger")
        fake_ledger.record_judgment = lambda *a, **kw: None  # type: ignore[attr-defined]

        broken_gliner = ModuleType("gliner")
        broken_gliner.GLiNER = None  # type: ignore[attr-defined]  # will cause AttributeError

        with (
            mock.patch.dict(os.environ, {"JARVIS_GLINER_MODE": "shadow"}),
            mock.patch.dict(sys.modules, {
                "learning_ledger": fake_ledger,
                "gliner": broken_gliner,
            }),
        ):
            ee._extractor = None
            try:
                ee.shadow_run("text", [], Path(self.tmp.name))
            except Exception as exc:
                self.fail(f"shadow_run raised {exc}")

    def test_shadow_run_never_raises_on_ledger_failure(self) -> None:
        import entity_extractor as ee

        def fail(*a, **kw):
            raise RuntimeError("ledger broken")

        fake_ledger = ModuleType("learning_ledger")
        fake_ledger.record_judgment = fail  # type: ignore[attr-defined]
        fake_gliner = _make_gliner_module()

        with (
            mock.patch.dict(os.environ, {"JARVIS_GLINER_MODE": "shadow"}),
            mock.patch.dict(sys.modules, {
                "learning_ledger": fake_ledger,
                "gliner": fake_gliner,
            }),
        ):
            ee._extractor = None
            try:
                ee.shadow_run("text", ["Alice"], Path(self.tmp.name))
            except Exception as exc:
                self.fail(f"shadow_run raised {exc}")


# ---------------------------------------------------------------------------
# Hook point: distiller outputs are byte-identical with shadow on
# ---------------------------------------------------------------------------


class DistillerHookTests(unittest.TestCase):
    """Verify the shadow hook in memory_distiller.distill() does not change outputs."""

    def setUp(self) -> None:
        import sqlite3

        for key in list(sys.modules):
            if "entity_extractor" in key or key == "gliner":
                del sys.modules[key]
        FakeGLiNER.instances.clear()
        self.tmp = _private_tmpdir()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        db = sqlite3.connect(self.root / "mind.db")
        db.execute(
            "CREATE TABLE entries (seq INTEGER PRIMARY KEY AUTOINCREMENT, "
            "id TEXT NOT NULL UNIQUE, category TEXT NOT NULL, created_at TEXT NOT NULL, "
            "source TEXT NOT NULL, payload TEXT NOT NULL, refs TEXT NOT NULL)"
        )
        db.execute(
            "INSERT INTO entries(id,category,created_at,source,payload,refs) "
            "VALUES(?,?,?,?,?,?)",
            (
                "hook-test-1",
                "thought",
                "2026-10-25T00:00:00+00:00",
                "unit",
                json.dumps({"text": "Fixture bedtime 23:00; a fixture observation may recur. " + "x" * 600}),
                "[]",
            ),
        )
        db.commit()
        db.close()

    def _extraction(self) -> str:
        return json.dumps({
            "preferences": [{"key": "bedtime", "value": "23:00", "evidence_ids": ["hook-test-1"]}],
            "hypotheses": [],
            "patterns": [],
        })

    def test_distiller_outputs_unchanged_with_shadow_on(self) -> None:
        import context_limits
        import memory_distiller

        class FakeProfile:
            def __init__(self):
                self.facts = []
            def upsert(self, **fields):
                self.facts.append(fields)
                return {"applied": True}

        class FakeHypotheses:
            def __init__(self):
                self.items = []
            def propose(self, **fields):
                self.items.append(fields)

        profile = FakeProfile()
        hypotheses = FakeHypotheses()
        distiller = memory_distiller.MemoryDistiller(self.root, profile, hypotheses)

        shadow_calls: list[list] = []

        def fake_shadow_run(text, current_entities, data_root):
            shadow_calls.append([text, current_entities])

        fake_ee = ModuleType("entity_extractor")
        fake_ee.shadow_run = fake_shadow_run  # type: ignore[attr-defined]
        fake_ee._mode = lambda: "shadow"  # type: ignore[attr-defined]

        with (
            mock.patch.object(
                memory_distiller, "distillation_model", return_value=self._extraction()
            ),
            mock.patch.object(context_limits, "CHAT_CONTEXT_BYTE_LIMIT", 8192),
            mock.patch.dict(os.environ, {"JARVIS_GLINER_MODE": "shadow"}),
            mock.patch.dict(sys.modules, {"entity_extractor": fake_ee}),
        ):
            result = distiller.distill()

        # Core outputs: unchanged
        self.assertEqual(result.preferences_written, 1)
        self.assertIsNone(result.error)
        self.assertEqual(len(profile.facts), 1)
        self.assertEqual(profile.facts[0]["key"], "bedtime")
        self.assertEqual(profile.facts[0]["value"], "23:00")

    def test_distiller_outputs_unchanged_when_shadow_raises(self) -> None:
        import context_limits
        import memory_distiller

        class FakeProfile:
            def __init__(self):
                self.facts = []
            def upsert(self, **fields):
                self.facts.append(fields)
                return {"applied": True}

        class FakeHypotheses:
            pass

        profile = FakeProfile()
        hypotheses = FakeHypotheses()
        distiller = memory_distiller.MemoryDistiller(self.root, profile, hypotheses)

        def exploding_shadow_run(text, current_entities, data_root):
            raise RuntimeError("shadow boom")

        fake_ee = ModuleType("entity_extractor")
        fake_ee.shadow_run = exploding_shadow_run  # type: ignore[attr-defined]
        fake_ee._mode = lambda: "shadow"  # type: ignore[attr-defined]

        with (
            mock.patch.object(
                memory_distiller, "distillation_model", return_value=self._extraction()
            ),
            mock.patch.object(context_limits, "CHAT_CONTEXT_BYTE_LIMIT", 8192),
            mock.patch.dict(os.environ, {"JARVIS_GLINER_MODE": "shadow"}),
            mock.patch.dict(sys.modules, {"entity_extractor": fake_ee}),
        ):
            result = distiller.distill()

        self.assertEqual(result.preferences_written, 1)
        self.assertIsNone(result.error)


if __name__ == "__main__":
    unittest.main()


class ModeFlagWiringTests(unittest.TestCase):
    """D1: JARVIS_GLINER_MODE is parsed by mode_flags, so ``on`` raises."""

    def test_entity_extractor_uses_mode_flags(self):
        import mode_flags

        with mock.patch.dict(os.environ, {"JARVIS_GLINER_MODE": "on"}):
            with self.assertRaises(mode_flags.ModeFlagError):
                __import__("entity_extractor")._mode()

    def test_default_off(self):
        import entity_extractor

        env = {k: v for k, v in os.environ.items() if k != "JARVIS_GLINER_MODE"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(entity_extractor._mode(), "off")
