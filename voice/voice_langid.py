"""Shadow language identification for TTS voice routing.

The existing rule (``voice_piper.detect_language``) is a CJK/Latin
character-density heuristic returning "zh" or "en". This module adds
**fast-langdetect** (wraps FastText lid.176) as a candidate and runs it
in SHADOW next to the rule: the rule still decides which voice speaks,
the candidate's label is only recorded for later offline evaluation.
When ``learning_eval`` says the candidate beats the rule, flip
``JARVIS_LANGID_MODE=on`` to let it decide.

Owner's rule (decision table #6): use existing libraries, do not
hand-roll a classifier. This module never trains anything and never
changes a decision unless mode=on.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

# ``_is_cjk`` / ``_is_latin_letter`` are the same helpers ``detect_language``
# uses internally; importing them avoids duplicating the CJK range table and
# keeps the feature counts consistent with the rule's own view of the text.
from voice_piper import _is_cjk, _is_latin_letter
from voice_piper import detect_language as _detect_language

LOG = logging.getLogger("jarvis.voice_langid")

ENV_LANGID_MODE = "JARVIS_LANGID_MODE"
DEFAULT_MODE = "shadow"
# fastText lid.176 is typically >0.95 on clear text; 0.5 is a conservative
# floor below which the candidate is genuinely uncertain.
CONFIDENCE_THRESHOLD = 0.5
VALID_MODES = ("off", "shadow", "on")

# Stable alias for the existing rule so callers and tests do not reach into
# voice_piper's private namespace for the callable itself.
RuleDetector = _detect_language


class CandidateDetector(Protocol):
    """A language-ID candidate. Returns (label, confidence) or (None, None)."""

    available: bool

    def detect(self, text: str) -> tuple[str | None, float | None]: ...


class FastLangDetector:
    """fast-langdetect (FastText lid.176) candidate. Lazy, never raises.

    Import and first inference happen on the first ``detect`` call. If the
    library is not installed or the model cannot load, the instance is marked
    unavailable and all later calls return (None, None). One warning is logged
    at most, so a missing dependency stays quiet after the first sentence.
    """

    def __init__(self) -> None:
        self._module: Any = None
        self._available: bool | None = None  # None = not yet probed
        self._warned = False

    @property
    def available(self) -> bool:
        if self._available is None:
            self._probe()
        return self._available is True

    def _probe(self) -> None:
        try:
            import fast_langdetect  # type: ignore[import-not-found]

            self._module = fast_langdetect
            self._available = True
        except Exception as exc:
            self._available = False
            self._module = None
            if not self._warned:
                self._warned = True
                LOG.warning("fast_langdetect_unavailable error_type=%s", type(exc).__name__)

    def detect(self, text: str) -> tuple[str | None, float | None]:
        """Return (mapped_label, confidence) or (None, None) on any failure."""
        if self._available is None:
            self._probe()
        if not self._available or self._module is None:
            return None, None
        try:
            result = self._module.detect(text, low_memory=True)
            raw_lang: str = (
                str(result.get("lang", "")).lower().strip() if isinstance(result, dict) else ""
            )
            score_raw = result.get("score", None) if isinstance(result, dict) else None
            confidence: float | None = float(score_raw) if score_raw is not None else None
            # Map to the two labels our voice path understands; anything else is
            # handed back to the rule via None so the rule decides.
            if raw_lang.startswith("zh"):
                label = "zh"
            elif raw_lang == "en":
                label = "en"
            else:
                # Korean, Japanese, etc. still reach Piper accidentally without
                # this guard; return None so the rule's CJK-density check applies.
                return None, confidence
            return label, confidence
        except Exception as exc:
            if not self._warned:
                self._warned = True
                LOG.warning("fast_langdetect_inference_error error_type=%s", type(exc).__name__)
            return None, None


def _mode_from_env() -> str:
    raw = os.environ.get(ENV_LANGID_MODE, DEFAULT_MODE).strip().lower()
    return raw if raw in VALID_MODES else DEFAULT_MODE


def _length_bucket(text: str) -> str:
    n = len(text)
    if n <= 20:
        return "xs"
    if n <= 80:
        return "sm"
    if n <= 300:
        return "md"
    return "lg"


class ShadowLanguageDetector:
    """Drop-in callable replacing ``detect_language`` inside ``LanguageRoutedSpeech``.

    Modes (from ``JARVIS_LANGID_MODE`` env var):
      off    – rule only; candidate is never called.
      shadow – (DEFAULT) return rule label, also call candidate, record features.
      on     – return candidate when available and confident, else rule.

    Mode is read once at construction. The recorder is ``learning_ledger.record_judgment``
    called with ``root``. Pass ``root=None`` to disable recording (candidate still
    runs in shadow/on modes for latency benchmarking but nothing is written).
    """

    def __init__(
        self,
        rule: Callable[[str], str] = RuleDetector,
        candidate: CandidateDetector | None = None,
        mode: str | None = None,
        recorder: Any = None,
        root: Path | None = None,
    ) -> None:
        self._rule = rule
        self._candidate = candidate if candidate is not None else FastLangDetector()
        self._mode = mode if mode is not None else _mode_from_env()
        self._recorder = recorder
        self._root = root

    def __call__(self, text: str) -> str:
        rule_label = self._rule(text)

        if self._mode == "off":
            return rule_label

        # Shadow and on: always call candidate (bounded by try/except, no threads).
        candidate_label: str | None = None
        candidate_conf: float | None = None
        try:
            candidate_label, candidate_conf = self._candidate.detect(text)
        except Exception as exc:
            # Guard should never be reached because FastLangDetector.detect()
            # already swallows, but protect against injected fakes that raise.
            LOG.debug("langid_candidate_exception error_type=%s", type(exc).__name__)
            candidate_label = None
            candidate_conf = None

        # Decide what to return.
        if self._mode == "on":
            if (
                candidate_label is not None
                and candidate_conf is not None
                and candidate_conf >= CONFIDENCE_THRESHOLD
                and self._candidate.available
            ):
                final_label = candidate_label
            else:
                final_label = rule_label
        else:
            # shadow: always return rule
            final_label = rule_label

        # Record features (no raw text, just structured values).
        self._maybe_record(text, rule_label, candidate_label, candidate_conf)

        return final_label

    def _maybe_record(
        self,
        text: str,
        rule_label: str,
        candidate_label: str | None,
        candidate_conf: float | None,
    ) -> None:
        if self._root is None or self._recorder is None:
            return
        try:
            cjk_count = sum(1 for ch in text if _is_cjk(ch))
            latin_count = sum(1 for ch in text if _is_latin_letter(ch))
            agree = (candidate_label == rule_label) if candidate_label is not None else None
            features: dict[str, Any] = {
                "candidate_label": candidate_label,
                "candidate_conf": round(candidate_conf, 4) if candidate_conf is not None else None,
                "agree": agree,
                "cjk_count": cjk_count,
                "latin_count": latin_count,
                "length_bucket": _length_bucket(text),
                "mode": self._mode,
            }
            if agree is False:
                features["disagree"] = True
            self._recorder(
                self._root,
                task="language_id",
                label=rule_label,
                features=features,
                source="rule",
                input_text=text,
            )
        except Exception as exc:
            LOG.debug("langid_record_failed error_type=%s", type(exc).__name__)
