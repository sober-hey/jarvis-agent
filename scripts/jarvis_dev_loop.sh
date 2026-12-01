#!/bin/bash
if [ "$(uname -s)" = "Darwin" ]; then
  printf '%s\n' "unsupported on macOS: requires Linux deployment/maintenance; use local supervisor" >&2
  exit 78
fi
# JARVIS 自研多轮执行器（jarvis-dev-run 在 systemd 临时单元里以 jarvisdev 身份调用）。
# 一轮 = 一次 hermes chat。任务只有写了 $RUN/DONE 或 $RUN/BLOCKED 才算结束；
# 撞上步数上限、模型出错或自己提前收工，都自动开下一轮接着做，直到轮数或总时长用完。
# 每轮结束把工作区改动自动 commit 到任务分支，成果不会只留在工作区里。
# 用法：jarvis-dev-loop <运行目录> <工作树> <总秒数> <最多轮数> <每轮步数>
# 另有只跑闸门的入口（可测、不 cd、不调 hermes）：
#   jarvis-dev-loop --vendor-guard-only <工作树>   exit 0 = 放行，exit 3 = 拒跑/找不到闸门
set -u
RUN=${1:-}; WT=${2:-}; BUDGET=${3:-0}; ROUNDS=${4:-0}; TURNS=${5:-0}
PY=/opt/jarvis/packaging/runtime/engine-venv/bin/python3
# 红队 ruw7 H：宿主轮次不许在 vendor/ 留下字节码（一次误导入就会让整棵树永远判红）。
export PYTHONDONTWRITEBYTECODE=1

# 红队 ruw5 medium3：vendor 闸门要**每轮前后各查一次**。搬入代码是轮次里写进分支的，
# 只在轮次开始前查（jarvis-dev-run 一次）等于没拦。闸门本体只有一份：
# scripts/jarvis_dev_run.sh --vendor-guard-only（找不到 = 没有闸门 = 拒跑）。
#
# 红队 ruw6 M1：闸门**只认安装路径**，绝不从工作树里取。轮次能改工作树，也就能改闸门——
# 旧版把工作树里的同名脚本当候选，等于把「改闸门」这道门交给被闸门管的那一方。
# 红队 ruw8 M：ruw7 加的两个环境变量覆盖（假闸门 + 测试模式）整段删除。ruw7 想用
# euid 非 0 给测试钩子上锁，但生产轮次本来就以 jarvisdev 非 root 运行，这道锁恒为真；
# 能 export 假闸门的人同样能 export 测试模式，等于没锁。现在闸门只有一个来源：下面这个
# 固定常量（部署时随 jarvis-dev-loop 一起装，root 所有、0755）。测试把本脚本复制到临时
# 目录，用 sed 改常量指向测试闸门；生产上的隔离来自 systemd-run 的干净环境。
GUARD=/usr/local/libexec/jarvis-dev-run
# 闸门文件必须归这个 uid 所有。生产值是 root；测试副本用 sed 改成当前 uid 才能覆盖属主分支。
GUARD_OWNER_UID=0

gate_mode() { stat -c '%a' "$1" 2>/dev/null || stat -f '%Lp' "$1" 2>/dev/null; }
gate_uid() { stat -c '%u' "$1" 2>/dev/null || stat -f '%u' "$1" 2>/dev/null; }

# 输出问题理由（返回 0 = 不可信），可信则返回 1。
gate_problem() {
  local gate=$1 mode g o uid
  if [ -L "$gate" ]; then
    echo "vendor gate $gate is a symlink: refusing to run rounds (the gate must be a plain file outside the worktree)"
    return 0
  fi
  if [ ! -f "$gate" ]; then
    echo "vendor gate is missing ($gate): refusing to run rounds (fail closed)"
    return 0
  fi
  mode=$(gate_mode "$gate")
  uid=$(gate_uid "$gate")
  # 红队 ruw8 low：stat 失败时 mode/uid 为空，旧版会把空 mode 当成「不可写」放行。
  # 取不到权限或属主就按不可信处理（fail closed）。
  if [ -z "$mode" ] || [ -z "$uid" ]; then
    echo "vendor gate $gate cannot be inspected (mode or uid unavailable): refusing to run rounds (fail closed)"
    return 0
  fi
  mode=${mode#0}
  g=${mode: -2:1}
  o=${mode: -1}
  case "$g$o" in
    *2*|*3*|*6*|*7*)
      echo "vendor gate $gate is writable by group or other (mode $mode): refusing to run rounds"
      return 0 ;;
  esac
  if [ "$uid" != "$GUARD_OWNER_UID" ]; then
    echo "vendor gate $gate is not owned by uid $GUARD_OWNER_UID (uid $uid): refusing to run rounds"
    return 0
  fi
  return 1
}

resolve_vendor_guard() {
  GUARD_PROBLEM=
  local guard_real wt_real problem
  guard_real=$(readlink -f "$GUARD" 2>/dev/null || printf '%s' "$GUARD")
  wt_real=$(readlink -f "$WT" 2>/dev/null || printf '%s' "$WT")
  if [ -n "$wt_real" ]; then
    case "$guard_real/" in
      "$wt_real/"*)
        GUARD_PROBLEM="vendor gate points inside the worktree ($GUARD resolves to $guard_real): refusing to run rounds (a round can rewrite the gate, so the gate must live outside the worktree)"
        return ;;
    esac
  fi
  if problem=$(gate_problem "$GUARD"); then
    GUARD_PROBLEM=$problem
  fi
}

vendor_guard() {
  if [ -n "$GUARD_PROBLEM" ]; then
    echo "$GUARD_PROBLEM" >&2
    return 3
  fi
  # 红队 ruw9 M2：用干净环境启动闸门。BASH_ENV 指向 `exit 0` 的文件会让非交互 bash
  # 在跑脚本前直接退出（0 = 放行）；导出的 shell 函数（如 find）还能替换闸门里的命令。
  # 只给 PATH 和 HOME（git 读用户级 safe.directory 要用），其余环境变量一律不传。
  # HOME 原样传入（未设时落 `/`），git 全局配置由它决定，接受；见 UPSTREAM_WATCH §11.9。
  /usr/bin/env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin HOME="${HOME:-/}" \
    /bin/bash "$GUARD" --vendor-guard-only "$WT"
}

if [ "${1:-}" = "--vendor-guard-only" ]; then
  WT=${2:?用法: jarvis-dev-loop --vendor-guard-only <工作树>}
  resolve_vendor_guard
  vendor_guard
  exit $?
fi

DEADLINE=$(( $(date +%s) + BUDGET ))
cd /opt/jarvis/components/agent_engine/upstream || exit 1
# jarvisdev 的 config.yaml 把终端默认目录写成 /opt/jarvis-dev，几路任务曾挤在同一目录、同一分支（2026-10-27 发现）。
# jarvis-dev-run 给新运行写 $RUN/cwd，这里把终端目录指到本任务自己的工作树；旧运行没有这个文件，行为不变。
[ -f "$RUN/cwd" ] && export TERMINAL_CWD="$(cat "$RUN/cwd")"
resolve_vendor_guard

block_on_vendor() {
  {
    echo "BLOCKED"
    echo "vendor/ 闸门拒跑（$1）：这一轮的宿主工作树带搬入代码或会改 pytest rootdir 的配置。"
    echo "搬入代码只能在 upstream_watch.run_vendor_tests() 的沙箱里跑；见 $GUARD --vendor-guard-only $WT 的输出。"
  } > "$RUN/BLOCKED"
  echo "blocked vendor-gate $1" > "$RUN/status"
}

footer() {
  cat <<EOF

---
【运行约定（启动器追加，必须遵守）】
- 本次运行目录：$RUN
- 你的工作树：${WT}。所有改动只在这里做、在这里 commit，不要进 /opt/jarvis-dev 或别的任务的目录。
- 全部验收项做完、报告写好、改动已 git commit 到当前分支之后，才写 $RUN/DONE：第一行写 DONE，后面一两句写结果和报告路径。
- 碰到你解决不了、必须由 Hermes 或 Sir 决定的阻碍，写 $RUN/BLOCKED：第一行写 BLOCKED，后面写原因和需要什么。
- 两个文件都没写就结束，启动器视为没做完，会自动开新一轮让你接着做（每轮最多 $TURNS 步）。所以别把步数花在长篇总结上，把活干完。
- 每完成一个能验证的小步就 git commit；DONE 里只写真跑过的结果。
EOF
}

autosave() {
  local branch
  branch=$(git -C "$WT" branch --show-current 2>/dev/null)
  case "$branch" in ""|main|master) return ;; esac
  git -C "$WT" add -A -- . ':(exclude)*.ps1' 2>/dev/null
  git -C "$WT" -c user.name="JARVIS selfdev" -c user.email=jarvisdev@jarvis-ecs \
    commit -q -m "自研自动存档：$(basename "$RUN") 第 $1 轮结束" 2>/dev/null || true
}

reason="首轮"
k=0
while [ "$k" -lt "$ROUNDS" ]; do
  k=$((k + 1))
  left=$(( DEADLINE - $(date +%s) ))
  if [ "$left" -lt 600 ]; then k=$((k - 1)); reason="总时长用完"; break; fi
  q="$RUN/round-$k.md"
  if [ "$k" -eq 1 ]; then
    { cat "$RUN/brief.md"; footer; } > "$q"
  else
    {
      echo "【续跑第 $k 轮】上一轮没写 DONE/BLOCKED 就停了（原因：${reason}）。上一轮的改动已自动 commit 到当前分支。"
      echo "先读 $RUN/round-$((k - 1))-output.md 的末尾、git log -5 和 git status，弄清做到哪了，只做剩下的部分，不要从头重来。原任务书如下。"
      echo
      cat "$RUN/brief.md"
      footer
    } > "$q"
  fi
  echo "running round=$k" > "$RUN/status"
  # 轮次**前**：上一轮（或外部）可能已经把搬入代码写进工作区/分支。
  if ! vendor_guard 2>> "$RUN/round-$k-stderr.log"; then
    block_on_vendor "round-$k 开始前"
    break
  fi
  "$PY" -m hermes_cli.main chat --query-file "$q" -Q --yolo -t terminal,file,web \
    --max-turns "$TURNS" --run-budget "$left" --in "$WT" \
    > "$RUN/round-$k-output.md" 2> "$RUN/round-$k-stderr.log"
  rc=$?
  cp "$RUN/round-$k-output.md" "$RUN/output.md"
  autosave "$k"
  # 轮次**后**：本轮写进去的搬入代码已经 commit 到分支，这里必须拦住，不许下一轮在宿主上跑它。
  if ! vendor_guard 2>> "$RUN/round-$k-stderr.log"; then
    block_on_vendor "round-$k 结束后"
    break
  fi
  [ -f "$RUN/DONE" ] || [ -f "$RUN/BLOCKED" ] && break
  if grep -q "iteration limit\|maximum number of tool-calling iterations\|已达工具调用上限" "$RUN/round-$k-output.md"; then
    reason="第 $k 轮撞上 $TURNS 步上限"
  elif [ "$rc" -ne 0 ]; then
    reason="第 $k 轮进程退出码 ${rc}，stderr 末行：$(tail -1 "$RUN/round-$k-stderr.log" | cut -c1-160)"
  else
    reason="第 $k 轮自己收工但没写 DONE"
  fi
  echo "$(date '+%F %T') $reason" >> "$RUN/rounds.log"
done

if [ -f "$RUN/DONE" ]; then
  echo "done rounds=$k" > "$RUN/status"
elif [ -f "$RUN/BLOCKED" ]; then
  echo "blocked rounds=$k" > "$RUN/status"
else
  echo "exhausted rounds=$k ($reason)" > "$RUN/status"
fi
git -C "$WT" log --oneline -15 > "$RUN/git-log.txt"
git -C "$WT" status --short > "$RUN/git-status.txt"
