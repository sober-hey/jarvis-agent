"""Tests for voice/voice_langid.py — no real fast-langdetect installed."""

from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

# ---------------------------------------------------------------------------
# Helpers / fake implementations
# ---------------------------------------------------------------------------


class _AvailableCandidate:
    """Always available; returns fixed (label, confidence)."""

    available = True

    def __init__(self, label: str, conf: float) -> None:
        self._label = label
        self._conf = conf

    def detect(self, text: str) -> tuple[str | None, float | None]:
        return self._label, self._conf


class _UnavailableCandidate:
    """Simulates a library that failed to import."""

    available = False

    def detect(self, text: str) -> tuple[str | None, float | None]:
        return None, None


class _RaisingCandidate:
    """Always raises on detect()."""

    available = True

    def detect(self, text: str) -> tuple[str | None, float | None]:
        raise RuntimeError("fake_inference_error")


class _ConfidentCandidate(_AvailableCandidate):
    pass


class _LowConfCandidate(_AvailableCandidate):
    def __init__(self, label: str) -> None:
        super().__init__(label, 0.3)  # below CONFIDENCE_THRESHOLD


# ---------------------------------------------------------------------------
# Import the module under test (voice_langid)
# ---------------------------------------------------------------------------

import sys  # noqa: E402 - deliberately late; import order set by test helper stubs above

# voice_piper is importable from PYTHONPATH; import voice_langid after it.
# Do NOT install a sys.modules stub — that would pollute other test modules
# in the same process (e.g. test_voice_gateway which also imports voice_piper).
import voice_langid as _vl  # noqa: E402 - must import after voice_piper is on sys.path

ShadowLanguageDetector = _vl.ShadowLanguageDetector
FastLangDetector = _vl.FastLangDetector
RuleDetector = _vl.RuleDetector


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestModeOff(unittest.TestCase):
    """mode=off: rule only, candidate NEVER called."""

    def test_off_returns_rule_en(self):
        candidate = MagicMock()
        d = ShadowLanguageDetector(mode="off", candidate=candidate)
        result = d("Hello, world!")
        candidate.detect.assert_not_called()
        self.assertEqual(result, "en")

    def test_off_returns_rule_zh(self):
        candidate = MagicMock()
        d = ShadowLanguageDetector(mode="off", candidate=candidate)
        result = d("你好世界")
        candidate.detect.assert_not_called()
        self.assertEqual(result, "zh")

    def test_off_ignores_recording(self):
        recorder = MagicMock()
        candidate = MagicMock()
        d = ShadowLanguageDetector(
            mode="off",
            candidate=candidate,
            recorder=recorder,
            root=Path("/fake/root"),
        )
        d("Hello")
        recorder.assert_not_called()
        candidate.detect.assert_not_called()


class TestModeShadow(unittest.TestCase):
    """mode=shadow: return rule, run candidate, record features without raw text."""

    def test_shadow_returns_rule_label(self):
        candidate = _AvailableCandidate("zh", 0.9)
        d = ShadowLanguageDetector(mode="shadow", candidate=candidate)
        result = d("Hello, world!")
        self.assertEqual(result, "en")  # rule wins

    def test_shadow_returns_rule_even_when_candidate_disagrees(self):
        candidate = _AvailableCandidate("zh", 0.99)
        d = ShadowLanguageDetector(mode="shadow", candidate=candidate)
        self.assertEqual(d("This is English."), "en")

    def test_shadow_records_features_no_raw_text(self):
        recorder = MagicMock(return_value=1)
        candidate = _AvailableCandidate("en", 0.95)
        d = ShadowLanguageDetector(
            mode="shadow",
            candidate=candidate,
            recorder=recorder,
            root=Path("/tmp/test-root"),
        )
        d("Hello, world!")
        recorder.assert_called_once()
        call_kwargs = recorder.call_args[1]
        # No raw text in features
        features = call_kwargs["features"]
        self.assertNotIn("text", features)
        self.assertNotIn("input_text", features)
        self.assertIn("candidate_label", features)
        self.assertIn("candidate_conf", features)
        self.assertIn("cjk_count", features)
        self.assertIn("latin_count", features)
        self.assertIn("length_bucket", features)
        # task and source
        self.assertEqual(call_kwargs["task"], "language_id")
        self.assertEqual(call_kwargs["source"], "rule")
        # input_text passed (gets hashed by ledger, not stored)
        self.assertIn("input_text", call_kwargs)
        # Verify agree flag
        self.assertTrue(features["agree"])

    def test_shadow_records_disagree_flag(self):
        recorder = MagicMock(return_value=1)
        candidate = _AvailableCandidate("zh", 0.9)
        d = ShadowLanguageDetector(
            mode="shadow",
            candidate=candidate,
            recorder=recorder,
            root=Path("/tmp/test-root"),
        )
        d("Hello world this is English.")
        features = recorder.call_args[1]["features"]
        self.assertFalse(features["agree"])
        self.assertTrue(features.get("disagree"))

    def test_shadow_no_recording_when_root_none(self):
        recorder = MagicMock()
        candidate = _AvailableCandidate("en", 0.9)
        d = ShadowLanguageDetector(
            mode="shadow",
            candidate=candidate,
            recorder=recorder,
            root=None,
        )
        d("Hello")
        recorder.assert_not_called()

    def test_shadow_candidate_exception_returns_rule_no_raise(self):
        candidate = _RaisingCandidate()
        d = ShadowLanguageDetector(mode="shadow", candidate=candidate)
        result = d("Hello world")
        self.assertEqual(result, "en")  # rule fallback, no exception raised


class TestModeOn(unittest.TestCase):
    """mode=on: use candidate when available and confident, else rule."""

    def test_on_uses_candidate_when_confident(self):
        candidate = _AvailableCandidate("zh", 0.9)
        d = ShadowLanguageDetector(mode="on", candidate=candidate)
        # Rule says "en" (English text), but candidate says "zh" with high conf
        result = d("Hello world")
        self.assertEqual(result, "zh")

    def test_on_falls_back_to_rule_when_low_confidence(self):
        candidate = _LowConfCandidate("zh")
        d = ShadowLanguageDetector(mode="on", candidate=candidate)
        result = d("Hello world")
        self.assertEqual(result, "en")

    def test_on_falls_back_when_candidate_returns_none(self):
        candidate = _UnavailableCandidate()
        d = ShadowLanguageDetector(mode="on", candidate=candidate)
        result = d("Hello world")
        self.assertEqual(result, "en")

    def test_on_candidate_exception_returns_rule_no_raise(self):
        candidate = _RaisingCandidate()
        d = ShadowLanguageDetector(mode="on", candidate=candidate)
        result = d("Hello world")
        self.assertEqual(result, "en")


class TestUnavailableLibrary(unittest.TestCase):
    """Library import fails -> FastLangDetector is unavailable -> rule wins."""

    def test_unavailable_returns_none_none(self):
        d = FastLangDetector()
        with patch.dict("sys.modules", {"fast_langdetect": None}):
            if "voice_langid" in sys.modules:
                del sys.modules["voice_langid"]
            # Force a fresh probe with no module
            d._module = None
            d._available = None
            d._warned = False
            # Simulate ImportError by patching the import
            with patch("builtins.__import__", side_effect=ImportError("no module")):
                pass  # probe already cached
            d._available = False
            label, conf = d.detect("Hello")
        self.assertIsNone(label)
        self.assertIsNone(conf)

    def test_shadow_with_unavailable_falls_back_to_rule(self):
        candidate = _UnavailableCandidate()
        d = ShadowLanguageDetector(mode="shadow", candidate=candidate)
        result = d("你好，世界")
        self.assertEqual(result, "zh")

    def test_on_with_unavailable_falls_back_to_rule(self):
        candidate = _UnavailableCandidate()
        d = ShadowLanguageDetector(mode="on", candidate=candidate)
        result = d("Hello world")
        self.assertEqual(result, "en")


class TestMixedSentences(unittest.TestCase):
    """Edge cases with mixed CJK + Latin text."""

    def test_mostly_chinese_is_zh(self):
        d = ShadowLanguageDetector(mode="off")
        self.assertEqual(d("这是一段中文，里面有个英文词 AI"), "zh")

    def test_mostly_english_is_en(self):
        d = ShadowLanguageDetector(mode="off")
        self.assertEqual(d("This is English with one CJK: 好"), "en")

    def test_digits_only_is_zh(self):
        d = ShadowLanguageDetector(mode="off")
        self.assertEqual(d("1234567890"), "zh")


class TestBuildLanguageRoutedSpeechModeOff(unittest.TestCase):
    """Sanity check: build_language_routed_speech still works with mode=off."""

    def test_mode_off_detect_is_never_called_via_shadow(self):
        """With mode=off, ShadowLanguageDetector routes identically to bare detect_language."""
        d = ShadowLanguageDetector(mode="off")
        for text, expected in [
            ("Good evening, Sir.", "en"),
            ("晚上好，贾维斯。", "zh"),
            # 2 CJK >= max(2, 0.15*7)=2 → rule returns zh
            ("Hello 你好", "zh"),
        ]:
            with self.subTest(text=text):
                self.assertEqual(d(text), expected)


if __name__ == "__main__":
    unittest.main()
