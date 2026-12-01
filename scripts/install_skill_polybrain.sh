#!/bin/sh
# 导入 PolyBrain（多模型分工编排）作为 JARVIS 技能。
# 源：https://github.com/mosesman831/PolyBrain  (MIT)
#
# PolyBrain 把一个目标拆成子任务，分给不同模型角色（研究员/构建者/审查员），
# 并行执行后合成输出并验证每条声明都有引用支撑。
# 它是 Hermes Agent 的 SKILL.md 技能，JARVIS 的技能系统兼容这个格式。
#
# 用法：在有网的 Mac 上，仓库根目录执行：
#   sh scripts/install_skill_polybrain.sh
set -eu

REPO=$(cd "$(dirname "$0")/.." && pwd)
SRC="${REPO}/优秀项目借鉴/PolyBrain"

if [ ! -d "$SRC" ]; then
  echo "拉取 PolyBrain 源码…"
  git clone --depth 1 https://github.com/mosesman831/PolyBrain.git "$SRC"
fi

cd "$REPO"
PYTHONPATH=packaging .venv/bin/python3 packaging/skill_markdown.py import "$SRC"
PYTHONPATH=packaging .venv/bin/python3 packaging/skill_markdown.py approve PolyBrain

echo ""
echo "✅ PolyBrain 已导入。"
echo "   用 skill_read PolyBrain 读取编排协议。"
echo "   配置多模型路由见 ~/.jarvis/config.json 的 fallbacks 字段。"
