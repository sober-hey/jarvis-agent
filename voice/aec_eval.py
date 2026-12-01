"""Offline AEC acceptance math: ERLE, echo-path delay, residual leak.

No audio hardware, no network, no model: reads WAV files and reports numbers.
Used by P0.6 to compare "AEC off / Apple VPIO / WebRTC AEC3 / DTLN" on the same
recording. Standard ERLE needs an echo-only window (far-end active, near-end
silent); pass --from/--to seconds for that window, otherwise the tool reports
the whole-file figure and marks it as *not* ERLE-grade.
"""

from __future__ import annotations

import argparse
import json
import sys
import wave
from dataclasses import dataclass
from pathlib import Path

import numpy as np

FRAME_MS = 10.0


@dataclass(frozen=True)
class Wav:
    samples: np.ndarray  # float32 mono in [-1, 1]
    rate: int

    @property
    def seconds(self) -> float:
        return len(self.samples) / self.rate


def read_wav(path: str | Path) -> Wav:
    with wave.open(str(path), "rb") as handle:
        if handle.getnchannels() != 1 or handle.getsampwidth() != 2:
            raise ValueError(
                f"{path}: need mono PCM16, got {handle.getnchannels()}ch/{handle.getsampwidth() * 8}bit"
            )
        rate = handle.getframerate()
        raw = handle.readframes(handle.getnframes())
    samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    return Wav(samples=samples, rate=rate)


def write_wav(path: str | Path, wav: Wav) -> None:
    pcm = np.clip(wav.samples, -1.0, 1.0)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(wav.rate)
        handle.writeframes((pcm * 32767.0).astype("<i2").tobytes())


def resample(wav: Wav, rate: int) -> Wav:
    if wav.rate == rate:
        return wav
    duration = wav.seconds
    count = max(1, int(round(duration * rate)))
    src = np.arange(len(wav.samples), dtype=np.float64)
    dst = np.linspace(0.0, len(wav.samples) - 1.0, count)
    return Wav(samples=np.interp(dst, src, wav.samples).astype(np.float32), rate=rate)


def frame_rms(samples: np.ndarray, rate: int, frame_ms: float = FRAME_MS) -> np.ndarray:
    size = max(1, int(round(rate * frame_ms / 1000.0)))
    usable = len(samples) // size
    if usable == 0:
        return np.zeros(1, dtype=np.float64)
    blocks = samples[: usable * size].reshape(usable, size).astype(np.float64)
    return np.sqrt(np.mean(blocks * blocks, axis=1) + 1e-12)


def estimate_delay_ms(mic: np.ndarray, far: np.ndarray, rate: int, max_ms: float = 400.0) -> float:
    """Envelope cross-correlation: robust enough for a delay sanity check."""
    mic_env = frame_rms(mic, rate)
    far_env = frame_rms(far, rate)
    hop = FRAME_MS / 1000.0
    max_lag = int(max_ms / (hop * 1000.0))
    if max_lag < 1 or len(mic_env) < 4 or len(far_env) < 4:
        return 0.0
    mic_env = mic_env - mic_env.mean()
    far_env = far_env - far_env.mean()
    best_lag, best = 0, -np.inf
    for lag in range(0, min(max_lag, len(far_env) - 1) + 1):
        a = mic_env[lag:]
        b = far_env[: len(far_env) - lag]
        n = min(len(a), len(b))
        if n < 4:
            break
        denom = np.linalg.norm(a[:n]) * np.linalg.norm(b[:n]) + 1e-12
        score = float(np.dot(a[:n], b[:n]) / denom)
        if score > best:
            best, best_lag = score, lag
    return best_lag * hop * 1000.0


def _window(samples: np.ndarray, rate: int, start: float | None, end: float | None) -> np.ndarray:
    if start is None and end is None:
        return samples
    lo = 0 if start is None else max(0, int(start * rate))
    hi = len(samples) if end is None else min(len(samples), int(end * rate))
    if hi <= lo:
        raise ValueError("empty analysis window")
    return samples[lo:hi]


def analyse(
    mic: Wav,
    far: Wav,
    processed: Wav | None = None,
    *,
    start: float | None = None,
    end: float | None = None,
    echo_only: bool = False,
) -> dict[str, object]:
    rate = mic.rate
    far = resample(far, rate)
    if processed is not None:
        processed = resample(processed, rate)
    mic_seg = _window(mic.samples, rate, start, end)
    far_seg = _window(far.samples, rate, start, end)
    proc_seg = _window(processed.samples, rate, start, end) if processed is not None else None

    delay_ms = estimate_delay_ms(mic_seg, far_seg, rate)
    far_active = frame_rms(far_seg, rate) > max(1e-4, float(frame_rms(far_seg, rate).max()) * 0.10)
    active_ratio = float(np.mean(far_active)) if len(far_active) else 0.0

    def _erle(reference: np.ndarray, candidate: np.ndarray) -> float:
        size = max(1, int(round(rate * FRAME_MS / 1000.0)))
        usable = min(len(reference), len(candidate)) // size
        if usable == 0:
            return 0.0
        ref = reference[: usable * size].reshape(usable, size).astype(np.float64)
        cand = candidate[: usable * size].reshape(usable, size).astype(np.float64)
        mask = far_active[:usable] if len(far_active) >= usable else np.ones(usable, dtype=bool)
        if not mask.any():
            mask = np.ones(usable, dtype=bool)
        ref_energy = float(np.sum(ref[mask] ** 2))
        cand_energy = float(np.sum(cand[mask] ** 2))
        if cand_energy <= 0.0:
            return 99.0
        return float(10.0 * np.log10(max(ref_energy, 1e-12) / cand_energy))

    result: dict[str, object] = {
        "sample_rate": rate,
        "seconds": round(mic_seg.size / rate, 3),
        "delay_ms": round(delay_ms, 1),
        "far_active_ratio": round(active_ratio, 3),
        "echo_only_window": echo_only,
        "erle_db": None,
        "erl_db": None,
        "residual_correlation": None,
    }

    # ERL: how loud the echo is relative to the far-end reference.
    if len(far_seg) == len(mic_seg) and far_seg.size:
        result["erl_db"] = round(
            float(
                10.0
                * np.log10(
                    max(np.sum(far_seg.astype(np.float64) ** 2), 1e-12)
                    / max(np.sum(mic_seg.astype(np.float64) ** 2), 1e-12)
                )
            ),
            1,
        )

    if proc_seg is not None:
        result["erle_db"] = round(_erle(mic_seg, proc_seg), 1)
        lag = int(round(delay_ms * rate / 1000.0))
        aligned = far_seg[max(0, lag) :]
        residual = proc_seg[: len(aligned)]
        n = min(len(aligned), len(residual))
        if n > rate // 10:
            a = aligned[:n] - aligned[:n].mean()
            b = residual[:n] - residual[:n].mean()
            denom = float(np.linalg.norm(a) * np.linalg.norm(b)) + 1e-12
            result["residual_correlation"] = round(float(np.dot(a, b) / denom), 3)

    if not echo_only and proc_seg is not None:
        result["warning"] = (
            "no echo-only window: ERLE is inflated by near-end speech; pass --from/--to"
        )
    if proc_seg is None:
        result["warning"] = "no --processed audio: only delay and ERL were computed"
    return result


def simulate(
    rate: int = 16000, seconds: float = 3.0, erle_target_db: float = 20.0, seed: int = 7
) -> tuple[Wav, Wav, Wav]:
    """Synthetic sanity check: far-end speech-like noise, delayed attenuated echo."""
    rng = np.random.default_rng(seed)
    t = np.arange(int(rate * seconds)) / rate
    envelope = 0.5 + 0.5 * np.sin(2 * np.pi * 3.0 * t) ** 2
    far = (rng.standard_normal(len(t)) * envelope * 0.15).astype(np.float32)
    delay = int(0.04 * rate)
    echo = np.zeros_like(far)
    echo[delay:] = far[:-delay] * 0.4
    mic = (echo + rng.standard_normal(len(t)).astype(np.float32) * 1e-4).astype(np.float32)
    gain = 10.0 ** (-erle_target_db / 20.0)
    processed = (echo * gain + rng.standard_normal(len(t)).astype(np.float32) * 1e-5).astype(
        np.float32
    )
    return Wav(far, rate), Wav(mic, rate), Wav(processed, rate)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Offline AEC acceptance: ERLE / delay / residual leak"
    )
    parser.add_argument("--far", help="far-end reference WAV (what the speaker played)")
    parser.add_argument("--mic", help="microphone recording WAV (AEC off or after AEC)")
    parser.add_argument("--processed", help="optional: same mic recording after AEC")
    parser.add_argument("--from", dest="start", type=float, help="echo-only window start (s)")
    parser.add_argument("--to", dest="end", type=float, help="echo-only window end (s)")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument(
        "--simulate", action="store_true", help="run the synthetic self-check (no files needed)"
    )
    parser.add_argument("--save-sim", help="directory to write simulated far/mic/processed WAVs")
    args = parser.parse_args(argv)

    if args.simulate:
        far, mic, processed = simulate()
        if args.save_sim:
            out = Path(args.save_sim)
            out.mkdir(parents=True, exist_ok=True)
            write_wav(out / "far.wav", far)
            write_wav(out / "mic.wav", mic)
            write_wav(out / "processed.wav", processed)
        report = analyse(mic, far, processed, echo_only=True)
        report["simulated_erle_target_db"] = 20.0
        print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else report)
        return 0

    if not args.far or not args.mic:
        parser.error("--far and --mic are required unless --simulate")

    mic = read_wav(args.mic)
    far = read_wav(args.far)
    processed = read_wav(args.processed) if args.processed else None
    report = analyse(
        mic,
        far,
        processed,
        start=args.start,
        end=args.end,
        echo_only=args.start is not None or args.end is not None,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
