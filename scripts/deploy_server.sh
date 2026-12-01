#!/bin/bash
if [ "$(uname -s)" = "Darwin" ]; then
  printf '%s\n' "unsupported on macOS: requires Linux deployment/maintenance; use local supervisor" >&2
  exit 78
fi
# JARVIS 服务器端部署 / 更新（在 ECS 上以 root 运行；代码就地在 /opt/jarvis 修改）
# 用法：bash /opt/jarvis/scripts/deploy_server.sh            # 增量：依赖有变才重建，装单元，重启，体检
#       bash /opt/jarvis/scripts/deploy_server.sh --rebuild  # 强制重建两套 Python 环境
# 布局：代码 /opt/jarvis（origin=/srv/jarvis.git）；凭据 /etc/jarvis（0700，jarvis 用户 0600）；
#       数据 /var/lib/jarvis/loop-data；语音侧密钥 /var/lib/jarvis/.jarvis；日志 /var/log/jarvis。
set -euo pipefail
REPO=/opt/jarvis
export PATH=/usr/local/bin:/usr/bin:/bin UV_PYTHON_INSTALL_DIR=/opt/python \
  UV_PYTHON_INSTALL_MIRROR=https://registry.npmmirror.com/-/binary/python-build-standalone \
  UV_HTTP_TIMEOUT=120 UV_HTTP_RETRIES=10 \
  JARVIS_PIP_INDEX=https://mirrors.aliyun.com/pypi/simple/
REBUILD=0; [ "${1:-}" = "--rebuild" ] && REBUILD=1
cd "$REPO"
[ "$(id -u)" = 0 ] || { echo "需要 root"; exit 1; }
id jarvis >/dev/null 2>&1 || useradd --system --home /var/lib/jarvis --shell /sbin/nologin jarvis
install -d -o jarvis -g jarvis -m 0700 /etc/jarvis /var/lib/jarvis/loop-data /var/lib/jarvis/.jarvis
install -d -o jarvis -g jarvis -m 0750 /var/log/jarvis
for f in config.json api.key voice-gateway.token; do
  [ -s /etc/jarvis/$f ] || { echo "缺少 /etc/jarvis/$f"; exit 1; }
done

stamp=/var/lib/jarvis/.deploy-lock-sha
want=$(cat uv.lock components/agent_engine/upstream/uv.lock scripts/build_engine_runtime.sh | sha256sum | cut -d" " -f1)
if [ $REBUILD = 1 ] || [ "$(cat $stamp 2>/dev/null)" != "$want" ] || [ ! -x .venv/bin/python ] || [ ! -x packaging/runtime/engine-venv/bin/python3 ]; then
  echo "== 1/4 重建 Python 环境"
  uv python install 3.12 3.14
  uv sync --locked --no-editable --extra runtime --python 3.12
  UV_BIN=/usr/local/bin/uv sh scripts/build_engine_runtime.sh --force
  echo "$want" > $stamp
else
  echo "== 1/4 依赖未变，跳过重建"
fi

echo "== 2/4 引擎完整性"
(cd packaging && PYTHONPATH=. runtime/engine-venv/bin/python3 -B -c "import engine_entry as E;print(\"vendor files\",E.verify_vendor(None)[\"file_count\"])")
chmod -R o+rX "$REPO" /opt/python

echo "== 3/4 systemd 单元"
install -m644 deploy/systemd/jarvis-daemon.service deploy/systemd/jarvis-voice-gateway.service /etc/systemd/system/
ts=$(tailscale ip -4 2>/dev/null | head -1 || true)
mkdir -p /etc/systemd/system/jarvis-voice-gateway.service.d
if [ -n "$ts" ]; then
  printf "[Service]\nEnvironment=JARVIS_TAILSCALE_HOST=%s\n" "$ts" > /etc/systemd/system/jarvis-voice-gateway.service.d/tailscale.conf
else
  rm -f /etc/systemd/system/jarvis-voice-gateway.service.d/tailscale.conf
  echo "   Tailscale 未登录：语音网关只监听 127.0.0.1"
fi
systemctl daemon-reload

# 凭据模式自检：product_config.read_key 要求 0600 + 当前用户所有，
# 单位 drop-in 会把 --key-file 指到 /etc/jarvis/*.key；模式一漂移（如 0640）
# 守护进程重启即崩、崩溃循环 5 次后单元 failed。部署时先纠正再重启。
for kf in api.key deepseek-official.key deepseek-search.key thought.key; do
  p="/etc/jarvis/$kf"
  [ -f "$p" ] || continue
  m=$(stat -c %a "$p"); o=$(stat -c %U "$p")
  if [ "$m" != "600" ] || [ "$o" != "jarvis" ]; then
    echo "   凭据模式修正：$p $o:$m -> jarvis:600"
    chown jarvis:jarvis "$p"; chmod 600 "$p"
  fi
done
# The voice gateway is optional: restart it only if it is enabled, never re-enable it.
units="jarvis-daemon"
systemctl is-enabled -q jarvis-voice-gateway 2>/dev/null && units="$units jarvis-voice-gateway"
systemctl enable jarvis-daemon >/dev/null 2>&1
systemctl restart $units

echo "== 4/4 体检（等 30 秒）"
sleep 30
systemctl is-active $units
cat /var/lib/jarvis/loop-data/daemon.heartbeat; echo
/usr/sbin/ss -tlnp | grep 8765 || true
