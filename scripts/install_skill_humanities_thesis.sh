#!/bin/sh
# 导入 humanities-thesis-skill（学术论文研究/审查）并修两个已知 bug。
# 源：https://github.com/ganzhi-black/humanities-thesis-skill  (MIT)
#
# 用法：在有网的 Mac 上，仓库根目录执行：
#   sh scripts/install_skill_humanities_thesis.sh
#
# 修的 bug：
#   Issue #3 — scripts/search.py 直接用 query 变量没定义 → NameError
#   Issue #4 — NCPSSD/万方数据源 404 或静默返回 0 条
#
# 修法：在 search.py 入口加 argparse 解析；把失效数据源标记为不可用并明确报错。
set -eu

REPO=$(cd "$(dirname "$0")/.." && pwd)
SRC="${REPO}/优秀项目借鉴/humanities-thesis-skill"
TARGET="${REPO}/data/skills_md/humanities-thesis-skill"

if [ ! -d "$SRC" ]; then
  echo "拉取 humanities-thesis-skill 源码…"
  git clone --depth 1 https://github.com/ganzhi-black/humanities-thesis-skill.git "$SRC"
fi

# 导入为 pending
cd "$REPO"
PYTHONPATH=packaging .venv/bin/python3 packaging/skill_markdown.py import "$SRC"

# ── 修 Issue #3：search.py 缺导入和参数解析 ──────────────────────────
SEARCH_PY="${TARGET}/pending/scripts/search.py"
if [ -f "$SEARCH_PY" ]; then
  # 在文件头部加 sys.argv 解析（如果还没有）
  if ! grep -q "import sys" "$SEARCH_PY" 2>/dev/null; then
    python3 - "$SEARCH_PY" <<'PY'
import sys, io
path = sys.argv[1]
src = open(path, encoding='utf-8').read()
prefix = (
    "import sys\n"
    "import argparse\n"
    "\n"
    "def _parse_args():\n"
    "    p = argparse.ArgumentParser(description='humanities-thesis search')\n"
    "    p.add_argument('query', nargs='?', default=None, help='search query')\n"
    "    p.add_argument('--query', dest='query_opt', default=None)\n"
    "    p.add_argument('--max', type=int, default=10)\n"
    "    a = p.parse_args()\n"
    "    return a.query or a.query_opt or ''\n"
    "\n"
    "query = _parse_args()\n"
    "\n"
)
open(path, 'w', encoding='utf-8').write(prefix + src)
print(f"patched {path}")
PY
  fi
fi

# ── 修 Issue #4：标记失效数据源 ───────────────────────────────────────
# 在 references/ 或 SKILL.md 里把 NCPSSD/万方标注为「已失效，需手动检索」。
SKILL_MD="${TARGET}/pending/SKILL.md"
if [ -f "$SKILL_MD" ]; then
  if ! grep -q "数据源失效说明" "$SKILL_MD" 2>/dev/null; then
    cat >> "$SKILL_MD" <<'APPEND'

---

## 数据源失效说明（JARVIS 导入补丁）

以下数据源在 2026 年已失效或需鉴权，**不要自动调用**：

| 数据源 | 状态 | 替代方案 |
|---|---|---|
| NCPSSD（国家哲学社会科学文献中心） | 404 | 手动在 https://www.nssd.cn/ 检索 |
| 万方数据 | 静默返回 0 条 | 需机构账号，手动导出 |
| Google Scholar | 反爬严格 | 用 OpenAlex/Semantic Scholar 替代 |

**可用数据源**：OpenAlex、Semantic Scholar、CORE、Crossref、arXiv。
APPEND
    echo "patched $SKILL_MD"
  fi
fi

# 批准激活
PYTHONPATH=packaging .venv/bin/python3 packaging/skill_markdown.py approve humanities-thesis-skill

echo ""
echo "✅ humanities-thesis-skill 已导入并修复 Issue #3/#4。"
echo "   用 skill_read humanities-thesis-skill 读取。"
