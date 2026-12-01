"""GLiNER shadow entity extraction beside JARVIS's memory-distiller.

JARVIS_GLINER_MODE defaults to 'off' because GLiNER (urchade/gliner_multi-v2.1)
loads a ~1 GB multilingual transformer and its torch dependency on first call.
Auto-loading at every daemon start or distillation round would add several seconds
of startup latency and consume memory that voice and model-call paths need.
Set JARVIS_GLINER_MODE=shadow to run comparison alongside the distiller without
changing any output.

Modes:
  off    (DEFAULT) — no import of gliner, no inference, no I/O.
  shadow — run GLiNER after the distiller's own extraction and record structured
           comparison metrics in the learning ledger; never changes distiller output.
"""

from __future__ import annotations

import importlib.util
import logging
import os
from pathlib import Path
from typing import Any, Final

LOGGER = logging.getLogger(__name__)

ENV_MODE: Final = "JARVIS_GLINER_MODE"
ENV_LOCAL_ONLY: Final = "JARVIS_GLINER_LOCAL_ONLY"
DEFAULT_MODE: Final = "off"
DEFAULT_LOCAL_ONLY: Final = "1"

# Bounded input: long context would stall torch inference and expose more private text.
_MAX_INPUT_CHARS: Final = 4000

_DEFAULT_LABELS: Final = (
    "person",
    "organization",
    "location",
    "project",
    "product",
    "date",
    "event",
    "skill",
    "habit",
)

_warned_unavailable = False


def _mode() -> str:
    from mode_flags import mode as _mf

    return _mf(ENV_MODE)


def _local_only() -> bool:
    return os.environ.get(ENV_LOCAL_ONLY, DEFAULT_LOCAL_ONLY).strip() not in ("0", "false", "no")


class GlinerExtractor:
    """Lazy-loading GLiNER wrapper; never raises; returns None on any failure."""

    def __init__(
        self,
        model_name: str = "urchade/gliner_multi-v2.1",
        labels: tuple[str, ...] = _DEFAULT_LABELS,
        threshold: float = 0.5,
    ) -> None:
        self.model_name = model_name
        self.labels = labels
        self.threshold = threshold
        self._model: Any = None
        self._unavailable = False

    def _load(self) -> bool:
        global _warned_unavailable
        if self._unavailable:
            return False
        if self._model is not None:
            return True
        try:
            from gliner import GLiNER  # noqa: PLC0415 — lazy: avoids loading torch at import time
            local_only = _local_only()
            self._model = GLiNER.from_pretrained(self.model_name, local_files_only=local_only)
            return True
        except Exception as exc:
            self._unavailable = True
            if not _warned_unavailable:
                _warned_unavailable = True
                LOGGER.warning("gliner_unavailable type=%s", type(exc).__name__)
            return False

    def extract(self, text: str) -> list[dict[str, Any]] | None:
        """Return [{text, label, score}, ...] or None if unavailable or any error."""
        if not self._load():
            return None
        try:
            bounded = text[:_MAX_INPUT_CHARS]
            raw = self._model.predict_entities(bounded, list(self.labels), threshold=self.threshold)
            return [
                {
                    "text": str(e.get("text", "")),
                    "label": str(e.get("label", "")),
                    "score": float(e.get("score", 0.0)),
                }
                for e in (raw or [])
                if isinstance(e, dict)
            ]
        except Exception as exc:
            LOGGER.warning("gliner_extract_failed type=%s", type(exc).__name__)
            return None


# Module-level singleton so the model is loaded at most once per process.
_extractor: GlinerExtractor | None = None


def _get_extractor() -> GlinerExtractor:
    global _extractor
    if _extractor is None:
        _extractor = GlinerExtractor()
    return _extractor


def compare(
    current_entities: list[str],
    gliner_entities: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """Structured metrics comparing current extraction with GLiNER output.

    No raw text is stored in the returned dict: overlap is computed as
    case-insensitive exact-text match and reported as a count only.
    Labels are reported as a histogram of counts.
    """
    if gliner_entities is None:
        return {
            "gliner_available": False,
            "current_count": len(current_entities),
            "gliner_count": 0,
            "overlap_count": 0,
            "gliner_only_count": 0,
            "current_only_count": len(current_entities),
            "gliner_label_histogram": {},
        }

    current_lower = {e.casefold() for e in current_entities if isinstance(e, str)}
    gliner_texts = [e.get("text", "") for e in gliner_entities if isinstance(e, dict)]
    gliner_lower = {t.casefold() for t in gliner_texts if t}

    overlap = current_lower & gliner_lower

    label_histogram: dict[str, int] = {}
    for e in gliner_entities:
        lbl = str(e.get("label", "unknown"))
        label_histogram[lbl] = label_histogram.get(lbl, 0) + 1

    return {
        "gliner_available": True,
        "current_count": len(current_entities),
        "gliner_count": len(gliner_lower),
        "overlap_count": len(overlap),
        "gliner_only_count": len(gliner_lower - current_lower),
        "current_only_count": len(current_lower - gliner_lower),
        "gliner_label_histogram": label_histogram,
    }


def shadow_run(
    text: str,
    current_entities: list[str],
    data_root: Path,
) -> None:
    """Run GLiNER shadow extraction and record comparison metrics.

    Called AFTER the distiller's own extraction. Never raises; never changes
    distiller output. Input text is hashed, never stored in the ledger.
    Only active when JARVIS_GLINER_MODE=shadow.
    """
    if _mode() != "shadow":
        return
    try:
        import learning_ledger  # noqa: PLC0415 — optional; not imported in off mode

        gliner_result = _get_extractor().extract(text)
        metrics = compare(current_entities, gliner_result)
        learning_ledger.record_judgment(
            data_root,
            task="entity_extraction",
            label="compared",
            features=metrics,
            source="rule",
            input_text=text,
        )
    except Exception as exc:
        LOGGER.warning("gliner_shadow_run_failed type=%s", type(exc).__name__)


def _gliner_installed() -> bool:
    try:
        return importlib.util.find_spec("gliner") is not None
    except (ImportError, ValueError):
        return False


def self_evaluate() -> dict[str, object]:
    return {
        "module": "entity_extractor",
        "domain": "GLiNER shadow-mode entity extraction compared against the rule extractor",
        "current_version": "shadow compare records feature deltas in the learning ledger; rules stay authoritative",
        "available": _gliner_installed(),
        "known_limitations": [
            "Shadow mode only: extracted entities never reach memory or KG writes.",
            "The GLiNER model is optional; without it every call degrades to a logged no-op.",
        ],
    }
