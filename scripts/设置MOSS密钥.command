#!/bin/zsh
# 双击运行：弹窗填写 MOSS API Key（隐藏输入，只存本机 0600），随后校验一次。
set -u
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PY="$ROOT/.venv/bin/python3"
if [ ! -x "$PY" ]; then
  echo "找不到 Python：$PY"
  read -k 1 "?按任意键关闭…"
  exit 1
fi
"$PY" "$ROOT/code/scripts/set_moss_key.py" --test
echo
read -k 1 "?按任意键关闭…"
