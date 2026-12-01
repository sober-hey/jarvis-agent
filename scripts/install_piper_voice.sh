#!/usr/bin/env bash
# 装 Piper 英文「Jarvis」音色：独立 venv（不进主 .venv，uv sync --frozen 会删掉它）+
# 下载社区克隆模型 + 自检合成一句话。幂等：已存在的东西不会重新下载/重建。
#
# 版权提示：jarvis-high.onnx 是社区训练的克隆音（HF jgkawell/jarvis /
# ModelScope rubintry/jarvis），版权来源不明确，仅供 Sir 本人自用，不得再分发。
#
# 用法：
#   scripts/install_piper_voice.sh                 # 建 venv、装包、下模型、自检
#   scripts/install_piper_voice.sh --sample out.mp3 # 额外生成一段试听 MP3
#   scripts/install_piper_voice.sh --skip-selftest  # 跳过自检合成（排障用）
#
# 环境变量（与 voice/voice_piper.py 的覆盖规则一致）：
#   JARVIS_PIPER_PYTHON  piper-venv 的 python3（默认 ~/.jarvis/piper-venv/bin/python3）
#   JARVIS_PIPER_MODEL   模型 .onnx 路径（默认 ~/.jarvis/models/piper/jarvis-high.onnx）
#   JARVIS_PIPER_VERSION 要装的 piper-tts 版本（默认 1.8.0；1.3 起才有 PiperVoice.load + SynthesisConfig，
#                        piper_worker.py 用的是这套 API，别降到 1.2）
#   JARVIS_PIPER_BASE_PYTHON 建 venv 用的基础解释器（默认自动找 3.12：先 /opt/python，再 PATH 里的 python3.12）
#   JARVIS_PIP_INDEX     装依赖用的 PyPI 镜像（默认阿里云；pypi.org 直连在本机服务器上会卡死）
#   JARVIS_SERVICE_USER  以 root 安装时把模型 chown 给谁（默认 jarvis，即网关服务用户）
#
# 已知坑（Linux 服务器实测）：
#   - 别让 `uv venv --python 3.12` 自己去下解释器：uv 会从 GitHub 拉 python-build-standalone，
#     本机 release-assets 经常被重置。这里先在本机 /opt/python 里找现成的 3.12。
#   - 装包必须走镜像索引，否则 pypi.org 直连会卡死。
#   - HuggingFace 在本机不可达；ModelScope 直连很快（156MB/12s），所以 ModelScope 优先。
set -euo pipefail

PIPER_VENV="${JARVIS_PIPER_VENV:-$HOME/.jarvis/piper-venv}"
PIPER_PYTHON="${JARVIS_PIPER_PYTHON:-$PIPER_VENV/bin/python3}"
MODEL_DIR="$HOME/.jarvis/models/piper"
MODEL_PATH="${JARVIS_PIPER_MODEL:-$MODEL_DIR/jarvis-high.onnx}"
CONFIG_PATH="${MODEL_PATH}.json"
WORKER_SCRIPT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/voice/piper_worker.py"
PIPER_VERSION="${JARVIS_PIPER_VERSION:-1.8.0}"
PIP_INDEX="${JARVIS_PIP_INDEX:-https://mirrors.aliyun.com/pypi/simple/}"
SERVICE_USER="${JARVIS_SERVICE_USER:-jarvis}"

MODELSCOPE_URL="https://modelscope.cn/datasets/rubintry/jarvis/resolve/master/jarvis%E8%AF%AD%E9%9F%B3%E6%A8%A1%E5%9E%8B/jarvis.zip"
HF_ONNX_URL="https://huggingface.co/jgkawell/jarvis/resolve/main/en/en_GB/jarvis/high/jarvis-high.onnx"
HF_JSON_URL="https://huggingface.co/jgkawell/jarvis/resolve/main/en/en_GB/jarvis/high/jarvis-high.onnx.json"
HF_MIRROR_PREFIX="https://hf-mirror.com/jgkawell/jarvis/resolve/main/en/en_GB/jarvis/high"

# 找本机现成的 3.12（uv venv --python 3.12 会去 GitHub 下解释器，本机经常下不动）
find_base_python() {
  if [ -n "${JARVIS_PIPER_BASE_PYTHON:-}" ]; then
    printf '%s' "$JARVIS_PIPER_BASE_PYTHON"
    return 0
  fi
  local candidate
  for candidate in /opt/python/cpython-3.12.*/bin/python3 /opt/python/cpython-3.12/bin/python3; do
    if [ -x "$candidate" ]; then
      printf '%s' "$candidate"
      return 0
    fi
  done
  if command -v python3.12 >/dev/null 2>&1; then
    command -v python3.12
    return 0
  fi
  return 1
}

SAMPLE_PATH=""
SKIP_SELFTEST=0
while [ $# -gt 0 ]; do
  case "$1" in
    --sample)
      SAMPLE_PATH="${2:?--sample needs a path}"
      shift 2
      ;;
    --skip-selftest)
      SKIP_SELFTEST=1
      shift
      ;;
    -h|--help)
      sed -n '2,18p' "$0"
      exit 0
      ;;
    *)
      echo "未知参数：$1（--help 看用法）" >&2
      exit 1
      ;;
  esac
done

log() { printf '[install_piper_voice] %s\n' "$1"; }

sha256() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1"
  else
    shasum -a 256 "$1"
  fi
}

command -v uv >/dev/null 2>&1 || { echo "需要 uv（https://docs.astral.sh/uv/）" >&2; exit 1; }
command -v ffmpeg >/dev/null 2>&1 || {
  echo "需要 ffmpeg（网关把 Piper 的 PCM 转 MP3 要用它）。本机是 Alibaba Cloud Linux 3，装法：" >&2
  echo "  dnf install -y ffmpeg 或解压 johnvansickle 静态包到 /usr/local/bin" >&2
  exit 1
}

# -- 1. 独立 venv ------------------------------------------------------------
if [ -x "$PIPER_PYTHON" ]; then
  log "piper-venv 已存在：$PIPER_VENV"
else
  BASE_PYTHON="$(find_base_python || true)"
  if [ -z "$BASE_PYTHON" ]; then
    echo "本机找不到 python3.12（/opt/python 和 PATH 都没有）。装一个 3.12 或用 JARVIS_PIPER_BASE_PYTHON 指定。" >&2
    exit 1
  fi
  log "建 piper-venv：${PIPER_VENV}（基础解释器 ${BASE_PYTHON}）"
  uv venv --python "$BASE_PYTHON" "$PIPER_VENV"
fi

if "$PIPER_PYTHON" -c 'import piper' >/dev/null 2>&1; then
  log "piper-tts 已安装：$("$PIPER_PYTHON" -c 'import importlib.metadata as m; print(m.version("piper-tts"))' 2>/dev/null || echo unknown)"
else
  log "装 piper-tts==${PIPER_VERSION}（独立 venv，不进主 .venv；索引 ${PIP_INDEX}）"
  uv pip install --python "$PIPER_PYTHON" --default-index "$PIP_INDEX" "piper-tts==$PIPER_VERSION"
fi

# -- 2. 下载模型（ModelScope 优先，失败再试 HuggingFace）--------------------
umask 077
mkdir -p "$MODEL_DIR"

if [ -f "$MODEL_PATH" ] && [ -f "$CONFIG_PATH" ]; then
  log "模型已存在，跳过下载：$MODEL_PATH"
else
  DOWNLOAD_TMP="$(mktemp -d "${TMPDIR:-/tmp}/jarvis-piper-model.XXXXXX")"
  trap 'rm -rf "$DOWNLOAD_TMP"' EXIT

  fetched=0
  if curl -fL --retry 10 --retry-delay 3 --connect-timeout 20 --output "$DOWNLOAD_TMP/jarvis.zip" "$MODELSCOPE_URL" 2>"$DOWNLOAD_TMP/curl.log"; then
    log "ModelScope 下载完成，解压查找 jarvis-high.onnx / .onnx.json"
    if command -v unzip >/dev/null 2>&1; then
      unzip -q "$DOWNLOAD_TMP/jarvis.zip" -d "$DOWNLOAD_TMP/extracted"
    else
      python3 -c "import zipfile,sys; zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])" \
        "$DOWNLOAD_TMP/jarvis.zip" "$DOWNLOAD_TMP/extracted"
    fi
    FOUND_ONNX="$(find "$DOWNLOAD_TMP/extracted" -name 'jarvis-high.onnx' -print -quit)"
    FOUND_JSON="$(find "$DOWNLOAD_TMP/extracted" -name 'jarvis-high.onnx.json' -print -quit)"
    if [ -n "$FOUND_ONNX" ] && [ -n "$FOUND_JSON" ]; then
      cp "$FOUND_ONNX" "$MODEL_PATH"
      cp "$FOUND_JSON" "$CONFIG_PATH"
      fetched=1
    else
      log "ModelScope 压缩包里没找到期望的文件名，改试 HuggingFace"
    fi
  else
    log "ModelScope 下载失败，改试 HuggingFace"
  fi

  if [ "$fetched" -ne 1 ]; then
    log "ModelScope 不可用，改试 HuggingFace 镜像 hf-mirror.com（huggingface.co 在本机不可达）"
    curl -fL --retry 10 --retry-delay 3 --connect-timeout 20 \
      --output "$MODEL_PATH" "$HF_MIRROR_PREFIX/jarvis-high.onnx"
    curl -fL --retry 10 --retry-delay 3 --connect-timeout 20 \
      --output "$CONFIG_PATH" "$HF_MIRROR_PREFIX/jarvis-high.onnx.json"
  fi

  rm -rf "$DOWNLOAD_TMP"
  trap - EXIT
fi

chmod 755 "$MODEL_DIR"
chmod 644 "$MODEL_PATH" "$CONFIG_PATH"
if [ "$(id -u)" -eq 0 ] && id "$SERVICE_USER" >/dev/null 2>&1; then
  chown -R "$SERVICE_USER:$SERVICE_USER" "$MODEL_DIR"
  log "已把模型目录 chown 给服务用户：$SERVICE_USER"
fi

log "sha256(jarvis-high.onnx)      = $(sha256 "$MODEL_PATH" | cut -d' ' -f1)"
log "sha256(jarvis-high.onnx.json) = $(sha256 "$CONFIG_PATH" | cut -d' ' -f1)"

# -- 3. 自检：合成一句话，量时长（直接内嵌，不额外落一个 .py 文件）--------------
if [ "$SKIP_SELFTEST" -eq 1 ]; then
  log "跳过自检（--skip-selftest）"
else
  SELFTEST_WAV="$(mktemp "${TMPDIR:-/tmp}/jarvis-piper-selftest.XXXXXX.wav")"
  trap 'rm -f "$SELFTEST_WAV"' EXIT
  PIPER_SAY_WORKER="$WORKER_SCRIPT" PIPER_SAY_MODEL="$MODEL_PATH" \
  PIPER_SAY_TEXT="Good evening, Sir." PIPER_SAY_WAV="$SELFTEST_WAV" \
  PIPER_SAY_MP3="$SAMPLE_PATH" "$PIPER_PYTHON" - <<'PYEOF'
# Install-time Piper self-test: spawns piper_worker.py for exactly one
# synthesis request over its real stdio protocol (the same one
# voice/voice_piper.py speaks at runtime), writes the PCM as a WAV file so
# the shell script can report a duration, and optionally re-encodes it to
# the MP3 shape the voice gateway streams to clients (24 kHz mono 64 kbps,
# no ID3/Xing) for the owner to listen to. Parameters come from env vars
# (PIPER_SAY_WORKER/MODEL/TEXT/WAV/MP3) so this stays inline in the shell
# script rather than a second installed file. Reads happen off a worker
# thread with an overall timeout (SELFTEST_TIMEOUT_S) rather than a bare
# blocking read, so a worker wedged mid-model-load (or a protocol bug) fails
# this self-test with a clear message and nonzero exit instead of hanging
# the installer forever.
from __future__ import annotations

import json
import os
import queue
import shutil
import struct
import subprocess
import sys
import threading
import wave

SELFTEST_TIMEOUT_S = 60.0


def _read_frame(stdout):
    header_len_bytes = stdout.read(4)
    if len(header_len_bytes) != 4:
        raise RuntimeError("piper_worker closed its stdout before responding")
    (header_len,) = struct.unpack(">I", header_len_bytes)
    header = json.loads(stdout.read(header_len).decode("utf-8"))
    if not isinstance(header, dict):
        raise RuntimeError("piper_worker sent a non-object header")
    size = header.get("bytes", 0)
    body = stdout.read(size) if isinstance(size, int) and size > 0 else b""
    return header, body


def _read_frame_with_timeout(stdout, timeout_s):
    """Read one frame off a daemon thread; raise TimeoutError if it takes too long.

    The blocking read itself cannot be cancelled mid-flight, but the thread
    is a daemon so it never keeps this process (or the self-test) alive --
    the caller is expected to kill the worker process right after a
    timeout, which unblocks (or orphans) the read.
    """
    result: "queue.Queue[object]" = queue.Queue(maxsize=1)

    def _worker() -> None:
        try:
            result.put(_read_frame(stdout))
        except BaseException as exc:  # noqa: BLE001 - re-raised on the main thread below
            result.put(exc)

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    try:
        item = result.get(timeout=timeout_s)
    except queue.Empty as exc:
        raise TimeoutError(f"piper_worker 在 {timeout_s:.0f}s 内没有响应（可能卡在模型加载）") from exc
    if isinstance(item, BaseException):
        raise item
    return item


def main() -> int:
    worker = os.environ["PIPER_SAY_WORKER"]
    model = os.environ["PIPER_SAY_MODEL"]
    text = os.environ["PIPER_SAY_TEXT"]
    wav_path = os.environ["PIPER_SAY_WAV"]
    mp3_path = os.environ.get("PIPER_SAY_MP3", "").strip()

    proc = subprocess.Popen(
        [sys.executable, worker, "--model", model],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None and proc.stdout is not None
    request = json.dumps({"id": 1, "text": text, "length_scale": 1.05}) + "\n"
    proc.stdin.write(request.encode("utf-8"))
    proc.stdin.flush()

    error: str | None = None
    header: dict | None = None
    pcm = b""
    try:
        # First frame off a freshly spawned worker is always either the
        # one-time "ready" frame (model loaded) or a load-failure frame --
        # never the synthesis response for request id=1 yet.
        first_header, _ = _read_frame_with_timeout(proc.stdout, SELFTEST_TIMEOUT_S)
        if not first_header.get("ok"):
            error = f"piper_worker 加载模型失败：{first_header!r}"
        elif not first_header.get("ready"):
            error = f"piper_worker 的第一帧既不是 ready 帧也不是失败帧：{first_header!r}"
        else:
            header, pcm = _read_frame_with_timeout(proc.stdout, SELFTEST_TIMEOUT_S)
    except TimeoutError as exc:
        error = str(exc)
    except Exception as exc:
        error = f"读取 piper_worker 响应失败：{exc!r}"
    finally:
        proc.stdin.close()
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)

    if error is not None:
        print(error, file=sys.stderr)
        return 1
    assert header is not None

    if not header.get("ok"):
        stderr = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
        print(f"piper_worker reported failure: {header!r}\n{stderr[:800]}", file=sys.stderr)
        return 1
    sample_rate = header["sample_rate"]
    if not pcm:
        print("piper_worker returned no audio", file=sys.stderr)
        return 1

    with wave.open(wav_path, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes(pcm)

    if mp3_path:
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg is None:
            print("ffmpeg not found on PATH; skipping sample MP3", file=sys.stderr)
            return 0
        argv = [
            ffmpeg,
            "-y",
            "-nostdin",
            "-hide_banner",
            "-v",
            "error",
            "-f",
            "s16le",
            "-ar",
            str(sample_rate),
            "-ac",
            "1",
            "-i",
            "-",
            "-ar",
            "24000",
            "-ac",
            "1",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "64k",
            "-id3v2_version",
            "0",
            "-write_xing",
            "0",
            mp3_path,
        ]
        subprocess.run(argv, input=pcm, check=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
PYEOF
  DURATION="$("$PIPER_PYTHON" -c '
import sys, wave
with wave.open(sys.argv[1], "rb") as handle:
    print(round(handle.getnframes() / handle.getframerate(), 2))
' "$SELFTEST_WAV")"
  log "自检合成成功，音频时长 ${DURATION}s（${SELFTEST_WAV}）"
  if [ -n "$SAMPLE_PATH" ]; then
    log "试听样本已生成：$SAMPLE_PATH"
  fi
  rm -f "$SELFTEST_WAV"
  trap - EXIT
fi

log "完成。voice_config.json 的 english_voice 默认就指向这里，网关下次启动会探测到。"
