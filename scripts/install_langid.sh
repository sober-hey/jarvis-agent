#!/usr/bin/env bash
# 为语种识别安装 fast-langdetect（FastText lid.176）到语音网关的独立 venv，
# 用于 voice/voice_langid.py 的影子对比实验（decision table #6）。
#
# 幂等：库已安装则跳过；不联网下载模型（模型在首次 detect() 时按需自动下载到
# ~/.cache/fast_langdetect，或 /tmp/fasttext-langdetect，取决于库版本）。
#
# 用法：
#   scripts/install_langid.sh                   # 装库、自检
#   scripts/install_langid.sh --allow-unhashed  # 允许无哈希安装（不推荐，仅离线调试用）
#   scripts/install_langid.sh --skip-selftest   # 跳过自检
#
# 环境变量：
#   JARVIS_LANGID_PYTHON  目标 python3（默认与 piper-venv 隔离；推荐传主 .venv/bin/python3）
#   JARVIS_PIPER_VENV     读 piper-venv 路径（默认 ~/.jarvis/piper-venv）
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REQS="$REPO_ROOT/voice/requirements-langid.txt"

PIPER_VENV="${JARVIS_PIPER_VENV:-$HOME/.jarvis/piper-venv}"
# Default: reuse the piper-venv so both Piper and langdetect share one Python
LANGID_PYTHON="${JARVIS_LANGID_PYTHON:-$PIPER_VENV/bin/python3}"

ALLOW_UNHASHED=0
SKIP_SELFTEST=0

while [ $# -gt 0 ]; do
  case "$1" in
    --allow-unhashed)
      ALLOW_UNHASHED=1
      shift
      ;;
    --skip-selftest)
      SKIP_SELFTEST=1
      shift
      ;;
    -h|--help)
      sed -n '2,16p' "$0"
      exit 0
      ;;
    *)
      echo "未知参数：$1（--help 看用法）" >&2
      exit 1
      ;;
  esac
done

log() { printf '[install_langid] %s\n' "$1"; }

# -- 0. 检查 requirements 文件是否有哈希 ------------------------------------
if [ "$ALLOW_UNHASHED" -eq 0 ]; then
  if ! grep -q -- '--hash=' "$REQS" 2>/dev/null; then
    echo "错误：$REQS 里没有 --hash= 行。" >&2
    echo "" >&2
    echo "安全做法：在联网机器上运行下面的命令，把哈希填回 ${REQS}：" >&2
    echo "  pip download --no-deps fast-langdetect==1.0.1 -d /tmp/langid-dl" >&2
    echo "  pip hash /tmp/langid-dl/fast_langdetect-*.whl" >&2
    echo "" >&2
    echo "如果只是离线调试，可加 --allow-unhashed 跳过此检查（不推荐用于生产）。" >&2
    exit 1
  fi
fi

# -- 1. 检查目标 Python 是否可用 --------------------------------------------
if [ ! -x "$LANGID_PYTHON" ]; then
  echo "错误：找不到可执行的 Python：$LANGID_PYTHON" >&2
  echo "提示：先运行 scripts/install_piper_voice.sh 建 piper-venv，或设置 JARVIS_LANGID_PYTHON。" >&2
  exit 1
fi

# -- 2. 安装 fast-langdetect ------------------------------------------------
if "$LANGID_PYTHON" -c 'import fast_langdetect' >/dev/null 2>&1; then
  log "fast-langdetect 已安装，跳过"
else
  log "安装 fast-langdetect 到 $LANGID_PYTHON"
  if [ "$ALLOW_UNHASHED" -eq 1 ]; then
    # 无哈希路径：直接从 requirements 文件安装（不传 --require-hashes）
    "$LANGID_PYTHON" -m pip install --quiet -r "$REQS"
  else
    "$LANGID_PYTHON" -m pip install --quiet --require-hashes -r "$REQS"
  fi
  log "安装完成"
fi

# -- 3. 自检 ----------------------------------------------------------------
if [ "$SKIP_SELFTEST" -eq 1 ]; then
  log "跳过自检（--skip-selftest）"
  exit 0
fi

log "自检：detect('你好') / detect('hello')"
"$LANGID_PYTHON" - <<'PYEOF'
from __future__ import annotations
import sys
try:
    from voice_langid import FastLangDetector
except ImportError:
    # Run from repo root via PYTHONPATH; fall back to direct import
    import os, pathlib
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "voice")
                    if hasattr(__file__, '__file__') else "voice")
    from voice_langid import FastLangDetector

det = FastLangDetector()
if not det.available:
    print("fast_langdetect unavailable (import failed) — self-test incomplete", file=sys.stderr)
    sys.exit(1)

for text in ("你好", "hello"):
    label, conf = det.detect(text)
    print(f"detect({text!r}) -> label={label!r} confidence={conf}")
PYEOF

log "完成。设 JARVIS_LANGID_MODE=shadow（默认）开启影子对比，mode=on 切换到候选决策。"
