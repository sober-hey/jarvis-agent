#!/usr/bin/env bash
# 装 GLiNER 实体抽取（影子对比 JARVIS 现有 memory distiller 抽取）：
#   装到主 venv（或 --python 指定），可选预下模型到 HF cache，跑一次中英文自检。
#
# 模型：urchade/gliner_multi-v2.1（多语，Apache-2.0）。库 gliner（Apache-2.0）。
# torch 是 gliner 的传递依赖，按平台/CPU-CUDA 不同，不在此锁；
# 首次在有网机器上跑 `pip-compile --generate-hashes packaging/requirements-entities.txt`
# 把全量哈希填回 requirements-entities.txt 再正式部署。本脚本在哈希为空时
# 默认拒绝安装（与 install_sensevoice.sh 一致），用 --allow-unhashed 显式放行。
#
# 用法：
#   scripts/install_gliner.sh                       # 装依赖 + 自检（需先填哈希）
#   scripts/install_gliner.sh --allow-unhashed      # 哈希未填，显式放行（首次引导）
#   scripts/install_gliner.sh --download-model      # 额外把模型预下到 HF cache
#   scripts/install_gliner.sh --skip-selftest       # 跳过中英文自检
#   scripts/install_gliner.sh --python /path/to/python3  # 装到指定解释器
#
# 环境变量：
#   JARVIS_VENV_PYTHON           主 venv 的 python3（默认 .venv/bin/python3）
#   JARVIS_GLINER_LOCAL_ONLY     运行时是否只读本地缓存（默认 1；为 0 才允许联网拉模型）
#
# 完整性校验：requirements-entities.txt 当前只锁 gliner 顶层版本，未带哈希。
# 在有网机器上跑：
#   pip-compile --generate-hashes -o packaging/requirements-entities.lock packaging/requirements-entities.txt
# 然后把 lock 文件提交，本脚本会优先用 .lock 做 --require-hashes 校验。
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV_PYTHON="${JARVIS_VENV_PYTHON:-$REPO_ROOT/.venv/bin/python3}"
GLINER_MODEL="urchade/gliner_multi-v2.1"
REQUIREMENTS="$REPO_ROOT/packaging/requirements-entities.txt"
LOCK_FILE="$REPO_ROOT/packaging/requirements-entities.lock"

ALLOW_UNHASHED=0
DOWNLOAD_MODEL=0
SKIP_SELFTEST=0
PYTHON_OVERRIDE=""

while [ $# -gt 0 ]; do
  case "$1" in
    --allow-unhashed)
      ALLOW_UNHASHED=1
      shift
      ;;
    --download-model)
      DOWNLOAD_MODEL=1
      shift
      ;;
    --skip-selftest)
      SKIP_SELFTEST=1
      shift
      ;;
    --python)
      PYTHON_OVERRIDE="${2:?--python needs a path to a python3}"
      shift 2
      ;;
    -h|--help)
      sed -n '2,25p' "$0"
      exit 0
      ;;
    *)
      echo "未知参数：$1（--help 看用法）" >&2
      exit 1
      ;;
  esac
done

if [ -n "$PYTHON_OVERRIDE" ]; then
  VENV_PYTHON="$PYTHON_OVERRIDE"
fi

log() { printf '[install_gliner] %s\n' "$1"; }

if [ ! -x "$VENV_PYTHON" ]; then
  echo "找不到 ${VENV_PYTHON}；先在仓库根目录跑 uv sync --extra runtime（或传 --python 指向可用 python3）" >&2
  exit 1
fi

# -- 1. 装依赖 --
if "$VENV_PYTHON" -c 'import gliner' >/dev/null 2>&1; then
  log "gliner 已可用：$VENV_PYTHON"
else
  if [ -f "$LOCK_FILE" ]; then
    log "用 $LOCK_FILE 装（--require-hashes）"
    "$VENV_PYTHON" -m pip install --no-deps -r "$LOCK_FILE" --require-hashes
    # 装传递依赖（torch 等）也需要哈希；pip-compile 的 lock 文件已包含全部。
    "$VENV_PYTHON" -m pip install -r "$LOCK_FILE" --require-hashes
  elif [ "$ALLOW_UNHASHED" -eq 1 ]; then
    echo "⚠️  未校验：requirements-entities.lock 不存在，按 --allow-unhashed 跳过哈希校验装 gliner。" >&2
    echo "   装完请在有网机器上跑 pip-compile --generate-hashes 生成 .lock，提交后正式部署。" >&2
    "$VENV_PYTHON" -m pip install -r "$REQUIREMENTS"
  else
    echo "拒绝安装：requirements-entities.lock 不存在，且未传 --allow-unhashed。" >&2
    echo "首次引导请显式加 --allow-unhashed；正式部署先生成 .lock。" >&2
    exit 1
  fi
  "$VENV_PYTHON" -c 'import gliner' >/dev/null 2>&1 || {
    echo "装完后 import gliner 仍失败；检查 torch 是否装上了（平台/架构可能没有对应 wheel）" >&2
    exit 1
  }
fi

# -- 2. 可选预下模型到 HF cache --
if [ "$DOWNLOAD_MODEL" -eq 1 ]; then
  log "预下模型 $GLINER_MODEL 到 HF cache（JARVIS_GLINER_LOCAL_ONLY 默认 1，运行时不再联网）"
  "$VENV_PYTHON" - <<PYEOF
from gliner import GLiNER
GLiNER.from_pretrained("$GLINER_MODEL", local_files_only=False)
print("model cached")
PYEOF
fi

# -- 3. 自检：中英文各一句实体抽取 --
if [ "$SKIP_SELFTEST" -eq 1 ]; then
  log "跳过自检（--skip-selftest）"
else
  log "自检：中英文各一句"
  JARVIS_GLINER_LOCAL_ONLY="${JARVIS_GLINER_LOCAL_ONLY:-1}" "$VENV_PYTHON" - <<'PYEOF'
import os
from gliner import GLiNER

model = GLiNER.from_pretrained("urchade/gliner_multi-v2.1",
                               local_files_only=os.environ.get("JARVIS_GLINER_LOCAL_ONLY", "1") != "0")
labels = ["person", "organization", "location", "date"]
zh = model.predict_entities("张三下周二去北京参加阿里云会议。", labels, threshold=0.5)
en = model.predict_entities("Alice will meet Bob at Google on Monday.", labels, threshold=0.5)
print(f"中文抽取：{zh}")
print(f"英文抽取：{en}")
assert zh, "中文自检没抽到实体（模型可能没装好）"
assert en, "英文自检没抽到实体（模型可能没装好）"
print("自检通过")
PYEOF
fi

log "完成。运行时把 JARVIS_GLINER_MODE=shadow 打开即可在 memory distiller 旁做影子对比；"
log "  对比指标写到 learning.db 的 judgments 表，task=entity_extraction，不含原始文本。"
