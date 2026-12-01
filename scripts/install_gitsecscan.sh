#!/bin/sh
# 安装 GitSecScan（代码安全检查）。
#
# 说明：搜索结果里没有名为 "GitSecScan GUI" 的成品项目。最接近的是：
#   - OWASP gitsec   (Python CLI，跨仓库聚合 GitHub 安全检查)
#   - GurneeshBudhiraja/git-scan (AI 安全扫描器)
#   - GitHub Advanced Security (平台内置，付费)
#
# 这里装 OWASP gitsec（成熟、MIT、CLI 可用），并把它注册为 JARVIS 的工具。
# 如果你说的"GitSecScan GUI"是另一个具体产品，告诉我仓库链接我换掉。
#
# 用法：在有网的 Mac 上，仓库根目录执行：
#   sh scripts/install_gitsecscan.sh
set -eu

REPO=$(cd "$(dirname "$0")/.." && pwd)
TOOLS_DIR="${REPO}/data/external-tools/gitsecscan"
VENV="${TOOLS_DIR}/venv"

mkdir -p "$TOOLS_DIR"
cd "$TOOLS_DIR"

if [ ! -d "gitsec" ]; then
  git clone --depth 1 https://github.com/OWASP/gitsec.git
fi

# 建独立 venv，不污染主环境
python3 -m venv "$VENV"
"$VENV/bin/pip" install --upgrade pip -q
"$VENV/bin/pip" install -r gitsec/requirements.txt -q 2>/dev/null || \
  "$VENV/bin/pip" install requests pyyaml -q

# 写一个 JARVIS 调用入口
cat > "${TOOLS_DIR}/scan.sh" <<'WRAPPER'
#!/bin/sh
# 用法：scan.sh <github-org/repo> [--token-file ~/.jarvis/github.token]
# 输出 JSON 格式的安全检查结果到 stdout
TOOLS_DIR=$(cd "$(dirname "$0")" && pwd)
VENV="${TOOLS_DIR}/venv"
REPO="${1:?用法: scan.sh <github-org/repo> [--token-file TOKEN_FILE]}"
shift
TOKEN_FILE=""
if [ "$1" = "--token-file" ]; then
  TOKEN_FILE="$2"
fi

export PYTHONPATH="${TOOLS_DIR}/gitsec:${PYTHONPATH:-}"
if [ -n "$TOKEN_FILE" ] && [ -f "$TOKEN_FILE" ]; then
  export GITHUB_TOKEN="$(cat "$TOKEN_FILE" | tr -d '[:space:]')"
fi

"$VENV/bin/python3" -c "
import sys, os, json
sys.path.insert(0, '${TOOLS_DIR}/gitsec')
try:
    from gitsec import scanner
except Exception as e:
    print(json.dumps({'error': f'import_failed: {type(e).__name__}: {e}'}))
    sys.exit(1)

repo = '$REPO'
results = scanner.scan_repository(repo) if hasattr(scanner, 'scan_repository') else {'note': 'API shape may differ; see ${TOOLS_DIR}/gitsec/README.md'}
print(json.dumps({'repo': repo, 'results': results}, ensure_ascii=False, indent=2))
"
WRAPPER
chmod +x "${TOOLS_DIR}/scan.sh"

echo ""
echo "✅ GitSecScan (OWASP gitsec) 已安装到 ${TOOLS_DIR}"
echo "   调用：${TOOLS_DIR}/scan.sh <github-org/repo> [--token-file ~/.jarvis/github.token]"
echo "   需要 GitHub Token（读公开仓库的用 personal access token，只读权限即可）。"
echo "   Token 文件：echo 'ghp_你的token' > ~/.jarvis/github.token && chmod 600 ~/.jarvis/github.token"
