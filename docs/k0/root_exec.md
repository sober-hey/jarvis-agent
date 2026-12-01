# K0 `root.exec` 协议与部署

状态：代码已合入仓库，**默认 shadow**；服务器部署与 `LIVE` 放行由 Hermes 执行。
本文是给部署者/接手 AI 的完整说明：协议、风险分级、备份闸门、目录权限、单元文件、验收与回滚。

---

## 1. 为什么需要它

`jarvis-daemon` 以 `jarvis` 用户运行且 `NoNewPrivileges=yes`，`sudo` 在它里面必然失败。
已有的 `system.maintain` 只能执行固定的维护子命令；遇到“必须 root 才能做、但不在白名单里”的
操作（改 unit、改 nginx、装包、动 `/opt/jarvis`、改用户/防火墙……）时，JARVIS 需要一个受控的
提权通道。

`root.exec` 的设计只有一条铁律：

> **可能危及内核/系统的命令，先把一份真上传成功的备份和一份交接文档放到 Sir 的百度网盘，
> 两者都核对成功后，才允许执行。任一失败 → 拒绝执行并回执原因。**

这样即使命令把机器弄挂，另一个 AI 也能凭网盘里的备份 + `HANDOFF-<id>.md` 从零修复。

## 2. 数据流

```
JARVIS (jarvis 用户)
  └─ K0 handler root.exec
       └─ 写 /run/jarvis-root-exec/queue/<32hex>.json   (queue root:jarvis 1770)
            └─ systemd .path: jarvis-root-broker.path
                 └─ root 执行 /usr/local/libexec/jarvis-root-broker
                      ├─ 校验请求（属主/大小/字段/schema）
                      ├─ 风险分级（只读白名单 + 真实路径）
                      ├─ 高危：backup_server.sh（真上传 + 远端核对）
                      │        → 写 HANDOFF-<id>.md 并上传到同一备份目录 + 核对
                      │        → 任一失败：写结果，命令不执行
                      ├─ 执行 argv（无 shell，进程组超时）
                      ├─ 结果原子写 /run/jarvis-root-exec/results/<id>.json (0640 root:jarvis)
                      └─ 审计追加 /var/log/jarvis-root-broker.jsonl (0600)
                 └─ JARVIS 下一轮轮询 results/<id>.json，把 rc/输出摘要写进 mind 事件
```

## 3. 请求协议 `root_exec_req/1`

```json
{
  "schema": "root_exec_req/1",
  "id": "0123456789abcdef0123456789abcdef",
  "job_id": "k0t-...",
  "argv": ["systemctl", "restart", "nginx"],
  "reason": "改完 nginx.conf 后重启验证",
  "timeout_s": 120.0,
  "handoff": "可选：JARVIS 写的交接说明（markdown，≤16000 字符）"
}
```

| 字段 | 必填 | 约束 |
| --- | --- | --- |
| `schema` | 是 | 固定 `root_exec_req/1` |
| `id` | 是 | 32 位小写 hex；必须与文件名 `<id>.json` 一致 |
| `job_id` | 否 | K0 job id，`[a-z0-9][a-z0-9._-]{7,63}` |
| `argv` | 是 | 1..64 个非空字符串，每个 ≤4096 字符，不含 NUL，**不经过 shell** |
| `reason` | 是 | 非空，≤2000 字符 |
| `timeout_s` | 否 | 命令自身超时，1..1800 秒，默认 120 |
| `handoff` | 否 | 交接说明，≤16000 字符；高危时原样写入交接文档 |

注意 `timeout_s`（命令超时）与 K0 请求级 `timeout_s`（整个 job 的期限）不是同一个东西。
高危命令的 job 期限必须覆盖“备份 + 上传 + 命令”，建议 ≥2400 秒；`root.exec` 的 kind 上限是
7200 秒，默认 1800 秒。

## 4. 回执协议 `root_exec_res/1`

成功：

```json
{
  "schema": "root_exec_res/1",
  "id": "...",
  "ok": true,
  "executed": true,
  "rc": 0,
  "stdout": "…（末尾 ≤8192 字符）",
  "stderr": "",
  "stdout_truncated": false,
  "stderr_truncated": false,
  "duration_s": 1.2,
  "risk": {"level": "high", "profile": "config", "hits": [{"rule": "...", "category": "...", "detail": "..."}], "hit_count": 1},
  "backup": {"ok": true, "name": "jarvis-20261029-120000", "remote": "/apps/.../jarvis-20261029-120000", "parts": 3, "bytes": 1572864, "profile": "config", "duration_s": 42.0},
  "handoff": {"ok": true, "remote": "/apps/.../jarvis-20261029-120000/HANDOFF-<id>.md", "bytes": 8192}
}
```

失败时同样带 `id/executed/risk`，并给出 `error`：

| `error` | 含义 | 命令执行了吗 |
| --- | --- | --- |
| `backup_failed:*` | 备份脚本失败/超时/输出不可解析/远端核对失败 | **没有** |
| `handoff_failed:*` | 交接文档上传或核对失败 | **没有** |
| `rejected:*` | 请求不合法（属主、schema、字段、大小） | **没有** |
| `timeout` | 命令超时，进程组已杀 | 可能已部分执行 |
| `exit_<rc>` | 命令跑完但退出码非 0 | **执行了** |
| `spawn_failed:*` | 命令无法启动 | 没有 |

`ok` 仅在“执行了且 rc=0”时为真。非 0 退出在 K0 里是 `state=FAILED`、`error_code=root_exec_failed`，
但回执仍保留 `rc/stdout/stderr`，下一轮思考能看到；备份/交接失败是 `root_exec_refused`。
因为 handler 在入队后必须把 effect 记成“可能已发生”，runner 的 `effect_applied` 对这两种失败都
会是保守的 true；回执里的 `executed=false` 才是“命令没跑”的准确依据。

## 5. 风险分级（只读白名单 + 真实路径）

纯函数 `classify(argv)`：**不执行**任何命令、不写任何文件；只读文件系统元数据
（`os.path.realpath` / `os.lstat`）来判断参数真正指向哪里。

判级只有一条主规则：**只有“能证明只读”的 argv 才是 `low`**，其余一律 `high`。

1. `argv[0]` 必须是**裸命令名**，或 realpath 后正好等于可信目录下的**同名文件**
   （`/usr/bin`、`/usr/sbin`、`/bin`、`/sbin`；`/bin/cat` 在合并 /usr 的系统上
   解析成 `/usr/bin/cat`，同名所以仍可 low）。红队第 5 轮 critical：旧实现按
   原始字符串前缀判断，`/usr/bin/../tmp/id` 前缀匹配 /usr/bin/、basename 又借
   `id` 拿到 low，最后以 root 执行了调用方给的路径。现在非裸名一律 realpath，
   入口与目标都必须是 root 属主、组/其他不可写的普通文件，所在目录也属 root 且
   组/其他不可写；裸名只按固定 PATH `TRUSTED_EXEC_PATH` 解析。满足这一条后，
   basename 还要在 `READ_ONLY_SPECS` 里（正向**选项**登记表，见下）；
2. **每个选项都必须落在该命令的登记集合内**，精确匹配：
   - 短选项组按 getopt 语义拆开逐个校验：`-abc` → `-a -b -c`；
   - 取值型选项在组里不是最后一个字符时，剩余字符就是它的值（`-n50` → `-n 50`）；
     否则值取下一个 token；
   - 长选项 `--opt=val` 拆成键与值，键必须登记，值非空、≤256 字符、不以 `-` 开头；
   - **没登记的选项一律 `high`**（`journalctl --cursor-file`、`hostname -F/tmp/x`、
     `dnf list --refresh` 都是这条兜住的）。
3. 参数里没有可写/可执行的词（`--to-command`、`--in-place`、`-exec`、`-delete`、
   `-fprintf`、`-fls`、`--compress-program` 等，登记表之外的第二道闸）；
4. 位置参数形状合法：`none`（不许有，如 `hostname`/`journalctl`/`uptime`/`free`）、
   `paths`（必须是路径类，如 `cat`/`ls`/`df`/`du`）、`any`（自由文本，如 `grep` 的模式、
   `systemctl` 的 unit 名），再叠一层动词校验：`systemctl` 只认只读动词、`rpm` 必须带
   `-q/-V`、`dnf/yum/dnf5/microdnf` 只认查询动词、`ip` 只认 `<对象> show|list`、
   `date` 的位置参数只允许 `+格式`、`find` 的位置参数只允许路径与 `( ) !`、
   `firewall-cmd` 只认固定开关；
5. 所有像路径的参数（含 `=`、`,` 切开的片段）经 realpath 后不落在受保护前缀里。

任何一条不满足 → `high`：先备份 + 交接文档，成功后才执行。

**为什么是正向表**：红队连续三轮用“没被列进黑名单的写参数”打穿这个闸门
（`journalctl --cursor-file=/tmp/x` 写任意文件、`hostname -F/tmp/name` 用 getopt 拼接、
`dnf list --refresh` 刷写 root 缓存）。黑名单只能证明“我认出了这些危险”，正向表才能
证明“这条命令只会读”。代价是覆盖面收窄：`ls --color=always`（可选参数歧义）、
`cat notes.txt`（不是路径类）这类写法现在都算 `high`。

登记表（`READ_ONLY_SPECS`，`READ_ONLY_COMMANDS` 就是它的键集合）：

- 文件/文本：`cat tac head tail nl ls stat file readlink realpath basename dirname
  wc cut grep egrep fgrep rg md5sum sha1sum sha256sum cksum cmp diff od hexdump
  strings find`
- 系统状态：`ps pstree free uptime uname id groups whoami who w last lastlog vmstat
  iostat mpstat pidstat lsof nproc getconf getenforce sestatus lsblk lsmod lscpu
  lspci lsusb lsns blkid findmnt mountpoint df du ss netstat printenv which`
- 带动词/专用校验：`systemctl journalctl rpm dnf dnf5 yum microdnf ip date hostname
  firewall-cmd`

要放宽只能往登记表里加命令或加选项，并在评审里说明这个选项为什么不可写。

黑名单时代能绕过的东西，现在都由这条主规则兜住，并显式列入 `OPAQUE_COMMANDS` 便于
审计定位：`awk/gawk/mawk` 的 `system()`、`sed` 的 `e` 命令与 `-i`、`tar
--to-command`/`--checkpoint-action`、`vim -c`、`less` 的 `!`、`git -c core.pager=`、
`make`、`ssh -o ProxyCommand`、`curl -o`、`tee`、`install`、`sort -o`、`uniq in out`、
`xargs`。**所有写文件的命令都是 high，即使目标在 `/tmp`**——`/tmp/link` 可能是符号
链接，`rm -rf /tmp/link/` 这类写法会跟进去。

### 5.1 路径、符号链接与残余风险

- 每个像路径的参数（以 `/`、`./`、`../` 开头或含 `/`）都做 `os.path.realpath`：
  相对路径按 `/` 解析（执行时 `cwd="/"`），目标不存在时解析到最近存在的父目录。
  **真实路径**再跑一遍下面的前缀表，命中记为 `symlink-path:<前缀>`。
  所以 `ln -s /etc/shadow /tmp/x` 之后 `cat /tmp/x` 会被判成 high。
- 写类命令的目标本身是符号链接时（`cp`/`mv`/`install`/`rm`/`ln`/`tee`/`dd`/
  `truncate`/`chmod`/…），额外记一条 `symlink-write-target`，供审计与交接文档定位。
- 残余 TOCTOU（**已接受风险**，Hermes 2026-10-30 裁决第 4 条）：分级检查路径后、
  执行前，jarvis 仍可把参数里的符号链接换成受保护文件。自查结论：这个窗口不能
  变成“写”或“执行”——low 只可能来自选项登记表里证明过只读的命令（能执行/能写
  的选项都没登记 → high），而 `argv[0]` 在决策时已 realpath 到 root 属主、组/其他
  不可写的可信目录文件，执行层用的就是这个绝对路径。所以换链接只改变**读什么**
  （多读一份 root 本来就能读的文件，不改系统状态），不改变**执行什么、写什么**，
  不构成绕过备份闸门，按已接受风险处置、不升 high。登记表另有一道结构性词网
  （`DANGEROUS_OPTION_FRAGMENTS` + `test_registry_has_no_dangerous_option_names`），
  拦住以后把 `pre/exec/command/output/...` 一类选项加回登记表的编辑。
- `argv[0]` 是任何非裸名、且 realpath 不在 `/usr/bin`、`/usr/sbin`、`/bin`、`/sbin`
  的路径（`/tmp/evil`、`/usr/bin/../tmp/id`、`/opt/jarvis/x`、`/usr/local/bin/x`）
  → **high**；执行层解析不出可信文件时直接回 `untrusted_argv0`，不备份、不执行。
  执行时 `argv[0]` 一律替换成 broker 自己解析出的绝对路径，调用方给的路径永不
  直接执行。root 在可信目录里建的别名链接（`/usr/bin/awk` → `gawk`）执行层可以
  解析，但入口与目标都要过属主/权限检查；非裸名的这种别名在**分级**时仍按
  “非同名”算 high（例如 `/usr/bin/egrep`），只是 high 之后可以正常执行。
  要跑 `/opt/jarvis` 里的脚本，请用可信解释器作 `argv[0]`（`bash /opt/jarvis/scripts/x.sh`、
  `python3 …`，都是 high），不要把脚本路径直接当 `argv[0]`——那会被 `untrusted_argv0` 拒绝。
- 取值型选项的“贴身值”（`-n50`、`-F/tmp/x`）按 getopt 语义拆成值与选项：值不要求是
  路径类，但仍会过路径规则（含 realpath），且不允许以 `-` 开头（否则等于在取值位置又
  塞了一个选项）。所以 `hostname -F/tmp/name` 会先被拆成“`-F` 带值 `/tmp/name`”，
  而 `-F` 没登记 → high。

### 5.2 规则类别（命中任意一条即 high）

| 类别 | 触发 |
| --- | --- |
| `code` | 参数/路径涉及 `/opt/jarvis`（含执行其中的脚本） |
| `config` | `/etc/systemd`、`/usr/lib/systemd/system`、`/lib/systemd/system`、`/etc/jarvis`、`/etc/nginx`、`/usr/local/libexec`；`cp/mv/install/rm/tee/sed/rsync/chmod/...` 写入 `/etc/...` 也命中（只读的 `cat /etc/hosts` 不命中） |
| `data` | `/var/lib/jarvis`（数据库/数据；比 spec 的 `*.db` 更宽） |
| `boot` | `/boot`、`/etc/default/grub`、`/etc/grub.d`、`/etc/fstab`、`/etc/crypttab`；`grubby`、`grub2-*`、`kexec`、`reboot`、`shutdown`、`poweroff`、`halt`、`init`；`systemctl reboot/poweroff/kexec/...` |
| `package` | `dnf/yum/microdnf/rpm/apt/apt-get/dpkg/snap/flatpak/npm/yarn/pnpm/gem/cargo`，以及 `pip/pip3`；只读查询（`rpm -q`、`dnf list`…）由白名单守卫放行 |
| `kernel` | `/proc/sys`、`/sys/`；`modprobe/insmod/rmmod/depmod/sysctl/setenforce/semanage/mount/umount/swapon/swapoff/dd/blkdiscard/fdisk/sfdisk/gdisk/parted/wipefs`，`mkfs*`/`fsck*` |
| `service` | `systemctl` 的启停/改单元动词与 `service <unit> ...`；不限于 jarvis-*/nginx/sshd，任何 unit 都先备份 |
| `privilege` | `useradd/usermod/userdel/groupadd/groupmod/groupdel/gpasswd/newusers/chpasswd/passwd/visudo/vipw/vigr`；`chmod/chown/chgrp/chattr/setfacl` 带 `-R/--recursive`；`setcap`；`/etc/shadow`、`/etc/gshadow`、`/etc/passwd`、`/etc/sudoers` |
| `firewall` | `firewall-cmd/firewall-offline-cmd/iptables/ip6tables/nft/ufw`；`/etc/firewalld`、`/etc/sysconfig/iptables`、`/etc/nftables.conf` |
| `access` | `/etc/ssh`、`/root` |
| `opaque` | `sh/bash/dash/zsh/ksh/csh/tcsh/fish/su/sudo/doas/env/xargs/unshare/nsenter/perl/ruby/node/php/lua/busybox/python*`、`awk/gawk/mawk/nawk/sed/ed/tar/bsdtar/make/gmake/vim/vi/nano/emacs/less/more/git/ssh/scp/sftp`、`find -exec/-execdir/-ok/-delete`、`systemd-run/chroot/pivot_root/setns/capsh/crontab/at/batch/docker/podman/nerdctl`：静态看不穿，一律升级 |
| `disk` | `rm`/`mv` 指向 `/`、`/etc`、`/usr`、`/var`、`/opt`、`/boot`、`/root`、`/home`、`/srv`、`/lib`、`/bin`、`/sbin`、`/dev`；或 `rm`/`mv` 的绝对路径不在 `/tmp`、`/var/tmp`、`/dev/shm` 下 |
| `unverified` | 白名单闸门：没命中上面任何规则，但也不能证明只读（`rm -rf /tmp/x`、`mkdir`、`touch`、`awk`、`chmod 755`、未知工具……）。按“无法证明安全”升级 |
| `opaque` | 另：`argv[0]` 不是裸名、realpath 也不在 `/usr/bin`、`/usr/sbin`、`/bin`、`/sbin`（`/tmp/evil`、`/usr/bin/../tmp/id`、`/usr/libexec/x`、`/usr/local/bin/x`、`/opt/jarvis/x`…），按“无法证明安全”升级为 full；执行层对这类 argv 直接回 `untrusted_argv0`（不备份、不执行）。只读白名单里的别名链接（`/usr/bin/egrep`）同样按“非同名”升 high，但可正常执行 |

`unverified` 属于 full 档（最全备份）。想让它变 low，唯一办法是把它加进白名单并证明只读。

备份 profile：

- `config`：命中 config/service/boot/privilege/firewall 时使用。包含代码 git bundle + HEAD、
  `/etc/jarvis`、jarvis systemd 单元、nginx 配置，以及 `stage_system_config` 追加的
  `/etc/{passwd,group,shadow,gshadow,sudoers}`（**必需清单**）与
  `fstab/crypttab/hosts`（存在则必须复制成功）、`sudoers.d`、`firewalld`、`sshd_config`、
  GRUB/引导配置、内核版本清单。**不含数据库快照。**
  `shadow`/`gshadow` 必须在里面：`passwd`/`chpasswd` 这类请求被判成 privilege 类后
  走的就是 config profile，缺了这两个文件就无法按交接文档恢复账号状态。
  **完整性语义**：必需清单里的文件缺失、不可读或复制失败 → 脚本非 0 退出、不打印
  `backup-ok`，broker 于是拒绝执行；每个落地文件写进 `snap/etc/system-etc.manifest`
  （sha256 + 相对路径）。**目录也逐文件入清单**（红队第 4 轮 medium）：`sudoers.d`、
  `firewalld`、`sshd_config.d`、`loader/entries` 复制后对目录内每个文件算源/目标 sha256
  并写入同一份 manifest，`system-etc.dirs` 只记该目录的条目数做交叉核对。上传前的本地解密
  校验（`verify_parts`）和 `--verify-remote` 三步都查：① `sha256sum -c` 逐个文件对哈希；
  ② `system-etc.dirs` 声明的条目数与 manifest 里该目录的条目数一致；③ 恢复出来的目录里
  实际文件集合（相对路径排序后）与 manifest 里的路径集合完全相同 —— **文件被换内容但数量
  不变**、**偷偷加一个文件**、**少一个文件**都算失败。
  **符号链接一律拒绝**（红队第 5 轮 medium）：`sudoers.d`、`firewalld`、`sshd_config.d`、
  `loader/entries` 等目录里只要出现链接，`stage_dir` 直接 FATAL、不复制（单文件配置项
  是链接也一样）；`verify_parts` 还会拒绝含链接的快照。理由：链接不带哈希、目标事后
  可变，`cp -a` 会把它原样打进备份却逃过逐文件清单。
- `full`：命中 code/data/package/kernel/opaque/disk/access/unverified 时使用。
  = config + 全部 SQLite 快照 + K0 账本 + 运行状态文件。

### 5.3 选项级审计（红队第 4 轮 critical）

红队第 4 轮证明：**“命令是只读的”不等于“它的每个选项都是只读的”**。`rg` 本身只读，
但 `rg --pre='<cmd>'` 会以当前权限执行任意程序，而它又登记在正向表里 → 一条 low 请求
直接拿到 root 执行权，完全绕过备份闸门。所以本轮把登记表按**选项**逐条重审了一遍。

判定准则（命中任意一条就不登记，长名短名一起删）：

1. **能执行外部程序**：`--pre`（rg）、`--to-command`（tar）、`-exec*`（find）、`-z`（file，
   fork gzip/bzip2/xz 解压）。这类选项把“只读命令”变成“任意代码执行的入口”。
2. **能写文件**：`-c/--cache-file`（blkid 创建/更新缓存）、`-C`（file 编译 magic）、
   `-o FILE`（sort/curl 一类）、`--cursor-file`/`--vacuum*`/`--rotate`/`--flush`（journalctl）。
3. **能读取并执行配置**：`--config`、`-c` 指定任意配置文件、pager/editor/hook/plugin 一类。
4. **能跟随设备/特殊文件或无限阻塞**：`-s/--special-files`（file 直接读块设备）、
   `--events`（ss 等事件）、`-r`（lsof 反复轮询）、间隔型位置参数（`vmstat 1`）。

**环境已清空**：`run_process` 使用 `_clean_env()`，只给
`PATH=/usr/sbin:/usr/bin:/sbin:/bin`、`HOME=/root`、`LANG/LC_ALL=C`、`TZ=UTC`。
`RIPGREP_CONFIG_PATH`、`GREP_OPTIONS`、`POSIXLY_CORRECT`、`PAGER`、`LESS`、`EDITOR`、
`BASH_ENV`、`LD_*` 一律不存在，所以“靠环境变量塞配置文件/分页器/加载器”的路径对登记表内
命令不成立；`HOME=/root` 下只有 root 能写的文件（rpm 的 `~/.rpmmacros` 等），JARVIS 侧
无法预置。

**结构性命名网**：`DANGEROUS_OPTION_FRAGMENTS = (pre, pager, exec, command, output, save,
log, cursor, config, editor, shell, script, hook, plugin, load)`。登记表里任何选项名（短名、
长名都算）包含其中之一，`test_registry_has_no_dangerous_option_names` 直接失败；词表本身
也被 `test_dangerous_fragment_list_is_the_agreed_one` 钉死，改小词表同样会红。这条网的字面
含义是“宁可少支持一个开关”，不是运行时判据（运行时只认正向表），作用是把“以后有人顺手加
一个 `--output-file`”挡在评审之前。

下表就是这次审计的结论，**逐命令**列出当前允许的选项与放行理由；下面的测试
`test_documented_audit_table_matches_the_registry` 会把这张表与 `READ_ONLY_SPECS` 逐项比对，
表和代码不同步就失败（防止文档漂移）。

<!-- ROOT_EXEC_OPTION_TABLE_START -->
| 命令 | 允许的选项（正向登记，逐项） | 为什么安全 |
| --- | --- | --- |
| `cat` | `-A` `-E` `-T` `-b` `-e` `-n` `-s` `-t` `-u` `-v` `--help` `--number` `--number-nonblank` `--show-all` `--show-ends` `--show-nonprinting` `--show-tabs` `--squeeze-blank` `--version` | 只把文件内容写到 stdout；所有选项都是显示控制，不改文件、不起子进程 |
| `tac` | `-b` `-r` `-s` `--before` `--help` `--regex` `--separator` `--version` | 同上，只逆序输出 |
| `head` | `-c` `-n` `-q` `-v` `-z` `--bytes` `--help` `--lines` `--quiet` `--silent` `--verbose` `--version` `--zero-terminated` | 只读前 N 行/字节；没有 `-f`（跟随会阻塞） |
| `tail` | `-c` `-n` `-q` `-v` `-z` `--bytes` `--help` `--lines` `--quiet` `--silent` `--verbose` `--version` `--zero-terminated` | 只读后 N 行/字节；没有 `-f/--follow` |
| `nl` | `-b` `-d` `-f` `-i` `-l` `-n` `-s` `-v` `-w` `--help` `--version` | 加行号输出 |
| `ls` | `-1` `-A` `-C` `-F` `-I` `-L` `-Q` `-R` `-S` `-T` `-X` `-Z` `-a` `-d` `-g` `-h` `-i` `-l` `-m` `-n` `-o` `-p` `-r` `-s` `-t` `-w` `-x` `--all` `--almost-all` `--block-size` `--classify` `--directory` `--format` `--help` `--hide` `--human-readable` `--ignore` `--inode` `--numeric-uid-gid` `--recursive` `--reverse` `--size` `--sort` `--tabsize` `--time` `--time-style` `--version` `--width` | 只列目录项；`-o` 是“长格式省略组名”，不是输出文件 |
| `stat` | `-L` `-c` `-f` `-t` `--dereference` `--file-system` `--format` `--help` `--printf` `--terse` `--version` | 只读 inode 元数据，`-c/--printf` 只格式化到 stdout |
| `file` | `-L` `-N` `-b` `-h` `-i` `-l` `-v` `--brief` `--dereference` `--help` `--list` `--mime` `--mime-encoding` `--mime-type` `--no-dereference` `--version` | 只读文件头做类型判定；`-z/-s/-C` 与全部取值选项已删（见 5.4） |
| `readlink` | `-e` `-f` `-m` `-n` `-q` `-s` `-v` `-z` `--canonicalize` `--canonicalize-existing` `--canonicalize-missing` `--help` `--no-newline` `--quiet` `--silent` `--verbose` `--version` `--zero` | 只解析链接目标 |
| `realpath` | `-P` `-e` `-m` `-q` `-s` `-z` `--canonicalize-existing` `--canonicalize-missing` `--help` `--physical` `--quiet` `--relative-base` `--relative-to` `--strip` `--version` `--zero` | 只解析路径（`-L/--logical` 已删：分级本来就要真实路径） |
| `basename` | `-a` `-s` `-z` `--help` `--multiple` `--suffix` `--version` `--zero` | 纯字符串处理 |
| `dirname` | `-z` `--help` `--version` `--zero` | 纯字符串处理 |
| `wc` | `-L` `-c` `-l` `-m` `-w` `--bytes` `--chars` `--help` `--lines` `--max-line-length` `--version` `--words` | 只计数 |
| `cut` | `-b` `-c` `-d` `-f` `-s` `-z` `--bytes` `--characters` `--complement` `--delimiter` `--fields` `--help` `--only-delimited` `--version` `--zero-terminated` | 只切列到 stdout |
| `grep` | `-A` `-B` `-C` `-E` `-F` `-G` `-H` `-I` `-L` `-P` `-R` `-Z` `-a` `-b` `-c` `-d` `-e` `-f` `-h` `-i` `-l` `-m` `-n` `-o` `-q` `-r` `-s` `-v` `-w` `-x` `-y` `-z` `--after-context` `--basic-regexp` `--before-context` `--byte-offset` `--color` `--colour` `--context` `--count` `--dereference-recursive` `--directories` `--exclude` `--exclude-dir` `--extended-regexp` `--file` `--files-with-matches` `--files-without-match` `--fixed-strings` `--help` `--ignore-case` `--include` `--invert-match` `--label` `--line-number` `--line-regexp` `--max-count` `--no-filename` `--no-messages` `--null` `--null-data` `--only-matching` `--perl-regexp` `--quiet` `--recursive` `--regexp` `--silent` `--text` `--version` `--with-filename` `--word-regexp` | 只读匹配；`-d` 只接受 skip/read/recurse，无 `--include` 型写入 |
| `egrep` | `-A` `-B` `-C` `-H` `-I` `-L` `-R` `-Z` `-a` `-b` `-c` `-d` `-e` `-f` `-h` `-i` `-l` `-m` `-n` `-o` `-q` `-r` `-s` `-v` `-w` `-x` `-z` `--after-context` `--before-context` `--byte-offset` `--color` `--context` `--count` `--dereference-recursive` `--directories` `--exclude` `--exclude-dir` `--file` `--files-with-matches` `--files-without-match` `--help` `--ignore-case` `--include` `--invert-match` `--label` `--line-number` `--line-regexp` `--max-count` `--no-filename` `--no-messages` `--null` `--null-data` `--only-matching` `--quiet` `--recursive` `--regexp` `--silent` `--text` `--version` `--with-filename` `--word-regexp` | 同 `grep` |
| `fgrep` | `-A` `-B` `-C` `-H` `-I` `-L` `-R` `-Z` `-a` `-b` `-c` `-d` `-e` `-f` `-h` `-i` `-l` `-m` `-n` `-o` `-q` `-r` `-s` `-v` `-w` `-x` `-z` `--after-context` `--before-context` `--byte-offset` `--color` `--context` `--count` `--dereference-recursive` `--directories` `--exclude` `--exclude-dir` `--file` `--files-with-matches` `--files-without-match` `--help` `--ignore-case` `--include` `--invert-match` `--label` `--line-number` `--line-regexp` `--max-count` `--no-filename` `--no-messages` `--null` `--null-data` `--only-matching` `--quiet` `--recursive` `--regexp` `--silent` `--text` `--version` `--with-filename` `--word-regexp` | 同 `grep` |
| `rg` | `-0` `-A` `-B` `-C` `-E` `-F` `-H` `-I` `-N` `-P` `-S` `-T` `-a` `-b` `-c` `-e` `-f` `-g` `-i` `-j` `-l` `-m` `-n` `-o` `-q` `-r` `-s` `-t` `-u` `-v` `-w` `-x` `--after-context` `--before-context` `--byte-offset` `--case-sensitive` `--color` `--colors` `--column` `--context` `--context-separator` `--count` `--encoding` `--field-context-separator` `--field-match-separator` `--file` `--files` `--files-with-matches` `--fixed-strings` `--glob` `--heading` `--help` `--hidden` `--ignore-case` `--ignore-file` `--invert-match` `--json` `--line-number` `--line-regexp` `--max-count` `--max-depth` `--no-filename` `--no-heading` `--no-ignore` `--no-ignore-dot` `--no-ignore-exclude` `--no-ignore-files` `--no-ignore-global` `--no-ignore-messages` `--no-ignore-parent` `--no-ignore-vcs` `--no-line-number` `--no-messages` `--null` `--only-matching` `--passthru` `--path-separator` `--pcre2` `--quiet` `--regexp` `--replace` `--smart-case` `--sort` `--stats` `--text` `--threads` `--trim` `--type` `--type-not` `--unrestricted` `--version` `--with-filename` `--word-regexp` | 只读搜索；`--pre/--pre-glob` 已删（critical，见 5.4） |
| `md5sum` | `-b` `-c` `-t` `-w` `-z` `--binary` `--check` `--help` `--ignore-missing` `--quiet` `--status` `--strict` `--tag` `--text` `--version` `--warn` `--zero` | 只算摘要；`-c/--check` 只读校验清单，不执行清单里的行 |
| `sha1sum` | `-b` `-c` `-t` `-w` `-z` `--binary` `--check` `--help` `--ignore-missing` `--quiet` `--status` `--strict` `--tag` `--text` `--version` `--warn` `--zero` | 同 `md5sum` |
| `sha256sum` | `-b` `-c` `-t` `-w` `-z` `--binary` `--check` `--help` `--ignore-missing` `--quiet` `--status` `--strict` `--tag` `--text` `--version` `--warn` `--zero` | 同 `md5sum` |
| `cksum` | `-a` `-b` `-t` `-z` `--algorithm` `--help` `--version` `--zero` | 只算校验和 |
| `cmp` | `-b` `-i` `-l` `-n` `-s` `--bytes` `--help` `--ignore-initial` `--print-bytes` `--quiet` `--silent` `--verbose` `--version` | 只比较两个文件 |
| `diff` | `-B` `-C` `-E` `-F` `-I` `-L` `-N` `-S` `-U` `-X` `-Z` `-a` `-c` `-i` `-p` `-q` `-r` `-s` `-t` `-u` `-w` `-x` `-y` `--brief` `--context` `--exclude` `--exclude-from` `--expand-tabs` `--from-file` `--help` `--horizon-lines` `--ignore-all-space` `--ignore-blank-lines` `--ignore-case` `--ignore-matching-lines` `--ignore-space-change` `--label` `--new-file` `--no-dereference` `--recursive` `--report-identical-files` `--show-c-function` `--show-function-line` `--side-by-side` `--starting-file` `--strip-trailing-cr` `--text` `--to-file` `--unified` `--version` | 只比较；`--from-file/--to-file` 只是操作数别名，不执行 |
| `od` | `-A` `-N` `-S` `-a` `-b` `-c` `-d` `-f` `-i` `-j` `-l` `-o` `-s` `-t` `-w` `-x` `--address-radix` `--format` `--help` `--read-bytes` `--skip-bytes` `--strings` `--version` `--width` | 只读转储；`-v/--output-duplicates` 已删（名字命中词表） |
| `hexdump` | `-C` `-b` `-c` `-d` `-e` `-f` `-n` `-o` `-s` `-v` `-x` `--format` `--format-file` `--help` `--length` `--skip` `--version` | 只读转储；`-f/--format-file` 只解析格式串，不执行 |
| `strings` | `-a` `-e` `-f` `-h` `-n` `-t` `-v` `--all` `--bytes` `--encoding` `--help` `--print-file-name` `--radix` `--version` | 只读抽取可打印串 |
| `find` | `-H` `-L` `-P` `-a` `-amin` `-and` `-atime` `-cmin` `-ctime` `-depth` `-empty` `-false` `-gid` `-group` `-ignore_readdir_race` `-ilname` `-iname` `-ipath` `-iregex` `-iwholename` `-links` `-lname` `-ls` `-maxdepth` `-mindepth` `-mmin` `-mount` `-mtime` `-name` `-newer` `-newermt` `-noignore_readdir_race` `-noleaf` `-not` `-o` `-or` `-path` `-perm` `-print` `-print0` `-readable` `-regex` `-size` `-true` `-type` `-uid` `-user` `-wholename` `-writable` `-xdev` `-xtype` `--help` `--version` | 只读遍历；无 `-exec/-execdir/-ok/-delete/-fprintf/-fls`，`-executable/-printf` 已删 |
| `ps` | `-A` `-C` `-G` `-H` `-N` `-S` `-T` `-U` `-V` `-a` `-c` `-d` `-e` `-f` `-g` `-h` `-j` `-l` `-m` `-n` `-o` `-p` `-q` `-r` `-t` `-u` `-w` `-x` `-y` `--cmd` `--format` `--group` `--headers` `--help` `--no-headers` `--pid` `--sid` `--sort` `--tty` `--version` | 读 /proc；`-o` 是列格式 |
| `pstree` | `-A` `-G` `-T` `-U` `-V` `-a` `-c` `-h` `-l` `-n` `-p` `-s` `-t` `-u` `--arguments` `--ascii` `--compact` `--help` `--hide-threads` `--long` `--numeric-sort` `--show-parents` `--show-pids` `--thread-names` `--uid-changes` `--unicode` `--version` `--vt100` | 读 /proc |
| `free` | `-b` `-g` `-h` `-k` `-l` `-m` `-t` `-w` `--bytes` `--gibi` `--help` `--human` `--kibi` `--lohi` `--mebi` `--pebi` `--tebi` `--total` `--version` `--wide` | 读 /proc/meminfo |
| `uptime` | `-V` `-h` `-s` `--help` `--since` `--version` | 读 /proc/uptime；`-p/--pretty` 已删（名字命中词表） |
| `uname` | `-a` `-i` `-m` `-n` `-o` `-p` `-r` `-s` `-v` `--all` `--hardware-platform` `--help` `--kernel-name` `--kernel-release` `--kernel-version` `--machine` `--nodename` `--operating-system` `--processor` `--version` | 读内核标识 |
| `id` | `-G` `-Z` `-a` `-g` `-n` `-r` `-u` `-z` `--context` `--group` `--groups` `--help` `--name` `--real` `--user` `--version` `--zero` | 读当前凭据 |
| `groups` | `--help` `--version` | 读组 |
| `whoami` | （无选项） | 读当前用户 |
| `who` | `-H` `-T` `-a` `-b` `-d` `-m` `-p` `-q` `-r` `-s` `-t` `-u` `--all` `--boot` `--count` `--dead` `--heading` `--help` `--message` `--process` `--runlevel` `--short` `--time` `--users` `--version` `--writable` | 读 utmp；`-l/--login` 已删（名字命中词表） |
| `w` | `-V` `-f` `-h` `-i` `-s` `-u` `--from` `--help` `--ip-addr` `--no-current` `--no-header` `--short` `--version` | 读 utmp + /proc |
| `last` | `-F` `-R` `-a` `-d` `-f` `-i` `-n` `-s` `-t` `-w` `-x` `--dns` `--file` `--fullnames` `--fulltimes` `--help` `--hostlast` `--ip` `--limit` `--nohostname` `--since` `--system` `--time-format` `--until` `--version` | 读 wtmp（`-f` 只指定要读的文件） |
| `lastlog` | `-V` `-b` `-h` `-t` `-u` `--before` `--help` `--time` `--user` `--version` | 读 /var/log/lastlog |
| `vmstat` | `-D` `-S` `-V` `-a` `-d` `-f` `-h` `-m` `-n` `-p` `-s` `-t` `-w` `-y` `--active` `--disk` `--disk-sum` `--forks` `--help` `--no-first` `--one-header` `--partition` `--slabs` `--stats` `--timestamp` `--unit` `--version` `--wide` | 一次性采样；不允许间隔参数（`vmstat 1` 会无限轮询 → high） |
| `iostat` | `-N` `-c` `-d` `-g` `-h` `-j` `-k` `-m` `-o` `-p` `-t` `-x` `-y` `-z` `--compact` `--dec` `--help` `--human` `--version` | 一次性采样；同上 |
| `mpstat` | `-A` `-I` `-P` `-T` `-V` `-h` `-n` `-o` `-u` `--dec` `--help` `--version` | 一次性采样；同上 |
| `pidstat` | `-C` `-G` `-R` `-T` `-V` `-d` `-h` `-l` `-p` `-r` `-s` `-t` `-u` `-v` `-w` `--dec` `--help` `--human` `--verbose` `--version` | 一次性采样；同上 |
| `lsof` | `-F` `-L` `-P` `-S` `-U` `-V` `-X` `-a` `-b` `-c` `-d` `-g` `-h` `-i` `-l` `-n` `-o` `-p` `-s` `-t` `-u` `-w` `--help` `--version` | 读 /proc 的 fd 表；`-r` 已删（反复轮询） |
| `nproc` | `--all` `--cpus` `--help` `--ignore` `--version` | 读 CPU 数 |
| `getconf` | `-a` `-v` `--help` `--version` | 读系统配置常量 |
| `getenforce` | （无选项） | 读 SELinux 模式 |
| `sestatus` | `-V` `-b` `-h` `-v` `--boot` `--help` `--verbose` `--version` | 读 SELinux 状态 |
| `lsblk` | `-D` `-I` `-J` `-S` `-T` `-V` `-a` `-b` `-d` `-e` `-f` `-h` `-l` `-m` `-n` `-p` `-r` `-s` `-x` `-z` `--all` `--bytes` `--discard` `--exclude` `--fs` `--help` `--include` `--inverse` `--json` `--list` `--nodeps` `--noheadings` `--paths` `--perms` `--raw` `--scsi` `--sort` `--tree` `--version` `--zoned` | 读 /sys 块设备树；`-o/--output`、`-t/--topology` 已删（名字命中词表） |
| `lsmod` | （无选项） | 读 /proc/modules |
| `lscpu` | `-B` `-C` `-J` `-V` `-b` `-c` `-e` `-h` `-p` `-s` `-x` `-y` `--bytes` `--caches` `--extended` `--help` `--hex` `--json` `--offline` `--online` `--parse` `--physical` `--sysroot` `--version` | 读 /proc/cpuinfo；`--sysroot` 只换读取根 |
| `lspci` | `-A` `-D` `-F` `-M` `-P` `-b` `-d` `-i` `-k` `-m` `-n` `-q` `-r` `-s` `-t` `-v` `-vv` `-vvv` `-x` `-xxx` `-xxxx` `--help` `--version` | 读 PCI 配置空间；`-i/-F` 只指定数据文件 |
| `lsusb` | `-V` `-d` `-h` `-s` `-t` `-v` `--help` `--version` | 读 USB 树 |
| `lsns` | `-J` `-T` `-V` `-W` `-h` `-l` `-n` `-p` `-r` `-t` `-u` `--help` `--json` `--list` `--no-wrap` `--noheadings` `--notruncate` `--persistent` `--raw` `--task` `--tree` `--type` `--version` | 读 namespace 列表；`-o/--output` 已删 |
| `blkid` | `-L` `-U` `-V` `-d` `-h` `-i` `-k` `-l` `-p` `-s` `-t` `-u` `--help` `--info` `--label` `--list-filesystems` `--list-one` `--match-tag` `--match-token` `--no-encoding` `--probe` `--usages` `--uuid` `--version` | 读块设备探测缓存/元数据；`-c/--cache-file`（会写缓存）与 `--output` 已删 |
| `findmnt` | `-A` `-D` `-F` `-J` `-M` `-N` `-O` `-P` `-R` `-S` `-T` `-a` `-f` `-g` `-h` `-i` `-k` `-l` `-m` `-n` `-r` `-s` `-t` `-u` `-v` `-x` `--all` `--ascii` `--df` `--fake` `--first-only` `--fstab` `--help` `--invert` `--json` `--kernel` `--list` `--mountinfo` `--mountpoint` `--nofsroot` `--noheadings` `--notruncate` `--options` `--pairs` `--raw` `--real` `--source` `--tab-file` `--target` `--task` `--types` `--verbose` `--verify` `--version` | 读 /proc/self/mountinfo；`-F` 只指定要解析的 tab 文件；`--output` 已删 |
| `mountpoint` | `-V` `-d` `-h` `-n` `-q` `-x` `--devno` `--fs-devno` `--help` `--nofollow` `--quiet` `--version` | 只判断路径是否为挂载点 |
| `df` | `-B` `-H` `-P` `-T` `-a` `-h` `-i` `-k` `-l` `-m` `-t` `-v` `-x` `--all` `--block-size` `--exclude` `--help` `--human-readable` `--inodes` `--local` `--portability` `--print-type` `--si` `--total` `--type` `--verbose` `--version` | 读 statfs；`--output` 已删 |
| `du` | `-0` `-B` `-L` `-P` `-S` `-X` `-a` `-b` `-c` `-d` `-h` `-k` `-l` `-m` `-s` `-t` `-x` `--all` `--apparent-size` `--block-size` `--bytes` `--count-links` `--dereference` `--exclude` `--exclude-from` `--help` `--human-readable` `--max-depth` `--null` `--one-file-system` `--separate-dirs` `--summarize` `--threshold` `--time` `--total` `--version` | 只统计占用；`-X/--exclude-from` 只读排除清单 |
| `ss` | `-0` `-4` `-6` `-A` `-D` `-F` `-N` `-V` `-Z` `-a` `-e` `-f` `-h` `-i` `-l` `-m` `-n` `-o` `-p` `-r` `-s` `-t` `-u` `-w` `-x` `--all` `--contexts` `--diag` `--extended` `--family` `--filter` `--help` `--info` `--listening` `--memory` `--net` `--no-header` `--numeric` `--options` `--packet` `--processes` `--query` `--raw` `--summary` `--tcp` `--udp` `--unix` `--version` `--wide` | 读内核 socket 表；`-E/--events` 已删（事件模式会一直阻塞） |
| `netstat` | `-4` `-6` `-M` `-V` `-W` `-Z` `-a` `-e` `-g` `-h` `-i` `-l` `-n` `-o` `-p` `-r` `-s` `-t` `-u` `-v` `-x` `--all` `--context` `--extend` `--groups` `--help` `--interfaces` `--listening` `--masquerade` `--numeric` `--programs` `--route` `--statistics` `--tcp` `--timers` `--udp` `--unix` `--verbose` `--version` `--wide` | 读内核 socket 表 |
| `printenv` | `-0` `--null` | 只打印环境变量 |
| `which` | `-a` `-h` `-i` `-p` `-s` `-t` `-v` `--all` `--help` `--show-dot` `--show-tilde` `--skip-dot` `--skip-tilde` `--version` | 只在 PATH 里查找 |
| `systemctl` | `-a` `-l` `-n` `-p` `-q` `-t` `--all` `--failed` `--full` `--help` `--job-mode` `--lines` `--no-block` `--no-legend` `--plain` `--property` `--quiet` `--show-types` `--state` `--timestamp` `--type` `--value` `--version` | 只读动词白名单（status/show/is-*/list-*/cat…）；`--root/-H/--machine` 未登记；`--no-pager/--output` 已删 |
| `journalctl` | `-F` `-S` `-U` `-a` `-b` `-e` `-g` `-k` `-l` `-m` `-n` `-p` `-q` `-r` `-t` `-u` `-x` `--all` `--boot` `--disk-usage` `--dmesg` `--facility` `--field` `--full` `--grep` `--header` `--help` `--identifier` `--lines` `--list-boots` `--merge` `--no-full` `--no-hostname` `--priority` `--quiet` `--reverse` `--since` `--system` `--unit` `--until` `--user` `--utc` `--version` | 只读 journal；`--vacuum*/--rotate/--flush/--setup-keys/--cursor-file/--root` 未登记；`--no-pager/--output*` 已删 |
| `rpm` | `-V` `-a` `-d` `-f` `-h` `-l` `-p` `-q` `-s` `-v` `--all` `--docfiles` `--dump` `--fileclass` `--filecolor` `--fileprovide` `--filerequire` `--filesbypkg` `--help` `--last` `--list` `--nodeps` `--nodigest` `--nosignature` `--provides` `--qf` `--queryformat` `--requires` `--state` `--version` `--whatprovides` `--whatrequires` | 必须带 `-q/--query` 或 `-V/--verify`；只查询 rpmdb，不跑 scriptlet（`-i/-e/-U` 未登记，`--scripts/--configfiles` 已删） |
| `dnf` | `-C` `-d` `-q` `-v` `--all` `--arch` `--available` `--bugfix` `--cacheonly` `--color` `--debuglevel` `--disableexcludes` `--disablerepo` `--enablerepo` `--enhancement` `--exclude` `--extras` `--forcearch` `--help` `--installed` `--newpackage` `--no-color` `--nodocs` `--obsoletes` `--quiet` `--recent` `--releasever` `--repo` `--repoid` `--security` `--showduplicates` `--updates` `--upgrades` `--verbose` `--version` | 只查询动词（list/info/search…）；可能刷新 root 自有的元数据缓存（见 5.5） |
| `dnf5` | `-C` `-d` `-q` `-v` `--all` `--arch` `--available` `--bugfix` `--cacheonly` `--color` `--debuglevel` `--disableexcludes` `--disablerepo` `--enablerepo` `--enhancement` `--exclude` `--extras` `--forcearch` `--help` `--installed` `--newpackage` `--no-color` `--nodocs` `--obsoletes` `--quiet` `--recent` `--releasever` `--repo` `--repoid` `--security` `--showduplicates` `--updates` `--upgrades` `--verbose` `--version` | 同 `dnf` |
| `yum` | `-C` `-d` `-q` `-v` `--all` `--arch` `--available` `--bugfix` `--cacheonly` `--color` `--debuglevel` `--disableexcludes` `--disablerepo` `--enablerepo` `--enhancement` `--exclude` `--extras` `--forcearch` `--help` `--installed` `--newpackage` `--no-color` `--nodocs` `--obsoletes` `--quiet` `--recent` `--releasever` `--repo` `--repoid` `--security` `--showduplicates` `--updates` `--upgrades` `--verbose` `--version` | 同 `dnf` |
| `microdnf` | `-C` `-d` `-q` `-v` `--all` `--arch` `--available` `--cacheonly` `--color` `--debuglevel` `--disableexcludes` `--disablerepo` `--enablerepo` `--exclude` `--extras` `--forcearch` `--help` `--installed` `--no-color` `--nodocs` `--quiet` `--recent` `--releasever` `--repo` `--repoid` `--showduplicates` `--updates` `--upgrades` `--verbose` `--version` | 同 `dnf` |
| `ip` | `-0` `-4` `-6` `-N` `-V` `-a` `-all` `-b` `-br` `-d` `-details` `-f` `-h` `-help` `-j` `-json` `-l` `-n` `-netns` `-o` `-oneline` `-r` `-resolve` `-s` `--brief` `--family` `--help` `--loops` `--stats` `--version` | 只 `<对象> show|list`；`-p/--pretty` 已删（名字命中词表） |
| `date` | `-I` `-R` `-d` `-f` `-h` `-r` `-u` `--date` `--file` `--help` `--iso-8601` `--reference` `--rfc-3339` `--rfc-email` `--universal` `--utc` `--version` | 只格式化时间；`-s/--set` 未登记 |
| `hostname` | `-A` `-I` `-V` `-a` `-d` `-f` `-h` `-i` `-s` `-v` `--alias` `--all-fqdns` `--all-ip-addresses` `--domain` `--fqdn` `--help` `--ip-address` `--short` `--verbose` `--version` | 只读查询；`-F/--file`、`-b` 未登记 |
| `firewall-cmd` | （整条 argv 正则，见理由） | 整条 argv 必须匹配 `--state|--permanent|--version|--help|--zone=…|--list-*|--get-*|--query-*|--info-*`；没有任何改规则的形式 |
<!-- ROOT_EXEC_OPTION_TABLE_END -->

### 5.4 本轮从登记表移除的选项

| 命令 | 移除 | 理由 |
| --- | --- | --- |
| `rg` | `--pre`、`--pre-glob` | **critical**：`--pre` 以当前权限执行任意外部程序；`--pre-glob` 只服务于它 |
| `file` | `-z`、`--uncompress` | 对压缩文件 fork 外部解压程序，等于执行外部程序 |
| `file` | `-s`、`--special-files` | 真的去读块/字符设备，可长时间阻塞 |
| `file` | `-m/--magic-file`、`-f/--files-from`、`-e`、`-F/--separator`、`-P/--parameter`、`-d/--debug` | 让调用方指定“要解析的 magic/输入”，没必要给 root 开任意输入解析面 |
| `blkid` | `-c`、`--cache-file` | 会创建/更新缓存文件（写任意路径） |
| `ss` | `-E`、`--events` | 事件模式一直阻塞等事件 |
| `lsof` | `-r` | 按间隔无限重复 |
| `vmstat`、`iostat`、`mpstat`、`pidstat` | 位置参数（间隔/次数） | `vmstat 1` 永不退出；只允许一次性采样 |
| `journalctl` | `--no-pager`、`--pager-end`、`--catalog`、`-o/--output`、`--output-fields` | 名字命中词表；输出走管道，本就不会起 pager |
| `systemctl` | `--no-pager`、`-o/--output` | 同上 |
| `lsblk`、`lsns`、`findmnt`、`df` | `-o/--output` | 名字命中词表（语义只是选列，收窄不影响安全） |
| `lsblk` | `-t/--topology` | 名字含 `log`（语义只是拓扑视图） |
| `rpm` | `-c/--configfiles`、`--changelog`、`--scripts`、`--noscripts` | 名字命中词表；都只打印或不产生实际作用 |
| `dnf`、`dnf5`、`yum`、`microdnf` | `--noplugins` | 名字含 `plugin`；插件本来就随解释器加载，去掉它不改变安全边界 |
| `ip`、`uptime` | `-p/--pretty` | 名字含 `pre`；`ip` 仍有 `-br`，`uptime` 仍有 `-s` |
| `who` | `-l/--login` | 名字含 `log`（语义只是显示登录名） |
| `realpath` | `-L/--logical` | 名字含 `log`；分级本来就要真实路径 |
| `od` | `-v/--output-duplicates` | 名字含 `output` |
| `find` | `-executable`、`-printf` | 名字含 `exec`；`-printf` 的格式串会被当成位置参数，登记了也用不了 |

### 5.5 残余风险与取舍（明写）

- **`dnf/yum` 查询可能刷新元数据缓存**（写 `/var/cache/dnf`，root 自有目录，不接受调用方
  给的路径）。这是包管理器查询的固有行为；要绝对只读就带 `-C/--cacheonly`。写目标不可被
  JARVIS 指定，所以不是提权面。
- **输出量与阻塞**：允许的只读命令仍可能产出巨量输出（`cat` 一个超大文件）或读 `/dev` 下的
  特殊文件直到超时。broker 只保留 8KB 输出、`timeout_s` 上限 1800s、超时后 `killpg` 整组，
  期间占用 broker 的单一执行锁。这是**可用性**面，不是提权面。
- **短选项的语义**：所有能力型选项（`-z`、`-s`、`-c`、`-r`、`-E`、`-o FILE`）连同长名一起
  删了；仍保留的短名（`ls -o` 省略组名、`ps -o` 列格式、`ss -o` 计时器、`lsof -o` 偏移、
  `netstat -o` 计时器、`iostat/mpstat -o`）逐条核对过：只影响 stdout 格式。

## 6. 备份与交接文档

高危时 broker **同步**执行：

1. `/opt/jarvis/scripts/backup_server.sh --profile <config|full>`
   - 脚本内部：SQLite 一致性快照（full）→ git bundle → 配置快照（逐文件 sha256 + 清单）→
     tar → AES-256 → 分片 → 本地解密恢复校验（含配置清单逐项核对）→ 上传百度网盘 →
     核对远端片数/总字节 → 打印
     `backup-ok: name=… remote=… parts=… bytes=… profile=…`。
   - broker **只认这一行**，且 `profile=` 必须与请求档位完全一致：`full` 请求收到
     `profile=config` 的回执 → `backup_failed:profile_mismatch`，命令不执行。
     旧版 `uploaded: …（N 片，M 字节，远端核对一致）` 回执（不带 profile）已废弃，
     现在会算 `backup_unparsed_output`（fail-closed）。退出码非 0、超时、无这一行都算失败。
   - **部署顺序**：`backup_server.sh` 与 `jarvis-root-broker` 必须一起更新。只更新 broker
     而脚本还是旧版时，高危请求会全部被拒（拒绝比“用不明档位的备份放行”安全）。
   - 如果部署的备份脚本还没有 `--profile`（broker 会读脚本内容探测），broker 会无参数调用
     （即 full 备份）；此时 `config` 请求拿不到 `profile=config` 回执，仍会被拒绝。
2. 生成 `HANDOFF-<id>.md` 并上传到**同一个远端备份目录**，再 `baidu_client.py ls <remote>` 核对
   文件名与字节数。交接文档包含：
   - 生成时间、主机、内核、请求 id、K0 job id；
   - 当前 `/opt/jarvis` git HEAD；
   - 风险命中清单、备份名/远端目录/片数/字节、profile；
   - 命令原文（JSON）、`reason`、JARVIS 的 `handoff`——**三者与命中明细都先过统一脱敏**
     （`password=/token=/secret=` 等键值、`Bearer`、`sk-*`、`AKIA*`、`gh*_`、
     PEM/OpenSSH 私钥块、≥40 位大小写数字齐全的长随机串），文档里只留 `***` 占位。
     纯 hex 的 git HEAD、`HANDOFF-<id>.md`、备份名这类恢复必需标识不会被抹掉；
   - 从网盘下载分片 → 解密解包 → 校验（SQLite integrity_check + git bundle verify +
     配置清单 sha256）→ 还原数据库（full）→ 还原代码 → 还原配置 → 重启验证的完整命令；
   - 明确写出“本文档不含口令”，口令位置只写路径。

任何一步失败 → 写结果（`executed=false`）并返回，命令不执行。已经上传成功的备份会保留，
不会因为交接失败而删除。

## 7. 审计日志

`/var/log/jarvis-root-broker.jsonl`，root:root 0600，追加写，每条请求两行：

- `event=request`：ts、id、job_id、脱敏后的 argv、脱敏截断的 reason、风险摘要；
- `event=result`：同样字段 + ok/executed/rc/duration/error/backup/handoff/输出字节数。

**不写 stdout/stderr 内容**，避免把命令输出里的密钥落盘；常见 `password=/token=/secret=` 形式
在 argv 与 reason 里替换为 `***`。请求被拒也写一行 `event=rejected`。

## 8. 目录、权限与部署

### 8.1 目录/文件

```bash
# /etc/tmpfiles.d/jarvis-root-exec.conf
d /run/jarvis-root-exec 0755 root root -
d /run/jarvis-root-exec/queue 1770 root jarvis -
d /run/jarvis-root-exec/results 0750 root jarvis -
```

- `queue` 1770 + sticky：jarvis 只能新建自己的请求，删不了别人的；broker 以 root 清理。
- `results` 0750 root:jarvis：jarvis 能读回执，不能改。
- 审计日志由 broker 以 0600 创建；部署时可预创建：
  `install -m 0600 -o root -g root /dev/null /var/log/jarvis-root-broker.jsonl`。

### 8.2 单元文件

`/etc/systemd/system/jarvis-root-broker.service`：

```ini
[Unit]
Description=JARVIS root broker (backs up kernel-risky commands before running them)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/libexec/jarvis-root-broker
TimeoutStartSec=4h
Nice=5
```

`/etc/systemd/system/jarvis-root-broker.path`：

```ini
[Unit]
Description=JARVIS root broker queue watcher

[Path]
PathExistsGlob=/run/jarvis-root-exec/queue/*.json
Unit=jarvis-root-broker.service

[Install]
WantedBy=paths.target
```

`TimeoutStartSec=4h` 必须覆盖最坏情况：full 备份（SQLite 快照 + 百度分片上传）+ 命令 1800s。

### 8.3 部署顺序（Hermes 执行）

```bash
# 1) 备份脚本（先部署，保证 --profile 与 backup-ok 协议可用）
install -m 0755 -o root -g root scripts/backup_server.sh /opt/jarvis/scripts/backup_server.sh

# 2) root 侧 broker
install -m 0755 -o root -g root scripts/jarvis-root-broker /usr/local/libexec/jarvis-root-broker

# 3) 目录
cat > /etc/tmpfiles.d/jarvis-root-exec.conf <<'EOF'
d /run/jarvis-root-exec 0755 root root -
d /run/jarvis-root-exec/queue 1770 root jarvis -
d /run/jarvis-root-exec/results 0750 root jarvis -
EOF
chmod 0644 /etc/tmpfiles.d/jarvis-root-exec.conf
systemd-tmpfiles --create /etc/tmpfiles.d/jarvis-root-exec.conf

# 4) 单元
#    把上面的 service/path 写成 /etc/systemd/system/jarvis-root-broker.{service,path}
systemctl daemon-reload
systemctl enable --now jarvis-root-broker.path

# 5) 放行 K0 kind（先确认队列存在，否则 is_live 仍为 false）
grep -qx 'root.exec' /var/lib/jarvis/k0/LIVE || echo 'root.exec' >> /var/lib/jarvis/k0/LIVE
```

注意：`/opt/jarvis` 是生产 git 工作树；用 `install` 覆盖会让它变 dirty。更稳的做法是让仓库部署
流程把这两个文件同步到 `/opt/jarvis`（backup_server.sh 属于仓库内文件）并把 broker 装到
`/usr/local/libexec`（仓库外）。部署后用 `git -C /opt/jarvis status --short` 确认只出现预期文件。

### 8.4 验收

分级自检（不执行任何命令、不触发备份，只读文件系统元数据）：

```bash
/usr/bin/python3.11 -I - <<'PY'
import importlib.util, sys
from importlib.machinery import SourceFileLoader
loader = SourceFileLoader("broker_check", "/usr/local/libexec/jarvis-root-broker")
spec = importlib.util.spec_from_loader(loader.name, loader)
mod = importlib.util.module_from_spec(spec)
sys.modules[loader.name] = mod
loader.exec_module(mod)
for argv in (["/usr/bin/id"], ["systemctl", "status", "nginx"], ["awk", "1"],
             ["sed", "-i", "s/a/b/", "/tmp/x"], ["tar", "--to-command=sh", "-cf", "/tmp/x", "/tmp"],
             ["tee", "/tmp/x"], ["rm", "-rf", "/tmp/x"]):
    risk = mod.classify(argv)
    print(risk.level, risk.profile, [h.rule for h in risk.hits], argv)
PY
# 期望：前两条 low/none；awk、sed、tar、tee、rm 全部 high（rm 走 unverified/full）
```

低风险（不触发备份，验证端到端）：

```bash
ID=$(openssl rand -hex 16)
printf '%s' "{\"schema\":\"root_exec_req/1\",\"id\":\"$ID\",\"argv\":[\"/usr/bin/id\"],\"reason\":\"smoke low risk\",\"timeout_s\":10}" \
  > /run/jarvis-root-exec/queue/$ID.json
chown jarvis:jarvis /run/jarvis-root-exec/queue/$ID.json
sleep 3
cat /run/jarvis-root-exec/results/$ID.json
# 期望：ok=true, executed=true, rc=0, risk.level=low, 无 backup/handoff
tail -n 4 /var/log/jarvis-root-broker.jsonl
```

高危（会真的做一次备份并上传百度，确认闸门）：

```bash
mkdir -p /tmp/jarvis-root-exec-smoke
ID=$(openssl rand -hex 16)
printf '%s' "{\"schema\":\"root_exec_req/1\",\"id\":\"$ID\",\"argv\":[\"/usr/bin/chmod\",\"-R\",\"755\",\"/tmp/jarvis-root-exec-smoke\"],\"reason\":\"smoke high risk backup gate\",\"timeout_s\":30}" \
  > /run/jarvis-root-exec/queue/$ID.json
chown jarvis:jarvis /run/jarvis-root-exec/queue/$ID.json
# 高危会同步做一次真备份；备份耗时取决于数据库大小，轮询等结果
for i in $(seq 1 120); do
  [ -f /run/jarvis-root-exec/results/$ID.json ] && break
  sleep 5
done
cat /run/jarvis-root-exec/results/$ID.json
# 期望：risk.profile=config；backup.ok=true 且 remote 非空；handoff.remote 以 HANDOFF-<id>.md 结尾；rc=0
python3 /opt/jarvis/scripts/baidu_client.py ls '<backup.remote>'   # 能看到分片 + HANDOFF-<id>.md
```

拒绝路径（不产生备份，验证 fail-closed）：把 `JARVIS_ROOT_EXEC_BACKUP` 指向一个 `exit 1`
的脚本，直接以 root 运行 `JARVIS_ROOT_EXEC_BACKUP=/tmp/fail.sh /usr/local/libexec/jarvis-root-broker`
（或给 service 加 Environment= drop-in 后重启 path 单元），再发一条高危请求，期望
`backup_failed:*`、`executed=false`、命令未执行。验证后恢复配置。

### 8.5 停用/回滚部署

```bash
systemctl disable --now jarvis-root-broker.path
sed -i '/^root\.exec$/d' /var/lib/jarvis/k0/LIVE
# 可选：移除 helper 与目录
rm -f /usr/local/libexec/jarvis-root-broker
rm -f /etc/systemd/system/jarvis-root-broker.service /etc/systemd/system/jarvis-root-broker.path
rm -f /etc/tmpfiles.d/jarvis-root-exec.conf
systemctl daemon-reload
```

停用后 `is_live('root.exec')` 因队列不存在返回 false，K0 自动回到 shadow，不会再有新请求。

## 9. 安全边界与已知取舍

- broker 只由 systemd `.path` 触发，不监听端口、不接受网络输入。
- 请求文件必须是 `jarvis` 属主、普通文件、≤512KB；symlink/他人文件/超大文件直接拒绝。
- 无 shell：`argv[0]` 一定替换成 broker 自己解析出的可信绝对路径，其余参数原样 exec；环境只给 `PATH/HOME/LANG/TZ`，不继承守护进程的密钥环境。
- 超时杀整个进程组（SIGTERM → 5s → SIGKILL），避免 dnf 之类留下子进程。
- `root.exec` 的 K0 live 守卫不看 argv 里的绝对路径（`live.guard_live_access` 对该 kind 特判），
  因为这些路径正是它的用途；安全由 broker 的风险分级 + 备份闸门承担。其他 kind 的守卫不变。
- K1：默认 `off`。若开启 `JARVIS_K1_MODE=self_review`，未登记 operation 的 kind 会被 fail-closed
  拒绝，`root.exec` 因此暂不可用；要启用需先在 `k1_self_review`/`k1_approval_outbox` 登记规则并
  单独评审（本任务未改 K1）。
- 审计脱敏是“常见形式”的尽力而为，不是密钥扫描器；JARVIS 不应把密钥写进 argv/reason/handoff。
  同一条脱敏规则也用在交接文档（argv/reason/handoff/命中明细）上；长随机串的判定要求
  同时含大小写与数字，避免误抹纯 hex 的 git HEAD。
- 风险分级是正向白名单（§5）：low 只给“命令在登记表里**且**每个选项都在该命令的登记集合内”
  的 argv。黑名单时代被绕过三次（`journalctl --cursor-file`、`hostname -F/tmp/x`、
  `dnf list --refresh`），所以现在没登记的选项一律 high。代价是覆盖面收窄：
  `ls --color=always`、`cat notes.txt`（非路径类位置参数）、`tail -f` 这类写法都要走备份；
  要放宽只能往登记表里加选项并证明它不可写。
- 备份脚本与 broker 的**回执契约**是强耦合的：broker 只认 `backup-ok: … profile=<x>` 且档位
  必须相等。升级时两个文件必须一起部署，否则高危请求会被全部拒绝（fail-closed）。
- 分级读的是**文件系统元数据**（realpath/lstat）。符号链接在分级时已解析，但分级到执行之间
  链接仍可能被换（TOCTOU）；因为所有写类命令都走 high、备份成功后才执行，这个窗口不改变
  “没备份不执行”的底线（§5.1）。只读命令的同一窗口按**已接受风险第 4 条**处置：只能改变
  “读什么”，不能改成“写”或“执行”（能执行/能写的选项都不登记；`argv[0]` 执行时已绑定
  可信绝对路径），所以不按 high 计、也不改行为。
- `argv[0]` 的可信解析（红队第 5 轮 critical）：裸名只用固定 PATH
  `/usr/sbin:/usr/bin:/sbin:/bin` 解析；非裸名 realpath 后必须落在
  `/usr/bin`、`/usr/sbin`、`/bin`、`/sbin`；入口与目标都属 root、组/其他不可写，
  所在目录也属 root 且组/其他不可写。执行前一律用解析出的绝对路径替换 `argv[0]`；
  解析失败 → `untrusted_argv0`、不备份不执行。`/usr/bin/../tmp/id` 因此既拿不到
  low，也执行不了。
- 这是**完整性**闸门，不是**保密**闸门：high 命令在备份 + 交接成功后仍会以 root 执行，
  所以 root 可读的文件（`/etc/shadow` 等）JARVIS 依然读得到。要限制读，需要另做读权限策略。
- 备份覆盖 `backup_server.sh` 列举的路径：config 含 `/etc/{passwd,group,shadow,gshadow,
  sudoers,fstab,crypttab,hosts}`、`sudoers.d`、`firewalld`、`sshd_config` 与引导配置；
  `/root`、`/home` 的家目录内容、host key 不在快照内。交接文档会说明本次改了哪些类别，
  接手者需结合 `reason` 判断。
