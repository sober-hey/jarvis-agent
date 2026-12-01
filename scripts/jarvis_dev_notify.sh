#!/bin/bash
if [ "$(uname -s)" = "Darwin" ]; then
  printf '%s\n' "unsupported on macOS: requires Linux deployment/maintenance; use local supervisor" >&2
  exit 78
fi
# 自研任务收尾通知（root 定时运行，不依赖 Mac 上的 Hermes）：
# 任务以 blocked / exhausted 结束（没做完），就由 JARVIS 发邮件告诉 Sir 一次（2026-10-28 起不再用 iMessage）。
# done 不在这里发：done 要等 Hermes 复审合入后，由 JARVIS 写汇报。
R=/var/lib/jarvisdev/runs
for r in "$R"/*/; do
  r=${r%/}; n=$(basename "$r")
  case "$n" in *smoke*) continue ;; esac
  [ -f "$r/notified" ] && continue
  s=$(head -1 "$r/status" 2>/dev/null)
  case "$s" in
    blocked*) why=$(sed -n '2,3p' "$r/BLOCKED" 2>/dev/null | tr '\n' ' ' | cut -c1-200)
              msg="自研任务 ${n} 卡住了，需要决定：${why:-原因见 BLOCKED 文件}。Hermes 会先看能不能自己定，定不了再找你。" ;;
    exhausted*) msg="自研任务 ${n} 跑完了全部轮数还没做完（${s#exhausted }）。改动已存档到分支，Hermes 会接着安排续跑或自己接手。" ;;
    *) continue ;;
  esac
  # 退出 0 = SMTP 已受理；失败不写 notified，下轮再试。
  if /opt/jarvis/scripts/notify_sir.sh "$msg" "自研任务 ${n}" > "$r/notified.tmp" 2>&1; then
    { date '+%F %T'; cat "$r/notified.tmp"; } > "$r/notified"
  fi
  rm -f "$r/notified.tmp"
done
