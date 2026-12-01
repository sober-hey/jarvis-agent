#!/bin/bash
if [ "$(uname -s)" = "Darwin" ]; then
  printf '%s\n' "unsupported on macOS: requires Linux deployment/maintenance; use local supervisor" >&2
  exit 78
fi
# JARVIS 守护健康看门狗：心跳过期或服务掉线就自动拉起；连续失败则回滚到上一个健康提交。
# 由 systemd timer（每分钟）调用，不常驻。
set -uo pipefail

# Linux-only：非 Linux 一律在**任何副作用之前**拒绝（78 = EX_CONFIG）。
# 这些脚本假定 systemd / /var/lib/jarvis / jarvis 用户存在；在 macOS 上跑下去
# 只会半路报 unbound variable 或真的去动目录（2026-11-25 实测 watchdog 会跑满 5 秒）。
if [ "$(uname -s)" != "Linux" ]; then
  echo "refusing: $(basename "$0") requires Linux (found $(uname -s))" >&2
  exit 78
fi

DATA=/var/lib/jarvis/loop-data
STATE=/var/lib/jarvis/.watchdog-state.json
STALE_SECONDS=300          # 心跳超过 5 分钟没更新算异常
FAIL_ROLLBACK_THRESHOLD=3  # 连续 3 次拉起仍不健康 → 回滚
LOG_TAG=jarvis-watchdog

log() { logger -t "$LOG_TAG" "$*"; echo "$(date '+%F %T') $*"; }

now=$(date +%s)
fail=0
rollback_stage=0
if [ -f "$STATE" ]; then
  fail=$(python3 -c "import json;print(int(json.load(open('$STATE')).get('fail',0)))" 2>/dev/null || echo 0)
  rollback_stage=$(python3 -c "import json;print(int(json.load(open('$STATE')).get('stage',0)))" 2>/dev/null || echo 0)
fi

healthy=1
if ! systemctl is-active --quiet jarvis-daemon; then healthy=0; log "jarvis-daemon 未运行"; fi
if [ "$healthy" = 1 ] && [ -f "$DATA/daemon.heartbeat" ]; then
  mtime=$(stat -c %Y "$DATA/daemon.heartbeat")
  age=$((now - mtime))
  if [ "$age" -gt "$STALE_SECONDS" ]; then healthy=0; log "心跳已 $age 秒未更新（阈值 ${STALE_SECONDS}）"; fi
elif [ "$healthy" = 1 ]; then
  healthy=0; log "缺少心跳文件"
fi

# 认知连续失败：心跳在跳但模型调用一直失败。不告警（Sir 2026-10-26 令），交给自愈脚本；
# 自愈在独立的 systemd 临时单元里跑，同一时间只一个，两次之间至少隔 1 小时。
COGNITION_HEAL_AT=6
# think_schedule (Sir 2026-10-30): the round count is no longer a proxy for
# "recently broken" -- rounds may be hours apart on purpose, so 6 consecutive
# failures would take days to accrue. The heartbeat carries the real signal:
# how far past its own due time the next round is (grace already subtracted).
COGNITION_HEAL_OVERDUE=300
HEAL_STAMP=/var/lib/jarvis/.selfheal-last
if [ "$healthy" = 1 ]; then
  cf=$(python3.11 -c "import json;print(json.load(open('$DATA/daemon.heartbeat')).get('cognition',{}).get('consecutive_failures',0))" 2>/dev/null || echo 0)
  od=$(python3.11 -c "import json;print(int((json.load(open('$DATA/daemon.heartbeat')).get('think_schedule') or {}).get('overdue_seconds') or 0))" 2>/dev/null || echo 0)
  if { [ "$cf" -ge "$COGNITION_HEAL_AT" ] || [ "$od" -gt "$COGNITION_HEAL_OVERDUE" ]; } && ! systemctl is-active --quiet jarvis-selfheal; then
    last=$(stat -c %Y "$HEAL_STAMP" 2>/dev/null || echo 0)
    if [ $((now - last)) -ge 3600 ]; then
      touch "$HEAL_STAMP"
      log "认知连续失败 $cf 次、超时未想 $od 秒，启动自愈"
      systemctl reset-failed jarvis-selfheal >/dev/null 2>&1 || true
      systemd-run --unit=jarvis-selfheal --property=RuntimeMaxSec=1800 /opt/jarvis/scripts/jarvis_selfheal.sh >/dev/null 2>&1 || log "自愈启动失败"
    fi
  fi
fi

if [ "$healthy" = 1 ]; then
  [ "$fail" != 0 ] && { fail=0; printf '{"fail":0,"stage":%s}\n' "$rollback_stage" > "$STATE"; }
  exit 0
fi

fail=$((fail + 1))
log "第 $fail 次尝试拉起（回滚档位 ${rollback_stage}）"
systemctl restart jarvis-daemon
sleep 45
if systemctl is-active --quiet jarvis-daemon; then
  m=$(stat -c %Y "$DATA/daemon.heartbeat" 2>/dev/null || echo 0)
  if [ $(( $(date +%s) - m )) -lt $STALE_SECONDS ]; then
    log "已恢复，心跳正常"
    printf '{"fail":0,"stage":%s}\n' "$rollback_stage" > "$STATE"
    exit 0
  fi
fi

if [ "$fail" -ge "$FAIL_ROLLBACK_THRESHOLD" ]; then
  # 依次尝试：上一提交 → 上一个 git tag → 最近一次部署前的 bundle 里的 HEAD
  log "连续失败 $fail 次，开始回滚（档位 ${rollback_stage}）"
  cd /opt/jarvis || exit 1
  prev=$(git rev-parse HEAD~1 2>/dev/null || true)
  if [ -n "$prev" ] && [ "$(git rev-parse HEAD)" != "$prev" ]; then
    log "回滚到 $prev"
    git -c user.name=watchdog -c user.email=watchdog@local revert --no-edit -m 1 "$(git rev-parse HEAD)" >/dev/null 2>&1 \
      || { git reset --hard "$prev" >/dev/null 2>&1; }
  else
    log "没有可回滚的上游提交"
  fi
  systemctl restart jarvis-daemon
  printf '{"fail":0,"stage":1}\n' > "$STATE"
  log "回滚完成，等待人工确认"
  exit 2
fi

printf '{"fail":%d,"stage":%s}\n' "$fail" "$rollback_stage" > "$STATE"
exit 1
