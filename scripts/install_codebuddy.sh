#!/bin/bash
if [ "$(uname -s)" = "Darwin" ]; then
  printf '%s\n' "unsupported on macOS: requires Linux deployment/maintenance; use local supervisor" >&2
  exit 78
fi
# 在服务器上装 CodeBuddy（WorkBuddy）官方 CLI 的独立运行环境。
#
# 装在 /opt/jarvis-cbc（root 所有、jarvis 可执行），不碰 /opt/jarvis 与任何
# jarvis-* 服务。幂等：已经装好同版本就跳过；--force 重装。
#
# 用法（root）：
#   bash scripts/install_codebuddy.sh            # 装/校验
#   bash scripts/install_codebuddy.sh --force    # 强制重装 CLI（不动 node）
#   bash scripts/install_codebuddy.sh --check    # 只检查，不改任何东西（会联网核对）
#
# ── 完整性模型（红队 r5 high）────────────────────────────────────────────────
# 以 root 从 npm 源装包，必须钉死到底装了哪一份字节，否则镜像/DNS/同版本替换就
# 等于给攻击者 root：
#   * CLI 包：版本与 dist.integrity（sha512）**硬编码在本脚本里**，不接受环境变量
#     覆盖。先把 tarball 下到本地，用 openssl（base64 形态）+ sha512sum（hex 形态）
#     两条独立实现交叉校验，再 `npm install <本地 tgz>` —— 装的就是校验过的那份字节。
#   * 依赖：官方包没有随包 lockfile（package.json 只有 @agentclientprotocol/sdk-server
#     与 @openai/agents-core 两条），所以依赖树靠 npm 自带的完整性校验：npm 对每个
#     packument 里的 dist.integrity 逐包验 sha512，任何被篡改的依赖 tarball 都会让
#     安装失败。生产默认源固定为官方 registry.npmjs.org；换镜像必须显式
#     CBC_ALLOW_REGISTRY_OVERRIDE=1，且 CLI 包本身仍按钉死的 sha512 校验。
#   * 装完立刻把「已安装目录」与「tarball 解出来的 package/」逐文件 sha256 对比 ——
#     npm 之后被谁动过、或者装进来的根本不是钉死那份，都在这里暴露。
#   * --check 做同一套核对（另加 registry 元数据 integrity），**不重装**、不写
#     /opt/jarvis-cbc；任何一项过不了就 exit 1。
#
# node 走官方二进制 + 脚本内钉死的 sha256（同样不接受环境覆盖）。
set -euo pipefail

PREFIX=${PREFIX:-/opt/jarvis-cbc}

# ── 钉死常量：改这里必须重新验收，不接受环境变量覆盖 ────────────────────────
NODE_VERSION=24.21.0
NODE_SHA256=fd8e59d5a511510f6a298afb548f18c7d2b1be404d8b4a27d94fbe49f56cb2d6
NODE_BASE=https://nodejs.org/dist
CBC_VERSION=2.161.4
CBC_INTEGRITY='sha512-JBoVzj8rdcpWsgbTlfmsy0TYE61RGHbBlXPoEeWHFbuNCtj0DCAXA9tQ435zJGGUAQmqOI+35Ag35FWNPf4mXg=='
CBC_NAME=@tencent-ai/codebuddy-code
# 官方源；镜像要显式 CBC_ALLOW_REGISTRY_OVERRIDE=1（见文件头）。
NPM_REGISTRY=${NPM_REGISTRY:-https://registry.npmjs.org}

FORCE=0
CHECK_ONLY=0
for arg in "$@"; do
  case "$arg" in
    --force) FORCE=1 ;;
    --check) CHECK_ONLY=1 ;;
    -h|--help) sed -n '2,40p' "$0"; exit 0 ;;
    *) echo "未知参数：$arg" >&2; exit 2 ;;
  esac
done

say() { printf '[install_codebuddy] %s\n' "$*"; }
die() { printf '[install_codebuddy] 失败：%s\n' "$*" >&2; exit 1; }

NODE_DIR="$PREFIX/node-v$NODE_VERSION-linux-x64"
NODE_BIN="$NODE_DIR/bin/node"
NODE_LINK="$PREFIX/node"
CBC_BIN="$PREFIX/bin/codebuddy"
CBC_PKG_DIR="$PREFIX/lib/node_modules/@tencent-ai/codebuddy-code"
NPM_BIN="$NODE_DIR/bin/npm"
CBC_TGZ_NAME="codebuddy-code-$CBC_VERSION.tgz"
CBC_TGZ_URL="$NPM_REGISTRY/@tencent-ai/codebuddy-code/-/$CBC_TGZ_NAME"

if [ "$NPM_REGISTRY" != "https://registry.npmjs.org" ] && [ "${CBC_ALLOW_REGISTRY_OVERRIDE:-0}" != "1" ]; then
  die "NPM_REGISTRY=$NPM_REGISTRY 不是官方源。要换镜像请显式 CBC_ALLOW_REGISTRY_OVERRIDE=1（CLI 包仍按钉死的 sha512 校验）"
fi

node_ok() {
  [ -x "$NODE_BIN" ] || return 1
  [ "$("$NODE_BIN" --version 2>/dev/null)" = "v$NODE_VERSION" ] || return 1
}

cbc_ok() {
  [ -x "$CBC_BIN" ] || return 1
  "$NODE_BIN" "$CBC_BIN" --version 2>/dev/null | tr -d '\r' | grep -qx "$CBC_VERSION"
}

integrity_b64() { printf '%s' "${CBC_INTEGRITY#sha512-}"; }

# tarball 字节必须等于钉死的 sha512：base64（openssl）与 hex（sha512sum）互证。
verify_cbc_tarball() {
  local file=$1 actual_b64 expected_hex actual_hex
  [ -f "$file" ] || { printf '找不到 %s\n' "$file" >&2; return 1; }
  actual_b64=$(openssl dgst -sha512 -binary "$file" | openssl base64 -A) || return 1
  if [ "sha512-$actual_b64" != "$CBC_INTEGRITY" ]; then
    printf 'CLI 包 sha512 不匹配：得到 sha512-%s（钉死 %s）\n' "$actual_b64" "$CBC_INTEGRITY" >&2
    return 1
  fi
  expected_hex=$(integrity_b64 | openssl base64 -d -A 2>/dev/null | od -An -v -tx1 | tr -d ' \n')
  actual_hex=$(sha512sum "$file" | awk '{print $1}')
  if [ -z "$expected_hex" ] || [ "$actual_hex" != "$expected_hex" ]; then
    printf 'sha512 hex 交叉校验不一致：%s vs %s\n' "$actual_hex" "$expected_hex" >&2
    return 1
  fi
  say "CLI 包 sha512 校验通过：$actual_hex"
}

extract_cbc() {
  local file=$1 out=$2
  rm -rf "$out"
  mkdir -p "$out"
  tar -xzf "$file" -C "$out" || { printf '解包 CLI 失败\n' >&2; return 1; }
  [ -d "$out/package" ] || { printf 'CLI 包结构不对（缺 package/）\n' >&2; return 1; }
}

# 已安装目录必须是 tarball 里那份字节 —— 逐文件 sha256 对比。
verify_installed_tree() {
  local src=$1 dst=$2 list count
  [ -d "$dst" ] || { printf '找不到已安装目录：%s\n' "$dst" >&2; return 1; }
  list="$TMP/cbc-files.txt"
  ( cd "$src" && find . -type f -print0 | xargs -0 sha256sum ) > "$list"
  count=$(wc -l < "$list")
  [ "$count" -gt 0 ] || { printf '制品里没有文件\n' >&2; return 1; }
  if ! ( cd "$dst" && sha256sum -c --quiet - < "$list" ); then
    printf '已安装文件与钉死制品不一致：%s\n' "$dst" >&2
    return 1
  fi
  say "安装树校验通过：$count 个文件与钉死制品逐字节一致"
}

# registry 元数据里的 dist.integrity（用已装的 node 解析，避免额外依赖）。
meta_integrity() {
  local url=$1 body
  body=$(curl -fsSL --retry 2 --max-time 60 "$url" 2>/dev/null) || return 1
  printf '%s' "$body" | "$NODE_BIN" -e '
let s = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", (d) => { s += d; }).on("end", () => {
  try {
    const doc = JSON.parse(s);
    process.stdout.write(String((doc.dist && doc.dist.integrity) || ""));
  } catch (err) { process.exit(2); }
});'
}

install_node() {
  local tarball="node-v$NODE_VERSION-linux-x64.tar.xz"
  local url="$NODE_BASE/v$NODE_VERSION/$tarball"
  say "下载 $url"
  curl -fsSL --retry 3 --max-time 600 -o "$TMP/$tarball" "$url" || die "下载 node 失败"
  curl -fsSL --retry 3 --max-time 120 -o "$TMP/SHASUMS256.txt" "$NODE_BASE/v$NODE_VERSION/SHASUMS256.txt" \
    || die "下载 SHASUMS256.txt 失败"
  local expected actual
  expected=$(awk -v f="$tarball" '$2 == f {print $1}' "$TMP/SHASUMS256.txt")
  [ -n "$expected" ] || die "SHASUMS256.txt 里找不到 $tarball"
  [ "$NODE_SHA256" = "$expected" ] || die "脚本内钉住的 sha256 与官方清单不一致（${expected}）"
  actual=$(sha256sum "$TMP/$tarball" | awk '{print $1}')
  [ "$actual" = "$expected" ] || die "node 包 sha256 不匹配：$actual"
  say "sha256 校验通过：$actual"
  rm -rf "$NODE_DIR"
  tar -xJf "$TMP/$tarball" -C "$PREFIX" || die "解包 node 失败"
  [ -x "$NODE_BIN" ] || die "解包后找不到 $NODE_BIN"
  ln -sfn "$NODE_DIR" "$NODE_LINK"
}

install_cbc() {
  local tgz="$TMP/$CBC_TGZ_NAME" unpacked="$TMP/unpacked"
  say "下载 $CBC_TGZ_URL"
  curl -fsSL --retry 3 --max-time 600 -o "$tgz" "$CBC_TGZ_URL" || die "下载 CLI 包失败"
  verify_cbc_tarball "$tgz" || die "CLI 包完整性校验失败，拒绝安装"
  extract_cbc "$tgz" "$unpacked" || die "解包 CLI 失败"
  # 装的就是刚校验过的那份本地 tarball；依赖由 npm 按 registry 的 integrity 校验。
  say "从本地 tarball 安装 $CBC_NAME@${CBC_VERSION}（registry=${NPM_REGISTRY}）"
  "$NPM_BIN" install -g --prefix "$PREFIX" \
    --registry "$NPM_REGISTRY" --no-fund --no-audit --loglevel=error \
    "$tgz" || die "npm 安装失败"
  verify_installed_tree "$unpacked/package" "$CBC_PKG_DIR" || die "安装后字节校验失败"
}

TMP=$(mktemp -d /var/tmp/cbc-install.XXXXXX)
trap 'rm -rf "$TMP"' EXIT

if [ "$CHECK_ONLY" = 1 ]; then
  # 只读核对：不写 $PREFIX，不重装。任何一项过不了就 exit 1。
  status=0
  if node_ok; then say "PASS node 已装：$("$NODE_BIN" --version) @ $NODE_DIR"; else say "FAIL node 未装或版本不符（期望 v${NODE_VERSION}）"; status=1; fi
  if cbc_ok; then say "PASS codebuddy 已装：$("$NODE_BIN" "$CBC_BIN" --version) @ $CBC_BIN"; else say "FAIL codebuddy 未装或版本不符（期望 ${CBC_VERSION}）"; status=1; fi
  for tool in curl openssl sha512sum tar; do
    command -v "$tool" >/dev/null || { say "FAIL 缺 ${tool}，无法核对完整性"; status=1; }
  done
  if [ "$status" = 0 ]; then
    if expected=$(meta_integrity "$NPM_REGISTRY/@tencent-ai%2Fcodebuddy-code/$CBC_VERSION"); then
      if [ "$expected" = "$CBC_INTEGRITY" ]; then
        say "PASS registry 元数据 integrity 与钉死常量一致（${expected}）"
      else
        say "FAIL registry 元数据 integrity=$expected ≠ 钉死 $CBC_INTEGRITY"; status=1
      fi
    else
      say "FAIL 取不到 registry 元数据（无网或源不可用），无法核对"; status=1
    fi
  fi
  if [ "$status" = 0 ]; then
    if curl -fsSL --retry 3 --max-time 600 -o "$TMP/$CBC_TGZ_NAME" "$CBC_TGZ_URL"; then
      if verify_cbc_tarball "$TMP/$CBC_TGZ_NAME" && extract_cbc "$TMP/$CBC_TGZ_NAME" "$TMP/unpacked"; then
        verify_installed_tree "$TMP/unpacked/package" "$CBC_PKG_DIR" || status=1
      else
        say "FAIL CLI 包字节校验/解包失败"; status=1
      fi
    else
      say "FAIL 下载 CLI 包失败，无法核对已装字节"; status=1
    fi
  fi
  ls -ld "$PREFIX" 2>/dev/null || true
  exit "$status"
fi

[ "$(id -u)" = 0 ] || die "需要 root（要写 ${PREFIX}）"
command -v curl >/dev/null || die "缺 curl"
command -v sha256sum >/dev/null || die "缺 sha256sum"
command -v sha512sum >/dev/null || die "缺 sha512sum"
command -v openssl >/dev/null || die "缺 openssl（校验 CLI 包 sha512 用）"
command -v tar >/dev/null || die "缺 tar"

mkdir -p "$PREFIX"
if node_ok; then
  say "node 已是 v${NODE_VERSION}，跳过"
else
  install_node
fi
ln -sfn "$NODE_DIR" "$NODE_LINK"

export PATH="$NODE_DIR/bin:$PATH"
export npm_config_fund=false
export npm_config_audit=false
export npm_config_update_notifier=false

if [ "$FORCE" = 1 ] || ! cbc_ok; then
  install_cbc
else
  say "codebuddy 已是 ${CBC_VERSION}，跳过（--force 可强制重装；--check 可核对字节）"
fi

# 权限：root 拥有，所有人可读可执行（jarvis 要能跑）；不允许组/其他写。
chown -R root:root "$PREFIX"
chmod -R a+rX,go-w "$PREFIX"
for f in "$PREFIX"/bin/*; do [ -f "$f" ] && chmod a+rx "$f"; done

# CLI 的 shebang 是 `#!/usr/bin/env node`，PATH 里没有 node 就跑不起来（实测 rc=127）。
# 在 /usr/local/bin 放软链接；已有同名且不指向本目录的文件一律不覆盖。
link_into_path() {
  local src=$1 name=$2
  local dst="/usr/local/bin/$name"
  if [ -L "$dst" ]; then
    ln -sfn "$src" "$dst"
  elif [ -e "$dst" ]; then
    say "跳过 /usr/local/bin/${name}（已存在且不是软链接，不覆盖）"
  else
    ln -s "$src" "$dst"
  fi
}
link_into_path "$NODE_DIR/bin/node" node
link_into_path "$NODE_DIR/bin/npm" npm
link_into_path "$NODE_DIR/bin/npx" npx
link_into_path "$CBC_BIN" codebuddy
if [ -x "$PREFIX/bin/cbc" ]; then link_into_path "$PREFIX/bin/cbc" cbc; fi

cbc_ok || die "装完仍跑不出 --version（${CBC_BIN}）"
say "完成：node $("$NODE_BIN" --version)  codebuddy $("$NODE_BIN" "$CBC_BIN" --version)"
say "路径：$PREFIX  （可执行：${CBC_BIN}）"
