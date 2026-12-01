#!/bin/bash
if [ "$(uname -s)" = "Darwin" ]; then
  printf '%s\n' "unsupported on macOS: requires Linux deployment/maintenance; use local supervisor" >&2
  exit 78
fi
# 启动一次 JARVIS 自研任务：jarvis-dev-run <任务名> <任务说明文件> [最长秒数]
# 任务以 $RUN/DONE 或 $RUN/BLOCKED 收尾；status 最终为 done / blocked / exhausted（轮数或时长用完仍没做完）。
# 以 jarvisdev 用户跑在 systemd 临时单元里（会话断了也不停；低 CPU/磁盘优先级，不跟生产抢 IO），产物在 /var/lib/jarvisdev/runs/<任务名>-<时间>/
#
# 另有一个只跑闸门的入口（可测、不碰 systemd）：
#   jarvis-dev-run --vendor-guard-only <工作树>
#       exit 0 = 工作树里没有 vendor/ 改动，允许宿主跑
#       exit 3 = 有 vendor/ 改动（或判不了）→ 拒跑（搬入代码只许在 upstream_watch.run_vendor_tests() 的沙箱里跑）
set -euo pipefail

# Linux-only：非 Linux 一律在**任何副作用之前**拒绝（78 = EX_CONFIG）。
# 这些脚本假定 systemd / /var/lib/jarvis / jarvis 用户存在；在 macOS 上跑下去
# 只会半路报 unbound variable 或真的去动目录（2026-11-25 实测 watchdog 会跑满 5 秒）。
if [ "$(uname -s)" != "Linux" ]; then
  echo "refusing: $(basename "$0") requires Linux (found $(uname -s))" >&2
  exit 78
fi


# 红队 ruw9 M2：固定 PATH 并清掉 BASH_ENV/ENV。BASH_ENV 指向一个 `exit 0` 的文件会让
# 非交互 bash 在跑脚本前就退出（退出码 0 = 闸门「放行」）；导出的 shell 函数还能替换
# 闸门里用到的命令（例如 find）。生产入口用 env -i 启动本脚本（见 jarvis_dev_loop.sh），
# 这里是第二道，保证脚本内部再起的 bash 也拿不到这两个变量。
PATH=/usr/sbin:/usr/bin:/sbin:/bin
export PATH
unset BASH_ENV ENV

# 「搬入的上游代码不许在宿主跑」的仓库侧闸门。四条拒绝，缺一条就挡不住：
#   1) 工作树里**未提交**的 vendor/ 改动（已暂存/未暂存/未跟踪）；
#   2) 分支相对基线（默认 origin/main）**已提交**的 vendor/ 差异 —— 搬入代码正是轮次里写进分支的，
#      只看工作区等于没拦（红队 ruw5 medium3）；
#   3) vendor/ 里除守卫四个文件外的**任何文件或符号链接**：直接遍历文件系统，不看 git 状态，
#      被 .gitignore / .git/info/exclude 忽略的东西因此也躲不过去（红队 ruw6 H2）；
#   4) vendor/** 下会改 pytest rootdir 的配置（pytest.ini/tox.ini/setup.cfg/pyproject.toml）：
#      rootdir 一挪，上层的 vendor/conftest.py 与仓库根 conftest.py 都不加载（红队 ruw5 medium2）。
# 守卫四个文件本身不再无条件放行：内容必须与下面钉住的 sha256 完全一致（新增、修改、删除都算
# 改动，改了就拒；红队 ruw6 H1）。这是「内容白名单」，不是「路径白名单」。
# git 跑不起来、基线取不到、内容算不出来，一律按「有改动」拒（fail closed），
# 不许把空输出当成「没改动」。
VENDOR_GUARD_FILE_PATHS='vendor/_guard.py vendor/__init__.py vendor/conftest.py vendor/README.md'
VENDOR_ROOTDIR_CONFIG_NAMES='pytest.ini tox.ini setup.cfg pyproject.toml'
# 守卫四个文件的规范内容 sha256（基线没有守卫文件时也用它判）。改守卫内容必须同时改这张表，
# 且改动只能走复审；测试会拿这张表跟仓库里的实际文件逐条比对，漂移就红。
VENDOR_GUARD_FILE_SHA256='
vendor/_guard.py=d20a0e67fc4a8ae07a7cef7ad016f63bda531b1821a480d20acacc6a343ae976
vendor/__init__.py=f905a3fcc993b0ace27714fa4ba7b17cac110db31941fa7eaebc5015c6991d40
vendor/conftest.py=bb7d31636406b0e29cf090f2df2e1cfc1f24e8975422f02e45728143fea15324
vendor/README.md=33e7f9de53784477f046a1e86999e92436d3101834d418844bbb2730f773218d
'

# 以**工作树属主**的身份跑 git。脚本主流程是 root，工作树属于 jarvisdev：
# root 直接跑 `git -C` 会撞 dubious ownership 并以非 0 退出；旧版把 stderr 吞掉、把空输出
# 当成「没有改动」，于是宿主轮次照常启动（红队 ruw5 medium1）。这里连退出码一起交出去。
vendor_git() {
  local wt=$1; shift
  if [ "$(id -u)" -ne 0 ]; then
    git -c safe.directory="$wt" -C "$wt" "$@"
    return $?
  fi
  local owner
  owner=$(stat -c %U -- "$wt" 2>/dev/null || stat -f %Su -- "$wt" 2>/dev/null || true)
  if [ -z "$owner" ]; then
    return 97                     # 拿不到属主 → 上层 fail closed
  fi
  if [ "$owner" = "root" ]; then
    git -c safe.directory="$wt" -C "$wt" "$@"
    return $?
  fi
  runuser -u "$owner" -- git -c safe.directory="$wt" -C "$wt" "$@"
}

# 文件内容 sha256；算不出来就输出空、返回 1（上层 fail closed）。
vendor_sha256() {
  local path=$1 out
  if [ ! -f "$path" ] || [ -L "$path" ]; then
    return 1
  fi
  if command -v sha256sum >/dev/null 2>&1; then
    out=$(sha256sum -- "$path" 2>/dev/null) || return 1
  else
    out=$(shasum -a 256 -- "$path" 2>/dev/null) || return 1
  fi
  printf '%s\n' "${out%% *}"
}

# 守卫文件的规范 sha256；不在表里就是空（= 没有规范内容，一律拒）。
vendor_canonical_sha() {
  local name=$1 line
  while IFS= read -r line; do
    case "$line" in
      "$name="*) printf '%s\n' "${line#*=}"; return 0 ;;
    esac
  done <<< "$VENDOR_GUARD_FILE_SHA256"
  return 1
}

is_vendor_guard_path() {
  case " $VENDOR_GUARD_FILE_PATHS " in
    *" $1 "*) return 0 ;;
  esac
  return 1
}

# 路径 $1（相对工作树）若是守卫文件的规范内容就返回 0；否则把理由写到 stdout 并返回 1。
vendor_guard_file_problem() {
  local wt=$1 rel=$2 want actual
  local path="$wt/$rel"
  if [ -L "$path" ]; then
    echo "guard file $rel is a symlink (the guard must be a regular file with the canonical content)"
    return 1
  fi
  if [ ! -f "$path" ]; then
    echo "guard file $rel is missing: the canonical guard content is required, a removal counts as a change"
    return 1
  fi
  if ! want=$(vendor_canonical_sha "$rel"); then
    echo "guard file $rel has no pinned canonical content in $0: refusing (fail closed)"
    return 1
  fi
  if ! actual=$(vendor_sha256 "$path"); then
    echo "cannot hash guard file $rel in $wt: refusing (fail closed)"
    return 1
  fi
  if [ "$actual" != "$want" ]; then
    echo "guard file $rel is not the canonical guard content (sha256 $actual, expected $want): a change to the guard files needs review, not a bypass"
    return 1
  fi
  return 0
}

# 输出拒跑理由（非空 = 拒跑）；返回 1 = 放行。任何「判不了」都走拒跑。
vendor_guard_reason() {
  local wt=$1 out rc base offender name status listing rel base_name want
  if [ ! -e "$wt/.git" ]; then
    echo "not a git worktree ($wt/.git is missing): cannot prove anything about vendor/"
    return 0
  fi
  if ! out=$(vendor_git "$wt" status --porcelain=v1 --untracked-files=all -- vendor 2>/dev/null); then
    echo "git status failed in $wt: treating vendor/ as changed (fail closed)"
    return 0
  fi
  if [ -n "$out" ]; then
    echo "$wt has uncommitted changes under vendor/"
    return 0
  fi
  base=origin/main
  if ! out=$(vendor_git "$wt" rev-parse -q --verify "$base" 2>/dev/null); then
    echo "cannot resolve the baseline $base in $wt (run 'git fetch origin'): refusing (fail closed)"
    return 0
  fi
  if ! vendor_git "$wt" rev-parse -q --verify HEAD >/dev/null 2>&1; then
    echo "cannot resolve HEAD in $wt: refusing (fail closed)"
    return 0
  fi
  # --no-renames：重命名拆成 D + A，两个路径都要被判到，不给「换个名字」留缝。
  if ! out=$(vendor_git "$wt" diff --name-status --no-renames "$base...HEAD" -- vendor 2>/dev/null); then
    echo "git diff against $base failed in $wt: refusing (fail closed)"
    return 0
  fi
  offender=""
  while IFS=$'\t' read -r status name; do
    [ -n "${name:-}" ] || continue
    if is_vendor_guard_path "$name"; then
      # 守卫文件只在内容是规范内容时放行（红队 ruw6 H1）：新增/修改/删除都先过这一关。
      if ! want=$(vendor_guard_file_problem "$wt" "$name"); then
        echo "$wt: $want"
        return 0
      fi
      continue
    fi
    offender="$name"
    break
  done <<< "$out"
  if [ -n "$offender" ]; then
    echo "$wt has vendored code committed on this branch (relative to $base): $offender"
    return 0
  fi
  # 守卫四个文件必须都在、内容必须是规范内容（红队 ruw6 H1）：删掉守卫等于删掉拦截。
  # 放在「已提交差异」判定之后：分支上真有搬入代码时，先报搬入代码那个更具体的原因。
  if [ -e "$wt/vendor" ] || [ -L "$wt/vendor" ]; then
    for name in $VENDOR_GUARD_FILE_PATHS; do
      if ! want=$(vendor_guard_file_problem "$wt" "$name"); then
        echo "$wt: $want"
        return 0
      fi
    done
  fi
  # 直接遍历 vendor/ 的文件系统（红队 ruw6 H2）：不看 git，只看那里到底有什么。
  # 除守卫四个文件外，任何文件或符号链接都拒；被 .gitignore / .git/info/exclude 忽略的也一样。
  # 红队 ruw7 H：不再按文件名放行 vendor/__pycache__ 里的 pyc——名字可以伪造（conftest.*.pyc、
  # _guard.*.pyc），按路径名放行等于给守卫开后门。vendor/ 下任何字节码都拒，人工删目录。
  if [ -e "$wt/vendor" ] || [ -L "$wt/vendor" ]; then
    # 红队 ruw8 M2：文件名来自不可信目录，find 用 -print0 读，避免换行目录名把路径拆断
    # （旧版 -print + read 会把含换行的目录名拆成两条，pyc 就此漏检）。
    local listing reason= path rel safe_rel base_name want
    listing=$(mktemp "${TMPDIR:-/tmp}/jarvis-vendor.XXXXXX") || {
      echo "cannot create a temporary listing for $wt/vendor: refusing (fail closed)"
      return 0
    }
    if ! find "$wt/vendor" \( -type f -o -type l \) -print0 >"$listing" 2>/dev/null; then
      rm -f "$listing"
      echo "cannot enumerate $wt/vendor (find failed): refusing (fail closed)"
      return 0
    fi
    while IFS= read -r -d '' path; do
      [ -n "$path" ] || continue
      rel=${path#"$wt"/}
      if is_vendor_guard_path "$rel"; then
        if ! want=$(vendor_guard_file_problem "$wt" "$rel"); then
          reason="$wt: $want"
          break
        fi
        continue
      fi
      # 红队 ruw9 M1：vendor/ 下的名字都来自不可信目录，所有拒绝分支统一只输出 %q 转义后的
      # 单行路径（含单引号、换行、$( )、ESC 的名字不能原样出现，更不能伪造出一行独立的闸门消息）。
      safe_rel=$(printf '%q' "$rel")
      if [ ! -L "$path" ]; then
        case "$rel" in
          *.pyc)
            reason=$(printf '%s has Python bytecode under vendor/: %s (name-based exceptions were removed: a forged .pyc can defeat the gate). That path comes from an untrusted directory; inspect it by hand, do not paste it into a shell command.' "$wt" "$safe_rel")
            break ;;
        esac
      fi
      base_name=${rel##*/}
      case " $VENDOR_ROOTDIR_CONFIG_NAMES " in
        *" $base_name "*)
          reason="$wt has a pytest config under vendor/ that would move the rootdir: $safe_rel (that path comes from an untrusted directory; inspect it by hand, do not paste it into a shell command)"
          break ;;
      esac
      if [ -L "$path" ]; then
        reason="$wt has a symlink under vendor/: $safe_rel (only the guard files may live there; that path comes from an untrusted directory; inspect it by hand, do not paste it into a shell command)"
      else
        reason="$wt has a vendored file under vendor/: $safe_rel (only the guard files may live there; that path comes from an untrusted directory; inspect it by hand, do not paste it into a shell command)"
      fi
      break
    done <"$listing"
    rm -f "$listing"
    if [ -n "$reason" ]; then
      printf '%s\n' "$reason"
      return 0
    fi
  fi
  return 1
}

refuse_if_vendor_changes() {
  local wt=$1 reason
  if reason=$(vendor_guard_reason "$wt"); then
    cat >&2 <<EOF
jarvis-dev-run: refusing to run a host round: $reason

vendor/ holds vendored upstream code; it only runs through
upstream_watch.run_vendor_tests() (bubblewrap sandbox, dedicated account,
controlled empty job root), never in a host round. Commit or revert the
vendor/ changes, keep vendored code off this branch, or drop the pytest config
under vendor/ (and plant the project guard with plant_vendor_project_guard()),
then run the sandbox entry directly.
EOF
    return 3
  fi
  return 0
}

if [ "${1:-}" = "--vendor-guard-only" ]; then
  WT_ONLY=${2:?用法: jarvis-dev-run --vendor-guard-only <工作树>}
  refuse_if_vendor_changes "$WT_ONLY" || exit $?
  exit 0
fi

if [ "$(/usr/bin/uname -s)" != Linux ]; then
  printf '%s\n' 'jarvis-dev-run: requires Linux systemd-run and dedicated-account isolation; refusing execution' >&2
  exit 78
fi

NAME=$1; BRIEF=$2; BUDGET=${3:-10800}
WT=/opt/jarvis-dev${JARVIS_DEV_WORKTREE:+-$JARVIS_DEV_WORKTREE}
if [ ! -d "$WT/.git" ]; then
  # --shared: objects come from /srv/jarvis.git, so each extra worktree costs only its checkout.
  git clone -q --shared /srv/jarvis.git "$WT"
  printf "components/agent_engine/upstream/**/*.ps1 -text\ncomponents/agent_engine/upstream/*.ps1 -text\n" > "$WT/.git/info/attributes"
  chown -R jarvisdev:jarvisdev "$WT"
  runuser -u jarvisdev -- git config --global --add safe.directory "$WT"
fi
# JARVIS_DEV_BRANCH: start (or keep) the task on this branch; created from origin/main if missing.
if [ -n "${JARVIS_DEV_BRANCH:-}" ]; then
  runuser -u jarvisdev -- git -C "$WT" fetch -q origin
  if runuser -u jarvisdev -- git -C "$WT" rev-parse -q --verify "refs/heads/$JARVIS_DEV_BRANCH" >/dev/null; then
    runuser -u jarvisdev -- git -C "$WT" checkout -q "$JARVIS_DEV_BRANCH"
  else
    runuser -u jarvisdev -- git -C "$WT" checkout -q -b "$JARVIS_DEV_BRANCH" origin/main
  fi
fi
# 闸门在 systemd-run 之前：有 vendor/ 改动的轮次不许在宿主起来（循环里每轮前后还会再查）。
refuse_if_vendor_changes "$WT" || exit $?
RUN=/var/lib/jarvisdev/runs/$NAME-$(date +%Y%m%d-%H%M%S)
install -d -o jarvisdev -g jarvisdev -m 700 "$RUN"
install -o jarvisdev -g jarvisdev -m 600 "$BRIEF" "$RUN/brief.md"
echo running > "$RUN/status"; chown jarvisdev:jarvisdev "$RUN/status"
echo "$WT" > "$RUN/cwd"; chown jarvisdev:jarvisdev "$RUN/cwd"
# 多轮执行：没写 DONE/BLOCKED 就自动续跑（JARVIS_DEV_ROUNDS 轮，每轮 JARVIS_DEV_MAX_TURNS 步），每轮结束自动 commit。
# 红队 ruw7 H：宿主轮次不许在 vendor/ 留下字节码（一次误导入就会让整棵树永远判红）。
export PYTHONDONTWRITEBYTECODE=1
systemd-run --unit="jarvis-selfdev-$NAME-$(date +%s)" --uid=jarvisdev --gid=jarvisdev \
  --property=RuntimeMaxSec=$((BUDGET+900)) --property=MemoryMax=1500M --property=CPUQuota=50% --property="BlockIOReadBandwidth=/dev/vda 6M" --property="BlockIOWriteBandwidth=/dev/vda 6M" \
  --setenv=PYTHONDONTWRITEBYTECODE=1 --setenv=HOME=/var/lib/jarvisdev --setenv=HERMES_HOME=/var/lib/jarvisdev/.hermes \
  --setenv=PYTHONPATH=/opt/jarvis/components/agent_engine/upstream \
  --property=WorkingDirectory=$WT \
  /usr/bin/nice -n 10 /usr/bin/ionice -c3 /usr/local/libexec/jarvis-dev-loop "$RUN" "$WT" "$BUDGET" "${JARVIS_DEV_ROUNDS:-8}" "${JARVIS_DEV_MAX_TURNS:-250}"
echo "$RUN"
