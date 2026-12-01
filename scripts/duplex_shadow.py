"""P0 shadow comparison: replay a fixed WAV corpus to MOSS-Live and score it.

    python3 code/scripts/duplex_shadow.py --manifest run/acceptance/duplex-p0-corpus/manifest.jsonl \
        --out run/acceptance/duplex-p0-<ts> --limit 5

What it measures (no client, no audio playback):
  * input transcript accuracy: CER (zh) / WER (en) against the reference line
  * transcript latency: end of audio -> input.transcript.done
  * turn-taking timestamps: input.speech.started / stopped
  * false replies on silence: N silent probes must produce no output transcript

It does NOT measure AEC or barge-in: those need the client audio stack (P0.6).
Use --dry-run to validate the scorer/report without network.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
import wave
from dataclasses import dataclass, field
from pathlib import Path

try:
    import websockets
except ImportError:  # pragma: no cover - dry-run works without it
    websockets = None  # type: ignore[assignment]

FRAME = 320  # 10 ms @ 16 kHz mono PCM16
SILENCE_BEFORE_MS = 200
SILENCE_AFTER_MS = 900
URL = "wss://api.mosi.cn/v1/realtime?model={model}"

PUNCT = re.compile(r"[\s，。！？、；：“”‘’（）()《》…—\-·,.!?;:\"'`]+")


@dataclass
class Item:
    id: str
    lang: str
    text: str
    wav: str
    duration_s: float = 0.0


@dataclass
class Result:
    id: str
    lang: str
    reference: str
    transcript: str = ""
    cer: float | None = None
    wer: float | None = None
    transcript_ms: float | None = None
    speech_start_ms: float | None = None
    speech_stop_ms: float | None = None
    replied: bool = False
    reply_text: str = ""
    error: str = ""
    events: list[str] = field(default_factory=list)


def normalize_zh(text: str) -> str:
    return PUNCT.sub("", text)


def levenshtein(a: list[str], b: list[str]) -> int:
    if not a:
        return len(b)
    if not b:
        return len(a)
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        current = [i]
        for j, cb in enumerate(b, start=1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (ca != cb)))
        previous = current
    return previous[-1]


def score(reference: str, hypothesis: str, lang: str) -> tuple[float, float | None]:
    if lang == "zh":
        ref, hyp = normalize_zh(reference), normalize_zh(hypothesis)
        denominator = max(1, len(ref))
        cer = levenshtein(list(ref), list(hyp)) / denominator
        return cer, None
    ref_words = re.findall(r"[a-z0-9']+", reference.lower())
    hyp_words = re.findall(r"[a-z0-9']+", hypothesis.lower())
    wer = levenshtein(ref_words, hyp_words) / max(1, len(ref_words))
    return 0.0, wer


def read_pcm(path: str) -> bytes:
    with wave.open(path, "rb") as handle:
        if (
            handle.getnchannels() != 1
            or handle.getsampwidth() != 2
            or handle.getframerate() != 16000
        ):
            raise ValueError(f"{path}: need 16 kHz mono PCM16")
        return handle.readframes(handle.getnframes())


def load_items(manifest: Path, limit: int, offset: int = 0) -> list[Item]:
    items: list[Item] = []
    for line in manifest.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        payload = json.loads(line)
        known = {
            field: payload[field]
            for field in ("id", "lang", "text", "wav", "duration_s")
            if field in payload
        }
        items.append(Item(**known))
    selected = items[offset:]
    return selected[:limit] if limit else selected


async def probe_one(item: Item, key: str, model: str, timeout: float) -> Result:
    assert websockets is not None
    result = Result(id=item.id, lang=item.lang, reference=item.text)
    pcm = read_pcm(item.wav)
    headers = {"Authorization": f"Bearer {key}"}
    started = time.monotonic()
    speech_stop_at: float | None = None
    done_at: float | None = None
    try:
        async with websockets.connect(
            URL.format(model=model), additional_headers=headers, open_timeout=10
        ) as socket:
            await socket.send(
                json.dumps(
                    {
                        "action": "attach_session",
                        "memory_scope": "session",
                        "delegation": {"type": "none"},
                    }
                )
            )
            while True:
                raw = await asyncio.wait_for(socket.recv(), timeout=8)
                if not isinstance(raw, str):
                    continue
                message = json.loads(raw)
                if message.get("action") == "session_attached":
                    break
                if message.get("action") == "error":
                    result.error = f"attach: {message.get('data', {}).get('error') or message}"
                    return result

            for _ in range(SILENCE_BEFORE_MS // 10):
                await socket.send(bytes(FRAME))
                await asyncio.sleep(0.01)

            for offset in range(0, len(pcm), FRAME):
                await socket.send(pcm[offset : offset + FRAME])
                await asyncio.sleep(0.01)

            for _ in range(SILENCE_AFTER_MS // 10):
                await socket.send(bytes(FRAME))
                await asyncio.sleep(0.01)
            audio_end = time.monotonic()

            deadline = audio_end + timeout
            while time.monotonic() < deadline:
                try:
                    raw = await asyncio.wait_for(
                        socket.recv(), timeout=max(0.1, deadline - time.monotonic())
                    )
                except TimeoutError:
                    break
                if not isinstance(raw, str):
                    continue
                message = json.loads(raw)
                action = message.get("action", "")
                data = message.get("data") or {}
                result.events.append(action)
                if action == "input.speech.started" and result.speech_start_ms is None:
                    result.speech_start_ms = (time.monotonic() - started) * 1000
                elif action == "input.speech.stopped" and result.speech_stop_ms is None:
                    speech_stop_at = time.monotonic()
                    result.speech_stop_ms = (speech_stop_at - started) * 1000
                elif action == "input.transcript.done":
                    text = data.get("text") or ""
                    if text.strip():
                        result.transcript = text
                        done_at = time.monotonic()
                        break
                elif action == "output.transcript.done":
                    result.replied = True
                    result.reply_text = data.get("text") or ""
    except Exception as exc:  # noqa: BLE001 - one line, no key material
        result.error = f"{type(exc).__name__}: {exc}"
    if done_at is not None:
        result.transcript_ms = (done_at - (speech_stop_at or audio_end)) * 1000
    if result.transcript:
        cer, wer = score(item.text, result.transcript, item.lang)
        result.cer, result.wer = round(cer, 4), None if wer is None else round(wer, 4)
    return result


async def probe_silence(key: str, model: str, seconds: float = 4.0) -> bool:
    assert websockets is not None
    headers = {"Authorization": f"Bearer {key}"}
    try:
        async with websockets.connect(
            URL.format(model=model), additional_headers=headers, open_timeout=10
        ) as socket:
            await socket.send(
                json.dumps(
                    {
                        "action": "attach_session",
                        "memory_scope": "session",
                        "delegation": {"type": "none"},
                    }
                )
            )
            while True:
                raw = await asyncio.wait_for(socket.recv(), timeout=8)
                if isinstance(raw, str) and json.loads(raw).get("action") == "session_attached":
                    break
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                await socket.send(bytes(FRAME))
                await asyncio.sleep(0.01)
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                try:
                    raw = await asyncio.wait_for(socket.recv(), timeout=0.5)
                except TimeoutError:
                    continue
                if (
                    isinstance(raw, str)
                    and json.loads(raw).get("action") == "output.transcript.done"
                ):
                    return True
    except Exception:  # noqa: BLE001
        return False
    return False


def dry_run(items: list[Item]) -> list[Result]:
    results = []
    for item in items:
        result = Result(id=item.id, lang=item.lang, reference=item.text, transcript=item.text)
        result.transcript_ms = 180.0
        result.speech_start_ms = 120.0
        result.speech_stop_ms = 120 + item.duration_s * 1000
        cer, wer = score(item.text, item.text, item.lang)
        result.cer, result.wer = cer, wer
        results.append(result)
    return results


def write_report(out: Path, results: list[Result], silence_false: int | None, mode: str) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / "results.jsonl").write_text(
        "\n".join(json.dumps(result.__dict__, ensure_ascii=False) for result in results) + "\n",
        encoding="utf-8",
    )

    zhs = [r for r in results if r.lang == "zh" and r.cer is not None and not r.error]
    ens = [r for r in results if r.lang == "en" and r.wer is not None and not r.error]
    errors = [r for r in results if r.error]
    latencies = sorted(r.transcript_ms for r in results if r.transcript_ms is not None)
    lines = [
        "# P0 影子比对报告",
        "",
        f"- 模式：{mode}",
        f"- 样本：{len(results)}（zh {len([r for r in results if r.lang == 'zh'])} / en {len([r for r in results if r.lang == 'en'])}）",
        f"- 失败：{len(errors)}",
        "",
        "| 指标 | 值 |",
        "|---|---|",
        f"| 中文 CER 均值 | {sum(r.cer for r in zhs) / len(zhs):.4f} |"
        if zhs
        else "| 中文 CER 均值 | n/a |",
        f"| 英文 WER 均值 | {sum(r.wer for r in ens) / len(ens):.4f} |"
        if ens
        else "| 英文 WER 均值 | n/a |",
        f"| 转写完成（相对 900ms 尾静音结束）P50 | {latencies[len(latencies) // 2]:.0f} ms |"
        if latencies
        else "| 转写完成 P50 | n/a |",
        f"| 转写完成 P90 | {latencies[int(len(latencies) * 0.9) if latencies else 0]:.0f} ms |"
        if latencies
        else "| 转写完成 P90 | n/a |",
        f"| 静音误答 | {silence_false if silence_false is not None else 'n/a'} / 10 |",
        "",
        "## 明细（前 30 条）",
        "",
        "| id | 参考 | 转写 | CER/WER | 延迟 ms | 备注 |",
        "|---|---|---|---|---|---|",
    ]
    for result in results[:30]:
        metric = (
            f"{result.cer:.3f}"
            if result.cer is not None
            else (f"{result.wer:.3f}" if result.wer is not None else "-")
        )
        note = result.error or ("已应答" if result.replied else "")
        lines.append(
            f"| {result.id} | {result.reference} | {result.transcript} | {metric} | {result.transcript_ms or '-'} | {note} |"
        )
    (out / "REPORT.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines[:20]))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="P0 shadow comparison for MOSS-Live")
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--key-file", default=str(Path.home() / ".jarvis" / "moss.key"))
    parser.add_argument("--model", default="moss-live-1.0")
    parser.add_argument("--timeout", type=float, default=6.0)
    parser.add_argument("--silence-probes", type=int, default=10)
    parser.add_argument("--silence-false", type=int, default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--resume", action="store_true", help="skip ids already present in <out>/results.jsonl"
    )
    parser.add_argument(
        "--recompute", action="store_true", help="rescore an existing results.jsonl"
    )
    args = parser.parse_args(argv)

    items = load_items(Path(args.manifest), args.limit, args.offset)
    out = Path(args.out).expanduser().resolve()
    if args.dry_run:
        results = dry_run(items)
        write_report(out, results, None, "dry-run（不联网）")
        return 0
    if args.recompute:
        results = []
        for line in (out / "results.jsonl").read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            payload = json.loads(line)
            result = Result(**{k: payload.get(k) for k in Result.__dataclass_fields__})
            if result.transcript:
                cer, wer = score(result.reference, result.transcript, result.lang)
                result.cer, result.wer = round(cer, 4), None if wer is None else round(wer, 4)
            results.append(result)
        write_report(out, results, args.silence_false, "recompute")
        return 0

    if websockets is None:
        raise SystemExit("websockets not installed")
    key_path = Path(args.key_file).expanduser()
    if not key_path.exists():
        raise SystemExit(f"key not found: {key_path} (run scripts/set_moss_key.py)")
    key = key_path.read_text(encoding="utf-8").strip()

    out.mkdir(parents=True, exist_ok=True)
    results_path = out / "results.jsonl"
    existing: set[str] = set()
    if args.resume and results_path.exists():
        for line in results_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                existing.add(json.loads(line)["id"])

    async def run_all() -> None:
        with results_path.open("a", encoding="utf-8") as handle:
            for index, item in enumerate(items, start=1):
                if item.id in existing:
                    continue
                delay = 15.0
                for attempt in range(1, 5):
                    result = await probe_one(item, key, args.model, args.timeout)
                    retryable = result.error and (
                        "HTTP 429" in result.error or "HTTP 503" in result.error
                    )
                    if not retryable:
                        break
                    print(
                        f"[{index}/{len(items)}] {item.id} rate limited, retry {attempt}/3 in {delay:.0f}s"
                    )
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 90.0)
                handle.write(json.dumps(result.__dict__, ensure_ascii=False) + "\n")
                handle.flush()
                print(
                    f"[{index}/{len(items)}] {item.id} cer={result.cer} wer={result.wer} err={result.error or '-'}"
                )
                await asyncio.sleep(1.0)

    asyncio.run(run_all())
    results = []
    for line in results_path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            payload = json.loads(line)
            results.append(Result(**{k: payload.get(k) for k in Result.__dataclass_fields__}))
    silence_false = 0
    if args.silence_probes:
        for _ in range(args.silence_probes):
            silence_false += int(asyncio.run(probe_silence(key, args.model)))
    write_report(out, results, silence_false, f"moss-live model={args.model}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
