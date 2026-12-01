#!/usr/bin/env bash
# 装 SetFit（少样本分类）和 Chronos（时序预测）学习依赖到引擎 venv。
# 幂等：能 import 的包不会重装；已有的模型权重目录不会重下。
#
# 依赖：packaging/requirements-learning.txt 里的哈希必须已填写真实值，否则
# 安装会被 pip --require-hashes 拒绝。用 --allow-unhashed 可绕过（打印警告）。
#
# 用法：
#   scripts/install_learning.sh                  # 装依赖，不下模型
#   scripts/install_learning.sh --download-models # 装依赖 + 下载默认模型权重
#   scripts/install_learning.sh --allow-unhashed  # 跳过哈希校验（首次引导用）
#
# 环境变量：
#   JARVIS_VENV_PYTHON       引擎 venv 的 python3（默认 .venv/bin/python3）
#   JARVIS_SETFIT_BACKBONE   SetFit 骨干模型 ID（默认 sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2）
#   JARVIS_CHRONOS_MODEL     Chronos 模型 ID（默认 amazon/chronos-bolt-tiny）
#
# 许可说明（未在离线环境验证，部署前须人工核对）：
#   setfit               Apache-2.0
#   chronos-forecasting  Apache-2.0
#   Amazon Chronos 权重  HuggingFace model card 条款（需单独核对）

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV_PYTHON="${JARVIS_VENV_PYTHON:-$REPO_ROOT/.venv/bin/python3}"
REQUIREMENTS="$REPO_ROOT/packaging/requirements-learning.txt"

DOWNLOAD_MODELS=0
ALLOW_UNHASHED=0

while [ $# -gt 0 ]; do
  case "$1" in
    --download-models)
      DOWNLOAD_MODELS=1
      shift
      ;;
    --allow-unhashed)
      ALLOW_UNHASHED=1
      shift
      ;;
    -h|--help)
      sed -n '2,14p' "$0"
      exit 0
      ;;
    *)
      echo "未知参数：$1（--help 看用法）" >&2
      exit 1
      ;;
  esac
done

log() { printf '[install_learning] %s\n' "$1"; }

if [ ! -x "$VENV_PYTHON" ]; then
  echo "找不到 ${VENV_PYTHON}；先在仓库根目录运行 uv sync --extra runtime（或传 JARVIS_VENV_PYTHON 指向可用的 python3）" >&2
  exit 1
fi

# --- 检查 requirements-learning.txt 是否含未填写的占位哈希 ---
if grep -q 'FILL_HASH_BEFORE_INSTALL' "$REQUIREMENTS"; then
  if [ "$ALLOW_UNHASHED" -eq 1 ]; then
    echo "⚠️  requirements-learning.txt 含未填写哈希（FILL_HASH_BEFORE_INSTALL）。" >&2
    echo "   已按 --allow-unhashed 继续；此安装未经完整性校验，不推荐用于生产。" >&2
    echo "   填写方法：" >&2
    echo "     pip download setfit==0.9.0 chronos-forecasting==1.4.0 --no-deps -d /tmp/pkgs" >&2
    echo "     sha256sum /tmp/pkgs/*.whl" >&2
    echo "   然后将哈希填入 packaging/requirements-learning.txt 并注明来源 URL 与计算日期。" >&2
  else
    echo "拒绝安装：packaging/requirements-learning.txt 中含占位哈希（FILL_HASH_BEFORE_INSTALL）。" >&2
    echo "请先填入真实 sha256 哈希（见文件内注释），或使用 --allow-unhashed 明确跳过校验。" >&2
    exit 1
  fi
fi

# --- 1. 安装 Python 依赖 ---
if "$VENV_PYTHON" -c 'import setfit, chronos' >/dev/null 2>&1; then
  log "setfit 和 chronos 已可用：$VENV_PYTHON"
else
  if [ "$ALLOW_UNHASHED" -eq 1 ]; then
    log "安装 setfit 和 chronos-forecasting（无哈希校验）"
    "$VENV_PYTHON" -m pip install setfit chronos-forecasting
  else
    log "安装 setfit 和 chronos-forecasting（--require-hashes）"
    "$VENV_PYTHON" -m pip install --require-hashes -r "$REQUIREMENTS"
  fi
  "$VENV_PYTHON" -c 'import setfit' >/dev/null 2>&1 || {
    echo "装完后 import setfit 仍失败；当前平台/架构可能没有对应 wheel" >&2
    exit 1
  }
  "$VENV_PYTHON" -c 'import chronos' >/dev/null 2>&1 || {
    echo "装完后 import chronos 仍失败；当前平台/架构可能没有对应 wheel" >&2
    exit 1
  }
fi

# --- 2. 可选：下载模型权重（需要网络）---
if [ "$DOWNLOAD_MODELS" -eq 1 ]; then
  SETFIT_BACKBONE="${JARVIS_SETFIT_BACKBONE:-sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2}"
  CHRONOS_MODEL="${JARVIS_CHRONOS_MODEL:-amazon/chronos-bolt-tiny}"
  log "下载 SetFit 骨干权重：$SETFIT_BACKBONE"
  "$VENV_PYTHON" - <<PYEOF
from setfit import SetFitModel
SetFitModel.from_pretrained("$SETFIT_BACKBONE", local_files_only=False)
print("SetFit 骨干权重已缓存")
PYEOF
  log "下载 Chronos 权重：$CHRONOS_MODEL"
  "$VENV_PYTHON" - <<PYEOF
try:
    from chronos import ChronosBoltPipeline as P
except ImportError:
    from chronos import BaseChronosPipeline as P
P.from_pretrained("$CHRONOS_MODEL", local_files_only=False)
print("Chronos 权重已缓存")
PYEOF
else
  log "跳过模型权重下载（传 --download-models 下载；首次 train_setfit/train_chronos 时按需拉取，须网络）"
  log "可用 JARVIS_LEARNING_ALLOW_DOWNLOAD=1 在运行时允许自动下载"
fi

# --- 3. 自检：能 import 并实例化就算通过 ---
log "自检 SetFit 和 Chronos 导入"
"$VENV_PYTHON" - <<PYEOF
import setfit
import chronos
print(f"setfit {setfit.__version__}  chronos OK")
PYEOF

log "完成。用 learning_eval.py train --task dialogue_intent 触发实际训练（需 >= 200 条带 outcome 的样本）。"
