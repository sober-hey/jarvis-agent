#!/usr/bin/env bash
# 装本地 SenseVoice 识别模型（云端识别兜底 + 情绪/声音事件）：装 sherpa-onnx 到主 venv +
# 下官方 int8 模型 + 跑一次常驻 worker 自检协议。幂等：已存在的东西不会重新下载/重装。
#
# 模型来源：k2-fsa/sherpa-onnx 官方 GitHub Release（asr-models），从
# https://www.modelscope.cn/models/iic/SenseVoiceSmall 导出的 int8 量化版本。
# 许可待核实（FunASR/SenseVoiceSmall 模型许可），由 Sir 判断是否接受；sherpa-onnx
# 引擎本身是 Apache-2.0。
#
# 用法：
#   scripts/install_sensevoice.sh                   # 装依赖、下模型、自检
#   scripts/install_sensevoice.sh --skip-selftest    # 跳过自检（排障用）
#   scripts/install_sensevoice.sh --sample ~/my.wav  # 用 Sir 自己的录音做一次真实识别自检
#   scripts/install_sensevoice.sh --force            # 强制重新下载并校验（配合已知哈希时）
#   scripts/install_sensevoice.sh --insecure-skip-verify  # 明确跳过快照校验（不推荐，会打印警告）
#
# 环境变量：
#   JARVIS_SENSEVOICE_MODEL_DIR  模型目录（默认 ~/.jarvis/models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17）
#   JARVIS_VENV_PYTHON           主 venv 的 python3（默认 .venv/bin/python3，随仓库走，不建独立 venv——
#                                 sherpa-onnx 已是 pyproject.toml 里 runtime extra 的常规依赖，
#                                 与 voice/voice_speaker.py 的 CAM++ 声纹模型共用同一套依赖，
#                                 不像 Piper 需要隔离 venv）
#   JARVIS_PIP_INDEX             装依赖用的 PyPI 镜像（默认阿里云；pypi.org 直连在本机服务器上会卡死）
#   JARVIS_SERVICE_USER          以 root 安装时把模型 chown 给谁（默认 jarvis，即网关服务用户）
#
# 已知坑（Linux 服务器实测）：
#   sherpa-onnx>=1.13 把原生库拆到独立包 sherpa-onnx-core，而 uv.lock 里没有它。
#   只跑 `uv sync --extra runtime` 会装出「能 import 包、但 ldd 缺 libonnxruntime.so」的坏环境
#   （症状：ImportError: libonnxruntime.so: cannot open shared object file），
#   因此本脚本改为显式 `uv pip install sherpa-onnx sherpa-onnx-core`，并在自检里验证 import。
#
# 完整性校验：
#   脚本内置 EXPECTED_TARBALL_SHA256 与 EXPECTED_MODEL_SHA256（未知时拒绝安装并提示如何计算）。
#   首次安装请先运行不带 --force 的脚本获取下载/解压后的真实哈希，填入脚本变量并加注释来源 URL 与计算日期，
#   再跑 scripts/install_sensevoice.sh --force 完成校验安装。
#   计算命令：
#     sha256sum 下载的 model.tar.bz2
#     sha256sum 解压后的 model.int8.onnx
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV_PYTHON="${JARVIS_VENV_PYTHON:-$REPO_ROOT/.venv/bin/python3}"
MODEL_DIR="${JARVIS_SENSEVOICE_MODEL_DIR:-$HOME/.jarvis/models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17}"
WORKER_SCRIPT="$REPO_ROOT/voice/sensevoice_worker.py"
PIP_INDEX="${JARVIS_PIP_INDEX:-https://mirrors.aliyun.com/pypi/simple/}"
SERVICE_USER="${JARVIS_SERVICE_USER:-jarvis}"

RELEASE_URL="https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17.tar.bz2"

# --- Integrity verification ---
# 计算方法：
#   curl -L "$RELEASE_URL" -o model.tar.bz2 && sha256sum model.tar.bz2
#   tar -xjf model.tar.bz2 && sha256sum sherpa-onnx-sense-voice-*/model.int8.onnx
# 来源 URL：$RELEASE_URL
# 计算日期：2026-10-26（阿里云 ECS 实机下载；下载走 https://gh-proxy.com/ 前缀，
#           GitHub release 直连只有 ~45KB/s，走代理 12MB/s，文件内容一致，sha256 按此校验）
EXPECTED_TARBALL_SHA256="7d1efa2138a65b0b488df37f8b89e3d91a60676e416f515b952358d83dfd347e"
EXPECTED_MODEL_SHA256="c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51"
# ----------------------------------------------------------------

FORCE=0
INSECURE_SKIP_VERIFY=0
UNVERIFIED=0

SAMPLE_PATH=""
SKIP_SELFTEST=0
LOCAL_TARBALL=""
while [ $# -gt 0 ]; do
  case "$1" in
    --sample)
      SAMPLE_PATH="${2:?--sample needs a path to a 16kHz mono WAV recording}"
      shift 2
      ;;
    --tarball)
      LOCAL_TARBALL="${2:?--tarball needs a path to an already-downloaded model.tar.bz2}"
      shift 2
      ;;
    --skip-selftest)
      SKIP_SELFTEST=1
      shift
      ;;
    --force)
      FORCE=1
      shift
      ;;
    --insecure-skip-verify)
      INSECURE_SKIP_VERIFY=1
      shift
      ;;
    -h|--help)
      sed -n '2,20p' "$0"
      exit 0
      ;;
    *)
      echo "未知参数：$1（--help 看用法）" >&2
      exit 1
      ;;
  esac
done

log() { printf '[install_sensevoice] %s\n' "$1"; }

# Linux 优先 sha256sum；macOS 自带 shasum。原脚本反过来写，在没装 perl-Digest-SHA
# 的精简 Linux 上会两条都失败（shasum 不存在时 `|| sha256sum` 仍能兜住，但错误信息很脏）。
sha256() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1"
  else
    shasum -a 256 "$1"
  fi
}

if [ ! -x "$VENV_PYTHON" ]; then
  echo "找不到 ${VENV_PYTHON}；先在仓库根目录运行 uv sync --extra runtime（或传 JARVIS_VENV_PYTHON 指向可用的 python3）" >&2
  exit 1
fi

# -- 1. sherpa-onnx(+core) + numpy：主 venv 的常规运行依赖（见 pyproject.toml runtime extra）--
# 不能只跑 `uv sync --extra runtime`：sherpa-onnx>=1.13 的原生库在独立的 sherpa-onnx-core 包里，
# 而 uv.lock 没锁它，sync 出来会是 import 得到、加载 .so 时缺 libonnxruntime.so 的坏环境。
# 这里显式把两个包都装进同一个 venv，并走镜像（pypi.org 直连会卡死）。
if "$VENV_PYTHON" -I -c 'import sherpa_onnx, numpy' >/dev/null 2>&1; then
  log "sherpa-onnx 已可用：$VENV_PYTHON"
else
  command -v uv >/dev/null 2>&1 || { echo "需要 uv（https://docs.astral.sh/uv/）装 sherpa-onnx" >&2; exit 1; }
  log "装 sherpa-onnx + sherpa-onnx-core + numpy（主 venv，索引 ${PIP_INDEX}）"
  uv pip install --python "$VENV_PYTHON" --default-index "$PIP_INDEX" \
    "sherpa-onnx>=1.13,<2" "sherpa-onnx-core>=1.13,<2" "numpy>=2,<3"
  "$VENV_PYTHON" -I -c 'import sherpa_onnx, numpy' >/dev/null 2>&1 || {
    echo "装完后 import sherpa_onnx 仍失败；当前平台/架构可能没有对应 wheel（见 docs/guides/OPTIONAL_COMPONENTS.md 第 2 节）" >&2
    "$VENV_PYTHON" -I -c 'import sherpa_onnx' 2>&1 | tail -3 >&2
    exit 1
  }
fi

# -- 2. 下载模型（官方 GitHub Release，int8 量化，约数十 MB）-----------------------
umask 077
mkdir -p "$(dirname "$MODEL_DIR")"

if [ -f "$MODEL_DIR/model.int8.onnx" ] && [ -f "$MODEL_DIR/tokens.txt" ] && [ "$FORCE" -ne 1 ]; then
  log "模型已存在，跳过下载：$MODEL_DIR"
else
  DOWNLOAD_TMP="$(mktemp -d "${TMPDIR:-/tmp}/jarvis-sensevoice-model.XXXXXX")"
  trap 'rm -rf "$DOWNLOAD_TMP"' EXIT

  if [ -n "$LOCAL_TARBALL" ]; then
    [ -f "$LOCAL_TARBALL" ] || { echo "找不到 --tarball 指定的文件：$LOCAL_TARBALL" >&2; exit 1; }
    log "复用本地压缩包：$LOCAL_TARBALL"
    cp "$LOCAL_TARBALL" "$DOWNLOAD_TMP/model.tar.bz2"
  else
    # GitHub release 直连在本机服务器上只有 ~45KB/s（155MB 要一小时），release-assets 还经常被重置。
    # curl 7.61（RHEL8/Alibaba Cloud Linux 3）不支持 --retry-all-errors，别用。
    # 直连只给一次机会：低于 300KB/s 持续 20 秒就自己放弃（curl 的 --speed-limit/--speed-time），
    # 否则会在一个「能连但极慢」的源上挂一小时。
    log "下载模型：${RELEASE_URL}（慢速/失败时依次改走 gh-proxy.com / ghfast.top 前缀）"
    fetched=0
    for url in "$RELEASE_URL" "https://gh-proxy.com/$RELEASE_URL" "https://ghfast.top/$RELEASE_URL"; do
      log "  尝试 $url"
      if curl -fL --retry 2 --retry-delay 3 --connect-timeout 20 \
        --speed-limit 300000 --speed-time 20 --max-time 1800 \
        --output "$DOWNLOAD_TMP/model.tar.bz2" "$url"; then
        fetched=1
        break
      fi
      log "  该来源失败或过慢，换下一个"
    done
    [ "$fetched" -eq 1 ] || { echo "三个来源都下载失败；可手动下载后用 --tarball <path> 重跑" >&2; exit 1; }
  fi

  ACTUAL_TARBALL_SHA256=$(sha256 "$DOWNLOAD_TMP/model.tar.bz2" | cut -d' ' -f1)
  log "sha256(model.tar.bz2) = $ACTUAL_TARBALL_SHA256"

  # 完整性校验：tarball
  if [ -n "$EXPECTED_TARBALL_SHA256" ]; then
    if [ "$ACTUAL_TARBALL_SHA256" != "$EXPECTED_TARBALL_SHA256" ]; then
      echo "校验失败：model.tar.bz2 sha256 不匹配（期望 ${EXPECTED_TARBALL_SHA256}，实际 ${ACTUAL_TARBALL_SHA256}）" >&2
      exit 1
    fi
    log "tarball sha256 校验通过"
  elif [ "$INSECURE_SKIP_VERIFY" -eq 1 ]; then
    echo "⚠️  未校验：EXPECTED_TARBALL_SHA256 为空，已按 --insecure-skip-verify 跳过 tarball 校验。" >&2
    echo "   把上面的 sha256(model.tar.bz2) 填进 EXPECTED_TARBALL_SHA256 并注明来源与日期，以后安装才会校验。" >&2
    UNVERIFIED=1
  else
    echo "拒绝安装：EXPECTED_TARBALL_SHA256 为空，无法校验下载的压缩包。" >&2
    echo "本次下载的 sha256(model.tar.bz2) = $ACTUAL_TARBALL_SHA256" >&2
    echo "把该值填进脚本的 EXPECTED_TARBALL_SHA256（连同来源 URL 与计算日期）后重跑；" >&2
    echo "确实要先装再看（例如首次引导），显式加 --insecure-skip-verify。" >&2
    exit 1
  fi

  # 解压前检查归档条目：拒绝绝对路径与 .. 穿越（tar 默认会拒，这里显式再挡一层）
  if tar -tjf "$DOWNLOAD_TMP/model.tar.bz2" 2>/dev/null | grep -Eq '(^/|(^|/)\.\.(/|$))'; then
    echo "拒绝安装：压缩包里有绝对路径或 .. 条目" >&2
    exit 1
  fi
  tar -xjf "$DOWNLOAD_TMP/model.tar.bz2" -C "$DOWNLOAD_TMP"
  EXTRACTED="$(find "$DOWNLOAD_TMP" -maxdepth 1 -type d -name 'sherpa-onnx-sense-voice-*' -print -quit)"
  if [ -z "$EXTRACTED" ] || [ ! -f "$EXTRACTED/model.int8.onnx" ] || [ ! -f "$EXTRACTED/tokens.txt" ]; then
    echo "压缩包里没找到期望的 model.int8.onnx / tokens.txt（发布格式可能变了）" >&2
    exit 1
  fi

  ACTUAL_MODEL_SHA256=$(sha256 "$EXTRACTED/model.int8.onnx" | cut -d' ' -f1)
  log "sha256(model.int8.onnx) = $ACTUAL_MODEL_SHA256"

  # 完整性校验：模型文件
  if [ -n "$EXPECTED_MODEL_SHA256" ]; then
    if [ "$ACTUAL_MODEL_SHA256" != "$EXPECTED_MODEL_SHA256" ]; then
      echo "校验失败：model.int8.onnx sha256 不匹配（期望 ${EXPECTED_MODEL_SHA256}，实际 ${ACTUAL_MODEL_SHA256}）" >&2
      exit 1
    fi
    log "model.int8.onnx sha256 校验通过"
  elif [ "$INSECURE_SKIP_VERIFY" -eq 1 ]; then
    echo "⚠️  未校验：EXPECTED_MODEL_SHA256 为空，已按 --insecure-skip-verify 跳过模型文件校验。" >&2
    echo "   把上面的 sha256(model.int8.onnx) 填进 EXPECTED_MODEL_SHA256 并注明来源与日期。" >&2
    UNVERIFIED=1
  else
    echo "拒绝安装：EXPECTED_MODEL_SHA256 为空，无法校验解压出的模型文件。" >&2
    echo "本次 sha256(model.int8.onnx) = $ACTUAL_MODEL_SHA256" >&2
    echo "把该值填进脚本的 EXPECTED_MODEL_SHA256 后重跑；确实要先装再看请显式加 --insecure-skip-verify。" >&2
    exit 1
  fi

  rm -rf "$MODEL_DIR"
  mkdir -p "$(dirname "$MODEL_DIR")"
  mv "$EXTRACTED" "$MODEL_DIR"
  rm -rf "$DOWNLOAD_TMP"
  trap - EXIT
fi

# 模型不是凭据（voice_sensevoice 的探测只查存在性），目录/文件按普通可读权限即可；
# 以 root 装时必须 chown 给服务用户，否则 systemd 里 User=jarvis 的网关读不到模型。
chmod 755 "$(dirname "$MODEL_DIR")" 2>/dev/null || true
chmod 755 "$MODEL_DIR"
chmod 644 "$MODEL_DIR"/*.onnx "$MODEL_DIR"/*.txt 2>/dev/null || true
if [ -d "$MODEL_DIR/test_wavs" ]; then
  chmod 755 "$MODEL_DIR/test_wavs"
  chmod 644 "$MODEL_DIR/test_wavs"/* 2>/dev/null || true
fi
if [ "$(id -u)" -eq 0 ] && id "$SERVICE_USER" >/dev/null 2>&1; then
  chown -R "$SERVICE_USER:$SERVICE_USER" "$(dirname "$MODEL_DIR")"
  log "已把模型目录 chown 给服务用户：$SERVICE_USER"
fi

log "sha256(model.int8.onnx) = $(sha256 "$MODEL_DIR/model.int8.onnx" | cut -d' ' -f1)"
log "sha256(tokens.txt)      = $(sha256 "$MODEL_DIR/tokens.txt" | cut -d' ' -f1)"

# -- 3. 自检：起一次常驻 worker，喂一段音频，确认协议/模型能跑 ----------------------
if [ "$SKIP_SELFTEST" -eq 1 ]; then
  log "跳过自检（--skip-selftest）"
else
  SELFTEST_WAV="$SAMPLE_PATH"
  GENERATED=0
  if [ -z "$SELFTEST_WAV" ] && [ -f "$MODEL_DIR/test_wavs/zh.wav" ]; then
    # 官方包里自带的真实中文录音，比合成音调有意义得多：能验证「模型真的能识别出字」，
    # 而不只是「协议跑通了」。合成音调在 SenseVoice 上只会得到空串或乱码。
    SELFTEST_WAV="$MODEL_DIR/test_wavs/zh.wav"
    log "自检用模型包自带的中文样例：$SELFTEST_WAV"
  fi
  if [ -z "$SELFTEST_WAV" ]; then
    SELFTEST_WAV="$(mktemp "${TMPDIR:-/tmp}/jarvis-sensevoice-selftest.XXXXXX.wav")"
    GENERATED=1
    log "没有传 --sample，生成一段合成测试音频（静音+音调，只验证协议/模型能跑，不代表识别准确率）"
    "$VENV_PYTHON" - "$SELFTEST_WAV" <<'PYEOF'
import math, struct, sys, wave

path = sys.argv[1]
rate = 16000
seconds = 1.0
n = int(rate * seconds)
samples = [int(4000 * math.sin(2 * math.pi * 220.0 * i / rate)) for i in range(n)]
with wave.open(path, "wb") as handle:
    handle.setnchannels(1)
    handle.setsampwidth(2)
    handle.setframerate(rate)
    handle.writeframes(struct.pack("<" + "h" * n, *samples))
PYEOF
  fi

  # set -e 会让自检失败时脚本立刻退出、STATUS 永远读不到；这里显式关掉再取退出码。
  set +e
  SENSEVOICE_SELFTEST_WORKER="$WORKER_SCRIPT" SENSEVOICE_SELFTEST_MODEL_DIR="$MODEL_DIR" \
  SENSEVOICE_SELFTEST_WAV="$SELFTEST_WAV" "$VENV_PYTHON" - <<'PYEOF'
# Install-time self-test: spawns sensevoice_worker.py for exactly one
# recognition request over its real stdio protocol (the same one
# voice/voice_sensevoice.py's SenseVoiceWorkerClient speaks at runtime),
# and reports whether the model loaded and produced a response. Reads
# happen with an overall timeout rather than a bare blocking read, so a
# worker wedged mid-model-load fails this self-test with a clear message
# and nonzero exit instead of hanging the installer forever.
from __future__ import annotations

import json
import os
import queue
import struct
import subprocess
import sys
import threading
import wave

SELFTEST_TIMEOUT_S = 60.0


def _read_frame(stdout):
    header_len_bytes = stdout.read(4)
    if len(header_len_bytes) != 4:
        raise RuntimeError("sensevoice_worker closed its stdout before responding")
    (header_len,) = struct.unpack(">I", header_len_bytes)
    header = json.loads(stdout.read(header_len).decode("utf-8"))
    if not isinstance(header, dict):
        raise RuntimeError("sensevoice_worker sent a non-object header")
    return header


def _read_frame_with_timeout(stdout, timeout_s):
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
        raise TimeoutError(
            f"sensevoice_worker 在 {timeout_s:.0f}s 内没有响应（可能卡在模型加载）"
        ) from exc
    if isinstance(item, BaseException):
        raise item
    return item


def main() -> int:
    worker = os.environ["SENSEVOICE_SELFTEST_WORKER"]
    model_dir = os.environ["SENSEVOICE_SELFTEST_MODEL_DIR"]
    wav_path = os.environ["SENSEVOICE_SELFTEST_WAV"]

    with wave.open(wav_path, "rb") as handle:
        if handle.getframerate() != 16000 or handle.getnchannels() != 1:
            print("自检音频必须是 16kHz 单声道 WAV", file=sys.stderr)
            return 1
        pcm = handle.readframes(handle.getnframes())

    proc = subprocess.Popen(
        [sys.executable, worker, "--model-dir", model_dir],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None and proc.stdout is not None

    error: str | None = None
    header: dict | None = None
    try:
        first_header = _read_frame_with_timeout(proc.stdout, SELFTEST_TIMEOUT_S)
        if not first_header.get("ok"):
            error = f"sensevoice_worker 加载模型失败：{first_header!r}"
        elif not first_header.get("ready"):
            error = f"sensevoice_worker 的第一帧既不是 ready 帧也不是失败帧：{first_header!r}"
        else:
            request = json.dumps({"id": 1, "sample_rate": 16000, "bytes": len(pcm)}).encode("utf-8")
            proc.stdin.write(struct.pack(">I", len(request)) + request + pcm)
            proc.stdin.flush()
            header = _read_frame_with_timeout(proc.stdout, SELFTEST_TIMEOUT_S)
    except TimeoutError as exc:
        error = str(exc)
    except Exception as exc:
        error = f"读取 sensevoice_worker 响应失败：{exc!r}"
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
        print(f"sensevoice_worker reported failure: {header!r}\n{stderr[:800]}", file=sys.stderr)
        return 1

    print(f"自检成功：worker 加载模型并返回了识别结果（语言={header.get('language')!r}，"
          f"情绪={header.get('emotion')!r}，声音事件={header.get('events')!r}）。")
    print(f"  识别文本：{header.get('text')!r}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
PYEOF
  STATUS=$?
  set -e
  if [ "$GENERATED" -eq 1 ]; then
    rm -f "$SELFTEST_WAV"
  fi
  if [ "$STATUS" -ne 0 ]; then
    exit "$STATUS"
  fi
fi

log "完成。voice_config.json 的 asr_fallback 默认就是 \"sensevoice\"，网关下次启动会探测到并记一条"
log "  asr_fallback engine=sensevoice status=ready|missing reason=… 日志。"
log "想用 Sir 自己的录音验证真实识别效果：先用手机/Mac 录一段 16kHz 单声道 WAV，再跑："
log "  scripts/install_sensevoice.sh --sample ~/Desktop/my-voice.wav"
if [ "$UNVERIFIED" -eq 1 ]; then
  echo "⚠️  本次安装的文件未经 sha256 校验（--insecure-skip-verify）。请核实来源后再使用。" >&2
fi
