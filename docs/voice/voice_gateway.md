# JARVIS voice gateway

## Start and ports

Install dependencies once, then run under launchd:

```sh
uv pip install --python .venv/bin/python3 -r packaging/requirements-voice-gateway.txt
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.jarvis.voice-gateway.plist
launchctl kickstart -k gui/$(id -u)/com.jarvis.voice-gateway
launchctl bootout gui/$(id -u)/com.jarvis.voice-gateway
```

The launchd job runs `/Users/sober/.jarvis/run_voice_gateway.sh` from the project root,
with KeepAlive and RunAtLoad. Its output and errors go to `~/.jarvis/voice-gateway.log`.
The script passes `--token-file ~/.jarvis/voice-gateway.token`; the token must be an
owner-owned regular file with mode 0600 and one non-whitespace ASCII line. It is never
printed or logged. `--config` remains the existing `~/.jarvis/config.json`.

At startup the gateway binds exactly `127.0.0.1:8765`, `100.64.0.1:8765`, and the
current private IPv4 address read from `en0` (currently `192.168.1.5`). A missing
Tailscale or en0 address is skipped; loopback remains required. No wildcard bind is
allowed. Every non-loopback listener requires the Bearer token; wrong/missing/duplicate
headers receive HTTP 401 before microphone admission. This exposes the LAN and tailnet
interfaces, so the token is the access boundary; use the same token in native clients
and do not use a cloud/model key.

`--lan` (default on) also re-probes `en0` while running: every 10 s rebind pass picks
up a LAN address that appeared after launchd started the gateway, and a changed DHCP
lease *replaces* the old LAN listener instead of accumulating dead addresses. Re-probing
only happens on macOS with a token configured. Hosts that fail to bind are retried with
backoff (10 s doubling to 5 min). `--no-lan` binds loopback + Tailscale only and never
looks at `en0`.

8765 is now reserved for iPhone/Mac/Watch voice. `web_server.py` defaults to
**8767** (8766 already belongs to `outreach_server.py`). All explicitly supplied
Web ports, including `--port 0`, retain their meaning; no live process is stopped
or migrated. Existing wrappers that pass `--port 8765` must be changed explicitly
to `--port 8767` before concurrently starting voice. Web uses relative browser
API/SSE URLs; actual-port Origin/authentication/CSRF behavior remains unchanged.
`voice_live.TimelineClient` is always passed an explicit base URL; for a running
Web use `--timeline-url http://127.0.0.1:8767`. This POST is never retried.
Existing acceptance/soak tools already use explicit or ephemeral ports.

Defaults: speech reads owner-only `~/.jarvis/dashscope.key` through
`voice_dashscope`; brain reads existing `~/.jarvis/config.json` and `api.key`.
Speech uses emotion-aware REST ASR and custom-voice MP3 TTS, off the event loop.
Native async `DashScopeSpeech` remains available/tested for injected legacy users.
The single timeline is `~/.jarvis/loop-data`, shared with Web and the daemon.
Brain goes through `voice_port.BrainVoiceSink` → existing launcher/chat entry,
with `source_channel="voice"`; no second personality or brain is instantiated.
No model configuration, launch agent, resident service or live timeline is changed
by installing/testing this module.

## TTS providers, failover and Jarvis timbre

`--tts volcengine` (default; env `JARVIS_TTS_PROVIDER`) speaks with Volcengine
seed-tts-2.0 MP3 (`voice/voice_volcengine.py`, key `~/.jarvis/volcengine.key`, owner-only
0600, or `VOLCENGINE_API_KEY` only when that file is absent); `--tts bailian` uses the
Bailian custom voice. ASR is always Bailian.

`--tts-fallback` (default on; `--no-tts-fallback` to disable) wraps the chosen vendor
and the other one in `FailoverSpeech`: a vendor that fails before producing any audio
is replaced by the other for the same sentence, and the switch is sticky. A failed
primary cools down for 300 s; the next sentence after that retries it first
(half-open probe) with its own first-chunk deadline — 4.5 s for Volcengine with
`timbre_fx=jarvis` and for Bailian REST (both buffer a whole segment first), 3 s for
Volcengine `timbre_fx=none` — so a slowly failing primary costs that sentence a few
seconds and the sentence still plays on the backup. The cursor moves as soon as a
vendor produced its first chunk, so an interrupted sentence still commits the switch.
If the 90 s synthesis deadline expires before any audio, the vendor is charged one
failure (and a primary is failed over for the next sentence); a user interrupt or
disconnect never counts as a vendor failure. A sentence that already sent audio is
never replayed on the other vendor; local back-pressure (`speech_busy`) never switches.
The startup preflight logs `volcengine_key_unavailable reason=…` without paths or keys.

Jarvis timbre: `voice/voice_config.json` key `timbre_fx` — `"none"` (default, also
when the key or file is missing) streams Volcengine chunks unbuffered (Sissi's own
voice, unprocessed). `"jarvis"` is a manual opt-in that runs each segment through one
FFmpeg pass (metallic aecho/chorus/EQ chain from GDDXX-Jarvis, MIT; +13 dB make-up gain;
`alimiter` peak limit 0.89 = -1 dBFS for true-peak headroom), re-encoded at the input's
sample rate/channels/bitrate (bitrate from all audio frames, Xing/Info frames skipped)
without ID3 or Xing headers; unknown values behave as `"none"` with a warning. Changes
need a gateway restart. FFmpeg lookup: `JARVIS_VOICE_FFMPEG` (exclusive when set) → PATH
→ `/opt/homebrew/bin` → `/usr/local/bin` → `/usr/bin`; startup logs
`timbre_fx mode=… ffmpeg=found|missing`. Missing/timeout (5 s)/failed FFmpeg falls back
to the untreated voice, never silence. Loudness (±3 LU) and peak limiting were measured
with the sandbox's FFmpeg 4.4.2; the production Mac uses Homebrew FFmpeg (a different
major version), so re-run `voice/tests/test_voice_volcengine.py` there (the loudness /
loud-input / Xing tests need a real ffmpeg and skip without one) before trusting the
numbers.

## Language-routed voice: English Piper "Jarvis", Chinese Sissi

`voice_gateway.build_language_routed_speech()` wraps whatever `build_speech()` returns
(the Volcengine/Bailian `FailoverSpeech` above, unchanged) in
`voice_piper.LanguageRoutedSpeech`: each reply is spoken in the Piper English "Jarvis"
voice when `voice_piper.detect_language()` classifies the reply text itself as English
(CJK character count ≥ max(2, 15% of CJK+Latin letters) → Chinese; any Latin letter
otherwise → English; digits/symbols only → Chinese), else the existing Chinese voice
unchanged. A single CJK character embedded in an English reply (e.g. a name) is not
enough to flip the whole sentence to Chinese, but is stripped before Piper ever sees the
text (`strip_for_piper`) since its en_GB espeak-ng backend cannot pronounce it.

Piper and its `onnxruntime` dependency are never installed into the main `.venv`
(`uv sync --frozen` deletes anything not locked there); they live in an isolated venv
(default `~/.jarvis/piper-venv`, built by `scripts/install_piper_voice.sh`) and are
reached only through a resident subprocess, `voice/piper_worker.py`, that loads the model
once and answers one request at a time over a small length-prefixed stdio protocol
(documented in that file's docstring). Before importing anything that could load the
model, `piper_worker.py` claims fd 1 for the binary protocol and repoints fd 1/`sys.stdout`
at stderr, so a stray `print()` from piper/onnxruntime during model load cannot corrupt
the framing. Once the model is loaded it writes one `ready` frame (with `sample_rate`)
before reading its first request; `voice_piper.PiperWorkerClient` waits for that frame
under a separate, longer `WARMUP_TIMEOUT` (60 s) so a slow cold model load is never
charged against the 15 s per-sentence `REQUEST_TIMEOUT`. The gateway also fires one
best-effort background warm-up at startup when Piper is available
(`voice_piper.schedule_warm_up`), so the first real English sentence usually does not pay
that cold-start cost; a failed warm-up only logs a warning and never blocks startup.
`PiperWorkerClient` serializes access with an `asyncio.Lock` and kills+reaps the worker on
timeout or crash, restarting it with exponential backoff (2 s doubling to 60 s) so a
persistently broken install cannot spin-loop. Its raw PCM is re-encoded with the shared
`voice_volcengine.resolve_ffmpeg()` to the same MP3 shape the clients expect (24 kHz mono
64 kbps, no ID3/Xing).

Configuration: `voice_config.json`'s `english_voice` block (`engine`, `python`, `model`,
`length_scale`; `~` is expanded), overridable by `JARVIS_PIPER_PYTHON` /
`JARVIS_PIPER_MODEL`. At startup the gateway checks (off the event loop, via
`voice_piper.probe_piper_availability`) that the python interpreter and model files exist
*and* that `import piper` actually succeeds under that interpreter (10 s timeout), and
logs one `english_voice engine=piper status=ready|missing reason=…` line; when not ready,
English replies are silently spoken by the Chinese voice instead (logged once per gateway
run, never once per sentence). If Piper fails before producing any audio for one sentence,
that sentence is spoken by the Chinese voice instead (not replayed twice; the
`piper_synthesis_failed_before_audio` warning is rate-limited per error type -- first
occurrence logs immediately, then at most once every 10 minutes with a suppressed count,
never once per failing sentence); once it has started streaming, a later failure is raised
like any other mid-sentence TTS failure, same as the Volcengine/Bailian failover above.
`LanguageRoutedSpeech.prepare_for_text(text)` returns a fresh, call-local route (language +
stream factory) rather than mutating shared state, so two concurrent sessions speaking
different languages through the same shared wrapper can never see or clobber each other's
decision; each `synthesize()` call likewise resolves its own language from its own text.
`create_stream` on that per-call route is `None` for an English reply (Piper has no PCM
duplex path, so it always takes the MP3 branch) and otherwise follows the wrapped Chinese
provider unchanged.

`gateway-status.json` adds `english_voice_ready` (bool) alongside the existing
`tts_active`/`tts_failovers`/`timbre_applied` fields; `tts_active` reports whichever voice
*most recently finished* a sentence (`piper` or `volcengine`/`bailian`) -- an approximation
under concurrent English+Chinese sessions, status/logging only, never used to route audio.

The Piper "Jarvis" voice model (community-trained clone, HF `jgkawell/jarvis` /
ModelScope `rubintry/jarvis`) has unclear upstream copyright; the owner has authorized
its use for personal, non-commercial use only — see `scripts/install_piper_voice.sh`.

## Local SenseVoice ASR fallback and emotion/event supplement

`voice_gateway.build_asr_fallback()` probes `~/.jarvis/models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17/`
(install with `scripts/install_sensevoice.sh`) off the event loop and logs one
`asr_fallback engine=sensevoice status=ready|missing reason=…` line; the resulting
`voice_sensevoice.ASRFallback` is injected into every `BailianSpeech`/
`VolcengineBailianSpeech` instance `build_speech()` constructs (both TTS failover
candidates' ASR leg is the same Bailian backend), so at most one resident
`voice/sensevoice_worker.py` subprocess ever exists per gateway run. When the model or
`sherpa-onnx` is missing, or `voice_config.json`'s `asr_fallback` is `"none"`, this is a
complete no-op: `BailianSpeech.transcribe()` behaves exactly as it did before this
feature existed, including its original two-attempt retry timing with no added deadline.

When enabled (default `"sensevoice"`), a cloud ASR call gets a bounded deadline
(`asr_fallback_timeout_seconds`, default 8 s, 1–60 configurable) before the same PCM is
recognized locally instead; `gateway-status.json` exposes `asr_active` (`"cloud"`/`"local"`,
whichever served most recently), `asr_fallbacks` (cumulative count), plus the new detailed
counters `asr_fallback_attempts`, `asr_fallback_success`, `asr_fallback_failures`,
`asr_affect_timeouts`, and `asr_affect_dropped`. Separately,
`asr_affect: "sensevoice"` (default `"off"`) runs local recognition *concurrently* with a
successful cloud call purely to borrow its emotion/event labels -- never its text. The
affect supplement has its own short deadline (`asr_affect_timeout_seconds`, default 1.5 s,
0.5–10 configurable); a slow/failed local decode is dropped silently
(`asr_affect_timeout`/`asr_affect_unavailable`, info-level) and **does not block or delay
the cloud result**. SenseVoice's own tag vocabulary (language, emotion
e.g. `<|HAPPY|>`, acoustic event e.g. `<|Laughter|>`, ITN marker) is parsed out of the raw
decode by `voice_sensevoice.parse_sensevoice_output`; tags never reach the transcript text,
and unrecognized bracket content is dropped rather than guessed into a label. The
`emotion`/`events` fields land in the same transcribe() result dict the cloud path already
returns (`metadata.get("emotion")`/`metadata.get("events")` in `ClientSession.work()`),
so they flow into the `voice_user` ledger entry exactly like the existing cloud `emotion`
field, and the worker subprocess restarts on crash/timeout with the same exponential
backoff pattern as `voice_piper.PiperWorkerClient`.

## Client wire protocol

Canonical iOS contract: `apps/ios/JarvisVoice/PROTOCOL.md`.

```json
{"type":"hello","device_id":"iphone-<stable UUID>","device_type":"iphone","sample_rate":16000,"channels":1,"encoding":"pcm_s16le","state":{"headphones_connected":true,"headphones_worn":null,"screen_on":null,"face_down":null}}
{"type":"device_state","device_id":"iphone-<same UUID>","state":{"headphones_connected":false,"headphones_worn":null,"app_foreground":false,"screen_on":null}}
{"type":"audio","data":"<base64 raw PCM>","format":"pcm_s16le","sample_rate":16000}
{"type":"audio_end"}
{"type":"text","device_id":"iphone-<same UUID>","text":"Intent input"}
{"type":"playback_done","generation":1}
```

Hello is mandatory on authenticated connections. Identity binds once per socket;
duplicate connected IDs and mismatched state/text IDs are rejected. Allowed kinds
are iphone/watch/mac/xiaoai. Unknown telemetry stays null: headphone connection is
not wearing, foreground is not screen-on, protected-data availability is not lock.
State updates do not flush or reset microphone utterances.

State freshness expires after 45s using **server monotonic receive time**, not
client timestamps. `device_routing.arbitrate()` scores eligible connected snapshots
and deterministically selects one winner; all others receive `suppressed` and are
blocked from audio/text/brain/TTS. Winner gets `selected`. An admitted utterance
holds its owner through ASR/brain/TTS/playback while eligible and fresh, preventing
mid-speech handoff. Suppressed buffers are discarded. Client must wait for the next
complete onset after selection. No claim of hardware wake synchronization/calibrated
DOA: absent signal/DOA is conservatively unscored; physical wear is never invented.

PCM must be mono signed-int16 little-endian, 16kHz, **not WAV**. Explicit audio_end
or the configured 500ms transport gap bounds an utterance; control heartbeats never
count as audio. Maximum 30s; invalid/odd/empty/rate-mismatched audio is rejected.
Per-client utterance queue, client count and provider in-flight calls are bounded.
Interrupted/disconnected REST worker calls retain their slot until they really end.

```json
{"type":"selected"}
{"type":"suppressed"}
{"type":"text","role":"user","text":"recognized","final":true,"generation":1}
{"type":"text","role":"assistant","text":"answer","final":true,"generation":1}
{"type":"audio","format":"mp3","data":"<base64>","final":false,"generation":1}
{"type":"audio","format":"mp3","data":"","final":true,"generation":1}
{"type":"interrupt","generation":2}
```

MP3 chunks share a generation and are bounded to 24MiB in total. Concatenate before
native playback. New valid input advances generation, cancels old TTS forwarding
and suppresses stale brain output. Submitted brain calls finish exactly once and
retain timeline records; they are never cancelled/replayed/retried. Errors include
`invalid_audio`, `invalid_control`, `hello_required`, `busy`,
`brain_provider_rejected` (with integer `provider_status` when the launcher returned
`model_request_state="provider_rejected"`), `brain_outcome_unknown`, `turn_failed` and
tts_failed. Provider rejection is not retried or spoken as an answer.

## Ledger and status

Every admitted final transcript is appended to the existing `voice_user` timeline,
including ASR `emotion` (null if unknown), `events` (acoustic event labels, null unless
the local SenseVoice fallback/affect supplement ran), confidence, device and audio
duration. Answers, generation time and TTS outcomes append through VoiceLedger's same
MindStore.
Unknown synthesized MP3 duration stays null, never synthesis elapsed time.
Interruption is a separate linked observation, never an invented playback end.
`playback_done` alone appends a **reported_end** observation: it proves only the
client callback, not that the server observed a playback start or heard audio.
An optional real `playback_started` callback permits full start/end reconstruction.
No fake playback starts are inferred from sending MP3 bytes.

Private atomic `gateway-status.json` in the shared data root is updated on start,
stop, calls and heartbeat. Web `/api/voice/status` reads it through
`read_gateway_status(root)`; no key/network probe. Running requires fresh heartbeat
and a live PID. Bailian validity starts null and becomes true only on an actual
successful vendor operation, false on invalid_key. Missing snapshot remains
not_connected/unknown; insecure/malformed snapshots fail visibly. Logs omit PCM,
transcripts, tokens and model keys.

The snapshot also carries three TTS fields: `tts_active` (short name of the vendor
currently serving TTS, e.g. `volcengine`/`bailian`), `tts_failovers` (switches away
from a vendor since start; switching back to the primary is not counted; 0 without
`--tts-fallback`) and `timbre_applied` (whether the latest Volcengine segment really
went through the Jarvis timbre pass: `true`, `false` when off/FFmpeg missing/failed or
the active vendor has no timbre pass, `null` before the first synthesis), plus seven ASR
fields: `asr_active` (`"cloud"`/`"local"`, whichever engine served the most recent
transcript), `asr_fallbacks` (cumulative count of utterances served by local
SenseVoice after a cloud ASR failure/timeout), `asr_fallback_attempts` (total fallback
attempts), `asr_fallback_success` (successful local fallbacks), `asr_fallback_failures`
(local fallback failures), `asr_affect_timeouts` (affect supplement timeouts), and
`asr_affect_dropped` (affect supplement errors; all default to `"cloud"`/`0` when the
local fallback is disabled or unavailable).

## Verification

```sh
TMPDIR="$HOME/.jarvis/tmp-test" PYTHONPATH=packaging .venv/bin/python3 -m pytest \
  packaging/test_voice_gateway.py packaging/test_voice_gateway_integration.py \
  packaging/test_voice_dashscope.py packaging/test_device_routing.py \
  packaging/test_voice_xiaoai.py packaging/test_voice_ledger.py \
  packaging/test_voice_registry_web.py packaging/test_web_voice.py -q
.venv/bin/python3 -m ruff check packaging/voice_gateway.py packaging/test_voice_gateway_integration.py
.venv/bin/python3 -m pyright packaging/voice_gateway.py
```

Fixtures use real WebSocket sockets, fake ASR/TTS/brain, isolated MindStore, and a
fixture-only token. They do not spend API credit or establish live vendor validity,
phone background recording, physical speaker playback or resident deployment.
The Python fixture run binds both exact private addresses and then closes them.
Do not run Python product-root tests with TMPDIR=/tmp: the root security gate
correctly rejects its shared parent. Use a private owner-only test temp directory.
