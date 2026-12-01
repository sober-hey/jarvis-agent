#!/bin/bash
if [ "$(uname -s)" = "Darwin" ]; then
  printf '%s\n' "unsupported on macOS: requires Linux deployment/maintenance; use local supervisor" >&2
  exit 78
fi
# JARVIS 服务器备份 → 百度网盘（服务器本地不留备份，Sir 2026-10-26 令）。
# 流程：SQLite 一致性快照 + 代码全量 bundle + 配置/单元快照 → tar → AES-256 加密 → 切 500MB 分片
#       → 本地先解密恢复一遍跑 integrity_check（坏的不上传）→ 上传百度网盘 → 核对远端片数与大小 → 删本地暂存。
# 用法：bash /opt/jarvis/scripts/backup_server.sh              # 备份并上传（profile=full）
#       bash /opt/jarvis/scripts/backup_server.sh --profile config  # 只备份配置+代码，不拍数据库快照
#       bash /opt/jarvis/scripts/backup_server.sh --list       # 列远端备份
#       bash /opt/jarvis/scripts/backup_server.sh --verify-remote [名字]  # 从网盘拉回最新（或指定）一份，解密并校验
# 依赖：/etc/jarvis/backup.pass（加密口令，0600；Sir 的 Mac 上 Hermes .env 存有同一口令
#       JARVIS_BACKUP_PASSPHRASE，服务器整机丢了也能解）；/etc/jarvis/baidu/{.env,baidu_tokens.json}。
set -euo pipefail
DATA=/var/lib/jarvis/loop-data
GITDIR=/srv/jarvis.git
PASS=/etc/jarvis/backup.pass
PY=/opt/jarvis/.venv/bin/python3
BAIDU="env HERMES_HOME=/etc/jarvis/baidu $PY /opt/jarvis/scripts/baidu_client.py"
REMOTE_SUB=jarvis-backup
KEEP_REMOTE=7
PART=500M
TS=$(date +%Y%m%d-%H%M%S)
NAME=jarvis-$TS
PROFILE=${PROFILE:-full}
case "$PROFILE" in
  full|config) ;;
  *) echo "unknown profile: ${PROFILE}（只支持 full / config）"; exit 2 ;;
esac
umask 077

DB_LIST="mind.db daemon.db knowledge_graph.db memory.db reflection.db sir_profile.db outreach.db affect.db goals.db hypotheses.db answer_cache.db model_registry.db web-presence.db senses_cursor.db"

app_dir() { $BAIDU whoami | sed -n 's/^  应用目录候选: //p'; }

# 系统配置快照：用户/权限/防火墙/引导这些“改了就难回”的文件也留一份。
# 凭据数据库 shadow/gshadow 也必须在里面：broker 会把 passwd/chpasswd 之类归为
# privilege 类并选 config profile，没有这两个文件就无法按交接文档恢复账号状态。
# 备份整体 AES-256 加密（口令只在 /etc/jarvis/backup.pass 与 Sir 的 Mac 上），
# 与同一份快照里的 /etc/jarvis 同等级敏感。
#
# 红队第 3 轮 high-5：以前每个文件都是 `cp -a ... 2>/dev/null || true`，shadow/gshadow
# 读失败（权限、SELinux、磁盘满）会被静默吞掉，脚本照样打印 backup-ok，broker 于是
# 带着一份缺凭据数据库的备份去执行 root 命令。现在：
#   * REQUIRED 清单里的文件必须存在、复制成功、且复制后 sha256 与源一致，任一不满足 → 非 0；
#   * 存在的可选文件同样必须复制成功；目录按**每个文件**的 sha256 核对（红队第 4 轮 medium）；
#   * 每个落地文件（含目录内文件）写进 MANIFEST，上传前/远端恢复校验都会按它逐个核对哈希，
#     并核对目录的路径集合（加文件/删文件/换内容都会失败）。
SYSTEM_ETC_REQUIRED="passwd group shadow gshadow sudoers"
SYSTEM_ETC_OPTIONAL="fstab crypttab hosts"

stage_system_config() {
  local out=$1
  local etc=${JARVIS_BACKUP_ETC_ROOT:-/etc}
  local dest="$out/etc/system-etc"
  local manifest="$out/etc/system-etc.manifest"
  local dirs="$out/etc/system-etc.dirs"
  local prefix f d src count src_count
  # 缺这些文件就无法按交接文档恢复账号/权限：必须存在且复制成功。
  local required=${SYSTEM_ETC_REQUIRED:-"passwd group shadow gshadow sudoers"}
  local optional=${SYSTEM_ETC_OPTIONAL:-"fstab crypttab hosts"}

  command -v sha256sum >/dev/null 2>&1 || { echo "FATAL: 缺少 sha256sum，无法校验配置快照"; return 1; }
  install -d -m 700 "$dest" "$out/etc/boot" "$out/etc/etc-ssh" || {
    echo "FATAL: 创建配置快照目录失败"; return 1; }
  : > "$manifest" || { echo "FATAL: 无法写 $manifest"; return 1; }
  : > "$dirs" || { echo "FATAL: 无法写 $dirs"; return 1; }
  # 清单里的相对路径以快照根为基准（生产是 snap/...），恢复校验时按同一基准核对。
  prefix=$(dirname "$out")/

  # 单文件：复制 + 立刻比对 sha256，任何一步失败都 FATAL。
  # 红队第 5 轮 medium：符号链接既不是普通文件，也会让 sha256sum 去读链接目标；
  # 配置项本身是链接时一律拒绝（快照必须自包含）。
  stage_file() {
    local source=$1 target_dir=$2 base target want_hash got_hash rel
    if [ -L "$source" ]; then
      echo "FATAL: 配置项是符号链接 ${source}（拒绝跟随）"; return 1
    fi
    base=$(basename "$source")
    target="$target_dir/$base"
    cp -a "$source" "$target" || { echo "FATAL: 复制失败 $source"; return 1; }
    want_hash=$(sha256sum "$source" | awk '{print $1}')
    got_hash=$(sha256sum "$target" | awk '{print $1}')
    [ -n "$want_hash" ] && [ "$want_hash" = "$got_hash" ] || {
      echo "FATAL: 复制后校验不一致 $source"; return 1; }
    rel=${target#"$prefix"}
    printf '%s  %s\n' "$want_hash" "$rel" >> "$manifest" || {
      echo "FATAL: 写配置清单失败 $rel"; return 1; }
    return 0
  }
  # 目录：复制后**逐文件**比对 sha256，并把每个文件的「相对路径 + 哈希」写进同一份清单。
  # 红队第 4 轮 medium：以前只核对文件数，内容被替换而数量不变时校验发现不了。
  # 侧车 system-etc.dirs 只记条目数，供恢复校验做交叉核对（清单条数 / 目录实际条数）。
  stage_dir() {
    local source=$1 target_root=$2 base target rel file sub want_hash got_hash count=0 links
    # 红队第 5 轮 medium：manifest/verify 只覆盖普通文件，目录里的符号链接会被
    # `cp -a` 原样带走却不进清单（链接目标事后还能变）。直接拒绝含链接的目录，
    # 宁可备份失败（fail-closed）也不留一条校验不到的路径。
    links=$(find "$source" -type l -print -quit)
    [ -z "$links" ] || { echo "FATAL: 配置快照目录含符号链接 ${links}（拒绝复制链接）"; return 1; }
    base=$(basename "$source")
    target="$target_root/$base"
    cp -a "$source" "$target_root/" || { echo "FATAL: 复制目录失败 $source"; return 1; }
    [ -d "$target" ] || { echo "FATAL: 目录未落地 $source"; return 1; }
    rel=${target#"$prefix"}
    while IFS= read -r -d '' file; do
      sub=${file#"$source"/}
      [ -n "$sub" ] || { echo "FATAL: 目录内路径异常 $file"; return 1; }
      [ -f "$target/$sub" ] || { echo "FATAL: 目录文件未复制 $source/$sub"; return 1; }
      want_hash=$(sha256sum "$file" | awk '{print $1}') || {
        echo "FATAL: 读取源文件哈希失败 $source/$sub"; return 1; }
      got_hash=$(sha256sum "$target/$sub" | awk '{print $1}') || {
        echo "FATAL: 读取快照文件哈希失败 $target/$sub"; return 1; }
      [ -n "$want_hash" ] && [ "$want_hash" = "$got_hash" ] || {
        echo "FATAL: 目录文件复制后校验不一致 $source/$sub"; return 1; }
      printf '%s  %s/%s\n' "$want_hash" "$rel" "$sub" >> "$manifest" || {
        echo "FATAL: 写配置清单失败 $rel/$sub"; return 1; }
      count=$((count + 1))
    done < <(find "$source" -type f -print0 | LC_ALL=C sort -z)
    printf '%s  %s\n' "$count" "$rel" >> "$dirs" || { echo "FATAL: 写目录清单失败 $rel"; return 1; }
    return 0
  }

  for f in $required; do
    src="$etc/$f"
    [ -f "$src" ] || { echo "FATAL: 必需文件缺失或不可读 ${src}（config profile 需要完整凭据快照）"; return 1; }
    stage_file "$src" "$dest" || return 1
  done
  for f in $optional; do
    src="$etc/$f"
    [ -e "$src" ] || continue
    [ -f "$src" ] || { echo "FATAL: 配置项不是普通文件 $src"; return 1; }
    stage_file "$src" "$dest" || return 1
  done
  for d in "$etc/sudoers.d" "$etc/firewalld"; do
    [ -e "$d" ] || continue
    [ -d "$d" ] || { echo "FATAL: 配置项不是目录 $d"; return 1; }
    stage_dir "$d" "$dest" || return 1
  done
  # 只留 sshd 配置，不复制 host key（恢复不需要，少扩散一份敏感材料）
  if [ -e "$etc/ssh/sshd_config" ]; then
    stage_file "$etc/ssh/sshd_config" "$out/etc/etc-ssh" || return 1
  fi
  if [ -e "$etc/ssh/sshd_config.d" ]; then
    stage_dir "$etc/ssh/sshd_config.d" "$out/etc/etc-ssh" || return 1
  fi
  # boot 目录允许被测试指到假根（JARVIS_BACKUP_BOOT_ROOT），生产上就是 /boot。
  local boot=${JARVIS_BACKUP_BOOT_ROOT:-/boot}
  for f in "$etc/default/grub" "$etc/sysconfig/iptables" "$etc/nftables.conf" \
           "$boot/grub2/grub.cfg"; do
    [ -e "$f" ] || continue
    stage_file "$f" "$out/etc/boot" || return 1
  done
  if [ -e "$boot/loader/entries" ]; then
    stage_dir "$boot/loader/entries" "$out/etc/boot" || return 1
  fi
  uname -r > "$out/etc/kernel.txt" 2>/dev/null || { echo "FATAL: 写 kernel.txt 失败"; return 1; }
  rpm -qa 'kernel*' > "$out/etc/kernels.txt" 2>/dev/null \
    || echo "WARN: rpm -qa 失败，kernels.txt 为空" >&2
  count=$(grep -c . "$manifest" || true)
  echo "config: $count 个文件已落盘并校验（MANIFEST=$(grep -c . "$dirs" || true) 个目录）"
  return 0
}

stage_snapshot() {
  local out=$1
  install -d -m 700 "$out/db" "$out/git" "$out/etc"
  if [ "$PROFILE" = full ]; then
    for db in $DB_LIST; do
      [ -f "$DATA/$db" ] || continue
      # .backup 走 SQLite 官方 API，WAL 模式下也是一致快照（不能直接 cp）
      # 守护进程正在写时可能短暂锁库：最多试 5 次，每次等锁 60 秒，间隔递增
      ok=0
      for attempt in 1 2 3 4 5; do
        if /usr/bin/sqlite3 -cmd ".timeout 60000" "$DATA/$db" ".backup '$out/db/$db'" 2>"$out/db/.err"; then ok=1; break; fi
        echo "WARN: $db 第 $attempt 次快照失败：$(cat "$out/db/.err")"; rm -f "$out/db/$db"; sleep $((attempt * 15))
      done
      rm -f "$out/db/.err"
      [ "$ok" = 1 ] || { echo "FATAL: $db 连续 5 次快照失败"; exit 1; }
      /usr/bin/sqlite3 "$out/db/$db" "PRAGMA quick_check;" | grep -qx ok || { echo "FATAL: $db 快照损坏"; exit 1; }
      echo "$db" >> "$out/db/MANIFEST"
    done
    # K0 执行内核的任务账本在它自己的授权根里，不在 loop-data。
    K0_DB=/var/lib/jarvis/k0/k0.sqlite3
    if [ -f "$K0_DB" ]; then
      /usr/bin/sqlite3 -cmd ".timeout 60000" "$K0_DB" ".backup '$out/db/k0.sqlite3'" || { echo "FATAL: k0.sqlite3 快照失败"; exit 1; }
      /usr/bin/sqlite3 "$out/db/k0.sqlite3" "PRAGMA quick_check;" | grep -qx ok || { echo "FATAL: k0.sqlite3 快照损坏"; exit 1; }
      echo "k0.sqlite3" >> "$out/db/MANIFEST"
    fi
    for f in daemon.heartbeat gateway-status.json controller_weights.json effort_budget.json evolution_schedule.json; do
      [ -f "$DATA/$f" ] || continue
      cp -p "$DATA/$f" "$out/db/" || { echo "FATAL: 复制运行状态文件失败 $f"; exit 1; }
    done
  else
    echo "profile=config：跳过数据库快照" > "$out/db/PROFILE"
  fi
  git --git-dir="$GITDIR" bundle create "$out/git/jarvis-all.bundle" --all >/dev/null 2>&1 \
    || { echo "FATAL: git bundle 失败（${GITDIR}）"; exit 1; }
  git -C /opt/jarvis rev-parse HEAD > "$out/git/HEAD" \
    || { echo "FATAL: 读 /opt/jarvis HEAD 失败"; exit 1; }
  cp -a /etc/jarvis "$out/etc/etc-jarvis" || { echo "FATAL: 复制 /etc/jarvis 失败"; exit 1; }
  install -d "$out/etc/systemd"
  local units=0 u
  for u in /etc/systemd/system/jarvis-*.service /etc/systemd/system/jarvis-*.timer; do
    [ -e "$u" ] || continue
    cp -a "$u" "$out/etc/systemd/" || { echo "FATAL: 复制单元失败 $u"; exit 1; }
    units=$((units + 1))
  done
  # 单元文件是 config profile 的核心：一个都没复制到说明备份不可用于恢复。
  [ "$units" -gt 0 ] || { echo "FATAL: 没有任何 jarvis-*.service/timer 被备份"; exit 1; }
  for d in /etc/systemd/system/jarvis-*.service.d; do
    [ -d "$d" ] || continue
    cp -a "$d" "$out/etc/systemd/" || { echo "FATAL: 复制单元 drop-in 失败 $d"; exit 1; }
  done
  if [ -e /etc/nginx/conf.d/jarvis-wss.conf ]; then
    cp -a /etc/nginx/conf.d/jarvis-wss.conf "$out/etc/" \
      || { echo "FATAL: 复制 nginx 配置失败"; exit 1; }
  fi
  stage_system_config "$out" || { echo "FATAL: 系统配置快照失败"; exit 1; }
}

# 解密 + 解包 + 每个库 integrity_check + git bundle verify + 配置清单逐项核对
verify_parts() {
  local dir=$1 prefix=$2 tmp
  tmp=$(mktemp -d /var/tmp/jarvis-verify.XXXXXX)
  cat "$dir/$prefix".part-* | openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass file:"$PASS" | tar -xzf - -C "$tmp"
  local bad=0 n=0
  if [ -f "$tmp/snap/db/MANIFEST" ]; then
    while read -r db; do
      n=$((n+1))
      /usr/bin/sqlite3 "$tmp/snap/db/$db" "PRAGMA integrity_check;" | grep -qx ok || { echo "FAIL integrity $db"; bad=$((bad+1)); }
    done < "$tmp/snap/db/MANIFEST"
  else
    echo "verify: 无数据库快照（profile=config）"
  fi
  # bundle verify 必须在仓库里跑；用一个空库验证，等于模拟“服务器整机丢了从零恢复”
  git init -q --bare "$tmp/verify.git"
  git --git-dir="$tmp/verify.git" bundle verify "$tmp/snap/git/jarvis-all.bundle" >/dev/null 2>&1 || { echo "FAIL git bundle"; bad=$((bad+1)); }
  # 配置快照完整性：清单必须在，条目数必须够，每个文件的 sha256 必须对得上。
  # 红队第 3 轮 high-5：没有这一步，缺 shadow/gshadow 的备份也会被当成“可恢复”。
  local manifest="$tmp/snap/etc/system-etc.manifest" dirs="$tmp/snap/etc/system-etc.dirs" links
  # 红队第 5 轮 medium：逐文件哈希清单只覆盖普通文件；快照里出现符号链接
  # 一律按不可恢复处理（stage 阶段已拒绝复制，这里再兜一次篡改过的备份）。
  if [ -d "$tmp/snap/etc/system-etc" ]; then
    links=$(find "$tmp/snap/etc/system-etc" -maxdepth 1 -type l -print -quit 2>/dev/null || true)
    [ -z "$links" ] || { echo "FAIL 配置快照含符号链接 ${links}"; bad=$((bad+1)); }
  fi
  if [ -f "$manifest" ]; then
    local entries=0 want got rel
    entries=$(grep -c . "$manifest" || true)
    [ "${entries:-0}" -ge 5 ] || { echo "FAIL 配置清单条目过少（${entries}）"; bad=$((bad+1)); }
    ( cd "$tmp" && sha256sum -c --quiet "$manifest" ) \
      || { echo "FAIL 配置清单哈希不符（${manifest}）"; bad=$((bad+1)); }
  else
    echo "FAIL 配置清单缺失（${manifest}）"
    bad=$((bad+1))
  fi
  if [ -f "$dirs" ] && [ -f "$manifest" ]; then
    local want rel listed actual got listed_count
    while read -r want rel; do
      [ -n "${rel:-}" ] || continue
      # ⓪ 目录里不许有符号链接（cp -a 会带走、清单却不记）
      links=$(find "$tmp/$rel" -type l -print -quit 2>/dev/null || true)
      [ -z "$links" ] || { echo "FAIL 目录含符号链接 ${rel}: ${links}"; bad=$((bad+1)); }
      # ① 清单里属于这个目录的条目数必须等于侧车声明的条数
      listed_count=$(awk -v p="$rel/" 'index($2, p) == 1 { n++ } END { print n + 0 }' "$manifest")
      [ "$listed_count" = "$want" ] || { echo "FAIL 目录清单条目数不符 ${rel}（声明 ${want}，清单 ${listed_count}）"; bad=$((bad+1)); }
      # ② 目录里实际的文件数与声明一致（数量维度）
      got=$(find "$tmp/$rel" -type f 2>/dev/null | wc -l | tr -d ' ')
      [ "$got" = "$want" ] || { echo "FAIL 目录条目数不符 ${rel}（清单 ${want}，实际 ${got}）"; bad=$((bad+1)); }
      # ③ 路径集合必须完全一致：偷偷加文件/改名/删文件都会在这里露出来
      listed=$(awk -v p="$rel/" 'index($2, p) == 1 { print substr($2, length(p) + 1) }' "$manifest" | LC_ALL=C sort)
      actual=$(find "$tmp/$rel" -type f 2>/dev/null | sed "s#^$tmp/$rel/##" | LC_ALL=C sort)
      [ "$listed" = "$actual" ] || {
        echo "FAIL 目录文件集合不符 ${rel}"; bad=$((bad+1));
        diff <(printf '%s\n' "$listed") <(printf '%s\n' "$actual") | sed 's/^/  /' || true
      }
    done < "$dirs"
  fi
  rm -rf "$tmp"
  [ "$bad" -eq 0 ] || { echo "FATAL: 恢复校验失败 $bad 项"; return 1; }
  echo "verify: $n 个数据库 + git bundle + 配置清单（${manifest}）可完整恢复"
}

do_backup() {
  [ -s "$PASS" ] || { echo "缺少 $PASS"; exit 1; }
  echo "profile: $PROFILE"
  work=$(mktemp -d /var/tmp/jarvis-backup.XXXXXX)
  trap 'rm -rf "${work:-}"' EXIT
  stage_snapshot "$work/snap"
  install -d "$work/out"
  tar -C "$work" -czf - snap | openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt -pass file:"$PASS" \
    | split -b $PART -d -a 3 - "$work/out/$NAME.tgz.enc.part-"
  rm -rf "$work/snap"
  verify_parts "$work/out" "$NAME.tgz.enc"
  local app remote; app=$(app_dir); remote="$app/$REMOTE_SUB/$NAME"
  local total=0
  for f in "$work/out/"*; do
    $BAIDU put "$f" "$remote" >/dev/null
    total=$((total + $(stat -c%s "$f")))
  done
  # 远端核对：片数与总大小必须一致
  local listing rcount rsize lcount
  listing=$($BAIDU ls "$remote")
  rcount=$(printf '%s\n' "$listing" | grep -c "part-" || true)
  rsize=$(printf '%s\n' "$listing" | awk '{gsub(",","",$1); s+=$1} END {print s+0}')
  lcount=$(ls "$work/out" | wc -l)
  [ "$rcount" = "$lcount" ] && [ "$rsize" = "$total" ] || { echo "FATAL: 远端核对不符 本地 $lcount 片/$total 字节，远端 $rcount 片/$rsize 字节"; exit 1; }
  echo "uploaded: ${remote}（$lcount 片，$total 字节，远端核对一致）"
  # 稳定机器可读回执：jarvis-root-broker 只认这一行（或兼容旧 uploaded 行）。
  echo "backup-ok: name=$NAME remote=$remote parts=$lcount bytes=$total profile=$PROFILE"
  # 远端只留最近 KEEP_REMOTE 份
  $BAIDU ls "$app/$REMOTE_SUB" | awk '{print $NF}' | sed 's#/$##' | grep "/jarvis-[0-9]" | sort | head -n -$KEEP_REMOTE | while read -r old; do
    $BAIDU rm "$old" >/dev/null && echo "pruned: $old"
  done
}

do_verify_remote() {
  local app; app=$(app_dir)
  local name=${1:-$($BAIDU ls "$app/$REMOTE_SUB" | awk '{print $NF}' | sed 's#/$##' | grep "/jarvis-[0-9]" | sort | tail -1 | xargs basename)}
  work=$(mktemp -d /var/tmp/jarvis-restore.XXXXXX)
  trap 'rm -rf "${work:-}"' EXIT
  $BAIDU ls "$app/$REMOTE_SUB/$name" | awk '{print $NF}' | while read -r p; do
    $BAIDU get "$p" "$work/$(basename "$p")" >/dev/null
  done
  echo "downloaded: ${name}（$(ls "$work" | wc -l) 片）"
  verify_parts "$work" "$name.tgz.enc"
}

case "${1:-}" in
  --list) $BAIDU ls "$(app_dir)/$REMOTE_SUB" ;;
  --verify-remote) do_verify_remote "${2:-}" ;;
  --profile)
    PROFILE="${2:-}"
    case "$PROFILE" in
      full|config) ;;
      *) echo "unknown profile: ${PROFILE}（只支持 full / config）"; exit 2 ;;
    esac
    do_backup ;;
  --profile=*)
    PROFILE="${1#--profile=}"
    case "$PROFILE" in
      full|config) ;;
      *) echo "unknown profile: ${PROFILE}（只支持 full / config）"; exit 2 ;;
    esac
    do_backup ;;
  "") do_backup ;;
  *) echo "unknown option"; exit 2 ;;
esac
