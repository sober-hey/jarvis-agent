#!/bin/bash
if [ "$(uname -s)" = "Darwin" ]; then
  printf '%s\n' "unsupported on macOS: requires Linux deployment/maintenance; use local supervisor" >&2
  exit 78
fi
# iMessage 中继的服务器端入口：只给 Mac 中继用的那把 SSH 钥匙的强制命令（authorized_keys command=）。
# 允许两种调用，其它一律拒绝：
#   pull           取走待发消息（原子移到 inflight，同一条只会被取一次），每条一行 JSON
#   ack <32位hex>  从 stdin 读发送结果 JSON，写回执
set -euo pipefail
SPOOL=/var/lib/jarvis/im-spool
umask 007
cmd=${SSH_ORIGINAL_COMMAND:-}
case "$cmd" in
  pull)
    shopt -s nullglob
    for f in "$SPOOL"/outbox/*.json; do
      name=$(basename "$f")
      if mv -n "$f" "$SPOOL/inflight/$name" 2>/dev/null && [ -f "$SPOOL/inflight/$name" ]; then
        cat "$SPOOL/inflight/$name"; echo
      fi
    done
    ;;
  ack\ *)
    id=${cmd#ack }
    [[ "$id" =~ ^[0-9a-f]{32}$ ]] || { echo "bad id" >&2; exit 2; }
    [ -f "$SPOOL/inflight/$id.json" ] || { echo "not inflight" >&2; exit 3; }
    head -c 8192 > "$SPOOL/receipts/.$id.tmp"
    mv "$SPOOL/receipts/.$id.tmp" "$SPOOL/receipts/$id.json"
    mv "$SPOOL/inflight/$id.json" "$SPOOL/done/$id.json"
    echo ok
    ;;
  *)
    echo "denied" >&2; exit 1 ;;
esac
