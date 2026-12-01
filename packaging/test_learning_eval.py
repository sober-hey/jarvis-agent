"""learning_eval: verdict gate, insufficient-data honesty, placeholder trainers."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import UTC
from pathlib import Path
from unittest.mock import patch

import learning_eval
import learning_ledger as ledger


class EvalTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"], prefix="learning-eval-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.root.chmod(0o700)
        self.addCleanup(ledger.reset_warnings)
        patcher = patch.dict(os.environ, {ledger.ENV_MODE: "shadow"})
        patcher.start()
        self.addCleanup(patcher.stop)
        ledger.reset_warnings()

    def seed(self, rows: list[tuple[str, str, str]]) -> list[int]:
        """rows: (label, outcome, task). Returns judgment ids in insertion order."""
        ids = []
        for label, outcome, task in rows:
            row_id = ledger.record_judgment(
                self.root,
                task=task,
                label=label,
                features={"f": 1},
                source="rule",
            )
            assert row_id is not None
            if outcome:
                self.assertTrue(ledger.record_outcome(self.root, row_id, outcome))
            ids.append(row_id)
        return ids


class InsufficientDataTests(EvalTestCase):
    def test_no_samples_is_insufficient_and_never_better(self) -> None:
        report = learning_eval.evaluate("dialogue_intent", self.root, {})
        self.assertEqual(report["verdict"], "insufficient_data")
        self.assertFalse(report["sufficient"])
        self.assertNotEqual(report["verdict"], "better")
        self.assertNotIn("model_id", report)

    def test_unlabeled_samples_do_not_count(self) -> None:
        self.seed([("normal", "", "dialogue_intent") for _ in range(300)])
        report = learning_eval.evaluate(
            "dialogue_intent", self.root, {index: "normal" for index in range(1, 301)}
        )
        self.assertEqual(report["verdict"], "insufficient_data")
        self.assertEqual(report["labeled_samples"], 0)

    def test_one_sample_short_of_the_minimum_stays_insufficient(self) -> None:
        rows = [
            ("normal", "normal", "dialogue_intent")
            for _ in range(learning_eval.MIN_SAMPLES - 1)
        ]
        self.seed(rows)
        predictions = {index: "normal" for index in range(1, learning_eval.MIN_SAMPLES)}
        report = learning_eval.evaluate("dialogue_intent", self.root, predictions)
        self.assertEqual(report["verdict"], "insufficient_data")
        self.assertLess(report["compared_samples"], learning_eval.MIN_SAMPLES)

    def test_perfect_predictions_on_short_data_are_still_insufficient(self) -> None:
        self.seed([("normal", "normal", "dialogue_intent") for _ in range(50)])
        predictions = {index: "normal" for index in range(1, 51)}
        report = learning_eval.evaluate("dialogue_intent", self.root, predictions)
        self.assertEqual(report["verdict"], "insufficient_data")
        self.assertEqual(report["recommendation"], "keep_collecting")
        with ledger._open_read_only(self.root) as db:  # noqa: SLF001 - assert no candidate row
            self.assertEqual(db.execute("SELECT COUNT(*) FROM models").fetchone()[0], 0)

    def test_baseline_reports_insufficient_below_threshold(self) -> None:
        self.seed([("normal", "normal", "dialogue_intent") for _ in range(10)])
        report = learning_eval.baseline_for("dialogue_intent", self.root)
        self.assertEqual(report["status"], "insufficient_data")
        self.assertFalse(report["sufficient"])
        self.assertEqual(report["samples"], 10)


class VerdictTests(EvalTestCase):
    def make(self, count: int, baseline_hits: int, model_hits: int) -> dict[int, str]:
        """Baseline right for the first ``baseline_hits``, model right for ``model_hits``."""
        rows = []
        for index in range(count):
            actual = "normal"
            label = actual if index < baseline_hits else "chill_formal"
            rows.append((label, actual, "dialogue_intent"))
        ids = self.seed(rows)
        return {
            sample_id: ("normal" if index < model_hits else "chill_formal")
            for index, sample_id in enumerate(ids)
        }

    def test_clear_win_is_better_and_records_a_candidate(self) -> None:
        predictions = self.make(400, baseline_hits=200, model_hits=380)
        report = learning_eval.evaluate("dialogue_intent", self.root, predictions)
        self.assertEqual(report["verdict"], "better")
        self.assertEqual(report["recommendation"], "propose_to_sir")
        self.assertGreaterEqual(report["accuracy_gain"], learning_eval.MIN_ACCURACY_GAIN)
        self.assertLess(report["sign_test_p"], learning_eval.SIGNIFICANCE)
        self.assertIn("model_id", report)
        stored = ledger.model_record(self.root, report["model_id"])
        assert stored is not None
        self.assertEqual(stored["status"], "candidate")

    def test_clear_loss_is_worse(self) -> None:
        predictions = self.make(400, baseline_hits=380, model_hits=200)
        report = learning_eval.evaluate("dialogue_intent", self.root, predictions)
        self.assertEqual(report["verdict"], "worse")
        self.assertEqual(report["recommendation"], "keep_baseline")
        self.assertNotIn("model_id", report)

    def test_tiny_gain_is_equal_not_better(self) -> None:
        # +1% accuracy: real but inside the noise band, so no switch.
        predictions = self.make(400, baseline_hits=300, model_hits=304)
        report = learning_eval.evaluate("dialogue_intent", self.root, predictions)
        self.assertEqual(report["verdict"], "equal")
        self.assertLess(report["accuracy_gain"], learning_eval.MIN_ACCURACY_GAIN)

    def test_large_gain_without_significance_is_equal(self) -> None:
        # Model wins on a handful of discordant pairs only: the gain clears the
        # band but McNemar's exact test says it is chance.
        rows = [("normal", "normal", "health_rule") for _ in range(200)]
        rows += [("sleep_low", "sleep_low", "health_rule") for _ in range(2)]
        ids = self.seed(rows)
        predictions = {sample_id: "normal" for sample_id in ids}
        for index in ids[200:201]:  # exactly one flipped win
            predictions[index] = "sleep_low"
        report = learning_eval.evaluate("health_rule", self.root, predictions)
        self.assertEqual(report["verdict"], "equal")
        self.assertGreaterEqual(report["sign_test_p"], learning_eval.SIGNIFICANCE)

    def test_baseline_accuracy_is_measured_against_outcomes(self) -> None:
        self.make(300, baseline_hits=240, model_hits=290)
        report = learning_eval.baseline_for("dialogue_intent", self.root)
        self.assertEqual(report["status"], "measured")
        self.assertAlmostEqual(report["accuracy"], 0.8, places=4)
        self.assertEqual(report["confusion"]["normal"]["normal"], 240)
        self.assertEqual(report["confusion"]["chill_formal"]["normal"], 60)

    def test_predictions_for_unlabeled_rows_are_ignored_not_credited(self) -> None:
        predictions = self.make(400, baseline_hits=200, model_hits=400)
        extra = ledger.record_judgment(self.root, task="dialogue_intent", label="defer")
        assert extra is not None
        predictions[extra] = "defer"
        report = learning_eval.evaluate("dialogue_intent", self.root, predictions)
        self.assertEqual(report["ignored_unlabeled_predictions"], 1)
        self.assertEqual(report["compared_samples"], 400)

    def test_prediction_shapes_are_validated(self) -> None:
        for bad in (
            "not a mapping",
            {"x": "normal"},
            {1: ""},
            [{"id": 1}],
            [{"id": "nope", "label": "x"}],
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                learning_eval.evaluate("dialogue_intent", self.root, bad)

    def test_list_prediction_shape_is_accepted(self) -> None:
        ids = self.seed([("normal", "normal", "dialogue_intent") for _ in range(3)])
        report = learning_eval.evaluate(
            "dialogue_intent", self.root, [{"id": i, "label": "normal"} for i in ids]
        )
        self.assertEqual(report["compared_samples"], 3)


class TrainerPlaceholderTests(EvalTestCase):
    def test_setfit_missing_dependency_is_reported_without_network(self) -> None:
        with (
            patch("learning_eval._dependency", return_value=False),
            patch("urllib.request.build_opener", side_effect=AssertionError("network")),
            patch("socket.socket", side_effect=AssertionError("network")),
        ):
            result = learning_eval.train_setfit("dialogue_intent", self.root)
        self.assertEqual(result["status"], "dependency_missing")
        self.assertEqual(result["dependency"], "setfit")
        self.assertIn("pip install", result["hint"]["install"])
        self.assertIn("license", result["hint"])
        self.assertIn("approval", result["note"])

    def test_chronos_missing_dependency_is_reported_without_network(self) -> None:
        with (
            patch("learning_eval._dependency", return_value=False),
            patch("urllib.request.build_opener", side_effect=AssertionError("network")),
            patch("socket.socket", side_effect=AssertionError("network")),
        ):
            result = learning_eval.train_chronos("tokens_spent", self.root)
        self.assertIn(result["status"], {"dependency_missing", "insufficient_data"})
        self.assertEqual(result["dependency"], "chronos")
        self.assertIn("pip install", result["hint"]["install"])

    def test_no_data_returns_insufficient_not_active(self) -> None:
        # With no ledger data at all, both trainers must return insufficient_data
        # without writing any DB row — not "not_implemented", not "active".
        with patch("learning_eval._dependency", return_value=True):
            setfit_result = learning_eval.train_setfit("dialogue_intent", self.root)
            chronos_result = learning_eval.train_chronos("errors", self.root)
        self.assertEqual(setfit_result["status"], "insufficient_data")
        self.assertEqual(chronos_result["status"], "insufficient_data")
        # No database file should have been created (nothing to write).
        self.assertFalse((self.root / ledger.DB_NAME).exists())

    def test_no_trainer_writes_an_active_model(self) -> None:
        with patch("learning_eval._dependency", return_value=True):
            learning_eval.train_setfit("dialogue_intent", self.root)
            learning_eval.train_chronos("errors", self.root)
        self.assertEqual(ledger.stats(self.root)["models"], {})


class ActivationTests(EvalTestCase):
    def test_candidate_activation_is_only_a_handoff(self) -> None:
        model_id = ledger.record_model(
            self.root, task="dialogue_intent", kind="setfit", metrics={}, baseline={}
        )
        assert model_id is not None
        result = learning_eval.request_activation(self.root, model_id)
        self.assertEqual(result["status"], "approval_required")
        self.assertEqual(result["approval_flow"], "self_evolution (Sir)")
        record = ledger.model_record(self.root, model_id)
        assert record is not None
        self.assertEqual(record["status"], "candidate")

    def test_unknown_model_id_is_reported_not_created(self) -> None:
        self.assertEqual(
            learning_eval.request_activation(self.root, 999)["status"], "no_model"
        )
        self.assertFalse((self.root / ledger.DB_NAME).exists())


class SelfEvaluationTests(EvalTestCase):
    def test_hook_is_read_only_and_reports_thresholds(self) -> None:
        with (
            patch("sqlite3.connect", side_effect=AssertionError("hook opened a database")),
            patch("urllib.request.build_opener", side_effect=AssertionError("hook used network")),
        ):
            report = learning_eval.self_evaluate()
        self.assertEqual(report["module"], "learning_eval")
        self.assertTrue(report["ok"])
        self.assertEqual(report["min_samples"], learning_eval.MIN_SAMPLES)


class CliTests(EvalTestCase):
    def run_cli(self, *args: str) -> tuple[int, str]:
        import contextlib
        import io

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = learning_eval.main(["--data-dir", str(self.root), *args])
        return code, buffer.getvalue()

    def test_baseline_and_compare_cli(self) -> None:
        ids = self.seed([("normal", "normal", "dialogue_intent") for _ in range(5)])
        code, output = self.run_cli("baseline", "--task", "dialogue_intent")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["samples"], 5)

        predictions = self.root / "preds.json"
        predictions.write_text(
            json.dumps({str(i): "normal" for i in ids}), encoding="utf-8"
        )
        code, output = self.run_cli(
            "compare", "--task", "dialogue_intent", "--file", str(predictions)
        )
        self.assertEqual(code, 2)  # insufficient_data is a distinct exit code
        self.assertEqual(json.loads(output)["verdict"], "insufficient_data")

    def test_compare_rejects_unreadable_prediction_file(self) -> None:
        code, _ = self.run_cli(
            "compare", "--task", "dialogue_intent", "--file", str(self.root / "absent.json")
        )
        self.assertEqual(code, 1)

    def test_train_cli_reports_placeholder(self) -> None:
        with patch("learning_eval._dependency", return_value=False):
            code, output = self.run_cli("train", "--task", "dialogue_intent")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["status"], "dependency_missing")


# ------------------------------------------------------------ fakes + helpers


def make_fake_setfit_loader(preds_for_holdout: list[str]):
    """Return a loader callable that yields a fake SetFitModel/Trainer/TrainingArguments.

    The fake Trainer records that ``.train()`` was called. The fake model's
    ``predict`` returns the caller-supplied labels in order. ``save_pretrained``
    writes a sentinel file so we can assert the artifact landed.
    """

    class FakeModel:
        def __init__(self) -> None:
            self.saved_to: Path | None = None

        def predict(self, texts):
            # Return a copy so the caller cannot mutate our state.
            return list(preds_for_holdout)[: len(texts)]

        def save_pretrained(self, target: str) -> None:
            self.saved_to = Path(target)
            Path(target).mkdir(parents=True, exist_ok=True)
            (Path(target) / "model.sentinel").write_text("fake", encoding="utf-8")

    class FakeTrainer:
        def __init__(self, model=None, train_dataset=None, eval_dataset=None, args=None):
            self.model = model
            self.train_dataset = train_dataset
            self.eval_dataset = eval_dataset
            self.args = args
            self.trained = False

        def train(self):
            self.trained = True

    class FakeArgs:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    fake_model = FakeModel()

    def loader(backbone, allow_download):
        return fake_model, FakeTrainer, FakeArgs

    return loader, fake_model


def make_fake_chronos_pipeline(preds_per_origin: list[float]):
    """Fake pipeline: ``predict(history, prediction_length=h)`` returns a
    list of length ``prediction_length`` drawn from ``preds_per_origin``."""

    class FakePipeline:
        def __init__(self):
            self.calls = 0

        def predict(self, history, prediction_length=1):
            self.calls += 1
            # Repeat the supplied predictions to fill the horizon.
            out: list[float] = []
            while len(out) < prediction_length:
                out.extend(preds_per_origin)
            return out[:prediction_length]

    return FakePipeline()


# ----------------------------------------------------- real-trainer tests


class SetFitTrainerTests(EvalTestCase):
    def _seed_labeled(self, n: int, baseline_hits: int, model_hits: int) -> list[int]:
        """Seed n labeled rows; baseline right for first baseline_hits, model
        right for first model_hits (so verdict is deterministic)."""
        rows = []
        for i in range(n):
            actual = "normal" if i % 2 == 0 else "defer"
            # Baseline is right for the first ``baseline_hits`` samples.
            label = actual if i < baseline_hits else "wrong"
            rows.append((label, actual, "dialogue_intent"))
        ids = self.seed(rows)
        # Model predictions: right for the first ``model_hits`` holdout ids.
        # We'll have the fake model emit predictions matching ``actual`` for
        # the first ``model_hits`` of the holdout, else "wrong".
        return ids

    def test_insufficient_data_returns_insufficient_not_trained(self) -> None:
        # Seed only 50 labeled rows (below MIN_SAMPLES=200).
        self.seed([("normal", "normal", "dialogue_intent") for _ in range(50)])
        loader, _ = make_fake_setfit_loader(["normal"])
        with patch("learning_eval._dependency", return_value=True):
            result = learning_eval.train_setfit(
                "dialogue_intent", self.root, loader=loader
            )
        self.assertEqual(result["status"], "insufficient_data")
        self.assertEqual(result["labeled_samples"], 50)
        # No learning artifact directory should be created (DB may exist from seeding).
        self.assertFalse((self.root / "learning").exists())

    def test_metrics_only_task_is_not_trainable(self) -> None:
        loader, _ = make_fake_setfit_loader(["x"])
        with patch("learning_eval._dependency", return_value=True):
            result = learning_eval.train_setfit(
                "entity_extraction", self.root, loader=loader
            )
        self.assertEqual(result["status"], "not_trainable")
        self.assertEqual(result["task"], "entity_extraction")

    def test_dependency_missing_path(self) -> None:
        self.seed([("normal", "normal", "dialogue_intent") for _ in range(250)])
        with (
            patch("learning_eval._dependency", return_value=False),
            patch("urllib.request.build_opener", side_effect=AssertionError("net")),
            patch("socket.socket", side_effect=AssertionError("net")),
        ):
            result = learning_eval.train_setfit("dialogue_intent", self.root)
        self.assertEqual(result["status"], "dependency_missing")
        self.assertEqual(result["dependency"], "setfit")

    def test_time_ordered_split_puts_newest_in_holdout(self) -> None:
        # 250 labeled rows: the newest 20% (50 rows) must be the holdout.
        rows = []
        for i in range(250):
            actual = "normal" if i < 200 else "defer"
            label = "normal" if i < 200 else "wrong"
            rows.append((label, actual, "dialogue_intent"))
        self.seed(rows)
        # Fake model predicts "normal" for everything; the holdout contains
        # ids 200..249 with outcome "defer", so model is wrong on all 50
        # holdout samples and baseline is also wrong on all 50 -> equal verdict
        # since both score 0.
        loader, fake_model = make_fake_setfit_loader(["normal"] * 50)
        with patch("learning_eval._dependency", return_value=True):
            result = learning_eval.train_setfit(
                "dialogue_intent", self.root, loader=loader
            )
        self.assertEqual(result["status"], "trained")
        self.assertEqual(result["train_samples"], 200)
        self.assertEqual(result["holdout_samples"], 50)
        # Artifact dir created and mode 0700.
        artifact = Path(result["artifact_dir"])
        self.assertTrue(artifact.exists())
        self.assertEqual(oct(artifact.stat().st_mode)[-3:], "700")
        self.assertTrue((artifact / "model.sentinel").exists())
        # Holdout ids are the newest 20% -- i.e. ids 201..250.
        # We can't read them back from the report directly, but we can assert
        # the model was called with 50 holdout texts by checking the saved
        # artifact's report.json.
        report_disk = json.loads((artifact / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(report_disk["compared_samples"], 50)

    def test_candidate_row_written_never_active(self) -> None:
        # 250 labeled rows: model wins decisively.
        rows = []
        for _ in range(250):
            actual = "normal"
            label = "wrong"  # baseline always wrong
            rows.append((label, actual, "dialogue_intent"))
        self.seed(rows)
        # Fake model predicts "normal" for all 50 holdout -> 100% model acc,
        # 0% baseline -> clear better verdict.
        loader, _ = make_fake_setfit_loader(["normal"] * 50)
        with patch("learning_eval._dependency", return_value=True):
            result = learning_eval.train_setfit(
                "dialogue_intent", self.root, loader=loader
            )
        self.assertIn(result["status"], {"trained"})
        # A model_id must be present and the row must be candidate.
        self.assertIn("model_id", result)
        record = ledger.model_record(self.root, result["model_id"])
        assert record is not None
        self.assertEqual(record["status"], "candidate")
        self.assertEqual(record["kind"], "setfit")

    def test_loss_still_records_candidate(self) -> None:
        # Model wrong on every holdout: verdict worse, but we still record a
        # candidate row so the registry tracks the attempt.
        rows = []
        for _ in range(250):
            actual = "normal"
            label = "normal"  # baseline always right
            rows.append((label, actual, "dialogue_intent"))
        self.seed(rows)
        loader, _ = make_fake_setfit_loader(["wrong"] * 50)
        with patch("learning_eval._dependency", return_value=True):
            result = learning_eval.train_setfit(
                "dialogue_intent", self.root, loader=loader
            )
        self.assertEqual(result["status"], "trained")
        self.assertIn("model_id", result)
        record = ledger.model_record(self.root, result["model_id"])
        assert record is not None
        self.assertEqual(record["status"], "candidate")

    def test_features_to_text_is_deterministic_and_bounded(self) -> None:
        a = learning_eval._features_to_text(
            {"intent": {"comply": True}, "style": {"formality": 0.7}, "scores": [0.1, 0.2]}
        )
        b = learning_eval._features_to_text(
            {"style": {"formality": 0.7}, "intent": {"comply": True}, "scores": [0.1, 0.2]}
        )
        self.assertEqual(a, b)
        self.assertIn("intent.comply=true", a)
        self.assertIn("style.formality=0.7", a)
        self.assertIn("scores[0]=0.1", a)
        # Long strings are truncated, not stored whole.
        long_val = "x" * 500
        text = learning_eval._features_to_text({"k": long_val})
        self.assertLessEqual(len(text.split("k=", 1)[1]), learning_eval._MAX_TEXT_FIELD_CHARS + 1)


class ChronosTrainerTests(EvalTestCase):
    def _seed_series(self, values: list[float], series: str = "tokens_spent") -> None:
        from datetime import datetime, timedelta

        base = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
        for i, v in enumerate(values):
            stamp = (base + timedelta(hours=i)).isoformat(timespec="seconds")
            self.assertTrue(
                ledger.record_observation(
                    self.root, series=series, value=v, unit="tokens", created_at=stamp
                )
            )

    def test_insufficient_series_returns_insufficient(self) -> None:
        # 100 points is below MIN_SERIES_POINTS (720).
        self._seed_series([float(i) for i in range(100)])
        def loader(name, dl):
            return make_fake_chronos_pipeline([1.0])
        with patch("learning_eval._dependency", return_value=True):
            result = learning_eval.train_chronos(
                "tokens_spent", self.root, loader=loader
            )
        self.assertEqual(result["status"], "insufficient_data")
        self.assertEqual(result["points"], 100)
        # No artifact directory should be created (DB exists from seeding, that's fine).
        self.assertFalse((self.root / "learning").exists())

    def test_dependency_missing_path(self) -> None:
        # Enough points but chronos not installed.
        self._seed_series([float(i) for i in range(800)])
        with (
            patch("learning_eval._dependency", return_value=False),
            patch("urllib.request.build_opener", side_effect=AssertionError("net")),
            patch("socket.socket", side_effect=AssertionError("net")),
        ):
            result = learning_eval.train_chronos("tokens_spent", self.root)
        self.assertEqual(result["status"], "dependency_missing")
        self.assertEqual(result["dependency"], "chronos")

    def test_backtest_known_answer_chronos_wins(self) -> None:
        # A step series where the jump happens near the end so the moving
        # average lags within the backtest window. Values are 1.0 for the
        # first 790 points, then 2.0 for the last 10. With horizon=1 and
        # origins=5 the cutoffs are 795..799; the last-value predictor (our
        # fake Chronos) is perfect (zero error), but the 24-point moving
        # average still includes pre-step 1.0 values, so it lags and has
        # positive MAE.
        values: list[float] = []
        for i in range(800):
            values.append(1.0 if i < 790 else 2.0)
        self._seed_series(values)
        class LastValuePipeline:
            def __init__(self):
                self.calls = 0
            def predict(self, history, prediction_length=1):
                self.calls += 1
                last = history[-1] if history else 0.0
                return [last] * prediction_length
        def loader(name, dl):
            return LastValuePipeline()
        with patch("learning_eval._dependency", return_value=True):
            result = learning_eval.train_chronos(
                "tokens_spent", self.root, horizon=1, origins=5, loader=loader
            )
        self.assertEqual(result["status"], "trained")
        # Last-value predictor has zero error; the moving-average baseline
        # lags the step so it has positive error.
        self.assertEqual(result["chronos_mae"], 0.0)
        self.assertGreater(result["baseline_mae"], 0.0)
        self.assertEqual(result["verdict"], "better")
        self.assertEqual(result["recommendation"], "propose_to_sir")
        # Candidate row written.
        self.assertIn("model_id", result)
        record = ledger.model_record(self.root, result["model_id"])
        assert record is not None
        self.assertEqual(record["status"], "candidate")
        self.assertEqual(record["kind"], "chronos")

    def test_backtest_known_answer_baseline_wins(self) -> None:
        # Flat series at 1.0: any predictor achieves zero MAE, so the verdict
        # is "equal" (Chronos MAE == baseline MAE == 0).
        values = [1.0] * 800
        self._seed_series(values)
        class ZeroPipeline:
            def predict(self, history, prediction_length=1):
                return [0.0] * prediction_length
        def loader(name, dl):
            return ZeroPipeline()
        with patch("learning_eval._dependency", return_value=True):
            result = learning_eval.train_chronos(
                "tokens_spent", self.root, horizon=10, origins=5, loader=loader
            )
        self.assertEqual(result["status"], "trained")
        # Chronos predicts 0 (wrong), baseline predicts 1.0 (right) -> Chronos
        # MAE = 1.0, baseline MAE = 0.0 -> verdict worse.
        self.assertEqual(result["chronos_mae"], 1.0)
        self.assertEqual(result["baseline_mae"], 0.0)
        self.assertEqual(result["verdict"], "worse")
        self.assertEqual(result["recommendation"], "keep_baseline")
        # Even a losing run records a candidate row.
        self.assertIn("model_id", result)
        record = ledger.model_record(self.root, result["model_id"])
        assert record is not None
        self.assertEqual(record["status"], "candidate")

    def test_moving_average_forecast_uses_numpy_and_window(self) -> None:
        # The baseline is the mean of the last ``window`` points (default 24).
        # Build history so the trailing 24 are all 3.0 -> forecast is 3.0.
        history = [1.0] + [3.0] * 24
        out = learning_eval._moving_average_forecast(history, horizon=3, window=24)
        self.assertEqual(out, [3.0, 3.0, 3.0])
        # Empty history -> zeros.
        self.assertEqual(learning_eval._moving_average_forecast([], 2), [0.0, 0.0])


class ExternalPredictionsTests(EvalTestCase):
    def test_evaluate_external_scores_file_against_baseline(self) -> None:
        # Seed 250 labeled rows: baseline always wrong, external always right.
        rows = []
        for _ in range(250):
            rows.append(("wrong", "normal", "dialogue_intent"))
        ids = self.seed(rows)
        # Write predictions file: every id -> "normal".
        preds_file = self.root / "preds.json"
        preds_file.write_text(
            json.dumps({str(i): "normal" for i in ids}), encoding="utf-8"
        )
        report = learning_eval.evaluate_external(
            "dialogue_intent", self.root, preds_file
        )
        self.assertEqual(report["verdict"], "better")
        self.assertEqual(report["recommendation"], "propose_to_sir")
        # A candidate row is recorded by evaluate() since verdict is better.
        self.assertIn("model_id", report)

    def test_evaluate_external_rejects_bad_file(self) -> None:
        bad = self.root / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        with self.assertRaises((OSError, ValueError)):
            learning_eval.evaluate_external("dialogue_intent", self.root, bad)

    def test_cli_evaluate_external_path(self) -> None:
        # Same scenario via the CLI.
        rows = [("wrong", "normal", "dialogue_intent") for _ in range(250)]
        ids = self.seed(rows)
        preds_file = self.root / "preds.json"
        preds_file.write_text(
            json.dumps({str(i): "normal" for i in ids}), encoding="utf-8"
        )
        import contextlib
        import io
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = learning_eval.main(
                ["--data-dir", str(self.root), "evaluate-external",
                 "--task", "dialogue_intent", "--file", str(preds_file)]
            )
        self.assertEqual(code, 0)
        out = json.loads(buffer.getvalue())
        self.assertEqual(out["verdict"], "better")


class TaskKindsTests(EvalTestCase):
    def test_language_id_and_entity_extraction_are_known(self) -> None:
        self.assertIn("language_id", learning_eval.TASK_KINDS)
        self.assertEqual(learning_eval.TASK_KINDS["language_id"], "setfit")
        self.assertIn("entity_extraction", learning_eval.TASK_KINDS)
        self.assertEqual(learning_eval.TASK_KINDS["entity_extraction"], "metrics_only")

    def test_metrics_only_task_cannot_train(self) -> None:
        # entity_extraction is metrics-only: train_setfit refuses.
        with patch("learning_eval._dependency", return_value=True):
            result = learning_eval.train_setfit("entity_extraction", self.root)
        self.assertEqual(result["status"], "not_trainable")

    def test_self_evaluate_includes_new_checks(self) -> None:
        report = learning_eval.self_evaluate()
        self.assertTrue(report["ok"])
        self.assertIn("min_series_points", report)
        self.assertIn("metrics_only_tasks_subset", report["checks"])


if __name__ == "__main__":
    unittest.main()
