#!/bin/bash
if [ "$(uname -s)" = "Darwin" ]; then
  printf '%s\n' "unsupported on macOS: requires Linux deployment/maintenance; use local supervisor" >&2
  exit 78
fi
# JARVIS 自愈：认知连续失败时由看门狗调用（Sir 2026-10-26：不发邮件给我，自己修，修好由 JARVIS 决定要不要告诉我）。
# 第一层：脚本化的已知修复（不调模型）；第二层：修不好就派一次自研修复任务（独立工作树，不碰正在进行的自研）。
# 修复结果交给 JARVIS 本人，由它决定是否给 Sir 发 iMessage。
set -uo pipefail

# Linux-only：非 Linux 一律在**任何副作用之前**拒绝（78 = EX_CONFIG）。
# 这些脚本假定 systemd / /var/lib/jarvis / jarvis 用户存在；在 macOS 上跑下去
# 只会半路报 unbound variable 或真的去动目录（2026-11-25 实测 watchdog 会跑满 5 秒）。
if [ "$(uname -s)" != "Linux" ]; then
  echo "refusing: $(basename "$0") requires Linux (found $(uname -s))" >&2
  exit 78
fi

DATA=/var/lib/jarvis/loop-data
U=/opt/jarvis/components/agent_engine/upstream
INC=/var/lib/jarvis/incidents
STAMP_L2=/var/lib/jarvis/.selfheal-l2-last
L2_COOLDOWN=21600            # 第二层（派自研）6 小时最多一次
TS=$(date +%Y%m%d-%H%M%S)
install -d -o jarvis -g jarvis -m 750 "$INC"
REPORT="$INC/$TS.md"
log() { logger -t jarvis-selfheal "$*"; echo "- $(date '+%H:%M:%S') $*" >> "$REPORT"; }
hb() { python3.11 -c "import json;d=json.load(open('$DATA/daemon.heartbeat'));print(d.get('cognition',{}).get('$1'))" 2>/dev/null; }

[ -n "${SELFHEAL_DRILL:-}" ] && echo "# 【演练】这是 Hermes 安排的自愈演练，故障是人为制造的" > "$REPORT.drill"
echo "# 事故 ${TS}：认知连续失败 $(hb consecutive_failures) 次，最后错误 $(hb last_error_type)" > "$REPORT"
fixed_something=0

# 已知故障 1：引擎完整性（upstream 里混进字节码/文件被改）
if ! (cd /opt/jarvis/packaging && PYTHONPATH=. runtime/engine-venv/bin/python3 -B -c "import engine_entry as E;E.verify_vendor(None)") >/dev/null 2>&1; then
  n=$(find "$U" -name __pycache__ -type d | wc -l)
  find "$U" -name __pycache__ -type d -prune -exec rm -rf {} +
  log "引擎完整性校验失败，清掉 $n 个 __pycache__ 目录"
  fixed_something=1
fi
# 已知故障 2：磁盘将满
use=$(df --output=pcent / | tail -1 | tr -dc 0-9)
if [ "$use" -ge 92 ]; then
  rm -rf /var/tmp/jarvis-verify.* /var/tmp/jarvis-restore.* /var/tmp/archive-up.* 2>/dev/null
  log "磁盘 ${use}%，清理临时目录后 $(df --output=pcent / | tail -1 | tr -d ' ')"
  fixed_something=1
fi
# 已知故障 3：引擎钉子与配置不一致（手改 config 导致 local_invalid）
# 只比"路由身份"（model/provider/base_url/context_length）：媒体开关与辅助模型
# 策略属于派生段，启动器会自己就地校准，不能当故障（否则每轮误报）。
# 三态探测：equal / differ / probe-error。取不到文本不等于不一致，别把异常当结论。
pin_out=$(cd /opt/jarvis/packaging && PYTHONPATH=. runtime/engine-venv/bin/python3 -B -c "
import json, pathlib, product_config as P
c=json.load(open('/etc/jarvis/config.json'))
root=pathlib.Path('$DATA')
text=open(root/'engine-home/config.yaml').read()
state,_=P.engine_pin_state(c, text, plugins=P.media_plugin_dirs(), auxiliary=P.engine_auxiliary(root=root))
print(('equal %s' if state in ('ok','calibrate') else 'differ %s') % state)" 2>/dev/null)
case "${pin_out:-probe-error}" in
  equal*) ;;
  differ*) log "引擎钉子与 /etc/jarvis/config.json 不一致（${pin_out#differ }）：需用 packaging/switch_model.py 迁移（脚本不自动改，交第二层）" ;;
  *) log "引擎钉子探测失败（取不到 pin 文本或读不了 engine-home/config.yaml），本次不下结论" ;;
esac
# 已知故障 4：模型通道本身不通
# 逐路由探测：每条路由用自己的 base_url + key_file。主路由没写 key_file 时用守护进程真正在用的
# JARVIS_DIALOGUE_KEY_FILE，其次 /etc/jarvis/api.key。拿 thought.key 去打主站只会得到假 401。
routes=$(python3.11 - <<'PYROUTES'
import json,os,subprocess
c=json.load(open('/etc/jarvis/config.json'))
default_key=os.environ.get('JARVIS_DIALOGUE_KEY_FILE')
if not default_key:
    try:
        pid=subprocess.check_output(['systemctl','show','-p','MainPID','--value','jarvis-daemon'],text=True).strip()
        if pid and pid!='0':
            for item in open('/proc/%s/environ' % pid,'rb').read().split(b'\0'):
                if item.startswith(b'JARVIS_DIALOGUE_KEY_FILE='):
                    default_key=item.split(b'=',1)[1].decode()
                    break
    except Exception:
        pass
default_key=default_key or '/etc/jarvis/api.key'
print('primary|%s|%s|%s' % ((c.get('base_url') or '').rstrip('/'), c.get('key_file') or default_key, c.get('model','')))
for i, fb in enumerate(c.get('fallbacks') or [], 1):
    rid = fb.get('route_id') or 'fallback-%d' % i
    print('%s|%s|%s|%s' % (rid, (fb.get('base_url') or '').rstrip('/'), fb.get('key_file') or default_key, fb.get('model','')))
PYROUTES
)
while IFS='|' read -r rid rurl rkeyf rmodel; do
  [ -n "${rurl:-}" ] || continue
  if [ ! -r "$rkeyf" ]; then log "${rid}（${rurl}）key 文件读不到：$rkeyf"; continue; fi
  code=$(curl -s -o /dev/null -w "%{http_code}" --max-time 90 "$rurl/chat/completions" \
    -H "Authorization: Bearer $(cat "$rkeyf")" -H "Content-Type: application/json" \
    -d "{\"model\":\"$rmodel\",\"messages\":[{\"role\":\"user\",\"content\":\"ping\"}],\"max_tokens\":64}")
  case "$code" in
    200) ;;
    000) log "${rid}（$rurl, $(basename "$rkeyf")）探测 90 秒无响应（站点慢或网络抖动，不是 key 问题）" ;;
    401|403) log "${rid}（$rurl, $(basename "$rkeyf")）被拒 HTTP ${code}（key 失效或无权限）" ;;
    402|429) log "${rid}（$rurl, $(basename "$rkeyf")）HTTP ${code}（额度用尽或限流）" ;;
    *) log "${rid}（$rurl, $(basename "$rkeyf")）调模型返回 HTTP $code" ;;
  esac
done <<< "$routes"

if [ "$fixed_something" = 1 ]; then
  since=$(date -u +%Y-%m-%dT%H:%M:%S)
  systemctl restart jarvis-daemon
  # think_schedule (Sir 2026-10-30): with a self-chosen interval, a restart
  # deliberately does NOT add a round -- the persisted due time is restored, so
  # waiting for a new `thought` row here would declare every healthy fix
  # "unfixed" and escalate to layer two. When the schedule is on, recovery means
  # the daemon is alive, healthy and not past its own due time.
  sched=$(python3.11 -c "import json;d=json.load(open('$DATA/daemon.heartbeat')).get('think_schedule') or {};print('%s %s' % (d.get('mode') or 'off', int(d.get('overdue_seconds') or 0)))" 2>/dev/null || echo "off 0")
  sched_mode=${sched%% *}
  sched_od=${sched##* }
  recovered=0
  for _ in $(seq 1 36); do
    sleep 10
    if [ "$sched_mode" = "on" ]; then
      hb_status=$(python3.11 -c "import json;print(json.load(open('$DATA/daemon.heartbeat')).get('status'))" 2>/dev/null)
      od=$(python3.11 -c "import json;print(int((json.load(open('$DATA/daemon.heartbeat')).get('think_schedule') or {}).get('overdue_seconds') or 0))" 2>/dev/null || echo 0)
      if [ "$hb_status" = "healthy" ] && [ "$od" -le 0 ]; then recovered=1; break; fi
    else
      n=$(sqlite3 "$DATA/mind.db" "select count(*) from entries where category='thought' and created_at > '$since'" 2>/dev/null || echo 0)
      [ "${n:-0}" -gt 0 ] && { recovered=1; break; }
    fi
  done
  if [ "$recovered" = 1 ]; then
    if [ "$sched_mode" = "on" ]; then
      log "第一层修复后守护进程健康、思考排期未超时（下次思考由 JARVIS 自己定）"
    else
      log "第一层修复后认知恢复（重启后出现新的有效思考）"
    fi
    status=fixed
  else
    status=unfixed
  fi
else
  status=unfixed
fi

if [ "$status" = unfixed ] && [ -n "${SELFHEAL_DRILL:-}" ]; then
  log "（演练：第一层未修好，按规则本应派第二层自研修复，演练中不派）"
elif [ "$status" = unfixed ]; then
  last=$(stat -c %Y "$STAMP_L2" 2>/dev/null || echo 0)
  if [ $(( $(date +%s) - last )) -lt $L2_COOLDOWN ]; then
    log "第二层冷却中（6 小时一次），本次只记录"
  else
    touch "$STAMP_L2"
    {
      echo "# 自愈任务：JARVIS 认知连续失败"
      echo
      echo "你的守护进程在服务器上，思考（内心独白）连续失败。下面是自愈脚本的第一层诊断："
      echo; cat "$REPORT"; echo
      echo "最近的模型错误与校验错误（mind.db）："
      echo '```'
      sqlite3 "$DATA/mind.db" "select category, created_at, substr(payload,1,300) from entries where category in ('model_error','validation_error') order by seq desc limit 20"
      echo '```'
      echo "守护进程日志（最近 40 行）："
      echo '```'
      journalctl -u jarvis-daemon -n 40 --no-pager | cut -c1-300
      echo '```'
      cat <<'B'
要求：
1. 先定位根因（读 packaging/daemon_wiring.py、inner_runtime.py、chat_launcher.py 相关段落），写清证据。
2. 在分支 selfdev/selfheal-<时间> 上修，加回归测试，并在旧代码上做负控（新测试必须红）。
3. 修完换一个视角自审一遍：有没有削弱校验、有没有掩盖错误、有没有越权改动；发现问题就再改，直到自审通过。
4. 报告写 docs/reports/SELFDEV_selfheal.md。Hermes 复审通过后合入生产。
5. 根因若在配置/凭据/站点（你改不了的），报告里写明需要谁做什么。
B
    } > /root/selfheal-brief-$TS.md
    run=$(JARVIS_DEV_WORKTREE=heal jarvis-dev-run "selfheal" /root/selfheal-brief-$TS.md 7200 2>&1 | tail -1)
    log "第二层：已派自研修复任务 $run"
  fi
fi

# 结果交给 JARVIS 本人：要不要告诉 Sir 由它决定
if [ "$status" = fixed ]; then
  reply=$( { [ -n "${SELFHEAL_DRILL:-}" ] && echo "【演练】Hermes 刚人为制造了一次故障来测试你的自愈流程，Sir 不会收到消息。"; echo "这是你刚刚出过的一次故障和自愈经过（自愈脚本自动处理，Sir 没有收到任何告警）："; cat "$REPORT"; echo;
             echo "要不要告诉 Sir，由你决定。要告诉就在回复里单独起一行写「TELL_SIR: 」后接你想对他说的话；不告诉就只回「不告诉」并说一句理由。"; } \
           | runuser -u jarvis -- python3.11 /usr/local/bin/jarvis-say --wait 600 2>/dev/null )
  echo -e "\n## JARVIS 的回应\n$reply" >> "$REPORT"
  msg=$(printf '%s\n' "$reply" | sed -n 's/^TELL_SIR: *//p' | head -c 1500)
  if [ -n "$msg" ] && [ -n "${SELFHEAL_DRILL:-}" ]; then
    echo "（演练：不实际发送）TELL_SIR=$msg" >> "$REPORT"
  elif [ -n "$msg" ]; then
    /opt/jarvis/scripts/notify_sir.sh "$msg" >> "$REPORT" 2>&1
  fi
fi
chown jarvis:jarvis "$REPORT"
echo "$REPORT"
