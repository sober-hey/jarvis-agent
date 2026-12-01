"""Build the fixed 100-utterance P0 corpus with macOS `say` (16 kHz mono WAV).

    python3 code/scripts/duplex_make_corpus.py --out run/acceptance/duplex-p0-corpus

Writes manifest.jsonl (id/lang/text/wav/duration_s) next to the WAVs. No network,
no model: only local text-to-speech so the same corpus can be replayed to any
provider and compared year to year.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

DEFAULT_TEXT = (
    Path(__file__).resolve().parents[1] / "voice" / "tests" / "data" / "duplex_corpus.txt"
)
VOICE_PREFERENCE = {
    "zh": ("Tingting", "Meijia", "Sinji", "Li-mu", "Yu-shu"),
    "en": ("Samantha", "Alex", "Daniel", "Karen", "Moira"),
}
MIN_DURATION_S = 0.3


def available_voices() -> dict[str, set[str]]:
    result = subprocess.run(["say", "-v", "?"], capture_output=True, text=True, check=True)
    found: dict[str, set[str]] = {"zh": set(), "en": set()}
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        name = parts[0]
        if "zh_CN" in line:
            found["zh"].add(name)
        if "en_US" in line or "en_GB" in line:
            found["en"].add(name)
    return found


def pick_voice(lang: str, voices: dict[str, set[str]]) -> str:
    for candidate in VOICE_PREFERENCE.get(lang, ()):
        if candidate in voices.get(lang, set()):
            return candidate
    pool = sorted(voices.get(lang, set()))
    if not pool:
        raise SystemExit(f"no macOS voice available for language: {lang}")
    return pool[0]


def synth(text: str, voice: str, out_wav: Path, ffmpeg: str) -> float:
    with tempfile.TemporaryDirectory() as tmp:
        aiff = Path(tmp) / "line.aiff"
        subprocess.run(["say", "-v", voice, "-r", "180", "-o", str(aiff), text], check=True)
        subprocess.run(
            [
                ffmpeg,
                "-nostdin",
                "-y",
                "-loglevel",
                "error",
                "-i",
                str(aiff),
                "-ar",
                "16000",
                "-ac",
                "1",
                "-c:a",
                "pcm_s16le",
                str(out_wav),
            ],
            check=True,
        )
    with wave.open(str(out_wav), "rb") as handle:
        duration = handle.getnframes() / handle.getframerate()
    if duration < MIN_DURATION_S:
        raise SystemExit(
            f"say produced {duration:.2f}s for {text!r} (voice {voice}); pick another voice"
        )
    return duration


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the P0 duplex corpus")
    parser.add_argument(
        "--text", default=str(DEFAULT_TEXT), help="corpus text file (lang|text per line)"
    )
    parser.add_argument("--out", required=True, help="output directory")
    parser.add_argument("--limit", type=int, default=0, help="only first N lines (0 = all)")
    args = parser.parse_args(argv)

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise SystemExit("ffmpeg not found on PATH")
    out = Path(args.out).expanduser().resolve()
    wav_dir = out / "wav"
    wav_dir.mkdir(parents=True, exist_ok=True)

    lines: list[tuple[str, str]] = []
    for raw in Path(args.text).read_text(encoding="utf-8").splitlines():
        raw = raw.strip()
        if not raw or raw.startswith("#"):
            continue
        lang, _, text = raw.partition("|")
        if lang not in {"zh", "en"} or not text.strip():
            raise SystemExit(f"bad corpus line: {raw!r}")
        lines.append((lang, text.strip()))
    if args.limit:
        lines = lines[: args.limit]

    voices = available_voices()
    picked = {lang: pick_voice(lang, voices) for lang in {lang for lang, _ in lines}}
    manifest = out / "manifest.jsonl"
    with manifest.open("w", encoding="utf-8") as handle:
        for index, (lang, text) in enumerate(lines, start=1):
            wav = wav_dir / f"{index:03d}-{lang}.wav"
            duration = synth(text, picked[lang], wav, ffmpeg)
            handle.write(
                json.dumps(
                    {
                        "id": f"{index:03d}",
                        "lang": lang,
                        "text": text,
                        "wav": str(wav),
                        "duration_s": round(duration, 3),
                        "voice": picked[lang],
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
            print(f"{index:03d} {lang} {duration:5.2f}s {text}")
    print(f"\n{len(lines)} lines -> {out} (voices: {picked})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
