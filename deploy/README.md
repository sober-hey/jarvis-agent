# 部署（Linux 生产目标）

状态：**草案，未在真实 Linux 主机上验收**。当前生产目标是阿里云 ECS / Alibaba Cloud Linux 4 x86_64。
依据见 [../docs/research/production_deploy_research.md](../docs/research/production_deploy_research.md)。

## 目录约定

| 路径 | 内容 |
|---|---|
| `/opt/jarvis` | 代码（只读，`ProtectSystem=strict` 下不可写） |
| `/opt/jarvis/.venv` | 依赖（部署时 `uv sync --locked --no-editable`，不在启动时联网） |
| `/var/lib/jarvis` | 运行数据（记忆库、语音片段） |
| `/var/lib/jarvis/.jarvis` | 语音网关硬编码读取的 TTS/ASR 凭据与录音（`jarvis:jarvis` 专属 0700 目录，文件 0600；见下方 BLOCKER 说明，不要和 `/etc/jarvis` 混淆） |
| `/var/log/jarvis` | 日志 |
| `/etc/jarvis` | 配置与凭据（`jarvis:jarvis` 专属 0700 目录，文件 0600；见下方 ENG-006 说明） |

## 安装步骤

```bash
# 1. 系统用户与目录
useradd --system --home /var/lib/jarvis --shell /usr/sbin/nologin jarvis
install -d -o jarvis -g jarvis -m 0750 /var/lib/jarvis /var/log/jarvis
install -d -o jarvis -g jarvis -m 0700 /etc/jarvis
# 语音网关硬编码读取 Path.home()/".jarvis"/{dashscope,volcengine}.key（无 CLI 覆盖
# 参数，见下方 BLOCKER 说明）；HOME=/var/lib/jarvis 单元已设置，所以是这里，不是 /etc/jarvis：
install -d -o jarvis -g jarvis -m 0700 /var/lib/jarvis/.jarvis

# 2. 代码与依赖（不要在 unit 里同步依赖，避免重启依赖公网）
install -d /opt/jarvis && rsync -a --exclude evidence/ ./ /opt/jarvis/
cd /opt/jarvis && uv sync --locked --no-editable --extra runtime
# 守护进程额外要求 engine-venv（Python 3.14），不是上面装的仓库 .venv（3.12）：
sh scripts/build_engine_runtime.sh

# 3. 凭据：owner 是 jarvis、0600（见下方 ENG-006 说明，不是 LoadCredential 的 0400）。
# 大脑 key、网关令牌、配置落 /etc/jarvis（两个单元都用 --config/--key-file/
# --token-file/--brain-key 显式指向这里）；dashscope/volcengine 的 TTS/ASR key 落
# /var/lib/jarvis/.jarvis（语音网关代码里没有对应的 CLI 参数可以指向别处，见下方 BLOCKER）。
install -m 0600 -o jarvis -g jarvis api.key            /etc/jarvis/api.key
install -m 0600 -o jarvis -g jarvis voice-gateway.token /etc/jarvis/voice-gateway.token
install -m 0600 -o jarvis -g jarvis config.json        /etc/jarvis/config.json
install -m 0600 -o jarvis -g jarvis dashscope.key      /var/lib/jarvis/.jarvis/dashscope.key
install -m 0600 -o jarvis -g jarvis volcengine.key     /var/lib/jarvis/.jarvis/volcengine.key

# 4. 单元
install -m 0644 deploy/systemd/jarvis-*.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now jarvis-daemon.service jarvis-voice-gateway.service
```

## 几个不能改错的点（来自调研，均有出处）

1. `StartLimitIntervalSec` / `StartLimitBurst` 必须写在 `[Unit]`，写在 `[Service]` 会被静默忽略，崩溃循环拦不住。
2. `KillMode=control-group`，不要用 `mixed`：混合模式下主进程按时退出时可能漏杀子进程，残留子进程会让单元进 failed，`Restart=` 不生效。
3. `WatchdogSec` 的心跳必须由事件循环内的任务发。用独立线程定时 ping，事件循环卡死时线程照样在 ping，watchdog 等于没有。
4. 不用 `DynamicUser=yes`：UID 每次启动可能变，和「稳定属主的 SQLite + 备份去重」冲突；`Path.home()` 也会指向 `/`。改用静态 `jarvis` 用户，并把沙箱项逐条手写。
5. **不用 `LoadCredential=`**（ENG-006，2026-10-23 审计）：`LoadCredential` 把文件复制进
   `$CREDENTIALS_DIRECTORY`，权限固定 0400；但 `packaging/product_config.py` 的
   `read_key`/`read_config` 校验凭据/配置文件必须是**当前运行用户拥有、恰好 0600、无硬链接**
   （父目录恰好 0700），0400 永远通不过，而且仓库里没有任何代码读
   `$CREDENTIALS_DIRECTORY`——照 `LoadCredential` 装单元会在参数都对的前提下仍然每次拒绝凭据。
   两个可选方案里本次选了 (a)：单元以专属 `jarvis` 用户运行，`/etc/jarvis` 本身就是该用户
   0700 私有目录，凭据文件直接 0600 落在里面（上面的安装步骤），`ExecStart` 的
   `--config`/`--key-file` 直接指向 `/etc/jarvis/...`。方案 (b)（改 `product_config.py` 认
   `$CREDENTIALS_DIRECTORY` 下 0400+当前用户视为合法）本次**未做**——那是 `packaging/` 核心
   校验逻辑，这次的改动范围只到部署模板和运维脚本，不碰 `product_config.py`。若将来想换成
   (b)，两处改动都要做：校验逻辑本身，以及把 `ExecStart` 参数换成读
   `$CREDENTIALS_DIRECTORY/<name>` 而不是 `/etc/jarvis/<name>`。
   环境变量依旧不用：`Environment=` 会出现在 `/proc/<pid>/environ`，凭据目录不会向下进程树
   传播，这条判断不变。
6. **[BLOCKER] 语音网关单元必须显式 `Environment=HOME=...`**（独立评审 2026-10-24）：
   `voice/voice_volcengine.py:47` 的 `DEFAULT_KEY_PATH` 和 `voice/voice_dashscope.py:27` 的
   `KEY_PATH` 都硬编码 `Path.home() / ".jarvis" / <key 文件名>`，且没有 CLI 覆盖参数（不同于
   `--brain-key`/`--token-file`/`--config`，它们已经显式指向 `/etc/jarvis`）；
   `voice/voice_gateway.py:132` 的 `UTTERANCE_DIR`（最近录音）同样硬编码
   `Path.home()/".jarvis"/"utterances"`。systemd 对 `User=` 单元默认不填充 `$HOME`（没配
   `PAMName=` 就不会从 NSS 填），不显式设置的话这三处会直接读/建失败，不是读到别的用户目录。
   `jarvis-voice-gateway.service` 现在显式 `Environment=HOME=/var/lib/jarvis`（即
   `useradd --home` 设的那个目录），凭据因此装在 `/var/lib/jarvis/.jarvis/`（上面的安装步骤）
   而不是 `/etc/jarvis`——不是喜好，是代码本身没给选择权。`/var/lib/jarvis/.jarvis` 已经在
   `ReadWritePaths=/var/lib/jarvis` 范围内，不需要再加路径。

   **两个常驻程序实际读写的路径**（`grep Path.home\(\)\|~/.jarvis` 两个程序得到）：

   | 程序 | 路径 | 读/写 | 来源 | 单元覆盖 |
   |---|---|---|---|---|
   | 语音网关 | `/etc/jarvis/voice-gateway.token` | 读 | `--token-file` | `ConfigurationDirectory=jarvis` |
   | 语音网关 | `/etc/jarvis/config.json` | 读 | `--config` | 同上 |
   | 语音网关 | `/etc/jarvis/api.key` | 读 | `--brain-key` | 同上 |
   | 语音网关 | `/var/lib/jarvis/loop-data` | 读写 | `--data-dir` | `ReadWritePaths=/var/lib/jarvis` |
   | 语音网关 | `/var/log/jarvis/voice-gateway.log` | 写 | `--log`（`RotatingFileHandler`） | `LogsDirectory=jarvis` |
   | 语音网关 | `/var/lib/jarvis/.jarvis/dashscope.key` | 读 | 硬编码，无 CLI 参数 | `Environment=HOME=` + `ReadWritePaths` |
   | 语音网关 | `/var/lib/jarvis/.jarvis/volcengine.key` | 读 | 硬编码，无 CLI 参数 | 同上 |
   | 语音网关 | `/var/lib/jarvis/.jarvis/utterances/` | 读写 | 硬编码，无 CLI 参数 | 同上 |
   | 守护进程 | `/var/lib/jarvis/loop-data` | 读写 | `--data-root`（含 `daemon.heartbeat`、`daemon.lock`、`mind.db` 等全部 SQLite 库） | `ReadWritePaths=/var/lib/jarvis` |
   | 守护进程 | `/etc/jarvis/config.json` | 读 | `--config` | `ConfigurationDirectory=jarvis` |
   | 守护进程 | `/etc/jarvis/api.key` | 读 | `--key-file` | 同上 |
   | 守护进程 | `/var/lib/jarvis/health/health.db` | 读写 | `daemon_wiring.configured_health_db()`，走 `JARVIS_HOME` 环境变量 | `Environment=JARVIS_HOME=` + `ReadWritePaths` |

   守护进程传了 `--data-root`/`--config`/`--key-file` 后不会退回 `Path.home()`，所以它的单元不需要
   额外设 `HOME=`（`JARVIS_HOME=/var/lib/jarvis` 已经覆盖了 `configured_health_db()` 的唯一
   Path.home() 退路）；语音网关则两者都要，因为上面三处硬编码路径没有 `JARVIS_HOME` 这道退路。

   ```bash
   systemd-analyze verify deploy/systemd/jarvis-daemon.service
   systemd-analyze verify deploy/systemd/jarvis-voice-gateway.service
   # 两次都验过（含本条修复后）：语法/字段都通过，唯一报错是 ExecStart 的二进制在沙盒里
   # 不存在（/opt/jarvis 没有真实部署），这是预期的。
   ```

## 网络入口

网关目前是明文 `ws://` + 共享 Bearer，**只能用于内网或 Tailscale**：

- 首选：设备侧走 Tailscale，网关只监听回环 + Tailscale 地址。
- 若要公网：前面加 Caddy/Nginx 终止 TLS（`wss://`），并对客户端做证书或 token 校验；不要把 8765 直接暴露到公网。
- Web 面板仍只监听回环，需要远程访问就通过 SSH 隧道。

## 备份与恢复

```bash
# 每日热备份：数据根下全部 SQLite 库（在线一致性快照 + integrity_check + sha256）
# 加 config.json；密钥文件默认不备份（见下）。保留 30 天，可用 --keep-days 覆盖。
JARVIS_BACKUP_DIR=/var/backups/jarvis python3 scripts/backup_data.py backup \
  --data-root /var/lib/jarvis/loop-data --config-root /etc/jarvis

# 旧路径 scripts/backup_mind_db.sh 仍可用（薄包装，原样转发到上面的脚本），
# 现有 launchd/cron/systemd timer 不用改。
```

备份覆盖的库以运行时实际存在的 `*.db` 文件为准（不是硬编码清单），当前至少含
`mind.db`、`daemon.db`、`outreach.db`、`memory.db`、`affect.db`、`reflection.db`、
`model_registry.db`、`engine-home/state.db`、`skills/registry.db`。密钥/令牌
（`*.key`、`*.token`）**默认不备份**：备份目录的保留期、异地同步目标往往比凭据轮换策略更松，
把密钥和可能需要给第三方存储、调试的数据快照放在一起增加泄露面；真要连密钥一起备份用
`--include-keys`（仍然是本机 0600，不额外加密）。每次备份落盘 0700 目录、0600 文件，并写
`manifest.json`（每个文件 sha256、大小；SQLite 库还有 `PRAGMA integrity_check` 结果）与
`latest.json`（供 `scripts/healthcheck.py` 读备份年龄）。

恢复演练：

```bash
python3 scripts/backup_data.py verify /var/backups/jarvis/<时间戳目录>
python3 scripts/backup_data.py verify /var/backups/jarvis/<时间戳目录> \
  --restore-into /tmp/jarvis-restore-trial   # 额外在另一空目录里复制+再跑一次 integrity_check
```

`verify` 重新计算每个文件的 sha256 与 manifest 比对，并对每个 SQLite 库重跑
`PRAGMA integrity_check` 核对（不是只信任备份时记的结果）。`--restore-into` 额外证明"这份
备份在别的机器/目录上也能被复制出来并打开"，但不会把它接到任何正在运行的进程上——真正切换
到恢复出的数据根仍需手工停服务、替换目录、再启动。异地：把备份目录用 restic 推到对象存储。

## 令牌轮换（撤权）

网关用共享 Bearer 令牌，没有逐设备吊销机制；令牌一旦外泄，唯一手段是整体轮换：

```bash
scripts/rotate_gateway_token.sh --dry-run   # 先看要做什么
scripts/rotate_gateway_token.sh             # 生成新令牌、原子落盘、重启网关
```

脚本只做「生成—落盘—重启—验证监听」，不代填设备：轮换后要在 Mac/iPhone/Watch
设置页各填一次新令牌。旧令牌随即失效（本机网关实测：无 token 与错误 token 均返回 401）。

## 健康检查

```bash
python3 scripts/healthcheck.py          # 人读
python3 scripts/healthcheck.py --json   # 告警系统读，异常退出码 1
```

检查项：网关端口、近 30 分钟是否有设备 hello、守护进程心跳（读 `daemon.heartbeat` 的
`status`/`failing_stages`，degraded 也报）、最近一次模型响应（`mind.db` 的 `model_response`）
多久以前、vendor 完整性（实际文件数对比 `VENDOR_MANIFEST.json`）、最新备份年龄（`scripts/
backup_data.py` 写的 `latest.json`，超过 48 小时报警）、记忆库与 WAL 体积、磁盘余量、三个
进程 RSS。同一问题一小时内只报一次（`--alert-state-dir`，去重状态落盘，不含问题原文只含
稳定分类键）。建议挂 systemd timer 每 5 分钟跑一次，异常时通过 iMessage 告警。

单元文件的 `systemd-analyze verify` 命令见上方「几个不能改错的点」第 6 条（含两个常驻程序的
实际读写路径清单与单元配置的对应关系）。
