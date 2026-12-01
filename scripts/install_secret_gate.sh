#!/bin/sh
# 把密钥闸门装进当前仓库的 .git/hooks（钩子文件不入库，所以用这个脚本复装）。
#
# 装两个钩子，都调 scripts/check_secrets.py --staged：
#   pre-merge-commit  合并进 main 的那一步（git merge 会先跑它，失败则整次合并回滚）
#   pre-commit        直接 commit 的情况
# 只报 文件:行号，不回显内容。
#
# 用法：sh scripts/install_secret_gate.sh [--uninstall]
set -eu

TOP=$(git rev-parse --show-toplevel)
HOOKS="$TOP/.git/hooks"
SCANNER="$TOP/scripts/check_secrets.py"

if [ "${1:-}" = "--uninstall" ]; then
  for h in pre-merge-commit pre-commit; do
    if [ -f "$HOOKS/$h" ] && grep -q "check_secrets.py" "$HOOKS/$h" 2>/dev/null; then
      rm -f "$HOOKS/$h"
      echo "已卸载 $h"
    fi
  done
  exit 0
fi

[ -f "$SCANNER" ] || { echo "找不到 $SCANNER" >&2; exit 1; }
mkdir -p "$HOOKS"

for h in pre-merge-commit pre-commit; do
  cat > "$HOOKS/$h" <<EOF
#!/bin/sh
# 密钥闸门（由 scripts/install_secret_gate.sh 安装，勿手改）。
# 命中即退出 1：合并/提交被拒，stderr 列出 文件:行号。
TOP=\$(git rev-parse --show-toplevel)
exec python3 "\$TOP/scripts/check_secrets.py" --staged
EOF
  chmod +x "$HOOKS/$h"
  echo "已安装 $HOOKS/$h"
done

echo "自检：python3 $SCANNER --all（全仓体检，命中即退出 1）"
