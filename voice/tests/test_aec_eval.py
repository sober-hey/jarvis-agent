"""Offline checks for the AEC acceptance tool (synthetic, no hardware)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import aec_eval


class AecEvalTest(unittest.TestCase):
    def test_simulated_erle_and_delay(self) -> None:
        far, mic, processed = aec_eval.simulate(erle_target_db=20.0)
        report = aec_eval.analyse(mic, far, processed, echo_only=True)
        self.assertAlmostEqual(report["delay_ms"], 40.0, delta=2.0)
        self.assertAlmostEqual(report["erle_db"], 20.0, delta=2.0)
        self.assertLess(abs(report["residual_correlation"]), 0.05)

    def test_erle_scales_with_residual(self) -> None:
        for target in (10.0, 20.0, 30.0):
            far, mic, processed = aec_eval.simulate(erle_target_db=target, seed=int(target))
            report = aec_eval.analyse(mic, far, processed, echo_only=True)
            self.assertAlmostEqual(report["erle_db"], target, delta=2.5)

    def test_missing_processed_reports_none(self) -> None:
        far, mic, _ = aec_eval.simulate()
        report = aec_eval.analyse(mic, far, None)
        self.assertIsNone(report["erle_db"])
        self.assertIn("warning", report)

    def test_window_without_echo_only_marks_warning(self) -> None:
        far, mic, processed = aec_eval.simulate()
        report = aec_eval.analyse(mic, far, processed)
        self.assertIn("warning", report)
        self.assertFalse(report["echo_only_window"])

    def test_wav_round_trip(self) -> None:
        far, mic, _ = aec_eval.simulate(seconds=0.5)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mic.wav"
            aec_eval.write_wav(path, mic)
            loaded = aec_eval.read_wav(path)
        self.assertEqual(loaded.rate, mic.rate)
        self.assertEqual(len(loaded.samples), len(mic.samples))
        self.assertLess(abs(float(loaded.samples.max() - mic.samples.max())), 1e-3)

    def test_resample_keeps_duration(self) -> None:
        far, _, _ = aec_eval.simulate(seconds=1.0, rate=16000)
        out = aec_eval.resample(far, 48000)
        self.assertEqual(out.rate, 48000)
        self.assertAlmostEqual(out.seconds, far.seconds, delta=0.01)


if __name__ == "__main__":
    unittest.main()
