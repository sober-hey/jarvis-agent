"""Offline evaluation and training for the shadow learning ledger.

This module answers one question honestly: given the samples the ledger holds,
does a candidate model do better than the simple rule baseline?  It also
implements real trainers for SetFit (few-shot classification) and Chronos
(time-series forecasting) once the optional dependencies are installed.

Rule baseline
-------------
For every task the ledger records the decision the product made (``label``)
together with the structured features it used (``source='rule'``).  The later
ground truth arrives in ``outcome``.  Baseline accuracy is measured only
against samples that carry an outcome, keeping the comparison non-circular.

``train_setfit``
----------------
Serialises each judgment's structured features to a short key=value string
(see ``_features_to_text``), then trains a SetFit model via the ``setfit``
library.  The split is time-ordered (oldest 80% train, newest 20% holdout) to
avoid temporal leakage.  The trained artifact is saved under
``<root>/learning/models/<task>-<timestamp>/`` (mode 0700).

``train_chronos``
-----------------
Runs a rolling-origin backtest of ``chronos-forecasting`` against a flat
moving-average baseline on the ledger's time-series observations.  Requires at
least ``MIN_SERIES_POINTS`` (720) hourly points.

External predictions (Kev / Laya)
----------------------------------
``evaluate_external(task, root, predictions_file)`` loads a JSON file of
predictions produced by any system and scores them against the rule baseline
with the same ``evaluate()`` logic.  The CLI ``compare --file`` command
exposes the same path.

Activation contract
-------------------
This module only ever writes ``candidate`` rows.  Activation is Sir's
approval through ``request_activation`` → the existing ``self_evolution``
flow.
"""

from __future__ import annotations

import json
import math
import os
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, cast

import learning_ledger

Record = dict[str, Any]

# Below this many *labeled* (outcome-bearing) samples no verdict is allowed.
MIN_SAMPLES: Final = 200
# A candidate must beat the baseline by at least this much accuracy to count as
# "better"; anything inside the band is "equal" (no reason to switch).
MIN_ACCURACY_GAIN: Final = 0.03
# One-sided sign-test level over discordant pairs (McNemar's exact test).
SIGNIFICANCE: Final = 0.05

VERDICT_BETTER: Final = "better"
VERDICT_EQUAL: Final = "equal"
VERDICT_WORSE: Final = "worse"
VERDICT_INSUFFICIENT: Final = "insufficient_data"

# "metrics_only" tasks accept evaluate() but refuse train_setfit: entity_extraction
# records span-level metrics that SetFit single-label classification cannot model.
TASK_KINDS: Final = {
    "dialogue_intent": "setfit",
    "health_rule": "setfit",
    "language_id": "setfit",
    "entity_extraction": "metrics_only",
}
SERIES_KINDS: Final = {
    "tokens_spent": "chronos",
    "tasks_completed": "chronos",
    "errors": "chronos",
}
# Tasks for which no training path exists; evaluate() still works.
METRICS_ONLY_TASKS: Final = frozenset({"entity_extraction"})

# Minimum series length before Chronos backtesting makes sense: 30 days × 24 hours.
MIN_SERIES_POINTS: Final = 24 * 30  # 720

# Chronos rolling-origin parameters.
CHRONOS_FORECAST_HORIZON: Final = 24   # one day ahead, hourly
CHRONOS_BACKTEST_ORIGINS: Final = 20   # number of test origins

# Default backbone for SetFit (small multilingual model, ~117 MB).
# Override with JARVIS_SETFIT_BACKBONE env var.
DEFAULT_SETFIT_BACKBONE: Final = (
    "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
)
# Default Chronos model: smallest Bolt variant, CPU-friendly.
# Override with JARVIS_CHRONOS_MODEL env var.
DEFAULT_CHRONOS_MODEL: Final = "amazon/chronos-bolt-tiny"

INSTALL_HINTS: Final = {
    "setfit": {
        "package": "setfit",
        "install": "python3 -m pip install --require-hashes -r packaging/requirements-learning.txt",
        "location": "the engine virtualenv next to packaging/runtime/engine-venv",
        "license": "Apache-2.0 (SetFit library); the sentence-transformers backbone it pulls in "
        "has its own license and must be reviewed separately -- unverified in this environment",
        "acceptance": "train_setfit returns a candidate row that learning_eval reports as "
        "'better' than the rule baseline on >= MIN_SAMPLES labeled samples",
        "network": "model weights are downloaded by sentence-transformers on first use; this "
        "batch never downloads them",
    },
    "chronos": {
        "package": "chronos-forecasting",
        "install": "python3 -m pip install --require-hashes -r packaging/requirements-learning.txt",
        "location": "the engine virtualenv; CPU inference only",
        "license": "Apache-2.0 (chronos-forecasting); the Amazon Chronos model weights have "
        "their own terms -- unverified in this environment",
        "acceptance": "rolling-origin error beats the moving-average baseline on 1-2 months of "
        "real observations",
        "network": "weights come from the Hugging Face hub on first use; this batch never "
        "downloads them",
    },
}

# Kept for backward compatibility with older tests that reference the constant
# by name. The trainers below are real once the optional dependency is installed;
# the note describes what still needs Sir's approval rather than claiming no
# training happens.
PLACEHOLDER_NOTE: Final = (
    "trained artifact recorded as a candidate only; activation still requires "
    "Sir's approval through request_activation / self_evolution."
)


def _accuracy(pairs: Sequence[tuple[str, str]]) -> float | None:
    if not pairs:
        return None
    hits = sum(1 for predicted, actual in pairs if predicted == actual)
    return round(hits / len(pairs), 6)


def _confusion(pairs: Sequence[tuple[str, str]]) -> dict[str, dict[str, int]]:
    matrix: dict[str, dict[str, int]] = {}
    for predicted, actual in pairs:
        row = matrix.setdefault(predicted, {})
        row[actual] = row.get(actual, 0) + 1
    return {key: dict(sorted(value.items())) for key, value in sorted(matrix.items())}


def _labeled(task: str, root: Path, limit: int = 100_000) -> list[Record]:
    """Samples with a ground-truth outcome; the only ones we may score."""
    samples = learning_ledger.export_task(root, task, limit)
    return [sample for sample in samples if sample.get("outcome")]


def baseline_for(task: str, root: Path, *, limit: int = 100_000) -> Record:
    """Score the existing rule/decision baseline against recorded outcomes.

    ``label`` is the decision the product made at the time (source ``rule`` for
    health_rules, the affect engine's chosen action for dialogue); ``outcome``
    is what actually turned out to be right. Accuracy is measured only on rows
    that carry both.
    """
    samples = _labeled(task, root, limit)
    pairs = [(str(s["label"]), str(s["outcome"])) for s in samples]
    accuracy = _accuracy(pairs)
    report: Record = {
        "task": task,
        "baseline": "recorded_rule_decision",
        "samples": len(pairs),
        "accuracy": accuracy,
        "confusion": _confusion(pairs),
        "labels": sorted({label for label, _ in pairs}),
        "sufficient": len(pairs) >= MIN_SAMPLES,
        "min_samples": MIN_SAMPLES,
    }
    if not pairs:
        report["status"] = "no_labeled_samples"
    elif not report["sufficient"]:
        report["status"] = VERDICT_INSUFFICIENT
    else:
        report["status"] = "measured"
    return report


def _normalize_predictions(predictions: object) -> dict[int, str]:
    """Accept ``{id: label}`` or ``[{"id": ..., "label": ...}, ...]``."""
    out: dict[int, str] = {}
    if isinstance(predictions, Mapping):
        for key, value in cast(Mapping[object, object], predictions).items():
            try:
                sample_id = int(cast(Any, key))
            except (TypeError, ValueError):
                raise ValueError("prediction keys must be integer sample ids") from None
            if not isinstance(value, str) or not value.strip():
                raise ValueError("prediction values must be nonempty labels")
            out[sample_id] = value.strip()
        return out
    if isinstance(predictions, Iterable) and not isinstance(predictions, (str, bytes)):
        for item in predictions:
            if not isinstance(item, Mapping):
                raise ValueError("predictions must be objects with id and label")
            row = cast(Mapping[str, object], item)
            if "id" not in row or "label" not in row:
                raise ValueError("predictions must carry id and label")
            try:
                sample_id = int(cast(Any, row["id"]))
            except (TypeError, ValueError):
                raise ValueError("prediction id must be an integer") from None
            label = row["label"]
            if not isinstance(label, str) or not label.strip():
                raise ValueError("prediction label must be nonempty text")
            out[sample_id] = label.strip()
        return out
    raise ValueError("predictions must be a mapping or a list of records")


def _sign_test(wins: int, losses: int) -> float:
    """One-sided exact binomial p-value for wins > losses (ties discarded)."""
    total = wins + losses
    if total == 0:
        return 1.0
    tail = sum(math.comb(total, k) for k in range(wins, total + 1))
    return tail / (2**total)


def evaluate(
    task: str,
    root: Path,
    model_predictions: object,
    *,
    record: bool = True,
    kind: str | None = None,
    limit: int = 100_000,
) -> Record:
    """Compare candidate predictions with the recorded rule baseline.

    Returns ``better``/``equal``/``worse`` only when both sides can be scored on
    the same labeled samples and there are at least ``MIN_SAMPLES`` of them.
    Otherwise ``insufficient_data`` with the counts, and no recommendation.
    """
    samples = {int(s["id"]): s for s in _labeled(task, root, limit)}
    predictions = _normalize_predictions(model_predictions)
    shared = sorted(set(samples) & set(predictions))
    pairs_model = [(predictions[i], str(samples[i]["outcome"])) for i in shared]
    pairs_base = [(str(samples[i]["label"]), str(samples[i]["outcome"])) for i in shared]
    report: Record = {
        "task": task,
        "compared_samples": len(shared),
        "labeled_samples": len(samples),
        "predicted_samples": len(predictions),
        "min_samples": MIN_SAMPLES,
        "model_accuracy": _accuracy(pairs_model),
        "baseline_accuracy": _accuracy(pairs_base),
        "model_confusion": _confusion(pairs_model),
        "baseline_confusion": _confusion(pairs_base),
    }
    missing = len(set(predictions) - set(samples))
    if missing:
        report["ignored_unlabeled_predictions"] = missing
    if len(shared) < MIN_SAMPLES:
        report.update(
            {
                "verdict": VERDICT_INSUFFICIENT,
                "reason": "not enough labeled samples to compare",
                "sufficient": False,
                "recommendation": "keep_collecting",
            }
        )
        return report

    wins = sum(
        1
        for i in shared
        if predictions[i] == samples[i]["outcome"] and samples[i]["label"] != samples[i]["outcome"]
    )
    losses = sum(
        1
        for i in shared
        if predictions[i] != samples[i]["outcome"] and samples[i]["label"] == samples[i]["outcome"]
    )
    model_acc = cast(float, report["model_accuracy"])
    base_acc = cast(float, report["baseline_accuracy"])
    gain = round(model_acc - base_acc, 6)
    p_value = round(_sign_test(wins, losses), 6)
    report.update(
        {
            "accuracy_gain": gain,
            "discordant_wins": wins,
            "discordant_losses": losses,
            "sign_test_p": p_value,
            "min_accuracy_gain": MIN_ACCURACY_GAIN,
            "sufficient": True,
        }
    )
    if gain >= MIN_ACCURACY_GAIN and p_value < SIGNIFICANCE:
        verdict = VERDICT_BETTER
        recommendation = "propose_to_sir"
    elif gain <= -MIN_ACCURACY_GAIN:
        verdict = VERDICT_WORSE
        recommendation = "keep_baseline"
    else:
        verdict = VERDICT_EQUAL
        recommendation = "keep_baseline"
    report.update({"verdict": verdict, "recommendation": recommendation})

    if record and verdict == VERDICT_BETTER:
        # Only a winning candidate is worth an approval request; the row is
        # still ``candidate`` -- activation needs Sir, not this function.
        model_id = learning_ledger.record_model(
            root,
            task=task,
            kind=kind or TASK_KINDS.get(task, "setfit"),
            metrics={
                "accuracy": model_acc,
                "baseline_accuracy": base_acc,
                "gain": gain,
                "samples": len(shared),
                "sign_test_p": p_value,
                "verdict": verdict,
            },
            baseline={
                "kind": "recorded_rule_decision",
                "accuracy": base_acc,
                "samples": len(shared),
            },
        )
        if model_id is not None:
            report["model_id"] = model_id
    return report


# --------------------------------------------------------- training entry points


def _dependency(name: str) -> bool:
    import importlib.util

    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _missing(dependency: str, hint: dict[str, str], **extra: object) -> Record:
    return {
        "status": "dependency_missing",
        "dependency": dependency,
        "hint": dict(hint),
        "note": PLACEHOLDER_NOTE,
        **extra,
    }


def _features_to_text(features: Mapping[str, Any]) -> str:
    """Serialise the ledger's structured features to a short classifier string.

    The ledger stores bounded, structured features only -- never raw user text
    (see learning_ledger.py docstring and the de-identification tests). SetFit
    is a text classifier, so we need a deterministic string per sample. The
    encoding below is stable across samples, readable, and bounded: keys are
    sorted, booleans render as ``key=true|false``, numbers as their repr,
    nested mappings and lists unfold with dotted keys and ``[i]`` subscripts,
    truncating at ``MAX_TEXT_TOKENS`` effective fields to keep the string short.

    Examples:
        {"intent": {"comply": True}, "formality": 0.7}
            -> "intent.comply=true formality=0.7"
        {"scores": [0.1, 0.2]}
            -> "scores[0]=0.1 scores[1]=0.2"

    This choice is deliberate: the model never sees the original input text, so
    it can only learn from the same structured signals the rule baseline used --
    which is the fair comparison the verdict gate demands.
    """
    parts: list[str] = []

    def emit(prefix: str, value: object) -> None:
        if len(parts) >= _MAX_TEXT_FIELDS:
            return
        if isinstance(value, Mapping):
            for key in sorted(value, key=str)[: _MAX_TEXT_FIELDS - len(parts)]:
                child = value[key]
                sep = "" if not prefix else "."
                emit(f"{prefix}{sep}{key}", child)
        elif isinstance(value, (list, tuple)):
            for index, child in enumerate(value):
                if len(parts) >= _MAX_TEXT_FIELDS:
                    return
                emit(f"{prefix}[{index}]", child)
        elif isinstance(value, bool):
            parts.append(f"{prefix}={'true' if value else 'false'}")
        elif isinstance(value, (int, float)):
            parts.append(f"{prefix}={value!r}")
        elif isinstance(value, str):
            # Truncate long strings; they're already bounded by the ledger but
            # we cap representation to keep the classifier input short.
            snippet = value[:_MAX_TEXT_FIELD_CHARS]
            parts.append(f"{prefix}={snippet}")
        # None and exotic types are silently dropped -- same rule the ledger uses.

    emit("", features)
    return " ".join(parts)


_MAX_TEXT_FIELDS: Final = 40
_MAX_TEXT_FIELD_CHARS: Final = 80


def _time_ordered_split(samples: Sequence[Record], train_fraction: float = 0.8) -> tuple[list[Record], list[Record]]:
    """Split samples oldest-first into train and a newest holdout.

    The ledger's ``export_task`` returns rows ordered by ascending ``id`` which
    is also chronological (autoincrement). A time-ordered split -- newest 20%
    as holdout -- is the only leakage-free choice here: a random split would
    mix future observations into the training set and inflate the verdict.
    """
    if not samples:
        return [], []
    # Defensive: sort by id so the split is stable even if a caller passed an
    # unsorted sequence; export_task already sorts, but tests may not.
    ordered = sorted(samples, key=lambda s: int(s["id"]))
    cut = max(1, int(len(ordered) * train_fraction))
    return ordered[:cut], ordered[cut:]


# --- injectable library loaders (tests pass fakes; prod imports lazily) ----


def _load_setfit(backbone: str, allow_download: bool) -> tuple[Any, Any, Any]:
    """Lazy import of setfit + sentence-transformers. Returns (Model, Trainer, TrainingArguments).

    The prod path imports lazily so the module stays importable when setfit is
    not installed. Tests inject fakes by patching this function or any of its
    three return slots via ``_load_setfit``.
    """
    from setfit import SetFitModel, Trainer
    from transformers import TrainingArguments

    # local_files_only maps to HF hub's flag; True means "use cache only".
    model = SetFitModel.from_pretrained(backbone, local_files_only=not allow_download)
    return model, Trainer, TrainingArguments


def _load_chronos(model_name: str, allow_download: bool) -> Any:
    """Lazy import of chronos-forecasting. Returns the pipeline factory callable."""
    try:
        from chronos import ChronosBoltPipeline as _Pipeline  # type: ignore[import-not-found]
    except ImportError:  # pragma: no cover - bolt path may be unavailable
        from chronos import BaseChronosPipeline as _Pipeline  # type: ignore[import-not-found]

    return _Pipeline.from_pretrained(model_name, local_files_only=not allow_download)


# ------------------------------------------------------------------ setfit


def train_setfit(
    task: str,
    root: Path,
    *,
    limit: int = 100_000,
    train_fraction: float = 0.8,
    backbone: str | None = None,
    allow_download: bool | None = None,
    loader: Any = None,
) -> Record:
    """Train a SetFit few-shot classifier on labeled ledger samples.

    Contract:
      - ``< MIN_SAMPLES`` labeled samples -> ``insufficient_data``.
      - ``setfit`` not importable -> ``dependency_missing`` with install hint.
      - ``task`` in ``METRICS_ONLY_TASKS`` -> ``not_trainable`` (no SetFit path).
      - Otherwise: train, evaluate on the newest 20% holdout, save artifact to
        ``<root>/learning/models/<task>-<timestamp>/`` (mode 0700), and
        ``record_model(...)`` as a ``candidate`` row only. Activation stays via
        ``request_activation`` (Sir approval).

    ``loader`` is an injectable callable ``(backbone, allow_download) ->
    (SetFitModel, Trainer, TrainingArguments)`` so tests can substitute fakes.
    ``backbone`` defaults to ``JARVIS_SETFIT_BACKBONE`` env var or a small
    multilingual sentence-transformers model. ``allow_download`` defaults to
    True only if ``JARVIS_LEARNING_ALLOW_DOWNLOAD=1``.
    """
    base: Record = {
        "task": task,
        "kind": "setfit",
        "labeled_samples": 0,
        "min_samples": MIN_SAMPLES,
    }

    if task in METRICS_ONLY_TASKS:
        return {
            "status": "not_trainable",
            "task": task,
            "kind": "setfit",
            "reason": "metrics-only task: no single-label classification target exists",
            "recommendation": "use evaluate_external with the external scorer",
        }

    # Dependency check first: the caller may be probing whether the library
    # is installed before they have any data, and the original contract
    # (preserved for backward compatibility) is that missing dep takes precedence.
    if not _dependency("setfit"):
        samples = _labeled(task, root, limit)
        base["labeled_samples"] = len(samples)
        return _missing("setfit", INSTALL_HINTS["setfit"], **base)

    if not _dependency("sentence_transformers"):
        samples = _labeled(task, root, limit)
        base["labeled_samples"] = len(samples)
        return _missing("sentence_transformers", INSTALL_HINTS["setfit"], **base)

    samples = _labeled(task, root, limit)
    base["labeled_samples"] = len(samples)
    if len(samples) < MIN_SAMPLES:
        return {
            "status": VERDICT_INSUFFICIENT,
            "reason": "not enough labeled samples to train",
            "sufficient": False,
            "recommendation": "keep_collecting",
            **base,
        }

    chosen_backbone = backbone or os.environ.get("JARVIS_SETFIT_BACKBONE") or DEFAULT_SETFIT_BACKBONE
    if allow_download is None:
        allow_download = os.environ.get("JARVIS_LEARNING_ALLOW_DOWNLOAD") == "1"

    load = loader or _load_setfit
    try:
        SetFitModel, Trainer, TrainingArguments = load(chosen_backbone, allow_download)
    except Exception as exc:  # pragma: no cover - exercised only with real libs
        return {
            "status": "model_load_failed",
            "dependency": "setfit",
            "error": type(exc).__name__,
            "backbone": chosen_backbone,
            "note": PLACEHOLDER_NOTE,
            **base,
        }

    train, holdout = _time_ordered_split(samples, train_fraction)
    if not holdout:
        # Edge case: train_fraction too high to leave a holdout. Refuse rather
        # than evaluate on the train set, which would leak.
        return {
            "status": VERDICT_INSUFFICIENT,
            "reason": "time-ordered split left no holdout; lower train_fraction",
            "sufficient": False,
            **base,
        }

    train_texts = [_features_to_text(s["features"]) for s in train]
    train_labels = [str(s["outcome"]) for s in train]
    # The baseline prediction for evaluate() is the recorded rule label, so
    # holdout ids need to be carried through to ``evaluate``.
    holdout_ids = [int(s["id"]) for s in holdout]

    model = SetFitModel  # alias for clarity; from_pretrained already called by loader
    # SetFit expects (texts, labels) as two parallel lists.
    trainer = Trainer(
        model=model,
        train_dataset=None,  # filled in below; some versions want a Dataset
        eval_dataset=None,
        args=TrainingArguments(
            output_dir=str(_models_root(root) / f"{task}-staging"),
            num_train_epochs=3,
            per_device_train_batch_size=16,
            seed=42,
            report_to="none",
        ),
    )
    # Build the dataset in the shape SetFit's trainer expects. We pass lists
    # directly: SetFit's Trainer accepts a list of (text, label) tuples.
    trainer.train_dataset = list(zip(train_texts, train_labels, strict=False))
    try:
        trainer.train()
    except Exception as exc:  # pragma: no cover - exercised only with real libs
        return {
            "status": "training_failed",
            "dependency": "setfit",
            "error": type(exc).__name__,
            "note": PLACEHOLDER_NOTE,
            **base,
        }

    # Predict holdout and score against the rule baseline.
    holdout_texts = [_features_to_text(s["features"]) for s in holdout]
    try:
        raw_preds = model.predict(holdout_texts)
    except Exception as exc:  # pragma: no cover - exercised only with real libs
        return {
            "status": "prediction_failed",
            "dependency": "setfit",
            "error": type(exc).__name__,
            "note": PLACEHOLDER_NOTE,
            **base,
        }
    # SetFit may return lists, tensors, or numpy arrays; normalise to labels.
    predictions: dict[int, str] = {}
    for sample_id, pred in zip(holdout_ids, raw_preds, strict=False):
        predictions[sample_id] = str(pred)

    # Score on the same holdout, comparing model vs the recorded rule baseline.
    # record=False: train_setfit always records one row below, regardless of verdict.
    report = evaluate(task, root, predictions, record=False, kind="setfit", limit=limit)

    # Save artifact. Mode 0700 on the parent dir; 0600 on files inside.
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    artifact_dir = _models_root(root) / f"{task}-{timestamp}"
    try:
        artifact_dir.mkdir(parents=True, exist_ok=False)
        artifact_dir.chmod(0o700)
        if hasattr(model, "save_pretrained"):
            model.save_pretrained(str(artifact_dir))
        (artifact_dir / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (artifact_dir / "report.json").chmod(0o600)
    except OSError:
        # Artifact save is best-effort; the verdict row still records the result.
        pass

    # Always record one candidate row so the models registry tracks every run.
    model_id = learning_ledger.record_model(
        root,
        task=task,
        kind="setfit",
        metrics={
            "accuracy": report.get("model_accuracy"),
            "baseline_accuracy": report.get("baseline_accuracy"),
            "samples": report.get("compared_samples", 0),
            "verdict": report.get("verdict", "insufficient_data"),
            "backbone": chosen_backbone,
            "train_samples": len(train),
            "holdout_samples": len(holdout),
        },
        baseline={
            "kind": "recorded_rule_decision",
            "accuracy": report.get("baseline_accuracy"),
            "samples": report.get("compared_samples", 0),
        },
    )
    if model_id is not None:
        report["model_id"] = model_id

    report["status"] = "trained"
    report["task"] = task
    report["kind"] = "setfit"
    report["backbone"] = chosen_backbone
    report["train_samples"] = len(train)
    report["holdout_samples"] = len(holdout)
    report["artifact_dir"] = str(artifact_dir) if artifact_dir.exists() else None
    report["activation"] = "requires_sir_approval"
    report["note"] = PLACEHOLDER_NOTE
    return report


# ------------------------------------------------------------------ chronos


def _moving_average_forecast(history: Sequence[float], horizon: int, window: int = 24) -> list[float]:
    """Flat moving-average baseline: mean of the last ``window`` points, repeated.

    Implemented with numpy only. The window is the trailing 24 points by
    default (one day for hourly series); the same flat forecast is emitted for
    every step in the horizon, which is the simplest non-trivial baseline a
    real forecaster must beat.
    """
    import numpy as np

    if not history:
        return [0.0] * horizon
    tail = np.asarray(history[-window:], dtype=float)
    if tail.size == 0:
        return [float(history[-1])] * horizon
    mean = float(np.mean(tail))
    return [mean] * horizon


def _chronos_backtest(
    series_values: list[float],
    horizon: int,
    origins: int,
    pipeline: Any,
) -> tuple[list[float], list[float], Record]:
    """Rolling-origin backtest.

    For each of ``origins`` cutoff points (stepping back from the end), forecast
    ``horizon`` steps with both the Chronos pipeline and the moving-average
    baseline, then collect absolute errors per step. Returns
    (chronos_errors, baseline_errors, summary) where summary holds the MAE of
    each and a win/loss flag.
    """
    if len(series_values) < horizon + origins:
        # Not enough history to run the requested number of origins.
        origins = max(1, len(series_values) - horizon)
    chronos_errors: list[float] = []
    baseline_errors: list[float] = []
    for origin_index in range(origins):
        cutoff = len(series_values) - horizon - (origins - 1 - origin_index)
        if cutoff < 1 or cutoff + horizon > len(series_values):
            continue
        history = series_values[:cutoff]
        actual = series_values[cutoff : cutoff + horizon]
        if not actual:
            continue
        # Chronos prediction. ``pipeline.predict`` may take a context list and a
        # prediction_length argument; we use that signature and fall back to a
        # no-arg stub for tests.
        try:
            raw = pipeline.predict(history, prediction_length=horizon)
        except TypeError:
            # Stub from tests: returns a fixed-length list directly.
            raw = pipeline.predict(history)
        # Normalise to a flat list of floats.
        if hasattr(raw, "tolist"):
            preds = [float(x) for x in raw.tolist()][:horizon]
        elif isinstance(raw, (list, tuple)):
            preds = [float(x) for x in raw][:horizon]
        else:
            preds = [float(raw)] * horizon
        # Pad if the model returned fewer than horizon steps.
        preds = (preds + [preds[-1] if preds else 0.0] * horizon)[:horizon]
        baseline = _moving_average_forecast(history, horizon)
        for p, b, a in zip(preds, baseline, actual, strict=False):
            chronos_errors.append(abs(p - float(a)))
            baseline_errors.append(abs(b - float(a)))
    summary: Record = {
        "chronos_mae": round(sum(chronos_errors) / max(1, len(chronos_errors)), 6),
        "baseline_mae": round(sum(baseline_errors) / max(1, len(baseline_errors)), 6),
        "horizon": horizon,
        "origins": origins,
        "forecast_points": len(chronos_errors),
    }
    return chronos_errors, baseline_errors, summary


def train_chronos(
    series: str,
    root: Path,
    *,
    limit: int = 100_000,
    horizon: int = CHRONOS_FORECAST_HORIZON,
    origins: int = CHRONOS_BACKTEST_ORIGINS,
    model_name: str | None = None,
    allow_download: bool | None = None,
    loader: Any = None,
) -> Record:
    """Train/evaluate a Chronos forecaster against a moving-average baseline.

    Contract:
      - ``< MIN_SERIES_POINTS`` points -> ``insufficient_data``.
      - ``chronos`` not importable -> ``dependency_missing``.
      - Otherwise: rolling-origin backtest, compare MAE vs moving-average
        baseline, and ``record_model(...)`` as a ``candidate`` row. Activation
        stays via ``request_activation`` (Sir approval).

    ``loader`` is an injectable callable ``(model_name, allow_download) ->
    pipeline`` so tests can substitute fakes.
    """
    points = learning_ledger.export_series(root, series, limit)
    base: Record = {
        "series": series,
        "kind": "chronos",
        "points": len(points),
        "min_points": MIN_SERIES_POINTS,
    }

    # Dependency check before data check: preserve backward-compatible contract.
    if not _dependency("chronos"):
        return _missing("chronos", INSTALL_HINTS["chronos"], **base)

    if len(points) < MIN_SERIES_POINTS:
        return {
            "status": VERDICT_INSUFFICIENT,
            "reason": "too few observations to forecast; keep collecting",
            "sufficient": False,
            "recommendation": "keep_collecting",
            **base,
        }

    if not _dependency("chronos"):
        return _missing("chronos", INSTALL_HINTS["chronos"], **base)

    chosen_model = model_name or os.environ.get("JARVIS_CHRONOS_MODEL") or DEFAULT_CHRONOS_MODEL
    if allow_download is None:
        allow_download = os.environ.get("JARVIS_LEARNING_ALLOW_DOWNLOAD") == "1"

    load = loader or _load_chronos
    try:
        pipeline = load(chosen_model, allow_download)
    except Exception as exc:  # pragma: no cover - exercised only with real libs
        return {
            "status": "model_load_failed",
            "dependency": "chronos",
            "error": type(exc).__name__,
            "model": chosen_model,
            "note": PLACEHOLDER_NOTE,
            **base,
        }

    values = [float(p["value"]) for p in points]
    chronos_errors, baseline_errors, summary = _chronos_backtest(
        values, horizon, origins, pipeline
    )

    chronos_mae = summary["chronos_mae"]
    baseline_mae = summary["baseline_mae"]
    # Chronos wins when its MAE is strictly lower than the moving-average
    # baseline by any nonzero margin. We do not impose a percentage threshold
    # here because the verdict gate in ``evaluate`` already enforces a
    # significance-style threshold for classification; for forecasting we keep
    # the gate simple: lower MAE = better, equal-or-higher = keep baseline.
    if chronos_mae < baseline_mae:
        verdict = VERDICT_BETTER
        recommendation = "propose_to_sir"
    elif chronos_mae > baseline_mae:
        verdict = VERDICT_WORSE
        recommendation = "keep_baseline"
    else:
        verdict = VERDICT_EQUAL
        recommendation = "keep_baseline"

    report: Record = {
        "status": "trained",
        "series": series,
        "kind": "chronos",
        "model": chosen_model,
        "verdict": verdict,
        "recommendation": recommendation,
        "chronos_mae": chronos_mae,
        "baseline_mae": baseline_mae,
        "mae_gain": round(baseline_mae - chronos_mae, 6),
        "horizon": horizon,
        "origins": summary["origins"],
        "forecast_points": summary["forecast_points"],
        "points": len(points),
        "activation": "requires_sir_approval",
        "note": PLACEHOLDER_NOTE,
    }

    # Save a small artifact dir with the backtest summary.
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    artifact_dir = _models_root(root) / f"{series}-{timestamp}"
    try:
        artifact_dir.mkdir(parents=True, exist_ok=False)
        artifact_dir.chmod(0o700)
        (artifact_dir / "backtest.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (artifact_dir / "backtest.json").chmod(0o600)
        report["artifact_dir"] = str(artifact_dir)
    except OSError:
        pass

    # Record a candidate row for every run, not just wins, so the registry
    # keeps a history of attempts. evaluate() is classification-only and is
    # not called here; we record directly.
    model_id = learning_ledger.record_model(
        root,
        task=series,
        kind="chronos",
        metrics={
            "chronos_mae": chronos_mae,
            "baseline_mae": baseline_mae,
            "mae_gain": report["mae_gain"],
            "verdict": verdict,
            "horizon": horizon,
            "origins": summary["origins"],
            "points": len(points),
            "model": chosen_model,
        },
        baseline={
            "kind": "moving_average_window_24",
            "mae": baseline_mae,
            "points": len(points),
        },
    )
    if model_id is not None:
        report["model_id"] = model_id
    return report


def _models_root(root: Path) -> Path:
    """Directory under the data root where trained artifacts live."""
    return Path(root) / "learning" / "models"


# ----------------------------------------------- external predictions (Laya/Kev)


def evaluate_external(task: str, root: Path, predictions_file: Path, *, limit: int = 100_000) -> Record:
    """Score predictions produced by an external system against the rule baseline.

    The predictions file is JSON in either accepted shape (see
    ``_normalize_predictions``): ``{id: label}`` or ``[{"id": ..., "label": ...}]``.
    Used to compare Laya (multilingual) or Kev (Mac-only) outputs with the
    existing rule baseline using the same ``evaluate()`` verdict gate.
    """
    raw = _load_predictions(predictions_file)
    return evaluate(task, root, raw, record=True, kind=TASK_KINDS.get(task, "setfit"), limit=limit)


def request_activation(root: Path, model_id: int) -> Record:
    """Hand an approved-candidate request to Sir; never activate on our own.

    The existing ``self_evolution`` flow is proposal/approval oriented (it
    reviews skill code, not model rows), so this returns the explicit handoff
    instead of pretending to approve. TODO(main-session): once the approval
    surface accepts model artifacts, create the proposal here and flip
    ``models.status`` only from the approved branch.
    """
    db = learning_ledger.model_record(root, model_id)
    if db is None:
        return {"status": "no_model", "model_id": model_id}
    if db["status"] != "candidate":
        return {"status": "not_candidate", "model_id": db["id"]}
    return {
        "status": "approval_required",
        "model_id": db["id"],
        "task": db["task"],
        "kind": db["kind"],
        "approval_flow": "self_evolution (Sir)",
        "note": "activation is Sir's decision; this batch never writes status='active'",
    }


def self_evaluate() -> Record:
    """Declared thresholds only; reads no ledger and no data root."""
    checks = {
        "min_samples_positive": MIN_SAMPLES > 0,
        "gain_band_positive": 0 < MIN_ACCURACY_GAIN < 1,
        "significance_sane": 0 < SIGNIFICANCE < 0.5,
        "tasks_known": set(TASK_KINDS) <= set(learning_ledger.JUDGMENT_TASKS),
        "series_known": set(SERIES_KINDS) <= set(learning_ledger.OBSERVATION_SERIES),
        "metrics_only_tasks_subset": METRICS_ONLY_TASKS <= set(TASK_KINDS),
        "min_series_points_positive": MIN_SERIES_POINTS > 0,
    }
    return {
        "module": "learning_eval",
        "domain": "offline baseline-vs-candidate comparison, SetFit and Chronos training handoff",
        "current_version": "1.1.0 verdict gate + real SetFit/Chronos trainers + external scorer",
        "known_limitations": [
            "The baseline is the recorded rule decision, so a task whose label and outcome "
            "always agree has nothing to improve on and will never look 'better'.",
            "The sign test assumes exchangeable discordant pairs; it is a sanity gate, not a "
            "guarantee on a small or drifting sample.",
            "train_setfit serialises structured features to a key=value string because the "
            "ledger never stores raw text; the model only sees the same signals the rule used.",
            "train_chronos compares against a flat moving-average baseline only; a seasonal "
            "baseline would be a stronger comparison once enough data exists.",
            "Real training requires the optional setfit / chronos-forecasting packages and "
            "their model weights; without them the trainers return dependency_missing.",
            "Nothing here can activate a model; activation is Sir's approval.",
        ],
        "improvement_directions": [
            "Replace the recorded-label baseline with a replayed rule run once features carry "
            "everything the rule needs.",
            "Add a seasonal naive baseline for Chronos once a year of observations exists.",
            "Wire the external predictions path to pull directly from Laya/Kev workers once "
            "they expose a stable endpoint.",
        ],
        "last_evaluated_at": datetime.now(UTC).isoformat(),
        "checks": checks,
        "ok": all(checks.values()),
        "min_samples": MIN_SAMPLES,
        "min_accuracy_gain": MIN_ACCURACY_GAIN,
        "significance": SIGNIFICANCE,
        "min_series_points": MIN_SERIES_POINTS,
    }


# ---------------------------------------------------------------------- CLI


def _load_predictions(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Offline learning evaluation")
    parser.add_argument("--data-dir", type=Path, default=None)
    sub = parser.add_subparsers(dest="command", required=True)
    base_cmd = sub.add_parser("baseline", help="Score the rule baseline for one task")
    base_cmd.add_argument("--task", required=True)
    cmp_cmd = sub.add_parser("compare", help="Compare candidate predictions with the baseline")
    cmp_cmd.add_argument("--task", required=True)
    cmp_cmd.add_argument("--file", type=Path, required=True)
    train_cmd = sub.add_parser("train", help="Train SetFit/Chronos for one task or series")
    train_cmd.add_argument("--task", required=True)
    ext_cmd = sub.add_parser(
        "evaluate-external",
        help="Score predictions from an external system (Laya, Kev, …) vs the rule baseline",
    )
    ext_cmd.add_argument("--task", required=True)
    ext_cmd.add_argument(
        "--file",
        type=Path,
        required=True,
        help="JSON file: {id: label} or [{id, label}, ...]",
    )
    args = parser.parse_args(argv)

    import product_home

    try:
        root = product_home.prepare_root(args.data_dir)
    except Exception as exc:
        print(f"数据目录无效：{exc}")
        return 1

    if args.command == "baseline":
        print(json.dumps(baseline_for(args.task, root), ensure_ascii=False, indent=2))
        return 0
    if args.command == "compare":
        try:
            predictions = _load_predictions(args.file)
        except (OSError, ValueError) as exc:
            print(f"预测文件无法读取：{type(exc).__name__}")
            return 1
        report = evaluate(args.task, root, predictions)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["verdict"] != VERDICT_INSUFFICIENT else 2
    if args.command == "evaluate-external":
        try:
            report = evaluate_external(args.task, root, args.file)
        except (OSError, ValueError) as exc:
            print(f"预测文件无法读取：{type(exc).__name__}")
            return 1
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report.get("verdict") != VERDICT_INSUFFICIENT else 2
    if args.command == "train":
        if args.task in learning_ledger.OBSERVATION_SERIES:
            result = train_chronos(args.task, root)
        else:
            result = train_setfit(args.task, root)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
